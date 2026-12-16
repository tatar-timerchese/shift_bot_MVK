from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from constants import CAFES, MONTH_NAMES_RU, normalize_cafe_name


def get_main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="📥 Загрузить график"),
                KeyboardButton(text="📋 Импорт текста"),
            ],
            [
                KeyboardButton(text="➕ Добавить смену вручную"),
                KeyboardButton(text="✏️ Мои смены"),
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


def get_manual_date_kb(
    prefix: str = "manual_date", cancel_cb: str = "cancel_manual"
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Сегодня", callback_data=f"{prefix}:today"),
                InlineKeyboardButton(text="Вчера", callback_data=f"{prefix}:yesterday"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_cb)],
        ]
    )


def get_cafe_kb(
    prefix: str = "manual_cafe", cancel_cb: str = "cancel_manual"
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(0, len(CAFES), 2):
        row = [
            InlineKeyboardButton(text=cafe, callback_data=f"{prefix}:{cafe}")
            for cafe in CAFES[idx : idx + 2]
        ]
        rows.append(row)
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_rate_kb(
    prefix: str = "rate", cancel_cb: str | None = None
) -> InlineKeyboardMarkup:
    """Клавиатура первичного выбора ставки (только 280 и 380)."""
    if cancel_cb is None:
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


def get_confirm_rate_kb(
    saved_rate: int, prefix: str, cancel_cb: str | None = None
) -> InlineKeyboardMarkup:
    """Клавиатура подтверждения с запомненной ставкой и быстрой сменой на вторую."""
    alt_rate = 380 if saved_rate == 280 else 280
    if cancel_cb is None:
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


def get_stats_months_kb(
    year_months: list[tuple[int, int]], mode: str = "stats"
) -> InlineKeyboardMarkup:
    """Кнопки выбора месяца для статистики или списка смен."""
    prefix = "stats_month" if mode == "stats" else "shifts_month"
    buttons = [
        [
            InlineKeyboardButton(
                text=f"📅 {MONTH_NAMES_RU[month]} {year}",
                callback_data=f"{prefix}:{year}:{month}",
            )
        ]
        for year, month in year_months
    ]
    if mode == "stats":
        buttons.append(
            [InlineKeyboardButton(text="🌍 За всё время", callback_data="stats_all")]
        )
    else:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="📋 Все смены", callback_data="shifts_list:all:0:full:0"
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_period_choice_kb(
    year: int,
    month: int,
    mode: str = "stats",
    has_other_months: bool = False,
    active_period: str | None = None,
) -> InlineKeyboardMarkup:
    """Кнопки выбора периода внутри месяца: 1–15, 16–конец месяца, Весь месяц."""
    cb_prefix = "stats_period" if mode == "stats" else "shifts_list"
    suffix = "" if mode == "stats" else ":0"

    def _mark(label: str, key: str) -> str:
        return f"• {label} •" if active_period == key else label

    buttons = [
        [
            InlineKeyboardButton(
                text=_mark("📆 1–15 число", "first_half"),
                callback_data=f"{cb_prefix}:{year}:{month}:first_half{suffix}",
            ),
            InlineKeyboardButton(
                text=_mark("📆 16–конец месяца", "second_half"),
                callback_data=f"{cb_prefix}:{year}:{month}:second_half{suffix}",
            ),
        ],
        [
            InlineKeyboardButton(
                text=_mark("📊 Весь месяц", "full"),
                callback_data=f"{cb_prefix}:{year}:{month}:full{suffix}",
            )
        ],
    ]

    if mode == "stats":
        manage_period = active_period or "full"
        buttons.append(
            [
                InlineKeyboardButton(
                    text="✏️ Редактировать / удалить смены",
                    callback_data=f"shifts_list:{year}:{month}:{manage_period}:0",
                )
            ]
        )
        if has_other_months:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text="📅 Другой месяц", callback_data="stats_pick_month"
                    ),
                    InlineKeyboardButton(
                        text="🌍 Всё время", callback_data="stats_all"
                    ),
                ]
            )
    else:
        if has_other_months:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text="📅 Другой месяц", callback_data="shifts_pick_month"
                    )
                ]
            )

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_shifts_list_kb(
    shifts: list,
    year_key: str,
    month: int,
    period: str,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    """Клавиатура со списком конкретных смен для редактирования/удаления."""
    buttons: list[list[InlineKeyboardButton]] = []
    for s in shifts:
        date_str = s.created_at.strftime("%d.%m") if s.created_at else "—"
        dur_str = f"{float(s.duration):g}ч"
        time_part = (
            f"{s.start_time}–{s.end_time}"
            if s.start_time != "—" and s.end_time != "—"
            else dur_str
        )
        cafe_disp = normalize_cafe_name(s.cafe) or s.cafe
        label = f"{date_str} • {cafe_disp} • {time_part} ({dur_str})"
        buttons.append(
            [
                InlineKeyboardButton(
                    text=label[:60],
                    callback_data=f"shift_view:{s.id}:{year_key}:{month}:{period}:{page}",
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data=f"shifts_list:{year_key}:{month}:{period}:{page - 1}",
            )
        )
    if page < total_pages - 1:
        nav_row.append(
            InlineKeyboardButton(
                text="Вперёд ➡️",
                callback_data=f"shifts_list:{year_key}:{month}:{period}:{page + 1}",
            )
        )
    if nav_row:
        buttons.append(nav_row)

    if year_key != "all":
        buttons.append(
            [
                InlineKeyboardButton(
                    text="📆 Сменить период",
                    callback_data=f"shifts_month:{year_key}:{month}",
                ),
                InlineKeyboardButton(
                    text="📊 Статистика",
                    callback_data=f"stats_period:{year_key}:{month}:{period}",
                ),
            ]
        )
    else:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="📅 Выбрать месяц", callback_data="shifts_pick_month"
                )
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_shift_detail_kb(
    shift_id: int, back_ctx: str
) -> InlineKeyboardMarkup:
    """Кнопки управления конкретной сменой."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="☕ Точка",
                    callback_data=f"shift_edit_cafe:{shift_id}:{back_ctx}",
                ),
                InlineKeyboardButton(
                    text="📅 Дата",
                    callback_data=f"shift_edit_date:{shift_id}:{back_ctx}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⏰ Время",
                    callback_data=f"shift_edit_time:{shift_id}:{back_ctx}",
                ),
                InlineKeyboardButton(
                    text="💰 Ставка",
                    callback_data=f"shift_edit_rate:{shift_id}:{back_ctx}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Удалить смену",
                    callback_data=f"shift_del_ask:{shift_id}:{back_ctx}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К списку смен",
                    callback_data=f"shifts_list:{back_ctx}",
                )
            ],
        ]
    )


def get_shift_delete_confirm_kb(
    shift_id: int, back_ctx: str
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, удалить",
                    callback_data=f"shift_del_confirm:{shift_id}:{back_ctx}",
                ),
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data=f"shift_view:{shift_id}:{back_ctx}",
                ),
            ]
        ]
    )


def get_text_import_confirm_kb(
    has_new_shifts: bool, needs_rate: bool = False
) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = []
    if has_new_shifts:
        if needs_rate:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text="✅ Сохранить (280 ₽/ч)",
                        callback_data="text_import_save:280",
                    ),
                    InlineKeyboardButton(
                        text="✅ Сохранить (380 ₽/ч)",
                        callback_data="text_import_save:380",
                    ),
                ]
            )
        else:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text="✅ Сохранить новые смены",
                        callback_data="text_import_save:auto",
                    )
                ]
            )
    buttons.append(
        [InlineKeyboardButton(text="❌ Отмена", callback_data="text_import_cancel")]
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
