import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from ai_parser import parse_text_summary_with_gemini
from constants import (
    ALLOWED_RATES,
    infer_shift_year,
    normalize_cafe_name,
    parse_shift_time_input,
    snap_rate,
)

logger = logging.getLogger(__name__)

SUMMARY_LINE_RE = re.compile(
    r"^\s*(?:итого|итог\b|общая\s+зп|общий\s+итог|общая\s+сумма|"
    r"всего\b|к\s+выплате|зп\s+итого|сумма\s*:|итогов)",
    re.IGNORECASE,
)

RU_MONTHS_MAP: dict[str, int] = {
    "янв": 1,
    "фев": 2,
    "мар": 3,
    "апр": 4,
    "май": 5,
    "мая": 5,
    "мае": 5,
    "июн": 6,
    "июл": 7,
    "авг": 8,
    "сен": 9,
    "окт": 10,
    "ноя": 11,
    "дек": 12,
}

DATE_NUMERIC_RE = re.compile(
    r"(?<!\d)(?P<day>\d{1,2})\.(?P<month>\d{1,2})(?:\.(?P<year>\d{2,4}))?(?!\d)"
)

DATE_RU_MONTH_RE = re.compile(
    r"(?<!\d)(?P<day>\d{1,2})\s+"
    r"(?P<mword>январ[яеь]|янв\.?|феврал[яеь]|фев\.?|март[ае]?|мар\.?|"
    r"апрел[яеь]|апр\.?|ма[йяе]|июн[яеь]|июн\.?|июл[яеь]|июл\.?|"
    r"август[ае]?|авг\.?|сентябр[яеь]|сен\.?|сент\.?|октябр[яеь]|окт\.?|"
    r"ноябр[яеь]|ноя\.?|декабр[яеь]|дек\.?)"
    r"(?:\s+(?P<year>\d{4}))?",
    re.IGNORECASE,
)

RELATIVE_DATE_RE = re.compile(r"\b(?P<rel>сегодня|вчера)\b", re.IGNORECASE)

TIME_RANGE_RE = re.compile(
    r"(?P<h1_m1>\d{1,2}[:.]\d{2})\s*[-–—]\s*(?P<h2_m2>\d{1,2}[:.]\d{2})"
)

TIME_FROM_TO_RE = re.compile(
    r"\bс\s*(?P<t1>\d{1,2}(?:[:.]\d{2})?)\s*до\s*(?P<t2>\d{1,2}(?:[:.]\d{2})?)\b",
    re.IGNORECASE,
)

TIME_SHORT_RANGE_RE = re.compile(
    r"(?<!\d|\.)(?P<h1>\d{1,2})\s*[-–—]\s*(?P<h2>\d{1,2})(?!\d|[:.])"
)

DURATION_PARENS_RE = re.compile(
    r"\(\s*(?P<dur>\d+(?:[.,]\d+)?)\s*(?:ч\.?|час(?:а|ов)?)?\s*\)",
    re.IGNORECASE,
)

AMOUNT_RE = re.compile(
    r"(?<!\d)(?P<amount>\d{3,6}(?:\s?\d{3})*)\s*(?:р\.?|руб\.?|₽)?\s*$",
    re.IGNORECASE,
)


@dataclass
class ParsedTextShift:
    date: str  # YYYY-MM-DD
    cafe: str
    start_time: str
    end_time: str
    duration: float
    rate: int | None
    amount: int | None = None
    is_duplicate: bool = False

    def to_dict(self) -> dict:
        return {
            "date": self.date,
            "cafe": self.cafe,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "duration": self.duration,
            "rate": self.rate,
            "amount": self.amount,
            "is_duplicate": self.is_duplicate,
        }


@dataclass
class TextParseResult:
    shifts: list[ParsedTextShift] = field(default_factory=list)
    method: str = "regex"
    unparsed_lines: list[str] = field(default_factory=list)


def _is_summary_line(line: str) -> bool:
    return bool(SUMMARY_LINE_RE.search(line.strip()))


def _extract_date_from_line(
    line: str, ref_date: date | None
) -> tuple[date, tuple[int, int]] | None:
    """Извлекает дату (ДД.ММ[.ГГГГ], '8 декабря' или 'сегодня'/'вчера') и её позицию в строке."""
    ref = ref_date or datetime.now().date()

    # Важно: не путать время вроде 06.30-15.00 с датой!
    for m in DATE_NUMERIC_RE.finditer(line):
        # Проверяем, не идёт ли сразу дефис со вторым временем (06.30-15.00)
        after = line[m.end() : m.end() + 8]
        before = line[max(0, m.start() - 3) : m.start()]
        if re.match(r"^\s*[-–—]\s*\d{1,2}\.\d{2}", after) or re.search(
            r"[-–—]\s*$", before
        ):
            continue
        day = int(m.group("day"))
        month = int(m.group("month"))
        year_raw = m.group("year")
        if year_raw:
            year = int(year_raw)
            if year < 100:
                year += 2000
        else:
            year = infer_shift_year(day, month, ref_date=ref)
        try:
            return date(year, month, day), m.span()
        except ValueError:
            continue

    ru_m = DATE_RU_MONTH_RE.search(line)
    if ru_m:
        day = int(ru_m.group("day"))
        mword = ru_m.group("mword").lower().rstrip(".")[:3]
        month = RU_MONTHS_MAP.get(mword, 0)
        if month:
            year = (
                int(ru_m.group("year"))
                if ru_m.group("year")
                else infer_shift_year(day, month, ref_date=ref)
            )
            try:
                return date(year, month, day), ru_m.span()
            except ValueError:
                pass

    rel_m = RELATIVE_DATE_RE.search(line)
    if rel_m:
        rel_word = rel_m.group("rel").lower()
        target = ref - timedelta(days=1) if rel_word == "вчера" else ref
        return target, rel_m.span()

    return None


def _has_time_interval(line: str) -> bool:
    return bool(
        TIME_RANGE_RE.search(line)
        or TIME_FROM_TO_RE.search(line)
        or TIME_SHORT_RANGE_RE.search(line)
    )


def _extract_cafe_header(line: str) -> str | None:
    """Распознаёт строку-заголовок кофейни (например 'Старокирочный', 'Баум', 'Пава', 'На Покре:')."""
    stripped = line.strip()
    if not stripped or _is_summary_line(stripped):
        return None
    if _extract_date_from_line(stripped, None) or _has_time_interval(stripped):
        return None
    cleaned = re.sub(r"[^а-яёa-z0-9\s-]", " ", stripped, flags=re.IGNORECASE).strip()
    words = cleaned.split()
    if not words or len(words) > 6:
        return None
    return normalize_cafe_name(cleaned)


def _parse_single_shift_line(
    line: str,
    current_cafe: str | None,
    default_rate: int | None,
    ref_date: date | None,
) -> ParsedTextShift | None:
    stripped = line.strip()
    if not stripped or _is_summary_line(stripped):
        return None

    date_info = _extract_date_from_line(stripped, ref_date)
    if not date_info:
        return None
    shift_dt, date_span = date_info

    # Убираем найденную дату из строки, чтобы числа даты не мешали поиску часов '8-16'
    without_date = (stripped[: date_span[0]] + " " + stripped[date_span[1] :]).strip()
    if not without_date:
        return None

    # Ищем интервал времени: '06:30-15:00', 'с 8 до 16', '8-16'
    time_match = TIME_RANGE_RE.search(without_date)
    from_to_match = None if time_match else TIME_FROM_TO_RE.search(without_date)
    short_match = (
        None
        if (time_match or from_to_match)
        else TIME_SHORT_RANGE_RE.search(without_date)
    )

    if time_match:
        raw_interval = f"{time_match.group('h1_m1')}-{time_match.group('h2_m2')}"
        parsed_time = parse_shift_time_input(raw_interval)
        time_span = time_match.span()
    elif from_to_match:
        raw_interval = f"с {from_to_match.group('t1')} до {from_to_match.group('t2')}"
        parsed_time = parse_shift_time_input(raw_interval)
        time_span = from_to_match.span()
    elif short_match:
        raw_interval = f"{short_match.group('h1')}-{short_match.group('h2')}"
        parsed_time = parse_shift_time_input(raw_interval)
        time_span = short_match.span()
    else:
        return None

    if not parsed_time:
        return None

    start_time, end_time, computed_duration = parsed_time

    # Ищем явную длительность в скобках, например (8,5ч)
    duration = computed_duration
    tail_after_time = without_date[time_span[1] :]
    dur_match = DURATION_PARENS_RE.search(tail_after_time)
    if dur_match:
        try:
            explicit_dur = round(float(dur_match.group("dur").replace(",", ".")), 2)
            if 0 < explicit_dur <= 24:
                duration = explicit_dur
        except ValueError:
            pass
        tail_for_amount = tail_after_time[dur_match.end() :].strip()
    else:
        tail_for_amount = tail_after_time.strip()

    # Ищем сумму в конце строки
    amount: int | None = None
    amount_match = AMOUNT_RE.search(tail_for_amount)
    if amount_match:
        amount_digits = re.sub(r"\s+", "", amount_match.group("amount"))
        try:
            amount = int(amount_digits)
        except ValueError:
            amount = None

    # Определяем ставку (280 или 380)
    rate: int | None = None
    if amount and duration > 0:
        rate = snap_rate(amount / duration)
    elif default_rate in ALLOWED_RATES:
        rate = default_rate

    # Определяем точку: inline во всей строке (старокирочный, баум, пава, покрой и т.д.) или заголовок блока
    inline_cafe = normalize_cafe_name(stripped)
    cafe = inline_cafe or current_cafe or "Не указана"

    return ParsedTextShift(
        date=shift_dt.strftime("%Y-%m-%d"),
        cafe=cafe,
        start_time=start_time,
        end_time=end_time,
        duration=duration,
        rate=rate,
        amount=amount,
    )


def _looks_like_unparsed_shift_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped or _is_summary_line(stripped):
        return False
    has_date = _extract_date_from_line(stripped, None) is not None
    has_time = _has_time_interval(stripped)
    has_hours = bool(re.search(r"\d+(?:[.,]\d+)?\s*(?:ч|час)", stripped, re.IGNORECASE))
    return has_date or (has_time and has_hours)


def parse_text_summary_regex(
    text: str,
    default_rate: int | None = None,
    ref_date: date | None = None,
) -> TextParseResult:
    """Шаг 1: быстрый детерминированный regex-парсер сводок и сообщений из рабочих чатов."""
    shifts: list[ParsedTextShift] = []
    unparsed: list[str] = []
    current_cafe: str | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if _is_summary_line(line):
            continue

        cafe_header = _extract_cafe_header(line)
        if cafe_header:
            current_cafe = cafe_header
            continue

        parsed = _parse_single_shift_line(line, current_cafe, default_rate, ref_date)
        if parsed:
            shifts.append(parsed)
        elif _looks_like_unparsed_shift_line(line):
            unparsed.append(line)

    return TextParseResult(shifts=shifts, method="regex", unparsed_lines=unparsed)


async def parse_text_summary_hybrid(
    text: str,
    default_rate: int | None = None,
    ref_date: date | None = None,
    allow_gemini_fallback: bool = True,
) -> TextParseResult:
    """Гибридный парсер: сначала regex, при нестандартном формате — фоллбэк в Gemini."""
    regex_result = parse_text_summary_regex(
        text, default_rate=default_rate, ref_date=ref_date
    )

    if regex_result.shifts and not regex_result.unparsed_lines:
        return regex_result

    if not allow_gemini_fallback:
        return regex_result

    logger.info(
        "Regex разобрал %d смен (нераспознанных строк: %d), запускаю фоллбэк Gemini...",
        len(regex_result.shifts),
        len(regex_result.unparsed_lines),
    )
    gemini_items = await parse_text_summary_with_gemini(text, default_rate=default_rate)
    if gemini_items:
        gemini_shifts = [
            ParsedTextShift(
                date=item["date"],
                cafe=item["cafe"],
                start_time=item["start_time"],
                end_time=item["end_time"],
                duration=item["duration"],
                rate=item["rate"],
                amount=item.get("amount"),
            )
            for item in gemini_items
        ]
        return TextParseResult(shifts=gemini_shifts, method="gemini")

    return regex_result


def looks_like_shift_summary(text: str, is_forwarded: bool = False) -> bool:
    """Определяет, является ли сообщение пересланной/вставленной сводкой смен из рабочего чата."""
    if not text or len(text.strip()) < 6:
        return False
    stripped = text.strip()
    if stripped.startswith("/"):
        return False
    if is_forwarded:
        return True
    has_date = _extract_date_from_line(stripped, None) is not None
    has_time = _has_time_interval(stripped)
    has_cafe = normalize_cafe_name(stripped) is not None
    return (has_date and has_time) or (has_cafe and (has_date or has_time))


def mark_duplicate_shifts(
    existing_shifts: list, parsed_shifts: list[ParsedTextShift]
) -> list[ParsedTextShift]:
    """Помечает дубликаты среди распознанных смен (по дате, времени и нормализованной точке)."""
    existing_keys: set[tuple[str, str, str, str]] = set()
    for s in existing_shifts:
        date_str = s.created_at.strftime("%Y-%m-%d") if s.created_at else ""
        norm_cafe = (normalize_cafe_name(s.cafe) or s.cafe or "").strip().lower()
        key = (
            date_str,
            norm_cafe,
            (s.start_time or "").strip(),
            (s.end_time or "").strip(),
        )
        existing_keys.add(key)

    seen_in_batch: set[tuple[str, str, str, str]] = set()
    for item in parsed_shifts:
        norm_cafe = (normalize_cafe_name(item.cafe) or item.cafe or "").strip().lower()
        key = (
            item.date.strip(),
            norm_cafe,
            (item.start_time or "").strip(),
            (item.end_time or "").strip(),
        )
        if key in existing_keys or key in seen_in_batch:
            item.is_duplicate = True
        else:
            item.is_duplicate = False
            seen_in_batch.add(key)

    return parsed_shifts
