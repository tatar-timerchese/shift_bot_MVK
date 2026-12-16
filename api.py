import logging
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import delete, extract, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from constants import (
    CAFES,
    PeriodType,
    compute_period_stats,
    get_period_date_bounds,
    is_admin,
    parse_date_string,
    parse_shift_time_input,
)
from migrations import ensure_schema_migrations
from models import Shift, User
from monitoring import log_shift_audit, report_error
from schemas import (
    BulkShiftCreate,
    CafeStatsOut,
    MonthStatsOut,
    ShiftOut,
    ShiftUpdate,
    UserProfileOut,
    UserRateUpdate,
)
from security import get_current_tg_user_id
from session import engine, get_db

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await ensure_schema_migrations(engine)
    yield


app = FastAPI(
    title="Barista Shift Tracker API",
    description="API для учёта смен и зарплаты бариста",
    version="2.0.0",
    lifespan=lifespan,
)


@app.exception_handler(Exception)
async def global_api_exception_handler(request: Request, exc: Exception):
    logger.exception("Необработанная ошибка API на %s %s", request.method, request.url.path)
    tg_user_id: int | None = None
    raw_uid = request.headers.get("X-User-Id")
    if raw_uid and raw_uid.isdigit():
        tg_user_id = int(raw_uid)

    await report_error(
        service="api",
        error=exc,
        handler=f"{request.method} {request.url.path}",
        tg_user_id=tg_user_id,
        input_preview=str(request.url),
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Внутренняя ошибка сервера"},
    )


@app.get("/health")
async def health_check():
    return {"status": "ok", "cafes": list(CAFES)}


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
        return UserProfileOut(user_id=user_id, first_name=None, username=None, current_rate=None)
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
    """Массово сохраняет смены (из графика, текста или вручную)."""
    await db.execute(pg_insert(User).values(user_id=user_id).on_conflict_do_nothing())

    created_shifts: list[Shift] = []
    for item in payload.shifts:
        shift_kwargs: dict = {
            "user_id": user_id,
            "cafe": item.cafe,
            "start_time": item.start_time,
            "end_time": item.end_time,
            "duration": Decimal(str(item.duration)),
            "rate": item.rate,
            "created_by": user_id,
            "source": item.source or "api",
        }
        if item.shift_date:
            parsed_dt = parse_date_string(item.shift_date)
            if parsed_dt:
                shift_kwargs["created_at"] = parsed_dt

        new_shift = Shift(**shift_kwargs)
        db.add(new_shift)
        created_shifts.append(new_shift)

    await db.flush()
    for shift in created_shifts:
        log_shift_audit(
            db,
            action="create",
            actor_tg_id=user_id,
            target_user_id=shift.user_id,
            shift_id=shift.id,
            cafe=shift.cafe,
            shift_date=shift.created_at.strftime("%Y-%m-%d") if shift.created_at else None,
            start_time=shift.start_time,
            end_time=shift.end_time,
            duration=shift.duration,
            rate=shift.rate,
            source=shift.source,
        )

    await db.commit()
    for shift in created_shifts:
        await db.refresh(shift)

    return created_shifts


def _apply_period_filters(stmt, year: int | None, month: int | None, period: PeriodType):
    if year and month:
        start_d, end_d = get_period_date_bounds(year, month, period)
        start_dt = datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0)
        end_dt = datetime(end_d.year, end_d.month, end_d.day, 23, 59, 59, 999999)
        return stmt.where(Shift.created_at >= start_dt, Shift.created_at <= end_dt)
    if year:
        stmt = stmt.where(extract("year", Shift.created_at) == year)
    if month:
        stmt = stmt.where(extract("month", Shift.created_at) == month)
    return stmt


@app.get("/api/shifts", response_model=list[ShiftOut])
@app.get("/shifts", response_model=list[ShiftOut])
async def read_user_shifts(
    year: Optional[int] = Query(None, ge=2020, le=2100),  # noqa: UP045
    month: Optional[int] = Query(None, ge=1, le=12),  # noqa: UP045
    period: PeriodType = Query("full"),
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    stmt = select(Shift).where(Shift.user_id == user_id)
    stmt = _apply_period_filters(stmt, year, month, period)
    stmt = stmt.order_by(Shift.created_at.desc(), Shift.id.desc())
    result = await db.execute(stmt)
    return result.scalars().all()


@app.get("/api/stats", response_model=MonthStatsOut)
@app.get("/stats", response_model=MonthStatsOut)
async def read_month_stats(
    year: Optional[int] = Query(None, ge=2020, le=2100),  # noqa: UP045
    month: Optional[int] = Query(None, ge=1, le=12),  # noqa: UP045
    period: PeriodType = Query("full"),
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    now = datetime.now()
    target_year = year or now.year
    target_month = month or now.month

    start_d, end_d = get_period_date_bounds(target_year, target_month, period)
    start_dt = datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0)
    end_dt = datetime(end_d.year, end_d.month, end_d.day, 23, 59, 59, 999999)

    stmt = (
        select(Shift)
        .where(
            Shift.user_id == user_id,
            Shift.created_at >= start_dt,
            Shift.created_at <= end_dt,
        )
        .order_by(Shift.created_at.desc())
    )
    result = await db.execute(stmt)
    shifts = result.scalars().all()
    stats = compute_period_stats(shifts)

    return MonthStatsOut(
        shifts_count=stats["shifts_count"],
        total_hours=stats["total_hours"],
        total_salary=stats["total_salary"],
        period=period,
        date_from=start_d.isoformat(),
        date_to=end_d.isoformat(),
        by_cafe={
            cafe: CafeStatsOut(**vals) for cafe, vals in stats["by_cafe"].items()
        },
    )


@app.patch("/api/shifts/{shift_id}", response_model=ShiftOut)
@app.patch("/shifts/{shift_id}", response_model=ShiftOut)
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

    if shift.user_id != user_id and not is_admin(user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Нет прав на редактирование этой смены",
        )

    update_dict = shift_data.model_dump(exclude_unset=True)
    changes: list[str] = []

    if "shift_date" in update_dict:
        raw_date = update_dict.pop("shift_date")
        if raw_date is not None:
            parsed_dt = parse_date_string(raw_date)
            if not parsed_dt:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Неверный формат даты (ожидается YYYY-MM-DD или ДД.ММ.ГГГГ)",
                )
            old_date = shift.created_at.strftime("%Y-%m-%d") if shift.created_at else "—"
            shift.created_at = parsed_dt
            changes.append(f"date: {old_date}->{parsed_dt.strftime('%Y-%m-%d')}")

    time_updated = "start_time" in update_dict or "end_time" in update_dict
    duration_explicit = "duration" in update_dict and update_dict["duration"] is not None

    for field, value in update_dict.items():
        if value is None:
            continue
        old_val = getattr(shift, field)
        new_val = Decimal(str(value)) if field == "duration" else value
        setattr(shift, field, new_val)
        if str(old_val) != str(new_val):
            changes.append(f"{field}: {old_val}->{new_val}")

    # Автопересчёт часов при изменении времени начала/окончания
    if time_updated and not duration_explicit:
        if shift.start_time != "—" and shift.end_time != "—":
            parsed_time = parse_shift_time_input(f"{shift.start_time}-{shift.end_time}")
            if not parsed_time:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Некорректный интервал времени смены",
                )
            start_norm, end_norm, duration_calc = parsed_time
            shift.start_time = start_norm
            shift.end_time = end_norm
            shift.duration = Decimal(str(duration_calc))
            changes.append(f"duration: auto->{duration_calc}")

    shift.updated_by = user_id
    shift.updated_at = datetime.now()

    log_shift_audit(
        db,
        action="edit",
        actor_tg_id=user_id,
        target_user_id=shift.user_id,
        shift_id=shift.id,
        cafe=shift.cafe,
        shift_date=shift.created_at.strftime("%Y-%m-%d") if shift.created_at else None,
        start_time=shift.start_time,
        end_time=shift.end_time,
        duration=shift.duration,
        rate=shift.rate,
        source="edit",
        details=", ".join(changes) if changes else "no-op",
    )

    await db.commit()
    await db.refresh(shift)
    return shift


@app.delete("/api/shifts/{shift_id}", status_code=status.HTTP_204_NO_CONTENT)
@app.delete("/shifts/{shift_id}", status_code=status.HTTP_204_NO_CONTENT)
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

    if shift.user_id != user_id and not is_admin(user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Нет прав на удаление этой смены",
        )

    log_shift_audit(
        db,
        action="delete",
        actor_tg_id=user_id,
        target_user_id=shift.user_id,
        shift_id=shift.id,
        cafe=shift.cafe,
        shift_date=shift.created_at.strftime("%Y-%m-%d") if shift.created_at else None,
        start_time=shift.start_time,
        end_time=shift.end_time,
        duration=shift.duration,
        rate=shift.rate,
        source="edit",
        details="Удалена через API",
    )

    await db.delete(shift)
    await db.commit()
    return None  # noqa: PLR1711, RET501


@app.delete("/shifts/clear/{telegram_id}")
async def clear_user_shifts(
    telegram_id: int,
    user_id: int = Depends(get_current_tg_user_id),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    if telegram_id != user_id and not is_admin(user_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Нет прав на очистку смен этого пользователя",
        )
    result = await db.execute(delete(Shift).where(Shift.user_id == telegram_id))
    deleted_count = result.rowcount or 0
    log_shift_audit(
        db,
        action="reset",
        actor_tg_id=user_id,
        target_user_id=telegram_id,
        source="edit",
        details=f"Полная очистка смен через API (удалено: {deleted_count})",
    )
    await db.commit()
    return {"deleted": deleted_count}
