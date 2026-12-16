import calendar
import os
import re
from datetime import date, datetime
from typing import Literal

from dotenv import load_dotenv

load_dotenv()

CAFES: tuple[str, ...] = ("Бауманка", "Покровка", "Павелецкая")
AllowedCafe = Literal["Бауманка", "Покровка", "Павелецкая"]

ALLOWED_RATES: tuple[int, ...] = (280, 380)
AllowedRate = Literal[280, 380]

PeriodType = Literal["first_half", "second_half", "full"]

MONTH_NAMES_RU: dict[int, str] = {
    1: "Январь",
    2: "Февраль",
    3: "Март",
    4: "Апрель",
    5: "Май",
    6: "Июнь",
    7: "Июль",
    8: "Август",
    9: "Сентябрь",
    10: "Октябрь",
    11: "Ноябрь",
    12: "Декабрь",
}

# Паттерны распознавания кофеен с учётом разговорных сокращений и падежей в рабочих чатах:
# - Покровка: покра, покры, покре, покру, покрой, покровка, покровке, покровку, покровкой, покр...
# - Павелецкая: пава, павы, паве, паву, павой, павеляга, павелецкая, павелецкой, стремянный, стремянка...
# - Бауманка: бауманка, баум, бауманская, старокирочный, старокирка, кирочный (+ старое даунка)...
_CAFE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?<![а-яёa-z])(?:"
            r"покровк[аиеуой]{0,2}|"
            r"покровск[а-яё]{0,3}|"
            r"покр(?:а|ы|е|у|ой|ою)?|"
            r"покров"
            r")(?![а-яёa-z])",
            re.IGNORECASE,
        ),
        "Покровка",
    ),
    (
        re.compile(
            r"(?<![а-яёa-z])(?:"
            r"павелецк[а-яё]{0,4}|"
            r"павеляг[а-яё]{0,3}|"
            r"пав(?:а|ы|е|у|ой|ою)|"
            r"пав|"
            r"стремян[а-яё]{0,5}|"
            r"стрем"
            r")(?![а-яёa-z])",
            re.IGNORECASE,
        ),
        "Павелецкая",
    ),
    (
        re.compile(
            r"(?<![а-яёa-z])(?:"
            r"бауманк[аиеуой]{0,2}|"
            r"бауманск[а-яё]{0,4}|"
            r"баум[аеуом]{0,2}|"
            r"старокирочн[а-яё]{0,4}|"
            r"старокирк[аиеуой]{0,2}|"
            r"старокир[аеуом]{0,2}|"
            r"кирочн[а-яё]{0,4}|"
            r"даунк[аиеуой]{0,2}|"
            r"даунтаун[аеуом]{0,2}|"
            r"даун[аеуом]{0,2}|"
            r"downtown"
            r")(?![а-яёa-z])",
            re.IGNORECASE,
        ),
        "Бауманка",
    ),
)


def get_admin_tg_id() -> int | None:
    """Возвращает Telegram ID администратора из переменных окружения."""
    for env_var in ("ADMIN_TG_ID", "ADMIN_ID", "DEV_USER_ID"):
        raw = os.getenv(env_var, "").strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                continue
    return None


def is_admin(user_id: int | None) -> bool:
    """Проверяет, является ли пользователь администратором."""
    if user_id is None:
        return False
    admin_id = get_admin_tg_id()
    return admin_id is not None and int(user_id) == admin_id


def normalize_cafe_name(raw: str | None) -> str | None:
    """Приводит название кофейни (включая сленг 'пава', 'покра', 'покрой' и падежи) к каноническому виду."""
    if not raw:
        return None
    text = raw.strip().lower().replace("ё", "е")
    if not text:
        return None
    for pattern, canonical in _CAFE_PATTERNS:
        if pattern.search(text):
            return canonical
    return None


def snap_rate(value: float) -> int:
    """Округляет расчётную ставку к ближайшей допустимой (280 или 380)."""
    return min(ALLOWED_RATES, key=lambda r: abs(value - r))


def infer_shift_year(day: int, month: int, ref_date: date | None = None) -> int:
    """Определяет год даты без года с учётом перехода декабрь/январь."""
    ref = ref_date or datetime.now().date()
    if ref.month in (1, 2) and month in (11, 12):
        return ref.year - 1
    if ref.month == 12 and month == 1:
        return ref.year + 1
    return ref.year


def parse_date_string(raw: str, ref_date: date | None = None) -> datetime | None:
    """Парсит дату в формате YYYY-MM-DD, DD.MM.YYYY, DD.MM.YY или DD.MM."""
    text = raw.strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(hour=12, minute=0, second=0, microsecond=0)
        except ValueError:
            continue

    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})", text)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year = infer_shift_year(day, month, ref_date=ref_date)
        try:
            return datetime(year, month, day, 12, 0, 0)
        except ValueError:
            return None

    return None


def parse_shift_time_input(raw: str) -> tuple[str, str, float] | None:
    """Парсит интервал '08:00-16:00', '9-21', 'с 8 до 16' или число часов '8.5'."""
    text = raw.strip().replace(",", ".")
    from_to_match = re.fullmatch(
        r"с\s*(\d{1,2})(?:[:.](\d{2}))?\s*до\s*(\d{1,2})(?:[:.](\d{2}))?",
        text,
        flags=re.IGNORECASE,
    )
    interval_match = from_to_match or re.fullmatch(
        r"(\d{1,2})(?:[:.](\d{2}))?\s*[-–—]\s*(\d{1,2})(?:[:.](\d{2}))?", text
    )
    if interval_match:
        h1, m1, h2, m2 = interval_match.groups()
        h1, m1 = int(h1), int(m1 or 0)
        h2, m2 = int(h2), int(m2 or 0)

        if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 24 and 0 <= m2 <= 59):
            return None
        if h2 == 24 and m2 > 0:
            return None

        start_mins = h1 * 60 + m1
        end_mins = h2 * 60 + m2
        if end_mins <= start_mins:
            end_mins += 24 * 60

        duration = round((end_mins - start_mins) / 60, 2)
        if duration <= 0 or duration > 24:
            return None

        return f"{h1:02d}:{m1:02d}", f"{(h2 % 24):02d}:{m2:02d}", duration

    try:
        duration = round(float(text), 2)
        if 0 < duration <= 24:
            return "—", "—", duration
    except ValueError:
        pass

    return None


def get_period_date_bounds(year: int, month: int, period: str = "full") -> tuple[date, date]:
    """Возвращает (start_date, end_date) включительно для периода месяца."""
    last_day = calendar.monthrange(year, month)[1]
    if period == "first_half":
        return date(year, month, 1), date(year, month, 15)
    if period == "second_half":
        return date(year, month, 16), date(year, month, last_day)
    if period == "full":
        return date(year, month, 1), date(year, month, last_day)
    raise ValueError(f"Неизвестный период: {period}")


def format_period_title(year: int, month: int, period: str = "full") -> str:
    """Форматирует заголовок периода с точными датами."""
    start_d, end_d = get_period_date_bounds(year, month, period)
    month_name = MONTH_NAMES_RU[month]
    if period == "first_half":
        label = "1-я половина"
    elif period == "second_half":
        label = "2-я половина"
    else:
        label = "весь месяц"
    return (
        f"{month_name} {year} — {label} "
        f"({start_d.strftime('%d.%m.%Y')}–{end_d.strftime('%d.%m.%Y')})"
    )


def compute_period_stats(shifts) -> dict:
    """Считает общие часы, зарплату и разбивку по каждой точке (Бауманка, Покровка, Павелецкая)."""
    by_cafe: dict[str, dict[str, float | int]] = {
        cafe: {"shifts_count": 0, "hours": 0.0, "salary": 0} for cafe in CAFES
    }
    total_hours = 0.0
    total_salary = 0

    for s in shifts:
        dur = float(s.duration or 0)
        rate = int(s.rate or 0)
        pay = round(dur * rate)
        raw_cafe = s.cafe or "Не указана"
        cafe_name = normalize_cafe_name(raw_cafe) or raw_cafe

        if cafe_name not in by_cafe:
            by_cafe[cafe_name] = {"shifts_count": 0, "hours": 0.0, "salary": 0}

        by_cafe[cafe_name]["shifts_count"] += 1
        by_cafe[cafe_name]["hours"] = round(float(by_cafe[cafe_name]["hours"]) + dur, 2)
        by_cafe[cafe_name]["salary"] = int(by_cafe[cafe_name]["salary"]) + pay

        total_hours = round(total_hours + dur, 2)
        total_salary += pay

    return {
        "shifts_count": len(shifts),
        "total_hours": total_hours,
        "total_salary": total_salary,
        "by_cafe": by_cafe,
    }
