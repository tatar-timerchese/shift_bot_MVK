from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from constants import CAFES, AllowedRate, normalize_cafe_name


class ShiftOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    cafe: str
    start_time: str
    end_time: str
    duration: float
    rate: int
    created_at: datetime
    created_by: Optional[int] = None  # noqa: UP045
    updated_by: Optional[int] = None  # noqa: UP045
    source: str = "manual"
    updated_at: Optional[datetime] = None  # noqa: UP045


class ShiftCreateItem(BaseModel):
    cafe: str = Field(..., max_length=100)
    start_time: str
    end_time: str
    duration: float = Field(..., gt=0, le=24)
    rate: AllowedRate
    shift_date: Optional[str] = None  # noqa: UP045
    source: str = Field(default="manual", max_length=32)

    @field_validator("cafe")
    @classmethod
    def validate_cafe(cls, value: str) -> str:
        raw = value.strip()
        if raw == "Не указана":
            return raw
        normalized = normalize_cafe_name(raw)
        if normalized in CAFES:
            return normalized
        raise ValueError(f"Неизвестная кофейня: {value}. Допустимые: {', '.join(CAFES)}")


class BulkShiftCreate(BaseModel):
    shifts: list[ShiftCreateItem]


class ShiftUpdate(BaseModel):
    cafe: Optional[str] = Field(None, max_length=100)  # noqa: UP045
    start_time: Optional[str] = None  # noqa: UP045
    end_time: Optional[str] = None  # noqa: UP045
    duration: Optional[float] = Field(None, gt=0, le=24)  # noqa: UP045
    rate: Optional[AllowedRate] = None  # noqa: UP045
    shift_date: Optional[str] = None  # noqa: UP045

    @field_validator("cafe")
    @classmethod
    def validate_cafe(cls, value: Optional[str]) -> Optional[str]:  # noqa: UP045
        if value is None:
            return None
        normalized = normalize_cafe_name(value)
        if normalized in CAFES:
            return normalized
        raise ValueError(f"Неизвестная кофейня: {value}. Допустимые: {', '.join(CAFES)}")


class CafeStatsOut(BaseModel):
    shifts_count: int
    hours: float
    salary: int


class MonthStatsOut(BaseModel):
    shifts_count: int
    total_hours: float
    total_salary: int
    period: str = "full"
    date_from: Optional[str] = None  # noqa: UP045
    date_to: Optional[str] = None  # noqa: UP045
    by_cafe: dict[str, CafeStatsOut] = Field(default_factory=dict)


class UserProfileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: int
    first_name: str | None
    username: str | None = None
    current_rate: int | None


class UserRateUpdate(BaseModel):
    current_rate: AllowedRate
