import asyncio
import csv
import io
import logging
import os
import time
from datetime import datetime

import openpyxl
from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field

load_dotenv()

logger = logging.getLogger(__name__)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_PROXY = os.getenv("GEMINI_PROXY", "").strip()

PRIMARY_MODEL = os.getenv("GEMINI_MODEL", "gemini-4-hydrogen").strip()
FALLBACK_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
]


class ParsedShiftItem(BaseModel):
    date: str = Field(description="Дата YYYY-MM-DD")
    cafe: str = Field(
        description=(
            "По цвету ячейки: красный/розовый -> 'Покровка', "
            "оранжевый/жёлтый -> 'Стремянный', "
            "синий/голубой -> 'Даунка'. Иначе текст или 'Не указана'."
        )
    )
    start_time: str = Field(description="Начало HH:MM")
    end_time: str = Field(description="Конец HH:MM")
    duration: float = Field(description="Часы (например 8.5)")


class EmployeeSchedule(BaseModel):
    employee_name: str = Field(description="Имя сотрудника как в таблице")
    shifts: list[ParsedShiftItem] = Field(default_factory=list)


class ScheduleParseResult(BaseModel):
    employees: list[EmployeeSchedule] = Field(default_factory=list)


def _get_model_chain() -> list[str]:
    chain = [PRIMARY_MODEL] if PRIMARY_MODEL else []
    for model_name in FALLBACK_MODELS:
        if model_name not in chain:
            chain.append(model_name)
    return chain


def _get_gemini_client() -> genai.Client:
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY не задан в файле .env")

    client_args: dict = {"http2": False}
    if GEMINI_PROXY:
        client_args["proxy"] = GEMINI_PROXY

    return genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(
            timeout=120_000,
            client_args=client_args,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def _get_generation_config(model_name: str) -> types.GenerateContentConfig:
    config_kwargs: dict = {
        "response_mime_type": "application/json",
        "response_schema": ScheduleParseResult,
        "temperature": 0.1,
    }
    # Thinking budget = 0 поддерживается только для Flash-моделей
    if "flash" in model_name and "pro" not in model_name:
        config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)

    return types.GenerateContentConfig(**config_kwargs)


def _compress_image(image_bytes: bytes, max_side: int = 1280) -> bytes:
    with Image.open(io.BytesIO(image_bytes)) as img:
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=82, optimize=True)
        return out.getvalue()


def _detect_fill_color_label(cell) -> str:
    fill = getattr(cell, "fill", None)
    if not fill or not fill.fill_type or fill.fill_type == "none":
        return ""

    fg = getattr(fill, "fgColor", None) or getattr(fill, "start_color", None)
    if not fg or fg.type != "rgb" or not fg.rgb:
        return ""

    rgb_hex = str(fg.rgb)[-6:].upper()
    if rgb_hex in ("000000", "FFFFFF"):
        return ""

    try:
        r = int(rgb_hex[0:2], 16)
        g = int(rgb_hex[2:4], 16)
        b = int(rgb_hex[4:6], 16)
    except ValueError:
        return ""

    if max(r, g, b) - min(r, g, b) < 35:
        return ""

    if b > r and b > g:
        return "синий"
    if r > b and r >= g:
        if g >= 115:
            return "оранжевый"
        return "красный"
    return ""


def _excel_bytes_to_text(file_bytes: bytes, filename: str) -> str:
    lower_name = filename.lower()
    if lower_name.endswith(".csv"):
        decoded = file_bytes.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(decoded))
        lines = [" | ".join(cell.strip() for cell in row) for row in reader if any(row)]
        return "\n".join(lines)

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    output_parts: list[str] = []

    for sheet_name in wb.sheetnames:
        sheet = wb[sheet_name]
        output_parts.append(f"=== Лист: {sheet_name} ===")
        for row in sheet.iter_rows():
            formatted_cells = []
            has_content = False
            for cell in row:
                val = str(cell.value).strip() if cell.value is not None else ""
                if val:
                    has_content = True
                    color_label = _detect_fill_color_label(cell)
                    if color_label:
                        formatted_cells.append(f"{val} [цвет: {color_label}]")
                    else:
                        formatted_cells.append(val)
                else:
                    formatted_cells.append("")

            if has_content:
                output_parts.append(" | ".join(formatted_cells))

    return "\n".join(output_parts)


def _build_prompt(date_range: str | None = None) -> str:
    now = datetime.now()
    date_hint = (
        f"ВАЖНО: шапка с датами обрезана или не указана. Пользователь указал период графика: {date_range}. "
        "Распредели столбцы таблицы слева направо строго по этим датам.\n"
        if date_range
        else "Если год не указан — бери текущий год и ближайший месяц.\n"
    )
    return (
        f"Ты парсер графика бариста. Сегодня {now.strftime('%Y-%m-%d')} (год {now.year}).\n"
        f"{date_hint}"
        "Извлеки рабочие смены КАЖДОГО сотрудника. Выходные ('х', 'В', 'ВЫХ', пустые) пропускай.\n"
        "Время приводи к HH:MM, считай duration в часах.\n"
        "Поле cafe определяй строго по цвету заливки ячейки или пометке [цвет: ...]:\n"
        "- красный/розовый -> 'Покровка'\n"
        "- оранжевый/жёлтый -> 'Стремянный'\n"
        "- синий/голубой -> 'Даунка'\n"
        "Если цвета нет — бери название из текста ('Покровка', 'Стремянный', 'Даунка') или 'Не указана'."
    )


def _generate_with_fallback(contents: list) -> ScheduleParseResult:
    client = _get_gemini_client()
    last_error: Exception | None = None

    for idx, model_name in enumerate(_get_model_chain()):
        try:
            logger.info("Отправляю график в модель %s...", model_name)
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=_get_generation_config(model_name),
            )
            if not response.text:
                raise ValueError(f"Модель {model_name} вернула пустой ответ")
            return ScheduleParseResult.model_validate_json(response.text)
        except genai_errors.APIError as e:
            logger.warning(
                "Модель %s вернула ошибку API (%s), пробую следующую...", model_name, e
            )
            last_error = e
            if idx < len(_get_model_chain()) - 1:
                time.sleep(1.5)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Ошибка при обработке ответа %s (%s), пробую следующую...",
                model_name,
                e,
            )
            last_error = e
            if idx < len(_get_model_chain()) - 1:
                time.sleep(1.5)

    raise RuntimeError(
        f"Все модели Gemini не смогли распознать график. Последняя ошибка: {last_error}"
    )


def _sync_parse_image(
    compressed_bytes: bytes, date_range: str | None = None
) -> ScheduleParseResult:
    contents = [
        types.Part.from_bytes(data=compressed_bytes, mime_type="image/jpeg"),
        _build_prompt(date_range),
    ]
    return _generate_with_fallback(contents)


def _sync_parse_excel(table_text: str) -> ScheduleParseResult:
    contents = [f"{_build_prompt()}\n\nТаблица:\n{table_text}"]
    return _generate_with_fallback(contents)


async def parse_schedule_from_image(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    date_range: str | None = None,
) -> ScheduleParseResult:
    """Распознаёт график смен с фотографии или скриншота через Gemini."""
    compressed_bytes = _compress_image(image_bytes)
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_sync_parse_image, compressed_bytes, date_range),
            timeout=130.0,
        )
    except TimeoutError as e:
        raise RuntimeError(
            "Превышено время ожидания ответа от Gemini (130 сек)."
        ) from e


async def parse_schedule_from_excel(
    file_bytes: bytes, filename: str
) -> ScheduleParseResult:
    """Распознаёт график смен из файла Excel (.xlsx) или CSV через Gemini."""
    table_text = _excel_bytes_to_text(file_bytes, filename)
    if not table_text.strip():
        return ScheduleParseResult(employees=[])
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_sync_parse_excel, table_text),
            timeout=130.0,
        )
    except TimeoutError as e:
        raise RuntimeError(
            "Превышено время ожидания ответа от Gemini (130 сек)."
        ) from e
