from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

AllowedRate = Literal[280, 380]


class ShiftOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    cafe: str
    start_time: str
    end_time: str
    duration: float
    rate: int
    created_at: datetime


class ShiftCreateItem(BaseModel):
    cafe: str = Field(..., max_length=100)
    start_time: str
    end_time: str
    duration: float = Field(..., gt=0, le=24)
    rate: AllowedRate
    shift_date: Optional[str] = None  # noqa: UP045


class BulkShiftCreate(BaseModel):
    shifts: list[ShiftCreateItem]


class ShiftUpdate(BaseModel):
    cafe: Optional[str] = Field(None, max_length=100)  # noqa: UP045
    start_time: Optional[str] = None  # noqa: UP045
    end_time: Optional[str] = None  # noqa: UP045
    duration: Optional[float] = Field(None, gt=0, le=24)  # noqa: UP045
    rate: Optional[AllowedRate] = None  # noqa: UP045


class MonthStatsOut(BaseModel):
    shifts_count: int
    total_hours: float
    total_salary: int


class UserProfileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: int
    first_name: str | None
    current_rate: int | None


class UserRateUpdate(BaseModel):
    current_rate: AllowedRate
