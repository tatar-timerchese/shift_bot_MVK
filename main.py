import asyncio
import html
import io
import logging
import math
import os
from datetime import datetime, timedelta
from decimal import Decimal

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv
from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ai_parser import (
    ScheduleParseResult,
    parse_schedule_from_excel,
    parse_schedule_from_image,
)
from constants import (
    ALLOWED_RATES,
    CAFES,
    MONTH_NAMES_RU,
    compute_period_stats,
    format_period_title,
    get_period_date_bounds,
    is_admin,
    normalize_cafe_name,
    parse_date_string,
    parse_shift_time_input,
)
from keyboards import (
    get_cafe_kb,
    get_confirm_rate_kb,
    get_confirm_reset_kb,
    get_date_range_kb,
    get_main_kb,
    get_manual_date_kb,
    get_period_choice_kb,
    get_rate_kb,
    get_shift_delete_confirm_kb,
    get_shift_detail_kb,
    get_shifts_list_kb,
    get_stats_months_kb,
    get_text_import_confirm_kb,
)
from migrations import ensure_schema_migrations
from models import BotActivityLog, BotErrorLog, Shift, ShiftAuditLog, User
from monitoring import ActivityLoggingMiddleware, log_shift_audit, report_error
from session import async_session_factory, engine
from states import EditShiftFSM, ManualShiftFSM, ScheduleUploadState, TextImportFSM
from text_parser import (
    looks_like_shift_summary,
    mark_duplicate_shifts,
    parse_text_summary_hybrid,
)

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

# Подключаем middleware логирования всех обращений пользователей
activity_middleware = ActivityLoggingMiddleware()
dp.message.outer_middleware(activity_middleware)
dp.callback_query.outer_middleware(activity_middleware)

SHIFTS_PER_PAGE = 8

MENU_BUTTON_TEXTS = {
    "📥 Загрузить график",
    "📋 Импорт текста",
    "➕ Добавить смену вручную",
    "✏️ Мои смены",
    "📊 Моя статистика",
    "🗑 Обнулить данные",
}


# --- Глобальный перехватчик ошибок бота ---


@dp.errors()
async def global_bot_error_handler(event: ErrorEvent):
    logger.exception("Необработанное исключение в боте: %s", event.exception)
    update = event.update
    tg_user = None
    input_preview = None
    handler_name = "aiogram_update"

    if update.message:
        tg_user = update.message.from_user
        input_preview = update.message.text or update.message.caption or f"[{update.message.content_type}]"
        handler_name = "message_handler"
    elif update.callback_query:
        tg_user = update.callback_query.from_user
        input_preview = update.callback_query.data
        handler_name = f"callback:{(update.callback_query.data or '').split(':')[0]}"

    await report_error(
        service="bot",
        error=event.exception,
        handler=handler_name,
        tg_user_id=tg_user.id if tg_user else None,
        username=tg_user.username if tg_user else None,
        full_name=tg_user.full_name if tg_user else None,
        input_preview=input_preview,
        bot=bot,
    )

    try:
        if update.message:
            await update.message.answer(
                "⚠️ Произошла непредвиденная ошибка. Администратор уже получил уведомление."
            )
        elif update.callback_query:
            await update.callback_query.answer(
                "⚠️ Ошибка при обработке действия.", show_alert=True
            )
    except Exception:  # noqa: BLE001
        pass
    return True


# --- Вспомогательные функции работы с БД и датами ---


async def ensure_user_exists(
    db: AsyncSession,
    user_id: int,
    first_name: str | None = None,
    username: str | None = None,
) -> None:
    """Гарантирует наличие пользователя в таблице users."""
    updates: dict = {}
    if first_name:
        updates["first_name"] = first_name
    if username:
        updates["username"] = username

    stmt = (
        pg_insert(User)
        .values(user_id=user_id, first_name=first_name, username=username)
        .on_conflict_do_update(
            index_elements=[User.user_id],
            set_=updates if updates else {"user_id": user_id},
        )
    )
    await db.execute(stmt)


async def get_saved_user_rate(db: AsyncSession, user_id: int) -> int | None:
    """Возвращает запомненную ставку пользователя (280 или 380), если она уже сохранена."""
    result = await db.execute(select(User.current_rate).where(User.user_id == user_id))
    rate = result.scalar_one_or_none()
    return rate if rate in ALLOWED_RATES else None


async def save_user_rate(
    db: AsyncSession,
    user_id: int,
    first_name: str | None,
    rate: int,
    username: str | None = None,
) -> None:
    """Сохраняет или обновляет выбранную ставку пользователя в таблице users."""
    updates: dict = {"current_rate": rate}
    if first_name:
        updates["first_name"] = first_name
    if username:
        updates["username"] = username

    stmt = (
        pg_insert(User)
        .values(
            user_id=user_id,
            first_name=first_name,
            username=username,
            current_rate=rate,
        )
        .on_conflict_do_update(
            index_elements=[User.user_id],
            set_=updates,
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


async def _fetch_user_unique_months(
    db: AsyncSession, user_id: int
) -> list[tuple[int, int]]:
    stmt = (
        select(Shift.created_at)
        .where(Shift.user_id == user_id)
        .order_by(Shift.created_at.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    unique_ym: list[tuple[int, int]] = []
    for dt in rows:
        if dt:
            ym = (dt.year, dt.month)
            if ym not in unique_ym:
                unique_ym.append(ym)
    return unique_ym


async def _fetch_shifts_for_period(
    db: AsyncSession,
    user_id: int,
    year_key: str,
    month: int = 0,
    period: str = "full",
) -> list[Shift]:
    stmt = select(Shift).where(Shift.user_id == user_id)
    if year_key != "all":
        year = int(year_key)
        start_d, end_d = get_period_date_bounds(year, month, period)
        start_dt = datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0)
        end_dt = datetime(end_d.year, end_d.month, end_d.day, 23, 59, 59, 999999)
        stmt = stmt.where(Shift.created_at >= start_dt, Shift.created_at <= end_dt)

    stmt = stmt.order_by(Shift.created_at.desc(), Shift.id.desc())
    result = await db.execute(stmt)
    return list(result.scalars().all())


def _format_stats_message(shifts: list[Shift], title: str) -> str:
    stats = compute_period_stats(shifts)

    lines = [
        f"📊 <b>Статистика: {html.escape(title)}</b>\n",
        "☕ <b>По точкам:</b>",
    ]
    for cafe, vals in stats["by_cafe"].items():
        if cafe not in CAFES and vals["shifts_count"] == 0:
            continue
        lines.append(
            f"• <b>{html.escape(cafe)}</b>: {vals['hours']:g} ч — <b>{vals['salary']} ₽</b> ({vals['shifts_count']} см.)"
        )

    lines.append(
        f"\n📌 <b>Итого за период:</b> смен <b>{stats['shifts_count']}</b> | "
        f"часов <b>{stats['total_hours']:g}</b> | зарплата <b>{stats['total_salary']} ₽</b>"
    )

    if shifts:
        lines.append("\n🗓 <b>Смены:</b>")
        for s in shifts[:25]:
            date_str = s.created_at.strftime("%d.%m") if s.created_at else "—"
            shift_pay = round(float(s.duration or 0) * (s.rate or 0))
            cafe_disp = normalize_cafe_name(s.cafe) or s.cafe
            lines.append(
                f"• {date_str} | {s.start_time}–{s.end_time} ({float(s.duration):g} ч) — {html.escape(cafe_disp)} • {shift_pay} ₽"
            )
        if len(shifts) > 25:
            lines.append(f"\n<i>Показаны последние 25 из {len(shifts)} смен.</i>")
    else:
        lines.append("\n📭 <i>За выбранный период смен пока нет.</i>")

    return "\n".join(lines)


def _format_shift_card(shift: Shift) -> str:
    date_str = shift.created_at.strftime("%d.%m.%Y") if shift.created_at else "—"
    dur = float(shift.duration or 0)
    pay = round(dur * int(shift.rate or 0))
    cafe_disp = normalize_cafe_name(shift.cafe) or shift.cafe
    return (
        f"🧾 <b>Смена #{shift.id}</b>\n\n"
        f"📅 Дата: <b>{date_str}</b>\n"
        f"☕ Точка: <b>{html.escape(cafe_disp)}</b>\n"
        f"⏰ Время: <b>{shift.start_time}–{shift.end_time}</b> ({dur:g} ч)\n"
        f"💰 Ставка: <b>{shift.rate} ₽/ч</b> → <b>{pay} ₽</b>\n\n"
        "Выбери, что нужно изменить или удали эту смену:"
    )


# --- Старт ---


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    async with async_session_factory() as db:
        await ensure_user_exists(
            db,
            message.from_user.id,
            message.from_user.first_name,
            message.from_user.username,
        )
        await db.commit()

    await message.answer(
        "Привет! Я бот для учёта смен и зарплаты.\n\n"
        "• 📥 Загружай график (фото или Excel)\n"
        "• 📋 Пересылай сообщения и сводки прямо из рабочих чатов (понимаю «старокирочный», «баум», «пава», «покра», «покрой»)\n"
        "• ➕ Добавляй подмены вручную или ✏️ редактируй любую смену\n"
        "• 📊 Считай зарплату по половинам месяца (1–15 и 16–конец месяца)",
        reply_markup=get_main_kb(),
    )


# --- Админ-команды (только для ADMIN_TG_ID) ---


@dp.message(Command("admin_stats", "admin_users"))
async def cmd_admin_stats(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Эта команда доступна только администратору.")
        return

    now = datetime.now()
    t_24h = now - timedelta(hours=24)
    t_7d = now - timedelta(days=7)
    t_30d = now - timedelta(days=30)

    async with async_session_factory() as db:
        act_stmt = (
            select(
                BotActivityLog.tg_user_id,
                func.max(BotActivityLog.username).label("username"),
                func.max(BotActivityLog.full_name).label("full_name"),
                func.count(BotActivityLog.id).label("total_hits"),
                func.max(BotActivityLog.created_at).label("last_seen"),
                func.sum(
                    case((BotActivityLog.created_at >= t_24h, 1), else_=0)
                ).label("hits_24h"),
                func.sum(
                    case((BotActivityLog.created_at >= t_7d, 1), else_=0)
                ).label("hits_7d"),
                func.sum(
                    case((BotActivityLog.created_at >= t_30d, 1), else_=0)
                ).label("hits_30d"),
            )
            .group_by(BotActivityLog.tg_user_id)
            .order_by(func.max(BotActivityLog.created_at).desc())
        )
        act_rows = {row.tg_user_id: row for row in (await db.execute(act_stmt)).all()}

        users_rows = (await db.execute(select(User))).scalars().all()
        shifts_cnt_rows = dict(
            (
                await db.execute(
                    select(Shift.user_id, func.count(Shift.id)).group_by(Shift.user_id)
                )
            ).all()
        )

    all_ids = list(act_rows.keys())
    users_by_id = {u.user_id: u for u in users_rows}
    for uid in users_by_id:
        if uid not in act_rows:
            all_ids.append(uid)

    active_24h = sum(1 for r in act_rows.values() if (r.hits_24h or 0) > 0)
    active_7d = sum(1 for r in act_rows.values() if (r.hits_7d or 0) > 0)
    active_30d = sum(1 for r in act_rows.values() if (r.hits_30d or 0) > 0)
    total_events = sum(int(r.total_hits or 0) for r in act_rows.values())

    lines = [
        "👑 <b>Статистика пользователей бота</b>\n",
        f"👥 Всего пользователей: <b>{len(all_ids)}</b> | Обращений: <b>{total_events}</b>",
        f"📈 Активны: 24ч — <b>{active_24h}</b> | 7д — <b>{active_7d}</b> | 30д — <b>{active_30d}</b>\n",
    ]

    for uid in all_ids[:30]:
        u = users_by_id.get(uid)
        act = act_rows.get(uid)
        name = (
            (act.full_name if act and act.full_name else None)
            or (u.first_name if u and u.first_name else None)
            or "Без имени"
        )
        uname = (act.username if act and act.username else None) or (
            u.username if u else None
        )
        uname_str = f" (@{html.escape(uname)})" if uname else ""
        shifts_cnt = shifts_cnt_rows.get(uid, 0)

        if act:
            last_str = (
                act.last_seen.strftime("%d.%m.%Y %H:%M") if act.last_seen else "—"
            )
            lines.append(
                f"• <b>{html.escape(name)}</b>{uname_str} [<code>{uid}</code>]\n"
                f"  Смен: <b>{shifts_cnt}</b> | Визит: {last_str} | "
                f"Запросов: <b>{act.total_hits}</b> (24ч:{act.hits_24h or 0} / 7д:{act.hits_7d or 0} / 30д:{act.hits_30d or 0})"
            )
        else:
            lines.append(
                f"• <b>{html.escape(name)}</b>{uname_str} [<code>{uid}</code>]\n"
                f"  Смен: <b>{shifts_cnt}</b> | Визитов после включения логов пока нет"
            )

    if len(all_ids) > 30:
        lines.append(f"\n<i>Показаны первые 30 из {len(all_ids)} пользователей.</i>")

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("admin_history"))
async def cmd_admin_history(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Эта команда доступна только администратору.")
        return

    async with async_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(ShiftAuditLog)
                    .order_by(ShiftAuditLog.created_at.desc(), ShiftAuditLog.id.desc())
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        users_map = {
            u.user_id: u for u in (await db.execute(select(User))).scalars().all()
        }

    if not rows:
        await message.answer("📭 Журнал действий со сменами пока пуст.")
        return

    action_labels = {
        "create": "➕ создал",
        "edit": "✏️ изменил",
        "delete": "🗑 удалил",
        "reset": "🧹 сбросил",
    }

    def _u_label(uid: int) -> str:
        u = users_map.get(uid)
        if u and u.username:
            return f"@{html.escape(u.username)}"
        if u and u.first_name:
            return f"{html.escape(u.first_name)} ({uid})"
        return str(uid)

    lines = ["📜 <b>Последние 20 действий со сменами:</b>\n"]
    for r in rows:
        ts = r.created_at.strftime("%d.%m %H:%M") if r.created_at else "—"
        act_lbl = action_labels.get(r.action, r.action)
        actor = _u_label(r.actor_tg_id)
        target = (
            f" → для {_u_label(r.target_user_id)}"
            if r.target_user_id != r.actor_tg_id
            else ""
        )
        if r.action == "reset":
            info = html.escape(r.details or "полный сброс")
        else:
            dur_s = f"{float(r.duration):g}ч" if r.duration is not None else "—"
            amt_s = f"{r.amount}₽" if r.amount is not None else "—"
            info = (
                f"{html.escape(r.cafe or '—')} | {html.escape(r.shift_date or '—')} | "
                f"{dur_s} | {amt_s}"
            )
        lines.append(
            f"• <code>{ts}</code> {actor} {act_lbl}{target}: {info} <i>[{html.escape(r.source)}]</i>"
        )

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("admin_errors"))
async def cmd_admin_errors(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Эта команда доступна только администратору.")
        return

    async with async_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(BotErrorLog)
                    .order_by(BotErrorLog.created_at.desc(), BotErrorLog.id.desc())
                    .limit(10)
                )
            )
            .scalars()
            .all()
        )

    if not rows:
        await message.answer("✅ Ошибок в журнале нет!")
        return

    lines = ["🚨 <b>Последние 10 ошибок из БД:</b>\n"]
    for err in rows:
        ts = err.created_at.strftime("%d.%m %H:%M:%S") if err.created_at else "—"
        u_str = (
            f"@{html.escape(err.username)}"
            if err.username
            else (str(err.tg_user_id) if err.tg_user_id else "—")
        )
        lines.append(
            f"• <code>{ts}</code> [<b>{html.escape(err.service)}</b>] {u_str} "
            f"(<code>{html.escape(err.handler or '—')}</code>)\n"
            f"  ❌ <b>{html.escape(err.error_type)}</b>: {html.escape(err.error_message[:180])}"
        )
        if err.input_preview:
            lines.append(
                f"  💬 <i>{html.escape(err.input_preview[:120])}</i>"
            )

    await message.answer("\n".join(lines), parse_mode="HTML")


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
    await state.update_data(
        photo_file_id=message.photo[-1].file_id, upload_source="photo"
    )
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
    await _run_photo_parsing(
        callback.message, state, date_range=None, actor_user=callback.from_user
    )


@dp.callback_query(
    ScheduleUploadState.waiting_for_date_range, F.data == "dates_next_week"
)
async def process_photo_next_week(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    next_week = get_next_week_range_str()
    await _run_photo_parsing(
        callback.message, state, date_range=next_week, actor_user=callback.from_user
    )


@dp.message(ScheduleUploadState.waiting_for_date_range, F.text)
async def process_photo_with_custom_dates(message: Message, state: FSMContext):
    await _run_photo_parsing(
        message, state, date_range=message.text.strip(), actor_user=message.from_user
    )


@dp.callback_query(F.data == "cancel_upload")
async def cancel_upload(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Отменено")
    await callback.message.edit_text("❌ Загрузка графика отменена.")


async def _run_photo_parsing(
    message: Message, state: FSMContext, date_range: str | None, actor_user=None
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
        u = actor_user or message.from_user
        await report_error(
            service="worker",
            error=e,
            handler="parse_schedule_from_image",
            tg_user_id=u.id if u else None,
            username=u.username if u else None,
            full_name=u.full_name if u else None,
            input_preview=f"photo date_range={date_range}",
            bot=bot,
        )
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

    await state.update_data(upload_source="excel")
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
        u = message.from_user
        await report_error(
            service="worker",
            error=e,
            handler="parse_schedule_from_excel",
            tg_user_id=u.id if u else None,
            username=u.username if u else None,
            full_name=u.full_name if u else None,
            input_preview=f"excel filename={filename}",
            bot=bot,
        )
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
        f"👤 <b>{html.escape(employee['employee_name'])}</b> — найдено смен: <b>{len(shifts)}</b> ({total_hours:g} ч)\n"
    ]
    for s in shifts:
        cafe_disp = normalize_cafe_name(s.get("cafe")) or s.get("cafe", "Не указана")
        preview_lines.append(
            f"• {s.get('date', '—')} | {s['start_time']}–{s['end_time']} ({s['duration']} ч) — {html.escape(cafe_disp)}"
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


@dp.callback_query(
    ScheduleUploadState.choosing_rate, F.data.startswith("import_rate:")
)
async def save_selected_employee_shifts(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    rate = int(callback.data.split(":")[1])
    data = await state.get_data()
    parsed = data.get("parsed_schedule", {})
    employees = parsed.get("employees", [])
    idx = data.get("selected_emp_idx", 0)
    upload_source = data.get("upload_source", "photo")

    if idx >= len(employees):
        await state.clear()
        await callback.message.edit_text("⚠️ Данные устарели, загрузи график заново.")
        return

    employee = employees[idx]
    shifts = employee.get("shifts", [])
    user_id = callback.from_user.id
    first_name = callback.from_user.first_name
    username = callback.from_user.username

    lines = [
        f"<b>{html.escape(employee['employee_name'])}</b> (ставка {rate} ₽/ч) — сохранено:\n"
    ]

    try:
        async with async_session_factory() as db:
            await save_user_rate(db, user_id, first_name, rate, username=username)

            created_records: list[Shift] = []
            for s in shifts:
                cafe_norm = normalize_cafe_name(s.get("cafe")) or s.get(
                    "cafe", "Не указана"
                )
                shift_kwargs: dict = {
                    "user_id": user_id,
                    "cafe": cafe_norm,
                    "start_time": s["start_time"],
                    "end_time": s["end_time"],
                    "duration": Decimal(str(s["duration"])),
                    "rate": rate,
                    "created_by": user_id,
                    "source": upload_source,
                }
                if s.get("date"):
                    parsed_dt = parse_date_string(s["date"])
                    if parsed_dt:
                        shift_kwargs["created_at"] = parsed_dt

                rec = Shift(**shift_kwargs)
                db.add(rec)
                created_records.append(rec)
                lines.append(
                    f"• {s.get('date', '—')} | {s['start_time']}–{s['end_time']} ({s['duration']} ч) — {html.escape(cafe_norm)}"
                )

            await db.flush()
            for rec in created_records:
                log_shift_audit(
                    db,
                    action="create",
                    actor_tg_id=user_id,
                    target_user_id=user_id,
                    shift_id=rec.id,
                    cafe=rec.cafe,
                    shift_date=rec.created_at.strftime("%Y-%m-%d")
                    if rec.created_at
                    else None,
                    start_time=rec.start_time,
                    end_time=rec.end_time,
                    duration=rec.duration,
                    rate=rec.rate,
                    source=upload_source,
                )

            await db.commit()
    except Exception as e:
        logger.exception("Ошибка при сохранении смен в БД")
        await report_error(
            service="worker",
            error=e,
            handler="save_selected_employee_shifts",
            tg_user_id=user_id,
            username=username,
            full_name=callback.from_user.full_name,
            input_preview=f"source={upload_source} count={len(shifts)}",
            bot=bot,
        )
        await state.clear()
        await callback.message.edit_text(f"⚠️ Ошибка сохранения в базу данных: {e}")
        return

    await state.clear()
    lines.append(f"\n✅ Сохранено смен: <b>{len(shifts)} из {len(shifts)}</b>.")
    await callback.message.edit_text("\n".join(lines), parse_mode="HTML")


# --- Импорт текстовых сводок и пересланных сообщений из рабочих чатов ---


@dp.message(F.text == "📋 Импорт текста")
async def start_text_import(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(TextImportFSM.waiting_for_text)
    await message.answer(
        "📋 <b>Отправь или перешли сообщение из рабочего чата / топика «подсчет часов»</b>.\n\n"
        "Бот понимает любые сокращения точек (<i>Бауманка / Баум / Старокирочный</i>, <i>Пава / Павелецкая</i>, <i>Покра / Покрой / Покровка</i>), "
        "несколько точек подряд в одном сообщении и автоматически пропускает строки «Итого…».\n\n"
        "Пример:\n"
        "<code>Пава\n"
        "08.12 06:30-15:00 (8,5ч) 3230р\n"
        "09.12 06:30-15:00 (8,5ч) 3230\n\n"
        "Итого часов пава: 17ч</code>",
        parse_mode="HTML",
    )


@dp.message(TextImportFSM.waiting_for_text, F.text | F.caption)
async def handle_text_import_input(message: Message, state: FSMContext):
    raw_text = (message.text or message.caption or "").strip()
    if raw_text in MENU_BUTTON_TEXTS:
        return
    await _process_text_summary_message(message, state, raw_text)


async def _process_text_summary_message(
    message: Message, state: FSMContext, raw_text: str
):
    user = message.from_user
    status_msg = await message.answer("⏳ Разбираю сообщение со сменами...")

    try:
        async with async_session_factory() as db:
            saved_rate = await get_saved_user_rate(db, user.id)
            existing_shifts = (
                (
                    await db.execute(
                        select(Shift).where(Shift.user_id == user.id)
                    )
                )
                .scalars()
                .all()
            )

        parse_res = await parse_text_summary_hybrid(
            raw_text, default_rate=saved_rate
        )
    except Exception as e:
        logger.exception("Ошибка при разборе текстовой сводки")
        await report_error(
            service="worker",
            error=e,
            handler="parse_text_summary_hybrid",
            tg_user_id=user.id,
            username=user.username,
            full_name=user.full_name,
            input_preview=raw_text,
            bot=bot,
        )
        await state.clear()
        await status_msg.edit_text(f"⚠️ Не удалось разобрать текст: {e}")
        return

    if not parse_res.shifts:
        await state.clear()
        await status_msg.edit_text(
            "😕 Не нашёл рабочих смен в этом сообщении.\n"
            "Проверь, что указаны дата и время (например: <code>08.12 Пава 06:30-15:00</code>).",
            parse_mode="HTML",
        )
        return

    marked = mark_duplicate_shifts(existing_shifts, parse_res.shifts)
    new_items = [s for s in marked if not s.is_duplicate]
    dup_items = [s for s in marked if s.is_duplicate]
    needs_rate = any(s.rate not in ALLOWED_RATES for s in new_items)

    await state.update_data(
        pending_text_shifts=[s.to_dict() for s in marked],
    )
    await state.set_state(TextImportFSM.confirming_import)

    method_note = " (распознано AI)" if parse_res.method == "gemini" else ""
    lines = [
        f"📋 <b>Предпросмотр импорта{method_note}:</b> найдено смен — <b>{len(marked)}</b>\n"
    ]

    for s in marked:
        dt_disp = datetime.strptime(s.date, "%Y-%m-%d").strftime("%d.%m.%Y")
        rate_part = (
            f"{s.rate} ₽/ч → <b>{round(s.duration * s.rate)} ₽</b>"
            if s.rate in ALLOWED_RATES
            else "<i>ставка не выбрана</i>"
        )
        dup_badge = " ⚠️ <i>уже в базе (дубль)</i>" if s.is_duplicate else ""
        lines.append(
            f"• {dt_disp} | <b>{html.escape(s.cafe)}</b> | "
            f"{s.start_time}–{s.end_time} ({s.duration:g} ч) • {rate_part}{dup_badge}"
        )

    if dup_items and new_items:
        lines.append(
            f"\n⚠️ Дубликатов уже в базе: <b>{len(dup_items)}</b> (они не будут повторно записаны).\n"
            f"К сохранению: <b>{len(new_items)}</b> новых смен."
        )
    elif dup_items and not new_items:
        lines.append(
            "\nℹ️ Все эти смены <b>уже сохранены</b> в твоём графике — дубли не создаются."
        )
    elif needs_rate:
        lines.append("\n💰 Выбери часовую ставку для сохранения новых смен:")
    else:
        total_new_hours = sum(s.duration for s in new_items)
        total_new_pay = sum(round(s.duration * (s.rate or 0)) for s in new_items)
        lines.append(
            f"\n📌 Итого новых: <b>{len(new_items)} см.</b> ({total_new_hours:g} ч) на <b>{total_new_pay} ₽</b>."
        )

    await status_msg.edit_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=get_text_import_confirm_kb(
            has_new_shifts=bool(new_items), needs_rate=needs_rate
        ),
    )


@dp.callback_query(F.data == "text_import_cancel")
async def cancel_text_import(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Отменено")
    await callback.message.edit_text("❌ Импорт текстовой сводки отменён.")


@dp.callback_query(
    TextImportFSM.confirming_import, F.data.startswith("text_import_save:")
)
async def confirm_text_import_save(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    rate_arg = callback.data.split(":")[1]
    fallback_rate = int(rate_arg) if rate_arg.isdigit() else None

    data = await state.get_data()
    items = data.get("pending_text_shifts", [])
    new_items = [item for item in items if not item.get("is_duplicate")]

    if not new_items:
        await state.clear()
        await callback.message.edit_text("ℹ️ Новых смен для сохранения нет.")
        return

    user = callback.from_user
    saved_lines: list[str] = []

    try:
        async with async_session_factory() as db:
            if fallback_rate in ALLOWED_RATES:
                await save_user_rate(
                    db, user.id, user.first_name, fallback_rate, username=user.username
                )
            else:
                await ensure_user_exists(
                    db, user.id, user.first_name, username=user.username
                )

            created_records: list[Shift] = []
            for item in new_items:
                rate = (
                    item["rate"]
                    if item.get("rate") in ALLOWED_RATES
                    else (fallback_rate or 280)
                )
                dt = parse_date_string(item["date"]) or datetime.now().replace(hour=12)
                cafe = normalize_cafe_name(item["cafe"]) or item["cafe"]
                dur = float(item["duration"])

                rec = Shift(
                    user_id=user.id,
                    cafe=cafe,
                    start_time=item["start_time"],
                    end_time=item["end_time"],
                    duration=Decimal(str(dur)),
                    rate=rate,
                    created_at=dt,
                    created_by=user.id,
                    source="text_import",
                )
                db.add(rec)
                created_records.append(rec)
                saved_lines.append(
                    f"• {dt.strftime('%d.%m.%Y')} | <b>{html.escape(cafe)}</b> | "
                    f"{rec.start_time}–{rec.end_time} ({dur:g} ч) — {round(dur * rate)} ₽"
                )

            await db.flush()
            for rec in created_records:
                log_shift_audit(
                    db,
                    action="create",
                    actor_tg_id=user.id,
                    target_user_id=user.id,
                    shift_id=rec.id,
                    cafe=rec.cafe,
                    shift_date=rec.created_at.strftime("%Y-%m-%d")
                    if rec.created_at
                    else None,
                    start_time=rec.start_time,
                    end_time=rec.end_time,
                    duration=rec.duration,
                    rate=rec.rate,
                    source="text_import",
                )

            await db.commit()
    except Exception as e:
        logger.exception("Ошибка при сохранении импортированных смен")
        await report_error(
            service="worker",
            error=e,
            handler="confirm_text_import_save",
            tg_user_id=user.id,
            username=user.username,
            full_name=user.full_name,
            input_preview=f"count={len(new_items)}",
            bot=bot,
        )
        await state.clear()
        await callback.message.edit_text(f"⚠️ Не удалось сохранить смены: {e}")
        return

    await state.clear()
    skipped = len(items) - len(new_items)
    skip_note = f" (пропущено дублей: {skipped})" if skipped else ""
    await callback.message.edit_text(
        f"✅ <b>Записано в график: {len(new_items)} см.</b>{skip_note}\n\n"
        + "\n".join(saved_lines),
        parse_mode="HTML",
    )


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
    await callback.message.edit_text("❌ Действие отменено.")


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
    dt = parse_date_string(message.text)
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
        f"Точка: <b>{html.escape(cafe)}</b>\n\n"
        "⏰ Напиши время смены (например, <code>08:00-16:00</code>, <code>9-21</code> или <code>с 8 до 16</code>) "
        "либо просто количество часов (например, <code>8</code> или <code>10.5</code>):",
        parse_mode="HTML",
    )


@dp.message(ManualShiftFSM.waiting_for_cafe, F.text)
async def handle_manual_cafe_text(message: Message, state: FSMContext):
    cafe = normalize_cafe_name(message.text)
    if not cafe:
        await message.answer(
            "⚠️ Не узнал точку. Выбери кнопкой или напиши (Бауманка/Старокирочный/Баум, Покровка/Покра, Павелецкая/Пава):",
            reply_markup=get_cafe_kb(),
        )
        return
    await state.update_data(cafe=cafe)
    await state.set_state(ManualShiftFSM.waiting_for_hours)
    await message.answer(
        f"Точка: <b>{html.escape(cafe)}</b>\n\n"
        "⏰ Напиши время смены (например, <code>08:00-16:00</code> или <code>8.5</code>):",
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
        f"☕ Точка: <b>{html.escape(cafe)}</b>\n"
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
    username = callback.from_user.username

    try:
        async with async_session_factory() as db:
            await save_user_rate(db, user_id, first_name, rate, username=username)
            new_shift = Shift(
                user_id=user_id,
                cafe=cafe,
                start_time=start_time,
                end_time=end_time,
                duration=Decimal(str(duration)),
                rate=rate,
                created_at=dt,
                created_by=user_id,
                source="manual",
            )
            db.add(new_shift)
            await db.flush()
            log_shift_audit(
                db,
                action="create",
                actor_tg_id=user_id,
                target_user_id=user_id,
                shift_id=new_shift.id,
                cafe=cafe,
                shift_date=dt.strftime("%Y-%m-%d"),
                start_time=start_time,
                end_time=end_time,
                duration=duration,
                rate=rate,
                source="manual",
            )
            await db.commit()
    except Exception as e:
        logger.exception("Ошибка при ручном сохранении смены")
        await report_error(
            service="worker",
            error=e,
            handler="handle_manual_rate_and_save",
            tg_user_id=user_id,
            username=username,
            full_name=callback.from_user.full_name,
            input_preview=f"{cafe} {dt.strftime('%Y-%m-%d')} {duration}h",
            bot=bot,
        )
        await state.clear()
        await callback.message.edit_text(f"⚠️ Не удалось сохранить смену: {e}")
        return

    await state.clear()
    await callback.message.edit_text(
        "✅ <b>Смена добавлена!</b>\n\n"
        f"📅 Дата: <b>{dt.strftime('%d.%m.%Y')}</b>\n"
        f"☕ Точка: <b>{html.escape(cafe)}</b>\n"
        f"⏰ Время: <b>{start_time}–{end_time}</b> ({duration:g} ч)\n"
        f"💰 Ставка: <b>{rate} ₽/ч</b> → <b>{earned} ₽</b>",
        parse_mode="HTML",
    )


# --- Статистика по периодам (1–15, 16–конец месяца, Весь месяц) ---


@dp.message(F.text == "📊 Моя статистика")
async def show_stats(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id

    async with async_session_factory() as db:
        unique_ym = await _fetch_user_unique_months(db, user_id)
        if not unique_ym:
            await message.answer("📭 У тебя пока нет сохранённых смен.")
            return

        year, month = unique_ym[0]
        shifts = await _fetch_shifts_for_period(db, user_id, str(year), month, "full")

    title = format_period_title(year, month, "full")
    await message.answer(
        _format_stats_message(shifts, title),
        parse_mode="HTML",
        reply_markup=get_period_choice_kb(
            year,
            month,
            mode="stats",
            has_other_months=len(unique_ym) > 1,
            active_period="full",
        ),
    )


@dp.callback_query(F.data == "stats_pick_month")
async def pick_stats_month(callback: CallbackQuery):
    await callback.answer()
    async with async_session_factory() as db:
        unique_ym = await _fetch_user_unique_months(db, callback.from_user.id)

    if not unique_ym:
        await callback.message.edit_text("📭 У тебя пока нет сохранённых смен.")
        return

    await callback.message.edit_text(
        "📅 Выбери месяц для расчёта зарплаты и статистики:",
        reply_markup=get_stats_months_kb(unique_ym, mode="stats"),
    )


@dp.callback_query(F.data.startswith("stats_month:"))
async def show_stats_for_selected_month(callback: CallbackQuery):
    await callback.answer()
    parts = callback.data.split(":")
    year, month = int(parts[1]), int(parts[2])
    user_id = callback.from_user.id

    async with async_session_factory() as db:
        unique_ym = await _fetch_user_unique_months(db, user_id)
        shifts = await _fetch_shifts_for_period(db, user_id, str(year), month, "full")

    title = format_period_title(year, month, "full")
    await callback.message.edit_text(
        _format_stats_message(shifts, title),
        parse_mode="HTML",
        reply_markup=get_period_choice_kb(
            year,
            month,
            mode="stats",
            has_other_months=len(unique_ym) > 1,
            active_period="full",
        ),
    )


@dp.callback_query(F.data.startswith("stats_period:"))
async def show_stats_for_period(callback: CallbackQuery):
    await callback.answer()
    _, y_str, m_str, period = callback.data.split(":")
    year, month = int(y_str), int(m_str)
    user_id = callback.from_user.id

    async with async_session_factory() as db:
        unique_ym = await _fetch_user_unique_months(db, user_id)
        shifts = await _fetch_shifts_for_period(db, user_id, str(year), month, period)

    title = format_period_title(year, month, period)
    text = _format_stats_message(shifts, title)
    kb = get_period_choice_kb(
        year,
        month,
        mode="stats",
        has_other_months=len(unique_ym) > 1,
        active_period=period,
    )
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception:  # noqa: BLE001
        pass


@dp.callback_query(F.data == "stats_all")
async def show_stats_all_time(callback: CallbackQuery):
    await callback.answer()
    user_id = callback.from_user.id
    async with async_session_factory() as db:
        unique_ym = await _fetch_user_unique_months(db, user_id)
        shifts = await _fetch_shifts_for_period(db, user_id, "all")

    if not shifts:
        await callback.message.edit_text("📭 У тебя пока нет сохранённых смен.")
        return

    buttons = [
        [
            InlineKeyboardButton(
                text="✏️ Редактировать / удалить смены",
                callback_data="shifts_list:all:0:full:0",
            )
        ]
    ]
    if unique_ym:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="📅 Выбрать месяц", callback_data="stats_pick_month"
                )
            ]
        )

    await callback.message.edit_text(
        _format_stats_message(shifts, "за всё время"),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


# --- Точечный просмотр, редактирование и удаление одной смены (Задача B) ---


@dp.message(F.text == "✏️ Мои смены")
async def open_my_shifts(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    async with async_session_factory() as db:
        unique_ym = await _fetch_user_unique_months(db, user_id)
        if not unique_ym:
            await message.answer("📭 У тебя пока нет сохранённых смен.")
            return
        year, month = unique_ym[0]
        shifts = await _fetch_shifts_for_period(db, user_id, str(year), month, "full")

    await _send_or_edit_shifts_list(
        message,
        shifts=shifts,
        year_key=str(year),
        month=month,
        period="full",
        page=0,
        edit=False,
    )


@dp.callback_query(F.data == "shifts_pick_month")
async def pick_shifts_month(callback: CallbackQuery):
    await callback.answer()
    async with async_session_factory() as db:
        unique_ym = await _fetch_user_unique_months(db, callback.from_user.id)
    if not unique_ym:
        await callback.message.edit_text("📭 У тебя пока нет сохранённых смен.")
        return
    await callback.message.edit_text(
        "📅 Выбери месяц для просмотра и редактирования смен:",
        reply_markup=get_stats_months_kb(unique_ym, mode="shifts"),
    )


@dp.callback_query(F.data.startswith("shifts_month:"))
async def choose_shifts_period_for_month(callback: CallbackQuery):
    await callback.answer()
    _, y_str, m_str = callback.data.split(":")
    year, month = int(y_str), int(m_str)
    async with async_session_factory() as db:
        unique_ym = await _fetch_user_unique_months(db, callback.from_user.id)

    await callback.message.edit_text(
        f"📆 <b>{MONTH_NAMES_RU[month]} {year}</b> — выбери период списка смен:",
        parse_mode="HTML",
        reply_markup=get_period_choice_kb(
            year, month, mode="shifts", has_other_months=len(unique_ym) > 1
        ),
    )


@dp.callback_query(F.data.startswith("shifts_list:"))
async def show_shifts_list_callback(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer()
    _, year_key, m_str, period, page_str = callback.data.split(":")
    month, page = int(m_str), int(page_str)

    async with async_session_factory() as db:
        shifts = await _fetch_shifts_for_period(
            db, callback.from_user.id, year_key, month, period
        )

    await _send_or_edit_shifts_list(
        callback.message,
        shifts=shifts,
        year_key=year_key,
        month=month,
        period=period,
        page=page,
        edit=True,
    )


async def _send_or_edit_shifts_list(
    target_msg: Message,
    *,
    shifts: list[Shift],
    year_key: str,
    month: int,
    period: str,
    page: int,
    edit: bool,
):
    title = (
        "все смены"
        if year_key == "all"
        else format_period_title(int(year_key), month, period)
    )
    if not shifts:
        kb = (
            get_period_choice_kb(int(year_key), month, mode="shifts")
            if year_key != "all"
            else None
        )
        txt = f"📭 За период <b>{html.escape(title)}</b> смен нет."
        if edit:
            await target_msg.edit_text(txt, parse_mode="HTML", reply_markup=kb)
        else:
            await target_msg.answer(txt, parse_mode="HTML", reply_markup=kb)
        return

    total_pages = max(1, math.ceil(len(shifts) / SHIFTS_PER_PAGE))
    page = max(0, min(page, total_pages - 1))
    page_shifts = shifts[page * SHIFTS_PER_PAGE : (page + 1) * SHIFTS_PER_PAGE]
    stats = compute_period_stats(shifts)

    header = (
        f"✏️ <b>Мои смены: {html.escape(title)}</b>\n"
        f"Всего: <b>{stats['shifts_count']} см.</b> | <b>{stats['total_hours']:g} ч</b> | <b>{stats['total_salary']} ₽</b>\n"
        f"Нажми на смену, чтобы изменить или удалить её (стр. {page + 1}/{total_pages}):"
    )
    kb = get_shifts_list_kb(page_shifts, year_key, month, period, page, total_pages)
    if edit:
        await target_msg.edit_text(header, parse_mode="HTML", reply_markup=kb)
    else:
        await target_msg.answer(header, parse_mode="HTML", reply_markup=kb)


async def _get_owned_shift(
    db: AsyncSession, shift_id: int, actor_user_id: int
) -> Shift | None:
    shift = (
        await db.execute(select(Shift).where(Shift.id == shift_id))
    ).scalar_one_or_none()
    if not shift:
        return None
    if shift.user_id != actor_user_id and not is_admin(actor_user_id):
        return None
    return shift


@dp.callback_query(F.data.startswith("shift_view:"))
async def view_single_shift(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer()
    parts = callback.data.split(":", 2)
    shift_id = int(parts[1])
    back_ctx = parts[2]

    async with async_session_factory() as db:
        shift = await _get_owned_shift(db, shift_id, callback.from_user.id)

    if not shift:
        await callback.message.edit_text("⚠️ Смена не найдена или уже удалена.")
        return

    await callback.message.edit_text(
        _format_shift_card(shift),
        parse_mode="HTML",
        reply_markup=get_shift_detail_kb(shift.id, back_ctx),
    )


# 1) Удаление одной смены с подтверждением
@dp.callback_query(F.data.startswith("shift_del_ask:"))
async def ask_delete_single_shift(callback: CallbackQuery):
    await callback.answer()
    parts = callback.data.split(":", 2)
    shift_id = int(parts[1])
    back_ctx = parts[2]

    async with async_session_factory() as db:
        shift = await _get_owned_shift(db, shift_id, callback.from_user.id)

    if not shift:
        await callback.message.edit_text("⚠️ Смена не найдена или уже удалена.")
        return

    date_str = shift.created_at.strftime("%d.%m") if shift.created_at else "—"
    cafe_disp = normalize_cafe_name(shift.cafe) or shift.cafe
    pay = round(float(shift.duration or 0) * int(shift.rate or 0))
    await callback.message.edit_text(
        f"⚠️ <b>Удалить смену {date_str} {html.escape(cafe_disp)} "
        f"{shift.start_time}–{shift.end_time}</b> ({float(shift.duration):g} ч, {pay} ₽)?",
        parse_mode="HTML",
        reply_markup=get_shift_delete_confirm_kb(shift.id, back_ctx),
    )


@dp.callback_query(F.data.startswith("shift_del_confirm:"))
async def confirm_delete_single_shift(callback: CallbackQuery):
    await callback.answer("Смена удалена")
    parts = callback.data.split(":", 2)
    shift_id = int(parts[1])
    back_ctx = parts[2]
    year_key, m_str, period, page_str = back_ctx.split(":")
    month, page = int(m_str), int(page_str)
    actor_id = callback.from_user.id

    async with async_session_factory() as db:
        shift = await _get_owned_shift(db, shift_id, actor_id)
        if not shift:
            await callback.message.edit_text("⚠️ Смена уже была удалена.")
            return

        date_str = shift.created_at.strftime("%d.%m.%Y") if shift.created_at else "—"
        cafe_disp = normalize_cafe_name(shift.cafe) or shift.cafe
        target_uid = shift.user_id

        log_shift_audit(
            db,
            action="delete",
            actor_tg_id=actor_id,
            target_user_id=target_uid,
            shift_id=shift.id,
            cafe=cafe_disp,
            shift_date=shift.created_at.strftime("%Y-%m-%d")
            if shift.created_at
            else None,
            start_time=shift.start_time,
            end_time=shift.end_time,
            duration=shift.duration,
            rate=shift.rate,
            source="edit",
            details="Удалена пользователем в боте",
        )
        await db.delete(shift)
        await db.commit()

        remaining = await _fetch_shifts_for_period(
            db, target_uid, year_key, month, period
        )

    recalc = compute_period_stats(remaining)
    await callback.message.edit_text(
        f"🗑 Смена <b>{date_str} ({html.escape(cafe_disp)})</b> удалена.\n"
        f"📊 Обновлённый итог за период: <b>{recalc['shifts_count']} см.</b> | "
        f"<b>{recalc['total_hours']:g} ч</b> | <b>{recalc['total_salary']} ₽</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⬅️ Вернуться к списку смен",
                        callback_data=f"shifts_list:{year_key}:{month}:{period}:{page}",
                    )
                ]
            ]
        ),
    )


# 2) Редактирование точки одной смены
@dp.callback_query(F.data.startswith("shift_edit_cafe:"))
async def start_edit_shift_cafe(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    parts = callback.data.split(":", 2)
    shift_id = int(parts[1])
    back_ctx = parts[2]
    await state.update_data(edit_shift_id=shift_id, edit_back_ctx=back_ctx)

    await callback.message.edit_text(
        "☕ Выбери новую точку для смены:",
        reply_markup=get_cafe_kb(
            prefix=f"shift_set_cafe:{shift_id}",
            cancel_cb=f"shift_view:{shift_id}:{back_ctx}",
        ),
    )


@dp.callback_query(F.data.startswith("shift_set_cafe:"))
async def apply_edit_shift_cafe(callback: CallbackQuery, state: FSMContext):
    await callback.answer("Точка обновлена")
    _, shift_id_str, new_cafe = callback.data.split(":", 2)
    shift_id = int(shift_id_str)
    data = await state.get_data()
    back_ctx = data.get("edit_back_ctx", "all:0:full:0")
    actor_id = callback.from_user.id

    async with async_session_factory() as db:
        shift = await _get_owned_shift(db, shift_id, actor_id)
        if not shift:
            await state.clear()
            await callback.message.edit_text("⚠️ Смена не найдена.")
            return

        old_cafe = shift.cafe
        shift.cafe = new_cafe
        shift.updated_by = actor_id
        shift.updated_at = datetime.now()
        log_shift_audit(
            db,
            action="edit",
            actor_tg_id=actor_id,
            target_user_id=shift.user_id,
            shift_id=shift.id,
            cafe=shift.cafe,
            shift_date=shift.created_at.strftime("%Y-%m-%d")
            if shift.created_at
            else None,
            start_time=shift.start_time,
            end_time=shift.end_time,
            duration=shift.duration,
            rate=shift.rate,
            source="edit",
            details=f"cafe: {old_cafe}->{new_cafe}",
        )
        await db.commit()
        await db.refresh(shift)

    await state.clear()
    await callback.message.edit_text(
        "✅ Точка обновлена!\n\n" + _format_shift_card(shift),
        parse_mode="HTML",
        reply_markup=get_shift_detail_kb(shift.id, back_ctx),
    )


# 3) Редактирование ставки одной смены
@dp.callback_query(F.data.startswith("shift_edit_rate:"))
async def start_edit_shift_rate(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    parts = callback.data.split(":", 2)
    shift_id = int(parts[1])
    back_ctx = parts[2]
    await state.update_data(edit_shift_id=shift_id, edit_back_ctx=back_ctx)

    await callback.message.edit_text(
        "💰 Выбери ставку для этой смены:",
        reply_markup=get_rate_kb(
            prefix=f"shift_set_rate:{shift_id}",
            cancel_cb=f"shift_view:{shift_id}:{back_ctx}",
        ),
    )


@dp.callback_query(F.data.startswith("shift_set_rate:"))
async def apply_edit_shift_rate(callback: CallbackQuery, state: FSMContext):
    await callback.answer("Ставка обновлена")
    _, shift_id_str, rate_str = callback.data.split(":")
    shift_id = int(shift_id_str)
    new_rate = int(rate_str)
    if new_rate not in ALLOWED_RATES:
        return

    data = await state.get_data()
    back_ctx = data.get("edit_back_ctx", "all:0:full:0")
    actor_id = callback.from_user.id

    async with async_session_factory() as db:
        shift = await _get_owned_shift(db, shift_id, actor_id)
        if not shift:
            await state.clear()
            await callback.message.edit_text("⚠️ Смена не найдена.")
            return

        old_rate = shift.rate
        shift.rate = new_rate
        shift.updated_by = actor_id
        shift.updated_at = datetime.now()
        log_shift_audit(
            db,
            action="edit",
            actor_tg_id=actor_id,
            target_user_id=shift.user_id,
            shift_id=shift.id,
            cafe=shift.cafe,
            shift_date=shift.created_at.strftime("%Y-%m-%d")
            if shift.created_at
            else None,
            start_time=shift.start_time,
            end_time=shift.end_time,
            duration=shift.duration,
            rate=shift.rate,
            source="edit",
            details=f"rate: {old_rate}->{new_rate}",
        )
        await db.commit()
        await db.refresh(shift)

    await state.clear()
    await callback.message.edit_text(
        "✅ Ставка и сумма пересчитаны!\n\n" + _format_shift_card(shift),
        parse_mode="HTML",
        reply_markup=get_shift_detail_kb(shift.id, back_ctx),
    )


# 4) Редактирование даты одной смены
@dp.callback_query(F.data.startswith("shift_edit_date:"))
async def start_edit_shift_date(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    parts = callback.data.split(":", 2)
    shift_id = int(parts[1])
    back_ctx = parts[2]
    await state.update_data(edit_shift_id=shift_id, edit_back_ctx=back_ctx)
    await state.set_state(EditShiftFSM.waiting_for_date)

    await callback.message.edit_text(
        "📅 Напиши новую дату смены в формате <b>ДД.ММ</b> или <b>ДД.ММ.ГГГГ</b> (например, <code>08.12</code>):",
        parse_mode="HTML",
        reply_markup=get_manual_date_kb(
            prefix="edit_date_btn",
            cancel_cb=f"shift_view:{shift_id}:{back_ctx}",
        ),
    )


@dp.callback_query(EditShiftFSM.waiting_for_date, F.data.startswith("edit_date_btn:"))
async def apply_edit_shift_date_btn(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    choice = callback.data.split(":")[1]
    dt = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
    if choice == "yesterday":
        dt -= timedelta(days=1)
    await _save_edited_shift_date(
        callback.message, state, dt, actor_id=callback.from_user.id, edit_msg=True
    )


@dp.message(EditShiftFSM.waiting_for_date, F.text)
async def apply_edit_shift_date_text(message: Message, state: FSMContext):
    dt = parse_date_string(message.text)
    if not dt:
        await message.answer(
            "⚠️ Не понял дату. Введи в формате <b>ДД.ММ</b> или <b>ДД.ММ.ГГГГ</b>:",
            parse_mode="HTML",
        )
        return
    await _save_edited_shift_date(
        message, state, dt, actor_id=message.from_user.id, edit_msg=False
    )


async def _save_edited_shift_date(
    target_msg: Message,
    state: FSMContext,
    new_dt: datetime,
    actor_id: int,
    edit_msg: bool,
):
    data = await state.get_data()
    shift_id = int(data["edit_shift_id"])
    back_ctx = data.get("edit_back_ctx", "all:0:full:0")

    async with async_session_factory() as db:
        shift = await _get_owned_shift(db, shift_id, actor_id)
        if not shift:
            await state.clear()
            await target_msg.answer("⚠️ Смена не найдена.")
            return

        old_date = shift.created_at.strftime("%Y-%m-%d") if shift.created_at else "—"
        shift.created_at = new_dt
        shift.updated_by = actor_id
        shift.updated_at = datetime.now()
        log_shift_audit(
            db,
            action="edit",
            actor_tg_id=actor_id,
            target_user_id=shift.user_id,
            shift_id=shift.id,
            cafe=shift.cafe,
            shift_date=new_dt.strftime("%Y-%m-%d"),
            start_time=shift.start_time,
            end_time=shift.end_time,
            duration=shift.duration,
            rate=shift.rate,
            source="edit",
            details=f"date: {old_date}->{new_dt.strftime('%Y-%m-%d')}",
        )
        await db.commit()
        await db.refresh(shift)

    await state.clear()
    txt = "✅ Дата смены обновлена!\n\n" + _format_shift_card(shift)
    kb = get_shift_detail_kb(shift.id, back_ctx)
    if edit_msg:
        await target_msg.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    else:
        await target_msg.answer(txt, parse_mode="HTML", reply_markup=kb)


# 5) Редактирование времени начала/окончания с автопересчётом часов и суммы
@dp.callback_query(F.data.startswith("shift_edit_time:"))
async def start_edit_shift_time(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    parts = callback.data.split(":", 2)
    shift_id = int(parts[1])
    back_ctx = parts[2]
    await state.update_data(edit_shift_id=shift_id, edit_back_ctx=back_ctx)
    await state.set_state(EditShiftFSM.waiting_for_time)

    await callback.message.edit_text(
        "⏰ Напиши новое время смены (например, <code>06:30-15:00</code>, <code>с 8 до 16</code> или просто часы <code>8.5</code>):",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="❌ Отмена",
                        callback_data=f"shift_view:{shift_id}:{back_ctx}",
                    )
                ]
            ]
        ),
    )


@dp.message(EditShiftFSM.waiting_for_time, F.text)
async def apply_edit_shift_time(message: Message, state: FSMContext):
    parsed_time = parse_shift_time_input(message.text)
    if not parsed_time:
        await message.answer(
            "⚠️ Неверный формат. Напиши интервал (<code>06:30-15:00</code>) или число часов (<code>8.5</code>):",
            parse_mode="HTML",
        )
        return

    new_start, new_end, new_dur = parsed_time
    data = await state.get_data()
    shift_id = int(data["edit_shift_id"])
    back_ctx = data.get("edit_back_ctx", "all:0:full:0")
    actor_id = message.from_user.id

    async with async_session_factory() as db:
        shift = await _get_owned_shift(db, shift_id, actor_id)
        if not shift:
            await state.clear()
            await message.answer("⚠️ Смена не найдена.")
            return

        old_info = f"{shift.start_time}-{shift.end_time} ({float(shift.duration):g}h)"
        shift.start_time = new_start
        shift.end_time = new_end
        shift.duration = Decimal(str(new_dur))
        shift.updated_by = actor_id
        shift.updated_at = datetime.now()
        log_shift_audit(
            db,
            action="edit",
            actor_tg_id=actor_id,
            target_user_id=shift.user_id,
            shift_id=shift.id,
            cafe=shift.cafe,
            shift_date=shift.created_at.strftime("%Y-%m-%d")
            if shift.created_at
            else None,
            start_time=shift.start_time,
            end_time=shift.end_time,
            duration=shift.duration,
            rate=shift.rate,
            source="edit",
            details=f"time: {old_info}->{new_start}-{new_end} ({new_dur:g}h)",
        )
        await db.commit()
        await db.refresh(shift)

    await state.clear()
    await message.answer(
        "✅ Время, часы и сумма пересчитаны!\n\n" + _format_shift_card(shift),
        parse_mode="HTML",
        reply_markup=get_shift_detail_kb(shift.id, back_ctx),
    )


# --- Обнуление данных с подтверждением ---


@dp.message(F.text == "🗑 Обнулить данные")
async def ask_reset_confirmation(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "⚠️ <b>Ты точно хочешь обнулить все данные?</b>\n"
        "Все твои сохранённые смены и статистика будут удалены без возможности восстановления.\n"
        "<i>(Если нужно удалить только одну смену — используй кнопку «✏️ Мои смены»).</i>",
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
        deleted_count = result.rowcount or 0
        log_shift_audit(
            db,
            action="reset",
            actor_tg_id=user_id,
            target_user_id=user_id,
            source="edit",
            details=f"Полный сброс пользователем (удалено смен: {deleted_count})",
        )
        await db.commit()

    await callback.message.edit_text(
        f"🗑 Готово! Удалено смен: <b>{deleted_count}</b>.",
        parse_mode="HTML",
    )


# --- Автоматический перехват пересланных сообщений и сводок из рабочих чатов ---


@dp.message(StateFilter(None), F.text | F.caption)
async def auto_detect_forwarded_or_pasted_summary(message: Message, state: FSMContext):
    raw_text = (message.text or message.caption or "").strip()
    if not raw_text or raw_text in MENU_BUTTON_TEXTS or raw_text.startswith("/"):
        return

    is_forwarded = getattr(message, "forward_origin", None) is not None
    if looks_like_shift_summary(raw_text, is_forwarded=is_forwarded):
        await _process_text_summary_message(message, state, raw_text)


# --- Запуск ---


async def main():
    logger.info("Проверяю и применяю миграции БД...")
    await ensure_schema_migrations(engine)

    logger.info("Запускаю бота...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
