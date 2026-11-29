from aiogram.fsm.state import State, StatesGroup


class ScheduleUploadState(StatesGroup):
    waiting_for_file = State()
    waiting_for_date_range = State()
    choosing_employee = State()
    choosing_rate = State()


class ManualShiftFSM(StatesGroup):
    waiting_for_date = State()  # Шаг 1: дата (Сегодня / Вчера / ДД.ММ)
    waiting_for_cafe = State()  # Шаг 2: точка (Покровка / Стремянный / Даунка)
    waiting_for_hours = State()  # Шаг 3: время (08:00-16:00 или число часов)
    waiting_for_rate = State()  # Шаг 4: ставка (280 или 380)
