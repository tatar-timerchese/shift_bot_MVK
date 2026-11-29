import asyncio
import io
import logging
import os
import re
from datetime import datetime, timedelta
from decimal import Decimal

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv
from sqlalchemy import delete, extract, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_parser import (
    ScheduleParseResult,
    parse_schedule_from_excel,
    parse_schedule_from_image,
)
from keyboards import (
    MONTH_NAMES_RU,
    get_cafe_kb,
    get_confirm_rate_kb,
    get_confirm_reset_kb,
    get_date_range_kb,
    get_main_kb,
    get_manual_date_kb,
    get_rate_kb,
    get_stats_months_kb,
)
from models import Base, Shift, User
from session import async_session_factory, engine
from states import ManualShiftFSM, ScheduleUploadState

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
BOT_PROXY = os.getenv("BOT_PROXY", "").strip()

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не задан в файле .env")

session = AiohttpSession(proxy=BOT_PROXY) if BOT_PROXY else None
bot = Bot(token=BOT_TOKEN, session=session)
dp = Dispatcher(storage=MemoryStorage())


# --- Вспомогательные функции работы с БД и датами ---


async def ensure_user_exists(
    db: AsyncSession, user_id: int, first_name: str | None = None
) -> None:
    """Гарантирует наличие пользователя в таблице users."""
    stmt = (
        pg_insert(User)
        .values(user_id=user_id, first_name=first_name)
        .on_conflict_do_update(
            index_elements=[User.user_id],
            set_={"first_name": first_name} if first_name else {},
        )
    )
    await db.execute(stmt)


async def get_saved_user_rate(db: AsyncSession, user_id: int) -> int | None:
    """Возвращает запомненную ставку пользователя (280 или 380), если она уже сохранена."""
    result = await db.execute(select(User.current_rate).where(User.user_id == user_id))
    rate = result.scalar_one_or_none()
    return rate if rate in (280, 380) else None


async def save_user_rate(
    db: AsyncSession, user_id: int, first_name: str | None, rate: int
) -> None:
    """Сохраняет или обновляет выбранную ставку пользователя в таблице users."""
    stmt = (
        pg_insert(User)
        .values(user_id=user_id, first_name=first_name, current_rate=rate)
        .on_conflict_do_update(
            index_elements=[User.user_id],
            set_={
                "current_rate": rate,
                **({"first_name": first_name} if first_name else {}),
            },
        )
    )
    await db.execute(stmt)


def get_next_week_range_str() -> str:
    """Возвращает диапазон следующей недели (Пн - Вс) в формате 'ДД.ММ.ГГГГ - ДД.ММ.ГГГГ'."""
    today = datetime.now().date()
    days_until_next_monday = 7 - today.weekday()
    next_monday = today + timedelta(days=days_until_next_monday)
    next_sunday = next_monday + timedelta(days=6)
    return f"{next_monday.strftime('%d.%m.%Y')} - {next_sunday.strftime('%d.%m.%Y')}"


def parse_shift_time_input(raw: str) -> tuple[str, str, float] | None:
    text = raw.strip().replace(",", ".")
    interval_match = re.fullmatch(
        r"(\d{1,2})(?:[:.](\d{2}))?\s*[-–—]\s*(\d{1,2})(?:[:.](\d{2}))?", text
    )
    if interval_match:
        h1, m1, h2, m2 = interval_match.groups()
        h1, m1 = int(h1), int(m1 or 0)
        h2, m2 = int(h2), int(m2 or 0)

        if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 24 and 0 <= m2 <= 59):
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


def parse_manual_date(raw: str) -> datetime | None:
    text = raw.strip()
    now = datetime.now()
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%d.%m"):
        try:
            dt = datetime.strptime(text, fmt)
            if fmt == "%d.%m":
                dt = dt.replace(year=now.year)
            return dt.replace(hour=12, minute=0, second=0, microsecond=0)
        except ValueError:
            continue
    return None


def _format_stats_message(shifts: list[Shift], title: str) -> str:
    total_hours = sum(float(s.duration or 0) for s in shifts)
    total_salary = sum(round(float(s.duration or 0) * (s.rate or 0)) for s in shifts)

    lines = [
        f"📊 <b>Статистика ({title})</b>\n"  # noqa: ISC004
        f"• Смен: <b>{len(shifts)}</b> | Часов: <b>{total_hours:g}</b> | Итого: <b>{total_salary} ₽</b>\n"
    ]
    for s in shifts[:25]:
        date_str = s.created_at.strftime("%d.%m") if s.created_at else "—"
        shift_pay = round(float(s.duration or 0) * (s.rate or 0))
        lines.append(
            f"• {date_str} | {s.start_time}–{s.end_time} ({float(s.duration):g} ч) — {s.cafe} • {shift_pay} ₽"
        )
    if len(shifts) > 25:
        lines.append(f"\n<i>Показаны последние 25 из {len(shifts)} смен.</i>")
    return "\n".join(lines)


# --- Старт ---


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    async with async_session_factory() as db:
        await ensure_user_exists(db, message.from_user.id, message.from_user.first_name)
        await db.commit()

    await message.answer(
        "Привет! Я бот для учёта смен и зарплаты.\n"
        "Загрузи график (фото или Excel), добавь подмену вручную или посмотри статистику.",
        reply_markup=get_main_kb(),
    )


# --- Загрузка графика (фото / Excel) ---


@dp.message(F.text == "📥 Загрузить график")
async def start_schedule_upload(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(ScheduleUploadState.waiting_for_file)
    await message.answer(
        "Отправь <b>фото/скриншот</b> графика или файл <b>Excel (.xlsx / .csv)</b>.",
        parse_mode="HTML",
    )


@dp.message(ScheduleUploadState.waiting_for_file, F.photo)
async def handle_schedule_photo(message: Message, state: FSMContext):
    await state.update_data(photo_file_id=message.photo[-1].file_id)
    await state.set_state(ScheduleUploadState.waiting_for_date_range)
    next_week = get_next_week_range_str()
    await message.answer(
        "Выбери период графика или напиши свой (например, <b>01.12 - 07.12</b>):\n"
        f"• <b>Следующая неделя</b> — подставит <code>{next_week}</code>",
        parse_mode="HTML",
        reply_markup=get_date_range_kb(),
    )


@dp.callback_query(
    ScheduleUploadState.waiting_for_date_range, F.data == "dates_on_photo"
)
async def process_photo_without_custom_dates(
    callback: CallbackQuery, state: FSMContext
):
    await callback.answer()
    await _run_photo_parsing(callback.message, state, date_range=None)


@dp.callback_query(
    ScheduleUploadState.waiting_for_date_range, F.data == "dates_next_week"
)
async def process_photo_next_week(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    next_week = get_next_week_range_str()
    await _run_photo_parsing(callback.message, state, date_range=next_week)


@dp.message(ScheduleUploadState.waiting_for_date_range, F.text)
async def process_photo_with_custom_dates(message: Message, state: FSMContext):
    await _run_photo_parsing(message, state, date_range=message.text.strip())


@dp.callback_query(F.data == "cancel_upload")
async def cancel_upload(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Отменено")
    await callback.message.edit_text("❌ Загрузка графика отменена.")


async def _run_photo_parsing(
    message: Message, state: FSMContext, date_range: str | None
):
    data = await state.get_data()
    file_id = data.get("photo_file_id")
    if not file_id:
        await state.clear()
        await message.answer("⚠️ Фото не найдено, попробуй загрузить ещё раз.")
        return

    status_msg = await message.answer("⏳ Распознаю график, подожди немного...")
    file = await bot.get_file(file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)

    try:
        result = await parse_schedule_from_image(buf.getvalue(), date_range=date_range)
        await status_msg.delete()
        await _show_parsed_employees(message, state, result)
    except Exception as e:
        logger.exception("Ошибка при парсинге фото")
        await state.clear()
        await status_msg.edit_text(f"⚠️ Не удалось распознать график: {e}")


@dp.message(ScheduleUploadState.waiting_for_file, F.document)
async def handle_schedule_document(message: Message, state: FSMContext):
    filename = message.document.file_name or ""
    if not filename.lower().endswith((".xlsx", ".csv")):
        await message.answer(
            "⚠️ Поддерживаются только файлы <b>.xlsx</b> и <b>.csv</b>.",
            parse_mode="HTML",
        )
        return

    status_msg = await message.answer("⏳ Читаю таблицу и распознаю смены...")
    file = await bot.get_file(message.document.file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)

    try:
        result = await parse_schedule_from_excel(buf.getvalue(), filename)
        await status_msg.delete()
        await _show_parsed_employees(message, state, result)
    except Exception as e:
        logger.exception("Ошибка при парсинге Excel")
        await state.clear()
        await status_msg.edit_text(f"⚠️ Не удалось распознать таблицу: {e}")


async def _show_parsed_employees(
    message: Message, state: FSMContext, result: ScheduleParseResult
):
    if not result.employees:
        await state.clear()
        await message.answer(
            "😕 Не удалось найти ни одного сотрудника с рабочими сменами."
        )
        return

    await state.update_data(parsed_schedule=result.model_dump())
    await state.set_state(ScheduleUploadState.choosing_employee)

    buttons = [
        [
            InlineKeyboardButton(
                text=f"{emp.employee_name} ({len(emp.shifts)} см.)",
                callback_data=f"select_emp:{idx}",
            )
        ]
        for idx, emp in enumerate(result.employees)
    ]
    buttons.append(
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_upload")]
    )

    await message.answer(
        "✅ График распознан! Выбери своё имя:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(
    ScheduleUploadState.choosing_employee, F.data.startswith("select_emp:")
)
async def select_employee_and_confirm(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    idx = int(callback.data.split(":")[1])
    data = await state.get_data()
    parsed = data.get("parsed_schedule", {})
    employees = parsed.get("employees", [])

    if idx >= len(employees):
        await state.clear()
        await callback.message.edit_text("⚠️ Данные устарели, загрузи график заново.")
        return

    await state.update_data(selected_emp_idx=idx)
    await state.set_state(ScheduleUploadState.choosing_rate)

    employee = employees[idx]
    shifts = employee.get("shifts", [])
    total_hours = sum(float(s.get("duration", 0)) for s in shifts)

    async with async_session_factory() as db:
        saved_rate = await get_saved_user_rate(db, callback.from_user.id)

    preview_lines = [
        f"👤 <b>{employee['employee_name']}</b> — найдено смен: <b>{len(shifts)}</b> ({total_hours:g} ч)\n"
    ]
    for s in shifts:
        preview_lines.append(
            f"• {s.get('date', '—')} | {s['start_time']}–{s['end_time']} ({s['duration']} ч) — {s['cafe']}"
        )

    if saved_rate:
        expected_pay = round(total_hours * saved_rate)
        preview_lines.append(
            f"\n💰 Твоя сохранённая ставка: <b>{saved_rate} ₽/ч</b> (~<b>{expected_pay} ₽</b>).\n"
            "Подтверди сохранение или переключи ставку:"
        )
        kb = get_confirm_rate_kb(saved_rate, prefix="import_rate")
    else:
        preview_lines.append(
            "\n💰 Выбери свою часовую ставку (я запомню её на будущее):"
        )
        kb = get_rate_kb(prefix="import_rate")

    await callback.message.edit_text(
        "\n".join(preview_lines),
        parse_mode="HTML",
        reply_markup=kb,
    )


@dp.callback_query(ScheduleUploadState.choosing_rate, F.data.startswith("import_rate:"))
async def save_selected_employee_shifts(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    rate = int(callback.data.split(":")[1])
    data = await state.get_data()
    parsed = data.get("parsed_schedule", {})
    employees = parsed.get("employees", [])
    idx = data.get("selected_emp_idx", 0)

    if idx >= len(employees):
        await state.clear()
        await callback.message.edit_text("⚠️ Данные устарели, загрузи график заново.")
        return

    employee = employees[idx]
    shifts = employee.get("shifts", [])
    user_id = callback.from_user.id
    first_name = callback.from_user.first_name

    lines = [f"<b>{employee['employee_name']}</b> (ставка {rate} ₽/ч) — сохранено:\n"]

    try:
        async with async_session_factory() as db:
            await save_user_rate(db, user_id, first_name, rate)

            for s in shifts:
                shift_kwargs = {
                    "user_id": user_id,
                    "cafe": s["cafe"],
                    "start_time": s["start_time"],
                    "end_time": s["end_time"],
                    "duration": Decimal(str(s["duration"])),
                    "rate": rate,
                }
                if s.get("date"):
                    try:
                        shift_kwargs["created_at"] = datetime.strptime(
                            s["date"], "%Y-%m-%d"
                        ).replace(hour=12)
                    except ValueError:
                        pass

                db.add(Shift(**shift_kwargs))
                lines.append(
                    f"• {s.get('date', '—')} | {s['start_time']}–{s['end_time']} ({s['duration']} ч) — {s['cafe']}"
                )

            await db.commit()
    except Exception as e:
        logger.exception("Ошибка при сохранении смен в БД")
        await state.clear()
        await callback.message.edit_text(f"⚠️ Ошибка сохранения в базу данных: {e}")
        return

    await state.clear()
    lines.append(f"\n✅ Сохранено смен: <b>{len(shifts)} из {len(shifts)}</b>.")
    await callback.message.edit_text("\n".join(lines), parse_mode="HTML")


# --- Ручное добавление смены (подмены и внеплановые выходы) ---


@dp.message(F.text == "➕ Добавить смену вручную")
async def start_manual_shift(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(ManualShiftFSM.waiting_for_date)
    await message.answer(
        "📅 Выбери дату смены или напиши её в формате <b>ДД.ММ</b> (например, <code>02.12</code>):",
        parse_mode="HTML",
        reply_markup=get_manual_date_kb(),
    )


@dp.callback_query(F.data == "cancel_manual")
async def cancel_manual_shift(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Отменено")
    await callback.message.edit_text("❌ Добавление смены отменено.")


@dp.callback_query(ManualShiftFSM.waiting_for_date, F.data.startswith("manual_date:"))
async def handle_manual_date_btn(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    choice = callback.data.split(":")[1]
    dt = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
    if choice == "yesterday":
        dt -= timedelta(days=1)

    await state.update_data(shift_date=dt.isoformat())
    await state.set_state(ManualShiftFSM.waiting_for_cafe)
    await callback.message.edit_text(
        f"Дата: <b>{dt.strftime('%d.%m.%Y')}</b>\n☕ Выбери кофейню:",
        parse_mode="HTML",
        reply_markup=get_cafe_kb(),
    )


@dp.message(ManualShiftFSM.waiting_for_date, F.text)
async def handle_manual_date_text(message: Message, state: FSMContext):
    dt = parse_manual_date(message.text)
    if not dt:
        await message.answer(
            "⚠️ Не понял дату. Напиши в формате <b>ДД.ММ</b> (например, <code>02.12</code>):",
            parse_mode="HTML",
        )
        return

    await state.update_data(shift_date=dt.isoformat())
    await state.set_state(ManualShiftFSM.waiting_for_cafe)
    await message.answer(
        f"Дата: <b>{dt.strftime('%d.%m.%Y')}</b>\n☕ Выбери кофейню:",
        parse_mode="HTML",
        reply_markup=get_cafe_kb(),
    )


@dp.callback_query(ManualShiftFSM.waiting_for_cafe, F.data.startswith("manual_cafe:"))
async def handle_manual_cafe(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    cafe = callback.data.split(":", 1)[1]
    await state.update_data(cafe=cafe)
    await state.set_state(ManualShiftFSM.waiting_for_hours)
    await callback.message.edit_text(
        f"Точка: <b>{cafe}</b>\n\n"
        "⏰ Напиши время смены (например, <code>08:00-16:00</code> или <code>9-21</code>) "
        "либо просто количество часов (например, <code>8</code> или <code>10.5</code>):",
        parse_mode="HTML",
    )


@dp.message(ManualShiftFSM.waiting_for_hours, F.text)
async def handle_manual_hours(message: Message, state: FSMContext):
    parsed_time = parse_shift_time_input(message.text)
    if not parsed_time:
        await message.answer(
            "⚠️ Неверный формат. Введи интервал (<code>08:00-16:00</code>) или число часов (<code>8</code>):",
            parse_mode="HTML",
        )
        return

    start_time, end_time, duration = parsed_time
    data = await state.get_data()
    dt = datetime.fromisoformat(data["shift_date"])
    cafe = data["cafe"]

    await state.update_data(
        start_time=start_time,
        end_time=end_time,
        duration=duration,
    )
    await state.set_state(ManualShiftFSM.waiting_for_rate)

    async with async_session_factory() as db:
        saved_rate = await get_saved_user_rate(db, message.from_user.id)

    summary = (
        f"📅 Дата: <b>{dt.strftime('%d.%m.%Y')}</b>\n"
        f"☕ Точка: <b>{cafe}</b>\n"
        f"⏰ Время: <b>{start_time}–{end_time}</b> ({duration:g} ч)\n"
    )

    if saved_rate:
        earned = round(duration * saved_rate)
        await message.answer(
            f"{summary}💰 Ставка: <b>{saved_rate} ₽/ч</b> → <b>{earned} ₽</b>\n\n"
            "Подтверди запись или измени ставку:",
            parse_mode="HTML",
            reply_markup=get_confirm_rate_kb(saved_rate, prefix="manual_rate"),
        )
    else:
        await message.answer(
            f"{summary}\n💰 Выбери часовую ставку (я запомню её на будущее):",
            parse_mode="HTML",
            reply_markup=get_rate_kb(prefix="manual_rate"),
        )


@dp.callback_query(ManualShiftFSM.waiting_for_rate, F.data.startswith("manual_rate:"))
async def handle_manual_rate_and_save(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    rate = int(callback.data.split(":")[1])
    data = await state.get_data()

    dt = datetime.fromisoformat(data["shift_date"])
    cafe = data["cafe"]
    start_time = data["start_time"]
    end_time = data["end_time"]
    duration = float(data["duration"])
    earned = round(duration * rate)

    user_id = callback.from_user.id
    first_name = callback.from_user.first_name

    try:
        async with async_session_factory() as db:
            await save_user_rate(db, user_id, first_name, rate)
            new_shift = Shift(
                user_id=user_id,
                cafe=cafe,
                start_time=start_time,
                end_time=end_time,
                duration=Decimal(str(duration)),
                rate=rate,
                created_at=dt,
            )
            db.add(new_shift)
            await db.commit()
    except Exception as e:
        logger.exception("Ошибка при ручном сохранении смены")
        await state.clear()
        await callback.message.edit_text(f"⚠️ Не удалось сохранить смену: {e}")
        return

    await state.clear()
    await callback.message.edit_text(
        "✅ <b>Смена добавлена!</b>\n\n"
        f"📅 Дата: <b>{dt.strftime('%d.%m.%Y')}</b>\n"
        f"☕ Точка: <b>{cafe}</b>\n"
        f"⏰ Время: <b>{start_time}–{end_time}</b> ({duration:g} ч)\n"
        f"💰 Ставка: <b>{rate} ₽/ч</b> → <b>{earned} ₽</b>",
        parse_mode="HTML",
    )


# --- Просмотр статистики с выбором месяца ---


@dp.message(F.text == "📊 Моя статистика")
async def show_stats(message: Message):
    user_id = message.from_user.id

    async with async_session_factory() as db:
        stmt = (
            select(Shift)
            .where(Shift.user_id == user_id)
            .order_by(Shift.created_at.desc())
        )
        result = await db.execute(stmt)
        shifts = result.scalars().all()

    if not shifts:
        await message.answer("📭 У тебя пока нет сохранённых смен.")
        return

    unique_ym: list[tuple[int, int]] = []
    for s in shifts:
        if s.created_at:
            ym = (s.created_at.year, s.created_at.month)
            if ym not in unique_ym:
                unique_ym.append(ym)

    if len(unique_ym) <= 1:
        title = (
            f"{MONTH_NAMES_RU[unique_ym[0][1]]} {unique_ym[0][0]}"
            if unique_ym
            else "всё время"
        )
        await message.answer(
            _format_stats_message(shifts, title),
            parse_mode="HTML",
        )
        return

    await message.answer(
        "📅 У тебя есть смены за несколько месяцев. Выбери период для просмотра сводки:",
        reply_markup=get_stats_months_kb(unique_ym),
    )


@dp.callback_query(F.data.startswith("stats_month:"))
async def show_stats_for_selected_month(callback: CallbackQuery):
    await callback.answer()
    parts = callback.data.split(":")
    user_id = callback.from_user.id

    async with async_session_factory() as db:
        stmt = select(Shift).where(Shift.user_id == user_id)

        if parts[1] == "all":
            title = "всё время"
        else:
            year, month = int(parts[1]), int(parts[2])
            stmt = stmt.where(
                extract("year", Shift.created_at) == year,
                extract("month", Shift.created_at) == month,
            )
            title = f"{MONTH_NAMES_RU[month]} {year}"

        stmt = stmt.order_by(Shift.created_at.desc())
        result = await db.execute(stmt)
        shifts = result.scalars().all()

    if not shifts:
        await callback.message.edit_text("📭 За выбранный период смен не найдено.")
        return

    await callback.message.edit_text(
        _format_stats_message(shifts, title),
        parse_mode="HTML",
    )


# --- Обнуление данных с подтверждением ---


@dp.message(F.text == "🗑 Обнулить данные")
async def ask_reset_confirmation(message: Message):
    await message.answer(
        "⚠️ <b>Ты точно хочешь обнулить все данные?</b>\n"
        "Все твои сохранённые смены и статистика будут удалены без возможности восстановления.",
        parse_mode="HTML",
        reply_markup=get_confirm_reset_kb(),
    )


@dp.callback_query(F.data == "cancel_reset_all")
async def cancel_reset(callback: CallbackQuery):
    await callback.answer("Отменено")
    await callback.message.edit_text("👍 Обнуление отменено, все данные на месте.")


@dp.callback_query(F.data == "confirm_reset_all")
async def confirm_reset(callback: CallbackQuery):
    await callback.answer()
    user_id = callback.from_user.id

    async with async_session_factory() as db:
        result = await db.execute(delete(Shift).where(Shift.user_id == user_id))
        await db.commit()
        deleted_count = result.rowcount

    await callback.message.edit_text(
        f"🗑 Готово! Удалено смен: <b>{deleted_count}</b>.",
        parse_mode="HTML",
    )


# --- Запуск ---


async def main():
    logger.info("Проверяю и создаю таблицы в БД...")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    logger.info("Запускаю бота...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
