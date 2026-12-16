from aiogram.fsm.state import State, StatesGroup


class ScheduleUploadState(StatesGroup):
    waiting_for_file = State()
    waiting_for_date_range = State()
    choosing_employee = State()
    choosing_rate = State()


class ManualShiftFSM(StatesGroup):
    waiting_for_date = State()  # Шаг 1: дата (Сегодня / Вчера / ДД.ММ)
    waiting_for_cafe = State()  # Шаг 2: точка (Бауманка / Покровка / Павелецкая)
    waiting_for_hours = State()  # Шаг 3: время (08:00-16:00 или число часов)
    waiting_for_rate = State()  # Шаг 4: ставка (280 или 380)


class EditShiftFSM(StatesGroup):
    waiting_for_date = State()
    waiting_for_time = State()


class TextImportFSM(StatesGroup):
    waiting_for_text = State()
    confirming_import = State()
    choosing_fallback_rate = State()
