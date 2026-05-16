from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import re
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Any
from uuid import uuid4

# Pydub на Python 3.13 пока работает нестабильно из-за удаления audioop.
# Поэтому завершаем работу сразу с понятным сообщением, не дожидаясь ImportError.
if sys.version_info >= (3, 13):
    print(
        "Этот бот нужно запускать на Python 3.12 или ниже, "
        "потому что pydub пока несовместим с Python 3.13."
    )
    raise SystemExit(1)

import imageio_ffmpeg

# Подставляем путь к ffmpeg в PATH ещё до импорта pydub.
# Это убирает предупреждение "Couldn't find ffmpeg or avconv" на старте.
_BUNDLED_FFMPEG_PATH = Path(imageio_ffmpeg.get_ffmpeg_exe())
_BUNDLED_FFMPEG_DIR = str(_BUNDLED_FFMPEG_PATH.parent)
os.environ["PATH"] = _BUNDLED_FFMPEG_DIR + os.pathsep + os.environ.get("PATH", "")
os.environ["IMAGEIO_FFMPEG_EXE"] = str(_BUNDLED_FFMPEG_PATH)

# Pydub проверяет наличие системного ffmpeg ещё на этапе импорта и может вывести
# предупреждение, хотя ниже мы явно подменяем путь на рабочий бинарник из imageio-ffmpeg.
warnings.filterwarnings(
    "ignore",
    message="Couldn't find ffmpeg or avconv - defaulting to ffmpeg, but may not work",
    category=RuntimeWarning,
)
warnings.filterwarnings(
    "ignore",
    message="Couldn't find ffprobe or avprobe - defaulting to ffprobe, but may not work",
    category=RuntimeWarning,
)

from pydub import AudioSegment
from telegram import ReplyKeyboardMarkup, Update
from telegram.error import Conflict
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

# ВАЖНО:
# Вручную устанавливать ffmpeg больше не нужно.
# Он подтягивается автоматически через зависимость imageio-ffmpeg,
# а ниже бот сам подключает этот бинарник для работы с pydub и конвертацией аудио.


logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# Состояния диалога для ConversationHandler.
SELECT_MODE, WAIT_AUDIO_1, WAIT_AUDIO_2, WAIT_AUDIO_3, WAIT_RESULT_TITLE = range(5)


# Базовые пути проекта.
BASE_DIR = Path(__file__).resolve().parent
AUDIO_DIR = BASE_DIR / "audio"
TEMP_DIR = BASE_DIR / "temp"


# Путь к автоматически найденному ffmpeg.
FFMPEG_EXE: Path | None = None


# Конфигурация режимов и текстов шагов.
MODE_NAMES = {"raif", "gos"}
STEP_PROMPTS = {
    1: "Пожалуйста, загрузите аудио с ФИО",
    2: "Загрузите аудио с подтверждением перевода",
    3: "Загрузите аудио с номером документа",
}


def build_main_menu() -> ReplyKeyboardMarkup:
    """Создаёт клавиатуру главного меню с двумя кнопками режимов."""
    return ReplyKeyboardMarkup([["raif", "gos"]], resize_keyboard=True)


def ensure_directories() -> None:
    """Создаёт временную папку temp, если её ещё нет."""
    TEMP_DIR.mkdir(parents=True, exist_ok=True)


def configure_audio_backend() -> None:
    """
    Находит ffmpeg из пакета imageio-ffmpeg и подключает его к приложению.

    Это избавляет пользователя от ручной установки ffmpeg в систему.
    """
    global FFMPEG_EXE

    ffmpeg_path = _BUNDLED_FFMPEG_PATH
    FFMPEG_EXE = ffmpeg_path

    # Pydub использует это поле при export в MP3 через ffmpeg.
    AudioSegment.converter = str(ffmpeg_path)
    AudioSegment.ffmpeg = str(ffmpeg_path)

    logger.info("Используется ffmpeg из Python-зависимостей: %s", ffmpeg_path)


def get_ffmpeg_executable() -> str:
    """Возвращает путь к ffmpeg или поднимает понятную ошибку конфигурации."""
    if FFMPEG_EXE is None:
        raise RuntimeError("ffmpeg ещё не инициализирован. Сначала вызовите configure_audio_backend().")
    return str(FFMPEG_EXE)


def run_ffmpeg_command(arguments: list[str]) -> None:
    """
    Запускает ffmpeg с переданными аргументами.

    Используем subprocess напрямую, чтобы не зависеть от ffprobe.
    Это делает обработку аудио на Windows заметно надёжнее.
    """
    command = [get_ffmpeg_executable(), "-y", *arguments]
    logger.info("Запуск ffmpeg: %s", " ".join(command))

    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        check=False,
    )

    if completed.returncode != 0:
        stderr_text = completed.stderr.strip()
        stdout_text = completed.stdout.strip()
        details = stderr_text or stdout_text or "ffmpeg завершился с ошибкой без подробностей."
        raise RuntimeError(details)


def validate_static_audio_files() -> list[Path]:
    """
    Проверяет наличие всех обязательных служебных MP3-файлов.

    Возвращает список отсутствующих файлов. Если список пустой,
    значит структура аудио подготовлена корректно.
    """
    required_files = [
        AUDIO_DIR / "raif" / "audio1.mp3",
        AUDIO_DIR / "raif" / "audio2.mp3",
        AUDIO_DIR / "raif" / "audio3.mp3",
        AUDIO_DIR / "gos" / "audio1.mp3",
        AUDIO_DIR / "gos" / "audio2.mp3",
        AUDIO_DIR / "gos" / "audio3.mp3",
    ]
    return [file_path for file_path in required_files if not file_path.exists()]


def get_static_audio_sequence(mode: str) -> list[Path]:
    """
    Возвращает список служебных аудио для выбранного режима.

    Для режима 'raif' используются файлы из audio/raif/,
    для режима 'gos' — из audio/gos/.
    """
    mode_dir = AUDIO_DIR / mode
    return [
        mode_dir / "audio1.mp3",
        mode_dir / "audio2.mp3",
        mode_dir / "audio3.mp3",
    ]


def normalize_audio_title(raw_title: str) -> tuple[str, str]:
    """Готовит название для отправки аудиофайла и безопасное имя файла."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw_title).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "result"

    base_name = Path(cleaned).stem.strip(" .") or "result"
    return base_name, f"{base_name}.mp3"


def guess_source_suffix(update: Update) -> str:
    """
    Пытается определить расширение загруженного пользователем файла.

    Для voice Telegram почти всегда присылает OGG, поэтому возвращаем '.ogg'.
    Для обычного audio стараемся взять расширение из имени файла или MIME-типа.
    """
    message = update.effective_message
    if message is None:
        return ".bin"

    if message.voice:
        return ".ogg"

    if message.audio and message.audio.file_name:
        suffix = Path(message.audio.file_name).suffix
        if suffix:
            return suffix

    if message.audio and message.audio.mime_type:
        guessed = mimetypes.guess_extension(message.audio.mime_type)
        if guessed == ".mpga":
            return ".mp3"
        if guessed:
            return guessed

    return ".bin"


def build_temp_file_path(user_id: int, name: str, suffix: str) -> Path:
    """Формирует уникальный путь во временной папке для конкретного пользователя."""
    unique_id = uuid4().hex
    return TEMP_DIR / f"{user_id}_{name}_{unique_id}{suffix}"


def convert_audio_to_mp3(source_path: Path, target_path: Path) -> None:
    """
    Конвертирует пользовательский аудиофайл в MP3 через ffmpeg.

    Такой подход одинаково хорошо обрабатывает и voice/ogg, и обычные audio-вложения.
    """
    run_ffmpeg_command(
        [
            "-i",
            str(source_path),
            "-vn",
            "-codec:a",
            "libmp3lame",
            "-q:a",
            "2",
            str(target_path),
        ]
    )


def convert_mp3_to_wav(source_path: Path, target_path: Path) -> None:
    """
    Конвертирует MP3 во временный WAV.

    Это нужно для склейки через pydub без зависимости от ffprobe:
    WAV pydub читает нативно и стабильно.
    """
    run_ffmpeg_command(
        [
            "-i",
            str(source_path),
            "-vn",
            "-f",
            "wav",
            str(target_path),
        ]
    )


def concatenate_mp3_files(file_paths: list[Path]) -> Path:
    """
    Склеивает список MP3-файлов в один итоговый файл.

    Функция принимает список путей к MP3-файлам и возвращает путь
    к сгенерированному итоговому MP3 в папке temp/.
    """
    if not file_paths:
        raise ValueError("Список MP3-файлов для склейки пуст.")

    combined = AudioSegment.empty()
    temp_wav_files: list[Path] = []

    try:
        for file_path in file_paths:
            wav_path = TEMP_DIR / f"concat_{uuid4().hex}.wav"
            temp_wav_files.append(wav_path)

            # Сначала переводим MP3 в WAV через ffmpeg,
            # затем читаем WAV через pydub без дополнительных системных утилит.
            convert_mp3_to_wav(file_path, wav_path)
            combined += AudioSegment.from_wav(wav_path)

        output_path = TEMP_DIR / f"result_{uuid4().hex}.mp3"
        combined.export(output_path, format="mp3")
        return output_path
    finally:
        for wav_path in temp_wav_files:
            try:
                if wav_path.exists():
                    wav_path.unlink()
            except OSError as error:
                logger.warning("Не удалось удалить временный WAV %s: %s", wav_path, error)


def register_temp_file(user_data: dict[str, Any], file_path: Path) -> None:
    """Сохраняет путь во временных данных пользователя, чтобы позже удалить файл."""
    temp_files = user_data.setdefault("temp_files", [])
    temp_files.append(str(file_path))


def cleanup_temp_files(user_data: dict[str, Any]) -> None:
    """
    Удаляет все временные файлы, связанные с текущей пользовательской сессией.

    Если какие-то файлы уже удалены или заблокированы, это логируется,
    но не ломает работу бота.
    """
    for file_name in user_data.get("temp_files", []):
        file_path = Path(file_name)
        try:
            if file_path.exists():
                file_path.unlink()
        except OSError as error:
            logger.warning("Не удалось удалить временный файл %s: %s", file_path, error)

    user_data["temp_files"] = []


def reset_user_session(user_data: dict[str, Any]) -> None:
    """
    Полностью очищает пользовательскую сессию:
    удаляет временные файлы и сбрасывает выбранный режим/шаги.
    """
    cleanup_temp_files(user_data)
    for key in ("mode", "current_step", "user_audio1", "user_audio2", "user_audio3", "pending_result_path"):
        user_data.pop(key, None)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Обрабатывает команду /start.

    Сбрасывает незавершённую сессию пользователя, показывает приветствие
    и клавиатуру с кнопками выбора режима.
    """
    reset_user_session(context.user_data)

    message = update.effective_message
    if message:
        await message.reply_text(
            "Здравствуйте! Выберите режим: raif или gos.",
            reply_markup=build_main_menu(),
        )

    return SELECT_MODE


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Дополнительная команда /cancel.

    Полезна, если пользователь хочет вручную прервать текущий сценарий
    и вернуться к начальному экрану выбора режима.
    """
    reset_user_session(context.user_data)

    message = update.effective_message
    if message:
        await message.reply_text(
            "Текущий сценарий отменён. Выберите режим: raif или gos.",
            reply_markup=build_main_menu(),
        )

    return SELECT_MODE


async def choose_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Обрабатывает нажатие кнопок 'raif' и 'gos'.

    После выбора режима бот начинает пошаговый сбор трёх аудио от пользователя.
    """
    message = update.effective_message
    if message is None or message.text is None:
        return SELECT_MODE

    selected_mode = message.text.strip().lower()
    if selected_mode not in MODE_NAMES:
        await message.reply_text(
            "Пожалуйста, выберите один из режимов: raif или gos.",
            reply_markup=build_main_menu(),
        )
        return SELECT_MODE

    reset_user_session(context.user_data)
    context.user_data["mode"] = selected_mode
    context.user_data["current_step"] = 1

    await message.reply_text(STEP_PROMPTS[1])
    return WAIT_AUDIO_1


async def invalid_menu_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Обрабатывает любые неподходящие сообщения в главном меню.

    Если пользователь прислал не текст кнопки, мягко просим выбрать режим.
    """
    message = update.effective_message
    if message:
        await message.reply_text(
            "Сейчас нужно выбрать режим с помощью кнопок: raif или gos.",
            reply_markup=build_main_menu(),
        )
    return SELECT_MODE


async def save_user_audio_as_mp3(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    storage_key: str,
) -> Path:
    """
    Скачивает присланное пользователем аудио и сохраняет его в формате MP3.

    Алгоритм такой:
    1. Получаем файл из Telegram.
    2. Временно сохраняем исходный файл в temp/.
    3. Конвертируем его в MP3 через ffmpeg.
    4. Регистрируем итоговый MP3 для последующей очистки.
    """
    message = update.effective_message
    if message is None:
        raise RuntimeError("Не удалось получить сообщение пользователя.")

    telegram_media = message.voice or message.audio
    if telegram_media is None:
        raise ValueError("В сообщении нет аудио или voice-вложения.")

    user_id = update.effective_user.id if update.effective_user else 0
    source_suffix = guess_source_suffix(update)
    source_path = build_temp_file_path(user_id, f"{storage_key}_source", source_suffix)
    target_path = build_temp_file_path(user_id, storage_key, ".mp3")

    telegram_file = await context.bot.get_file(telegram_media.file_id)
    await telegram_file.download_to_drive(custom_path=str(source_path))
    logger.info("Файл пользователя сохранён во временный путь: %s", source_path)

    try:
        await asyncio.to_thread(convert_audio_to_mp3, source_path, target_path)
    except Exception:
        try:
            if target_path.exists():
                target_path.unlink()
        except OSError as error:
            logger.warning("Не удалось удалить повреждённый временный MP3 %s: %s", target_path, error)
        raise
    finally:
        try:
            if source_path.exists():
                source_path.unlink()
        except OSError as error:
            logger.warning("Не удалось удалить исходный временный файл %s: %s", source_path, error)

    register_temp_file(context.user_data, target_path)
    context.user_data[storage_key] = str(target_path)
    logger.info("Аудио пользователя конвертировано в MP3: %s", target_path)

    return target_path


async def handle_audio_step(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step_number: int,
) -> int:
    """
    Универсальный обработчик шагов 1-3.

    На каждом шаге:
    - сохраняем пользовательское аудио как MP3;
    - переходим к следующему шагу;
    - после третьего файла запускаем склейку и отправку результата.
    """
    storage_key = f"user_audio{step_number}"
    next_step = step_number + 1
    message = update.effective_message

    try:
        await save_user_audio_as_mp3(update, context, storage_key)
    except Exception as error:
        logger.exception("Ошибка при сохранении пользовательского аудио: %s", error)
        if message:
            await message.reply_text(
                "Не удалось обработать это аудио. "
                "Проверьте файл и пришлите аудиофайл или голосовое сообщение ещё раз."
            )
            await message.reply_text(STEP_PROMPTS[step_number])
        return {
            1: WAIT_AUDIO_1,
            2: WAIT_AUDIO_2,
            3: WAIT_AUDIO_3,
        }[step_number]

    if step_number < 3:
        context.user_data["current_step"] = next_step
        if message:
            await message.reply_text(STEP_PROMPTS[next_step])
        return {
            1: WAIT_AUDIO_2,
            2: WAIT_AUDIO_3,
        }[step_number]

    if message:
        await message.reply_text("Аудио генерируется...")

    return await generate_and_request_title(update, context)


async def receive_audio_1(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Принимает первое аудио пользователя: файл с ФИО."""
    return await handle_audio_step(update, context, step_number=1)


async def receive_audio_2(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Принимает второе аудио пользователя: подтверждение перевода."""
    return await handle_audio_step(update, context, step_number=2)


async def receive_audio_3(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Принимает третье аудио пользователя: номер документа."""
    return await handle_audio_step(update, context, step_number=3)


async def invalid_audio_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Обрабатывает сообщения, которые пришли вместо аудио на одном из шагов.

    Бот не двигается дальше и повторяет текущую инструкцию, пока не получит
    audio или voice.
    """
    current_step = context.user_data.get("current_step", 1)
    prompt_text = STEP_PROMPTS.get(current_step, STEP_PROMPTS[1])

    message = update.effective_message
    if message:
        await message.reply_text(
            "Пожалуйста, пришлите именно аудиофайл или голосовое сообщение."
        )
        await message.reply_text(prompt_text)

    return {
        1: WAIT_AUDIO_1,
        2: WAIT_AUDIO_2,
        3: WAIT_AUDIO_3,
    }.get(current_step, WAIT_AUDIO_1)


async def generate_and_send_result(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """
    Собирает итоговую последовательность файлов, склеивает их и отправляет пользователю.

    Порядок склейки строго соответствует ТЗ:
    audio1 + user_audio1 + user_audio2 + audio2 + user_audio3 + audio3
    """
    message = update.effective_message
    mode = context.user_data.get("mode")

    try:
        if mode not in MODE_NAMES:
            raise ValueError("Режим не выбран или повреждены данные пользовательской сессии.")

        static_audio = get_static_audio_sequence(mode)
        user_audio1 = Path(context.user_data["user_audio1"])
        user_audio2 = Path(context.user_data["user_audio2"])
        user_audio3 = Path(context.user_data["user_audio3"])

        files_to_merge = [
            static_audio[0],
            user_audio1,
            user_audio2,
            static_audio[1],
            user_audio3,
            static_audio[2],
        ]

        result_path = await asyncio.to_thread(concatenate_mp3_files, files_to_merge)
        register_temp_file(context.user_data, result_path)
        logger.info("Итоговый MP3-файл создан: %s", result_path)

        if message:
            with result_path.open("rb") as audio_file:
                await message.reply_audio(audio=audio_file, caption="Готовое аудио")

            await message.reply_text(
                "Выберите режим для новой операции: raif или gos.",
                reply_markup=build_main_menu(),
            )
    except Exception as error:
        logger.exception("Ошибка при генерации итогового аудио: %s", error)
        if message:
            await message.reply_text(
                "Не удалось сгенерировать итоговое аудио. "
                "Проверьте зависимости и наличие служебных MP3-файлов, затем попробуйте ещё раз.",
                reply_markup=build_main_menu(),
            )
    finally:
        reset_user_session(context.user_data)

    return SELECT_MODE


async def generate_and_request_title(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Собирает итоговый файл и просит пользователя ввести название."""
    message = update.effective_message
    mode = context.user_data.get("mode")

    try:
        if mode not in MODE_NAMES:
            raise ValueError("Режим не выбран или повреждены данные пользовательской сессии.")

        static_audio = get_static_audio_sequence(mode)
        user_audio1 = Path(context.user_data["user_audio1"])
        user_audio2 = Path(context.user_data["user_audio2"])
        user_audio3 = Path(context.user_data["user_audio3"])

        files_to_merge = [
            static_audio[0],
            user_audio1,
            user_audio2,
            static_audio[1],
            user_audio3,
            static_audio[2],
        ]

        result_path = await asyncio.to_thread(concatenate_mp3_files, files_to_merge)
        register_temp_file(context.user_data, result_path)
        context.user_data["pending_result_path"] = str(result_path)
        logger.info("Итоговый MP3-файл создан: %s", result_path)
    except Exception as error:
        logger.exception("Ошибка при генерации итогового аудио: %s", error)
        if message:
            await message.reply_text(
                "Не удалось сгенерировать итоговое аудио. "
                "Проверьте зависимости и наличие служебных MP3-файлов, затем попробуйте ещё раз.",
                reply_markup=build_main_menu(),
            )
        reset_user_session(context.user_data)
        return SELECT_MODE

    if message:
        try:
            await message.reply_text("Файл готов, введите название для аудио.")
        except Exception as error:
            logger.warning("Не удалось отправить запрос названия файла: %s", error)

    return WAIT_RESULT_TITLE


async def send_result_audio_with_title(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Отправляет готовое аудио с названием, введённым пользователем."""
    message = update.effective_message
    if message is None or message.text is None:
        return WAIT_RESULT_TITLE

    pending_result_path = context.user_data.get("pending_result_path")
    if not pending_result_path:
        if message:
            await message.reply_text(
                "Не найден готовый файл. Начните заново через /start.",
                reply_markup=build_main_menu(),
            )
        reset_user_session(context.user_data)
        return SELECT_MODE

    title, filename = normalize_audio_title(message.text)
    result_path = Path(pending_result_path)

    try:
        with result_path.open("rb") as audio_file:
            await message.reply_audio(
                audio=audio_file,
                caption="Готовое аудио",
                title=title,
                filename=filename,
            )

        reset_user_session(context.user_data)
        if message:
            await message.reply_text(
                "Выберите режим для новой операции: raif или gos.",
                reply_markup=build_main_menu(),
            )
        return SELECT_MODE
    except Exception as error:
        logger.exception("Не удалось отправить готовое аудио: %s", error)
        if message:
            await message.reply_text("Не удалось отправить аудио. Попробуйте ещё раз ввести название.")
        return WAIT_RESULT_TITLE


async def invalid_result_title_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Просит ввести название текстом, если в этом шаге пришло не-текстовое сообщение."""
    message = update.effective_message
    if message:
        await message.reply_text("Пожалуйста, введите название текстом.")
    return WAIT_RESULT_TITLE


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Глобальный обработчик необработанных ошибок.

    Нужен для логирования неожиданных исключений, чтобы бот не падал молча.
    При возможности отправляет пользователю вежливое сообщение об ошибке.
    """
    if isinstance(context.error, Conflict):
        logger.error(
            "Telegram вернул 409 Conflict: этот токен уже используется другим запущенным "
            "экземпляром бота. Остановите второй процесс и запустите только один экземпляр."
        )
        context.application.stop_running()
        return

    if context.error:
        logger.error(
            "Необработанная ошибка в боте",
            exc_info=(type(context.error), context.error, context.error.__traceback__),
        )
    else:
        logger.error("Необработанная ошибка в боте без объекта исключения.")

    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "Произошла внутренняя ошибка. Попробуйте ещё раз с команды /start.",
                reply_markup=build_main_menu(),
            )
        except Exception as error:
            logger.warning("Не удалось отправить сообщение об ошибке пользователю: %s", error)


def build_application(token: str) -> Application:
    """Создаёт и настраивает экземпляр Telegram-приложения."""
    conversation_handler = ConversationHandler(
        entry_points=[CommandHandler("start", start_command)],
        states={
            SELECT_MODE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, choose_mode),
                MessageHandler(~filters.COMMAND, invalid_menu_input),
            ],
            WAIT_AUDIO_1: [
                MessageHandler(filters.VOICE | filters.AUDIO, receive_audio_1),
                MessageHandler(~filters.COMMAND, invalid_audio_input),
            ],
            WAIT_AUDIO_2: [
                MessageHandler(filters.VOICE | filters.AUDIO, receive_audio_2),
                MessageHandler(~filters.COMMAND, invalid_audio_input),
            ],
            WAIT_AUDIO_3: [
                MessageHandler(filters.VOICE | filters.AUDIO, receive_audio_3),
                MessageHandler(~filters.COMMAND, invalid_audio_input),
            ],
            WAIT_RESULT_TITLE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, send_result_audio_with_title),
                MessageHandler(~filters.COMMAND, invalid_result_title_input),
            ],
        },
        fallbacks=[
            CommandHandler("start", start_command),
            CommandHandler("cancel", cancel_command),
        ],
        allow_reentry=True,
    )

    application = Application.builder().token(token).build()
    application.add_handler(conversation_handler)
    application.add_error_handler(error_handler)
    return application

def main() -> None:
    """
    Точка входа в программу.

    Проверяет переменную окружения BOT_TOKEN, создаёт нужные папки,
    инициализирует ffmpeg из зависимостей, валидирует служебные аудиофайлы
    и запускает long polling.
    """
    token = os.getenv("BOT_TOKEN")
    if not token:
        logger.error("Переменная окружения BOT_TOKEN не задана. Завершение работы.")
        return

    ensure_directories()
    configure_audio_backend()

    missing_files = validate_static_audio_files()
    if missing_files:
        logger.error("Не найдены обязательные служебные аудиофайлы:")
        for file_path in missing_files:
            logger.error("  %s", file_path)
        logger.error("Исправьте структуру папок и перезапустите бота.")
        return

    application = build_application(token)
    logger.info("Бот запущен и ожидает сообщения...")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
