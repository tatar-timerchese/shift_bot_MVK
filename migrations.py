import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from models import Base

logger = logging.getLogger(__name__)

POSTGRES_ALTER_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS username VARCHAR(100)",
    "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS created_by BIGINT",
    "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS updated_by BIGINT",
    "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS source VARCHAR(32) NOT NULL DEFAULT 'manual'",
    "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP",
    "UPDATE shifts SET created_by = user_id WHERE created_by IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_shift_audit_logs_actor ON shift_audit_logs (actor_tg_id)",
    "CREATE INDEX IF NOT EXISTS ix_shift_audit_logs_target ON shift_audit_logs (target_user_id)",
    "CREATE INDEX IF NOT EXISTS ix_shift_audit_logs_created ON shift_audit_logs (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_bot_activity_logs_user ON bot_activity_logs (tg_user_id)",
    "CREATE INDEX IF NOT EXISTS ix_bot_activity_logs_created ON bot_activity_logs (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_bot_error_logs_user ON bot_error_logs (tg_user_id)",
    "CREATE INDEX IF NOT EXISTS ix_bot_error_logs_created ON bot_error_logs (created_at)",
)


async def ensure_schema_migrations(engine: AsyncEngine) -> None:
    """Безопасная идемпотентная миграция схемы БД без потери данных."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        dialect_name = conn.dialect.name
        if dialect_name == "postgresql":
            for stmt in POSTGRES_ALTER_STATEMENTS:
                await conn.execute(text(stmt))
    logger.info("Схема БД проверена и актуализирована.")
