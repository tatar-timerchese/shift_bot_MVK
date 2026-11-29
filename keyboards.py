from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

MONTH_NAMES_RU = {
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


def get_main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="📥 Загрузить график"),
                KeyboardButton(text="➕ Добавить смену вручную"),
            ],
            [
                KeyboardButton(text="📊 Моя статистика"),
                KeyboardButton(text="🗑 Обнулить данные"),
            ],
        ],
        resize_keyboard=True,
    )


def get_date_range_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📅 Даты видны на фото", callback_data="dates_on_photo"
                )
            ],
            [
                InlineKeyboardButton(
                    text="➡️ Следующая неделя", callback_data="dates_next_week"
                )
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_upload")],
        ]
    )


def get_manual_date_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Сегодня", callback_data="manual_date:today"),
                InlineKeyboardButton(
                    text="Вчера", callback_data="manual_date:yesterday"
                ),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_manual")],
        ]
    )


def get_cafe_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Покровка", callback_data="manual_cafe:Покровка"
                ),
                InlineKeyboardButton(
                    text="Стремянный", callback_data="manual_cafe:Стремянный"
                ),
            ],
            [
                InlineKeyboardButton(text="Даунка", callback_data="manual_cafe:Даунка"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_manual")],
        ]
    )


def get_rate_kb(prefix: str = "rate") -> InlineKeyboardMarkup:
    """Клавиатура первичного выбора ставки (только 280 и 380)."""
    cancel_cb = "cancel_upload" if prefix == "import_rate" else "cancel_manual"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="280 ₽/ч", callback_data=f"{prefix}:280"),
                InlineKeyboardButton(text="380 ₽/ч", callback_data=f"{prefix}:380"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_cb)],
        ]
    )


def get_confirm_rate_kb(saved_rate: int, prefix: str) -> InlineKeyboardMarkup:
    """Клавиатура подтверждения с запомненной ставкой и быстрой сменой на вторую."""
    alt_rate = 380 if saved_rate == 280 else 280
    cancel_cb = "cancel_upload" if prefix == "import_rate" else "cancel_manual"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Сохранить ({saved_rate} ₽/ч)",
                    callback_data=f"{prefix}:{saved_rate}",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"✏️ Изменить ставку на {alt_rate} ₽/ч",
                    callback_data=f"{prefix}:{alt_rate}",
                )
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_cb)],
        ]
    )


def get_stats_months_kb(year_months: list[tuple[int, int]]) -> InlineKeyboardMarkup:
    """Кнопки выбора месяца для просмотра статистики (year_months от новых к старым)."""
    buttons = [
        [
            InlineKeyboardButton(
                text=f"📅 {MONTH_NAMES_RU[month]} {year}",
                callback_data=f"stats_month:{year}:{month}",
            )
        ]
        for year, month in year_months
    ]
    buttons.append(
        [InlineKeyboardButton(text="📊 За всё время", callback_data="stats_month:all")]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_confirm_reset_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, удалить всё", callback_data="confirm_reset_all"
                ),
                InlineKeyboardButton(
                    text="❌ Отмена", callback_data="cancel_reset_all"
                ),
            ]
        ]
    )
