import html
import logging
import os
import time
import traceback as tb_module
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import aiohttp
from aiogram import BaseMiddleware, Bot
from aiogram.types import CallbackQuery, Message, TelegramObject
from sqlalchemy.ext.asyncio import AsyncSession

from constants import get_admin_tg_id
from models import BotActivityLog, BotErrorLog, ShiftAuditLog
from session import async_session_factory

logger = logging.getLogger(__name__)

ALERT_THROTTLE_SECONDS = 120.0
_alert_throttle: dict[tuple[int | None, str], float] = {}


def should_send_alert(
    tg_user_id: int | None,
    error_type: str,
    now_monotonic: float | None = None,
    cooldown: float = ALERT_THROTTLE_SECONDS,
) -> bool:
    """Антиспам-троттлинг в памяти: не чаще 1 алерта раз в 2 минуты на пару (user_id, error_type)."""
    now = time.monotonic() if now_monotonic is None else now_monotonic
    key = (tg_user_id, error_type)
    last_sent = _alert_throttle.get(key)
    if last_sent is not None and (now - last_sent) < cooldown:
        return False
    _alert_throttle[key] = now
    return True


def reset_alert_throttle() -> None:
    """Очищает кеш троттлинга (для тестов)."""
    _alert_throttle.clear()


def log_shift_audit(
    db: AsyncSession,
    *,
    action: str,
    actor_tg_id: int,
    target_user_id: int,
    cafe: str | None = None,
    shift_date: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    duration: float | Decimal | None = None,
    rate: int | None = None,
    amount: int | None = None,
    source: str = "manual",
    shift_id: int | None = None,
    details: str | None = None,
) -> ShiftAuditLog:
    """Добавляет запись аудита операции со сменой в текущую транзакцию."""
    calc_amount = amount
    if calc_amount is None and duration is not None and rate is not None:
        calc_amount = round(float(duration) * int(rate))

    entry = ShiftAuditLog(
        shift_id=shift_id,
        action=action,
        actor_tg_id=actor_tg_id,
        target_user_id=target_user_id,
        cafe=cafe,
        shift_date=shift_date,
        start_time=start_time,
        end_time=end_time,
        duration=Decimal(str(duration)) if duration is not None else None,
        rate=rate,
        amount=calc_amount,
        source=source,
        details=details[:500] if details else None,
    )
    db.add(entry)
    return entry


def _format_user_line(
    tg_user_id: int | None, username: str | None, full_name: str | None
) -> str:
    parts: list[str] = []
    if full_name:
        parts.append(html.escape(full_name))
    if username:
        parts.append(f"@{html.escape(username)}")
    if tg_user_id is not None:
        parts.append(f"<code>{tg_user_id}</code>")
    return " | ".join(parts) if parts else "Неизвестный"


async def _send_telegram_alert_http(admin_id: int, text: str) -> None:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        return
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": admin_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    timeout = aiohttp.ClientTimeout(total=8)
    async with aiohttp.ClientSession(timeout=timeout) as http_session:
        async with http_session.post(url, json=payload) as resp:
            if resp.status >= 400:
                body = await resp.text()
                logger.warning("Не удалось отправить алерт через HTTP: %s %s", resp.status, body[:200])


async def report_error(
    *,
    service: str,
    error: BaseException,
    handler: str | None = None,
    tg_user_id: int | None = None,
    username: str | None = None,
    full_name: str | None = None,
    input_preview: str | None = None,
    bot: Bot | None = None,
    session_factory=async_session_factory,
) -> None:
    """Пишет ошибку в bot_error_logs и отправляет структурированный алерт админу (с троттлингом)."""
    error_type = type(error).__name__
    error_message = str(error) or repr(error)
    tb_text = "".join(
        tb_module.format_exception(type(error), error, error.__traceback__)
    )
    preview = (input_preview or "").strip()[:500] or None

    # 1. Всегда сохраняем ошибку в БД
    try:
        async with session_factory() as db:
            db.add(
                BotErrorLog(
                    tg_user_id=tg_user_id,
                    username=username,
                    full_name=full_name,
                    service=service,
                    handler=handler,
                    error_type=error_type,
                    error_message=error_message[:2000],
                    traceback=tb_text[:8000],
                    input_preview=preview,
                )
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось сохранить ошибку в таблицу bot_error_logs")

    # 2. Отправляем алерт администратору с антиспам-троттлингом
    admin_id = get_admin_tg_id()
    if not admin_id:
        return

    if not should_send_alert(tg_user_id, error_type):
        logger.info(
            "Алерт для (%s, %s) пропущен из-за троттлинга.", tg_user_id, error_type
        )
        return

    user_line = _format_user_line(tg_user_id, username, full_name)
    alert_lines = [
        f"🚨 <b>Ошибка в сервисе [{html.escape(service)}]</b>",
        f"👤 Пользователь: {user_line}",
    ]
    if handler:
        alert_lines.append(f"⚙️ Обработчик: <code>{html.escape(handler)}</code>")
    if preview:
        alert_lines.append(f"💬 Ввод: <code>{html.escape(preview[:250])}</code>")
    alert_lines.append(f"❌ Тип: <code>{html.escape(error_type)}</code>")
    alert_lines.append(f"📝 Текст: <code>{html.escape(error_message[:700])}</code>")
    alert_text = "\n".join(alert_lines)

    try:
        if bot is not None:
            await bot.send_message(admin_id, alert_text, parse_mode="HTML")
        else:
            await _send_telegram_alert_http(admin_id, alert_text)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось отправить Telegram-алерт администратору %s", admin_id)


def _extract_activity_meta(event: TelegramObject) -> dict[str, Any] | None:
    if isinstance(event, Message) and event.from_user:
        user = event.from_user
        if event.text:
            text = event.text.strip()
            if text.startswith("/"):
                action_name = text.split()[0][:128]
            else:
                action_name = text[:80]
            details = text[:300]
        elif event.photo:
            action_name = "upload:photo"
            details = (event.caption or "Фото графика")[:300]
        elif event.document:
            action_name = "upload:document"
            details = (event.document.file_name or "Документ")[:300]
        else:
            action_name = f"message:{event.content_type}"
            details = None

        return {
            "tg_user_id": user.id,
            "username": user.username,
            "full_name": user.full_name,
            "event_type": "message",
            "action_name": action_name,
            "details": details,
        }

    if isinstance(event, CallbackQuery) and event.from_user:
        user = event.from_user
        data = event.data or ""
        action_name = data.split(":")[0][:128] if data else "callback"
        return {
            "tg_user_id": user.id,
            "username": user.username,
            "full_name": user.full_name,
            "event_type": "callback_query",
            "action_name": action_name,
            "details": data[:300] if data else None,
        }

    return None


class ActivityLoggingMiddleware(BaseMiddleware):
    """Лёгкий middleware для логирования всех обращений пользователей в bot_activity_logs."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        meta = _extract_activity_meta(event)
        if meta:
            try:
                async with async_session_factory() as db:
                    db.add(BotActivityLog(**meta))
                    await db.commit()
            except Exception:  # noqa: BLE001
                logger.exception("Сбой логирования активности (игнорируется)")

        return await handler(event, data)
