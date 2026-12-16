import asyncio
import csv
import io
import logging
import os
import time
from datetime import datetime
from typing import TypeVar

import openpyxl
from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field

from constants import ALLOWED_RATES, CAFES, normalize_cafe_name, snap_rate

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

TModel = TypeVar("TModel", bound=BaseModel)


class ParsedShiftItem(BaseModel):
    date: str = Field(description="Дата YYYY-MM-DD")
    cafe: str = Field(
        description=(
            "Кофейня: только 'Бауманка', 'Покровка' или 'Павелецкая'. "
            "По цвету ячейки: красный/розовый -> 'Покровка', "
            "оранжевый/жёлтый -> 'Павелецкая' (бывш. Стремянный), "
            "синий/голубой -> 'Бауманка' (Старокирочный). "
            "Сленг: 'покра'/'покрой' -> 'Покровка', 'пава'/'стремянный' -> 'Павелецкая', "
            "'старокирочный'/'старокирка'/'баум'/'бауманка'/'даунка' -> 'Бауманка'. "
            "Иначе 'Не указана'."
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


class GeminiTextShiftItem(BaseModel):
    date: str = Field(description="Дата смены строго в формате YYYY-MM-DD")
    cafe: str = Field(
        description="Одна из точек: 'Бауманка', 'Покровка', 'Павелецкая' или 'Не указана'"
    )
    start_time: str = Field(description="Время начала HH:MM или '—'")
    end_time: str = Field(description="Время окончания HH:MM или '—'")
    duration: float = Field(description="Длительность в часах (например 8.5)")
    amount: int | None = Field(
        default=None, description="Сумма за смену в рублях, если указана"
    )
    rate: int | None = Field(
        default=None, description="Почасовая ставка 280 или 380, если удаётся определить"
    )


class GeminiTextSummaryResult(BaseModel):
    shifts: list[GeminiTextShiftItem] = Field(default_factory=list)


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


def _get_generation_config(
    model_name: str, response_schema: type[BaseModel]
) -> types.GenerateContentConfig:
    config_kwargs: dict = {
        "response_mime_type": "application/json",
        "response_schema": response_schema,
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
    cafes_list = ", ".join(f"'{c}'" for c in CAFES)
    date_hint = (
        f"ВАЖНО: шапка с датами обрезана или не указана. Пользователь указал период графика: {date_range}. "
        "Распредели столбцы таблицы слева направо строго по этим датам.\n"
        if date_range
        else "Если год не указан — бери текущий год и ближайший месяц (с учётом перехода декабрь/январь).\n"
    )
    return (
        f"Ты парсер графика бариста. Сегодня {now.strftime('%Y-%m-%d')} (год {now.year}).\n"
        f"{date_hint}"
        "Извлеки рабочие смены КАЖДОГО сотрудника. Выходные ('х', 'В', 'ВЫХ', пустые) пропускай.\n"
        "Время приводи к HH:MM, считай duration в часах.\n"
        "Поле cafe определяй строго по цвету заливки ячейки, названию листа/заголовка или пометке [цвет: ...]:\n"
        "- красный/розовый -> 'Покровка'\n"
        "- оранжевый/жёлтый -> 'Павелецкая'\n"
        "- синий/голубой -> 'Бауманка'\n"
        "Сленг и старые названия: 'покра'/'покрой' -> 'Покровка', "
        "'пава'/'павеляга'/'стремянный'/'стремянка' -> 'Павелецкая', "
        "'старокирочный'/'старокирка'/'баум'/'бауманка'/'бауманская'/'даунка' -> 'Бауманка'.\n"
        f"Допустимые точки: {cafes_list} (или 'Не указана', если определить невозможно)."
    )


def _build_text_summary_prompt(raw_text: str) -> str:
    now = datetime.now()
    cafes_list = ", ".join(f"'{c}'" for c in CAFES)
    return (
        f"Ты парсер сообщений о сменах бариста из рабочих чатов и топика «подсчет часов». "
        f"Сегодня {now.strftime('%Y-%m-%d')} (год {now.year}).\n"
        "Извлеки все отдельные рабочие смены из сообщения.\n"
        "Правила:\n"
        f"1. Допустимые канонические названия точек (cafe): {cafes_list}.\n"
        "   Распознавай разговорные сокращения и любые падежи:\n"
        "   - 'покра', 'покры', 'на покре', 'покру', 'покрой', 'покровка' -> 'Покровка'\n"
        "   - 'пава', 'павы', 'на паве', 'паву', 'павой', 'павеляга', 'павелецкая', 'стремянный', 'стремянка' -> 'Павелецкая'\n"
        "   - 'старокирочный', 'на старокирочном', 'старокирка', 'кирочный', 'баум', 'на бауме', 'бауманка', 'на бауманке', 'бауманская', 'даунка' -> 'Бауманка'\n"
        "   Если точка указана заголовком над блоком смен — применяй её ко всем сменам блока до следующего заголовка.\n"
        "2. Итоговые строки ('Итого часов...', 'Итого зп...', 'Общая зп...', 'Всего...') ИГНОРИРУЙ — это НЕ смены.\n"
        "3. Если год у даты не указан (или написано 'сегодня'/'вчера'/'8 декабря'), определяй дату относительно сегодняшнего дня с учётом перехода декабрь/январь.\n"
        "4. Время приводи к HH:MM, длительность (duration) — число часов (например 8.5).\n"
        "5. Если указана сумма (amount) за смену и часы, определи ставку (rate), округляя к 280 или 380.\n\n"
        f"Текст сообщения:\n{raw_text}"
    )


def _normalize_schedule_result(result: ScheduleParseResult) -> ScheduleParseResult:
    for emp in result.employees:
        for shift in emp.shifts:
            normalized = normalize_cafe_name(shift.cafe)
            if normalized:
                shift.cafe = normalized
    return result


def _generate_with_fallback(contents: list, response_schema: type[TModel]) -> TModel:
    client = _get_gemini_client()
    last_error: Exception | None = None

    for idx, model_name in enumerate(_get_model_chain()):
        try:
            logger.info("Отправляю запрос в модель %s...", model_name)
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=_get_generation_config(model_name, response_schema),
            )
            if not response.text:
                raise ValueError(f"Модель {model_name} вернула пустой ответ")
            return response_schema.model_validate_json(response.text)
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
        f"Все модели Gemini не смогли распознать данные. Последняя ошибка: {last_error}"
    )


def _sync_parse_image(
    compressed_bytes: bytes, date_range: str | None = None
) -> ScheduleParseResult:
    contents = [
        types.Part.from_bytes(data=compressed_bytes, mime_type="image/jpeg"),
        _build_prompt(date_range),
    ]
    return _normalize_schedule_result(
        _generate_with_fallback(contents, ScheduleParseResult)
    )


def _sync_parse_excel(table_text: str) -> ScheduleParseResult:
    contents = [f"{_build_prompt()}\n\nТаблица:\n{table_text}"]
    return _normalize_schedule_result(
        _generate_with_fallback(contents, ScheduleParseResult)
    )


def _sync_parse_text_summary(raw_text: str) -> GeminiTextSummaryResult:
    contents = [_build_text_summary_prompt(raw_text)]
    return _generate_with_fallback(contents, GeminiTextSummaryResult)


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


async def parse_text_summary_with_gemini(
    raw_text: str, default_rate: int | None = None
) -> list[dict]:
    """Фоллбэк-парсер текстовых сводок и пересланных сообщений через Gemini API."""
    try:
        parsed = await asyncio.wait_for(
            asyncio.to_thread(_sync_parse_text_summary, raw_text),
            timeout=90.0,
        )
    except TimeoutError as e:
        raise RuntimeError(
            "Превышено время ожидания ответа от Gemini при разборе текста (90 сек)."
        ) from e

    items: list[dict] = []
    for s in parsed.shifts:
        if s.duration <= 0 or s.duration > 24:
            continue
        cafe = normalize_cafe_name(s.cafe) or "Не указана"
        rate = s.rate if s.rate in ALLOWED_RATES else None
        if rate is None and s.amount and s.duration > 0:
            rate = snap_rate(s.amount / s.duration)
        if rate is None and default_rate in ALLOWED_RATES:
            rate = default_rate

        items.append(
            {
                "date": s.date,
                "cafe": cafe,
                "start_time": s.start_time,
                "end_time": s.end_time,
                "duration": round(float(s.duration), 2),
                "amount": s.amount,
                "rate": rate,
            }
        )
    return items
