from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0010_scheduled_msgs"
down_revision = "0009_temp_mail_messages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scheduled_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("created_by_admin_id", sa.Integer(), nullable=True),
        sa.Column("target_ref", sa.String(length=256), nullable=False),
        sa.Column("message_text", sa.Text(), nullable=False),
        sa.Column("schedule_type", sa.String(length=16), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False, server_default="Asia/Shanghai"),
        sa.Column("interval_minutes", sa.Integer(), nullable=True),
        sa.Column("daily_time", sa.String(length=5), nullable=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="scheduled"),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_message_id", sa.BigInteger(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("run_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "schedule_type IN ('once', 'interval', 'daily')",
            name="ck_scheduled_messages_type",
        ),
        sa.CheckConstraint(
            "interval_minutes IS NULL OR interval_minutes BETWEEN 1 AND 525600",
            name="ck_scheduled_messages_interval",
        ),
        sa.ForeignKeyConstraint(
            ["account_id"], ["tg_accounts.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["created_by_admin_id"], ["admins.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_scheduled_messages_account_id", "scheduled_messages", ["account_id"]
    )
    op.create_index(
        "ix_scheduled_messages_created_by_admin_id",
        "scheduled_messages",
        ["created_by_admin_id"],
    )
    op.create_index(
        "ix_scheduled_messages_next_run_at", "scheduled_messages", ["next_run_at"]
    )
    op.create_index(
        "ix_scheduled_messages_is_enabled", "scheduled_messages", ["is_enabled"]
    )
    op.create_index(
        "ix_scheduled_messages_status", "scheduled_messages", ["status"]
    )
    op.create_index(
        "ix_scheduled_messages_due",
        "scheduled_messages",
        ["is_enabled", "status", "next_run_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_scheduled_messages_due", table_name="scheduled_messages")
    op.drop_index("ix_scheduled_messages_status", table_name="scheduled_messages")
    op.drop_index("ix_scheduled_messages_is_enabled", table_name="scheduled_messages")
    op.drop_index("ix_scheduled_messages_next_run_at", table_name="scheduled_messages")
    op.drop_index(
        "ix_scheduled_messages_created_by_admin_id", table_name="scheduled_messages"
    )
    op.drop_index("ix_scheduled_messages_account_id", table_name="scheduled_messages")
    op.drop_table("scheduled_messages")
