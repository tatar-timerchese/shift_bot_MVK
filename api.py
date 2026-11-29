from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy import delete, extract, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import Base, Shift, User
from schemas import (
    BulkShiftCreate,
    MonthStatsOut,
    ShiftOut,
    ShiftUpdate,
    UserProfileOut,
    UserRateUpdate,
)
from security import get_current_tg_user_id
from session import engine, get_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield


app = FastAPI(
    title="Barista Shift Tracker API",
    description="API для учёта смен и зарплаты бариста",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/")
async def serve_dashboard():
    return FileResponse("static/index.html")


@app.get("/api/me", response_model=UserProfileOut)
async def read_user_profile(
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    result = await db.execute(select(User).where(User.user_id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        return UserProfileOut(user_id=user_id, first_name=None, current_rate=None)
    return user


@app.patch("/api/me/rate", response_model=UserProfileOut)
async def update_user_rate(
    payload: UserRateUpdate,
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    stmt = (
        pg_insert(User)
        .values(user_id=user_id, current_rate=payload.current_rate)
        .on_conflict_do_update(
            index_elements=[User.user_id],
            set_={"current_rate": payload.current_rate},
        )
        .returning(User)
    )
    result = await db.execute(stmt)
    await db.commit()
    return result.scalar_one()


@app.post(
    "/api/shifts/bulk",
    response_model=list[ShiftOut],
    status_code=status.HTTP_201_CREATED,
)
async def create_shifts_bulk(
    payload: BulkShiftCreate,
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """Массово сохраняет смены (из графика или вручную)."""
    await db.execute(pg_insert(User).values(user_id=user_id).on_conflict_do_nothing())

    created_shifts: list[Shift] = []
    for item in payload.shifts:
        shift_kwargs = {
            "user_id": user_id,
            "cafe": item.cafe,
            "start_time": item.start_time,
            "end_time": item.end_time,
            "duration": item.duration,
            "rate": item.rate,
        }
        if item.shift_date:
            try:
                dt = datetime.strptime(item.shift_date, "%Y-%m-%d").replace(hour=12)
                shift_kwargs["created_at"] = dt
            except ValueError:
                pass

        new_shift = Shift(**shift_kwargs)
        db.add(new_shift)
        created_shifts.append(new_shift)

    await db.commit()
    for shift in created_shifts:
        await db.refresh(shift)

    return created_shifts


@app.get("/api/shifts", response_model=list[ShiftOut])
async def read_user_shifts(
    year: Optional[int] = Query(None, ge=2020, le=2100),  # noqa: UP045
    month: Optional[int] = Query(None, ge=1, le=12),  # noqa: UP045
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    stmt = select(Shift).where(Shift.user_id == user_id)

    if year:
        stmt = stmt.where(extract("year", Shift.created_at) == year)
    if month:
        stmt = stmt.where(extract("month", Shift.created_at) == month)

    stmt = stmt.order_by(Shift.created_at.desc())
    result = await db.execute(stmt)
    return result.scalars().all()


@app.get("/api/stats", response_model=MonthStatsOut)
async def read_month_stats(
    year: Optional[int] = Query(None, ge=2020, le=2100),  # noqa: UP045
    month: Optional[int] = Query(None, ge=1, le=12),  # noqa: UP045
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    stmt = select(
        func.count(Shift.id).label("shifts_count"),
        func.coalesce(func.sum(Shift.duration), 0).label("total_hours"),
        func.coalesce(func.sum(func.round(Shift.duration * Shift.rate)), 0).label(
            "total_salary"
        ),
    ).where(Shift.user_id == user_id)

    if year and month:
        stmt = stmt.where(
            extract("year", Shift.created_at) == year,
            extract("month", Shift.created_at) == month,
        )
    else:
        stmt = stmt.where(
            func.date_trunc("month", Shift.created_at)
            == func.date_trunc("month", func.current_date())
        )

    result = await db.execute(stmt)
    row = result.one()

    return MonthStatsOut(
        shifts_count=row.shifts_count,
        total_hours=float(row.total_hours),
        total_salary=int(row.total_salary),
    )


@app.patch("/api/shifts/{shift_id}", response_model=ShiftOut)
async def update_shift(
    shift_id: int,
    shift_data: ShiftUpdate,
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    result = await db.execute(select(Shift).where(Shift.id == shift_id))
    shift = result.scalar_one_or_none()

    if not shift:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Смена не найдена",
        )

    if shift.user_id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Нет прав на редактирование этой смены",
        )

    update_dict = shift_data.model_dump(exclude_unset=True)
    for field, value in update_dict.items():
        setattr(shift, field, value)

    await db.commit()
    await db.refresh(shift)
    return shift


@app.delete("/api/shifts/{shift_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_shift(
    shift_id: int,
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    result = await db.execute(select(Shift).where(Shift.id == shift_id))
    shift = result.scalar_one_or_none()

    if not shift:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Смена не найдена",
        )

    if shift.user_id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Нет прав на удаление этой смены",
        )

    await db.delete(shift)
    await db.commit()
    return None  # noqa: PLR1711, RET501


@app.delete("/shifts/clear/{telegram_id}")
async def clear_user_shifts(telegram_id: int, db: AsyncSession = Depends(get_db)):  # noqa: B008
    result = await db.execute(delete(Shift).where(Shift.user_id == telegram_id))
    await db.commit()
    return {"deleted": result.rowcount}
