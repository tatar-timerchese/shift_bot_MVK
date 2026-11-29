import hashlib
import hmac
import json
import os
import time
from typing import Optional
from urllib.parse import parse_qsl

from dotenv import load_dotenv
from fastapi import Header, HTTPException, status

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не найден в .env")

API_SECRET_KEY = os.getenv("API_SECRET_KEY")
DEV_USER_ID = os.getenv("DEV_USER_ID")


def validate_telegram_init_data(init_data: str, max_age_seconds: int = 86400) -> dict:
    """Проверяет подпись initData от Telegram и возвращает словарь с данными пользователя."""
    if not init_data:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Отсутствует заголовок авторизации Telegram (X-Telegram-Init-Data)",
        )

    parsed_data = dict(parse_qsl(init_data, strict_parsing=True))
    received_hash = parsed_data.pop("hash", None)
    if not received_hash:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="В initData отсутствует подпись hash",
        )

    auth_date = int(parsed_data.get("auth_date", 0))
    if time.time() - auth_date > max_age_seconds:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Срок действия сессии Telegram истёк, перезапусти Mini App",
        )

    data_check_string = "\n".join(
        f"{key}={value}" for key, value in sorted(parsed_data.items())
    )
    secret_key = hmac.new(
        key=b"WebAppData",
        msg=BOT_TOKEN.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    calculated_hash = hmac.new(
        key=secret_key,
        msg=data_check_string.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Недействительная подпись Telegram initData",
        )

    user_raw = parsed_data.get("user")
    if not user_raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="В initData отсутствуют данные пользователя",
        )

    return json.loads(user_raw)


async def get_current_tg_user_id(
    x_telegram_init_data: str = Header(default="", alias="X-Telegram-Init-Data"),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),  # noqa: UP045
    x_user_id: Optional[int] = Header(default=None, alias="X-User-Id"),  # noqa: UP045
) -> int:
    """Универсальная авторизация: по API-ключу бота, через Mini App или через DEV_USER_ID."""
    if x_api_key is not None:
        if not API_SECRET_KEY or not hmac.compare_digest(x_api_key, API_SECRET_KEY):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Недействительный API-ключ (X-API-Key)",
            )
        if x_user_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="При авторизации по X-API-Key необходимо передать заголовок X-User-Id",
            )
        return x_user_id

    if not x_telegram_init_data and DEV_USER_ID:
        return int(DEV_USER_ID)

    user_data = validate_telegram_init_data(x_telegram_init_data)
    return int(user_data["id"])
