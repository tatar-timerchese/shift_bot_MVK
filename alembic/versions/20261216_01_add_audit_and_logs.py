"""add audit, activity/error logs, and shift metadata

Revision ID: 20261216_01
Revises: 773c0236d4a1
Create Date: 2026-12-16 19:30:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261216_01"
down_revision: Union[str, Sequence[str], None] = "773c0236d4a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Idempotent upgrade for production safety."""
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS username VARCHAR(100)")
    op.execute("ALTER TABLE shifts ADD COLUMN IF NOT EXISTS created_by BIGINT")
    op.execute("ALTER TABLE shifts ADD COLUMN IF NOT EXISTS updated_by BIGINT")
    op.execute(
        "ALTER TABLE shifts ADD COLUMN IF NOT EXISTS source VARCHAR(32) NOT NULL DEFAULT 'manual'"
    )
    op.execute("ALTER TABLE shifts ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP")
    op.execute("UPDATE shifts SET created_by = user_id WHERE created_by IS NULL")

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS shift_audit_logs (
            id SERIAL PRIMARY KEY,
            shift_id INTEGER,
            action VARCHAR(32) NOT NULL,
            actor_tg_id BIGINT NOT NULL,
            target_user_id BIGINT NOT NULL,
            cafe VARCHAR(100),
            shift_date VARCHAR(32),
            start_time VARCHAR(16),
            end_time VARCHAR(16),
            duration NUMERIC(4, 2),
            rate INTEGER,
            amount INTEGER,
            source VARCHAR(32) NOT NULL DEFAULT 'manual',
            details TEXT,
            created_at TIMESTAMP NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_shift_audit_logs_actor ON shift_audit_logs (actor_tg_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_shift_audit_logs_target ON shift_audit_logs (target_user_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_shift_audit_logs_created ON shift_audit_logs (created_at)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_activity_logs (
            id SERIAL PRIMARY KEY,
            tg_user_id BIGINT NOT NULL,
            username VARCHAR(100),
            full_name VARCHAR(200),
            event_type VARCHAR(32) NOT NULL,
            action_name VARCHAR(128) NOT NULL,
            details TEXT,
            created_at TIMESTAMP NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_bot_activity_logs_user ON bot_activity_logs (tg_user_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_bot_activity_logs_created ON bot_activity_logs (created_at)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_error_logs (
            id SERIAL PRIMARY KEY,
            tg_user_id BIGINT,
            username VARCHAR(100),
            full_name VARCHAR(200),
            service VARCHAR(32) NOT NULL,
            handler VARCHAR(150),
            error_type VARCHAR(150) NOT NULL,
            error_message TEXT NOT NULL,
            traceback TEXT,
            input_preview TEXT,
            created_at TIMESTAMP NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_bot_error_logs_user ON bot_error_logs (tg_user_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_bot_error_logs_created ON bot_error_logs (created_at)"
    )


def downgrade() -> None:
    """Safe downgrade."""
    op.execute("DROP TABLE IF EXISTS bot_error_logs")
    op.execute("DROP TABLE IF EXISTS bot_activity_logs")
    op.execute("DROP TABLE IF EXISTS shift_audit_logs")
    op.execute("ALTER TABLE shifts DROP COLUMN IF EXISTS updated_at")
    op.execute("ALTER TABLE shifts DROP COLUMN IF EXISTS source")
    op.execute("ALTER TABLE shifts DROP COLUMN IF EXISTS updated_by")
    op.execute("ALTER TABLE shifts DROP COLUMN IF EXISTS created_by")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS username")
