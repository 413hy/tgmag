from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import AllowedTarget, Base, ScheduledMessage, TgAccount, TgSession
from app.services.scheduled_messages import (
    ScheduledMessageRunner,
    ScheduleExecutionClaim,
    next_daily_run,
    next_recurring_run,
    parse_schedule_configuration,
    validate_message_text,
)
from app.tg import batch_ops


def test_schedule_configuration_supports_once_interval_and_daily() -> None:
    now = datetime(2026, 8, 15, 0, 0, tzinfo=UTC)

    once = parse_schedule_configuration(
        {"schedule_type": "once", "run_at": "2026-08-15T01:30:00+00:00"},
        now=now,
    )
    interval = parse_schedule_configuration(
        {"schedule_type": "interval", "interval_minutes": 30},
        now=now,
    )
    daily = parse_schedule_configuration(
        {"schedule_type": "daily", "daily_time": "09:15"},
        now=now,
    )

    assert once.next_run_at == datetime(2026, 8, 15, 1, 30, tzinfo=UTC)
    assert interval.next_run_at == now + timedelta(minutes=30)
    assert interval.interval_minutes == 30
    assert daily.next_run_at == datetime(2026, 8, 15, 1, 15, tzinfo=UTC)
    assert daily.daily_time == "09:15"


def test_daily_schedule_rolls_to_next_shanghai_day() -> None:
    now = datetime(2026, 8, 15, 2, 0, tzinfo=UTC)

    assert next_daily_run("09:15", now=now) == datetime(
        2026, 8, 16, 1, 15, tzinfo=UTC
    )


def test_interval_schedule_skips_missed_ticks_without_bursting() -> None:
    claim = ScheduleExecutionClaim(
        schedule_id=1,
        account_id=11,
        target_ref="@target",
        message_text="hello",
        schedule_type="interval",
        timezone="Asia/Shanghai",
        interval_minutes=10,
        daily_time=None,
        scheduled_for=datetime(2026, 8, 15, 0, 0, tzinfo=UTC),
        consume_scheduled_run=True,
        previous_enabled=True,
        previous_status="scheduled",
    )

    assert next_recurring_run(
        claim, now=datetime(2026, 8, 15, 0, 36, tzinfo=UTC)
    ) == datetime(2026, 8, 15, 0, 40, tzinfo=UTC)


@pytest.mark.parametrize(
    "payload",
    [
        {"schedule_type": "once", "run_at": "2026-08-14T23:00:00+00:00"},
        {"schedule_type": "interval", "interval_minutes": 0},
        {"schedule_type": "interval", "interval_minutes": 1.5},
        {"schedule_type": "interval", "interval_minutes": True},
        {"schedule_type": "daily", "daily_time": "25:00"},
        {"schedule_type": "unknown"},
    ],
)
def test_schedule_configuration_rejects_invalid_plans(payload: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        parse_schedule_configuration(
            payload,
            now=datetime(2026, 8, 15, 0, 0, tzinfo=UTC),
        )


def test_message_validation_is_bounded() -> None:
    assert validate_message_text("  hello  ") == "hello"
    with pytest.raises(ValueError, match="不能为空"):
        validate_message_text("  ")
    with pytest.raises(ValueError, match="4096"):
        validate_message_text("x" * 4097)


def test_runner_claims_and_executes_only_the_due_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    sync_session = Session(engine, expire_on_commit=False)
    sync_session.add_all(
        [
            TgAccount(
                id=11,
                phone_encrypted="encrypted-11",
                phone_masked="+44****0011",
                status="active",
                login_email_window_hours=0,
            ),
            TgAccount(
                id=22,
                phone_encrypted="encrypted-22",
                phone_masked="+44****0022",
                status="active",
                login_email_window_hours=0,
            ),
            TgSession(account_id=11, session_encrypted="session-11", is_active=True),
            TgSession(account_id=22, session_encrypted="session-22", is_active=True),
            AllowedTarget(target_type="user", target_ref="@due"),
            AllowedTarget(target_type="user", target_ref="@future"),
            ScheduledMessage(
                id=101,
                account_id=11,
                target_ref="@due",
                message_text="due message",
                schedule_type="once",
                timezone="Asia/Shanghai",
                next_run_at=now - timedelta(seconds=1),
                is_enabled=True,
                status="scheduled",
                run_count=0,
                failure_count=0,
            ),
            ScheduledMessage(
                id=202,
                account_id=22,
                target_ref="@future",
                message_text="future message",
                schedule_type="once",
                timezone="Asia/Shanghai",
                next_run_at=now + timedelta(hours=1),
                is_enabled=True,
                status="scheduled",
                run_count=0,
                failure_count=0,
            ),
        ]
    )
    sync_session.commit()

    class AsyncSessionAdapter:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def scalar(self, statement):
            return sync_session.scalar(statement)

        async def commit(self):
            sync_session.commit()

    send = AsyncMock(return_value={"message_id": 909})
    monkeypatch.setattr(batch_ops, "send_message", send)
    runner = ScheduledMessageRunner(
        lambda: AsyncSessionAdapter(),
        SimpleNamespace(),
        poll_seconds=1,
    )

    async def exercise() -> None:
        claim = await runner._claim_due()
        assert claim is not None and claim.schedule_id == 101
        await runner._execute(claim)
        assert await runner._claim_due() is None

    asyncio.run(exercise())

    due = sync_session.get(ScheduledMessage, 101)
    future = sync_session.get(ScheduledMessage, 202)
    assert due.status == "completed" and due.is_enabled is False
    assert due.run_count == 1 and due.last_message_id == 909
    assert future.status == "scheduled" and future.is_enabled is True
    assert future.run_count == 0 and future.last_message_id is None
    send.assert_awaited_once_with(SimpleNamespace(), 11, "@due", "due message")
    sync_session.close()


def test_three_failures_pause_only_the_failing_schedule() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    sync_session = Session(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    sync_session.add_all(
        [
            TgAccount(
                id=11,
                phone_encrypted="encrypted-11",
                phone_masked="+44****0011",
                status="active",
                login_email_window_hours=0,
            ),
            TgAccount(
                id=22,
                phone_encrypted="encrypted-22",
                phone_masked="+44****0022",
                status="active",
                login_email_window_hours=0,
            ),
            ScheduledMessage(
                id=101,
                account_id=11,
                target_ref="@failing",
                message_text="failing",
                schedule_type="interval",
                timezone="Asia/Shanghai",
                interval_minutes=10,
                next_run_at=now,
                is_enabled=True,
                status="running",
                run_count=0,
                failure_count=2,
            ),
            ScheduledMessage(
                id=202,
                account_id=22,
                target_ref="@healthy",
                message_text="healthy",
                schedule_type="daily",
                timezone="Asia/Shanghai",
                daily_time="09:00",
                next_run_at=now + timedelta(hours=1),
                is_enabled=True,
                status="scheduled",
                run_count=4,
                failure_count=0,
            ),
        ]
    )
    sync_session.commit()

    class AsyncSessionAdapter:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def scalar(self, statement):
            return sync_session.scalar(statement)

        async def commit(self):
            sync_session.commit()

    runner = ScheduledMessageRunner(lambda: AsyncSessionAdapter(), SimpleNamespace())
    claim = ScheduleExecutionClaim(
        schedule_id=101,
        account_id=11,
        target_ref="@failing",
        message_text="failing",
        schedule_type="interval",
        timezone="Asia/Shanghai",
        interval_minutes=10,
        daily_time=None,
        scheduled_for=now,
        consume_scheduled_run=True,
        previous_enabled=True,
        previous_status="scheduled",
    )

    asyncio.run(runner._finalize(claim, None, RuntimeError("network unavailable")))

    failing = sync_session.get(ScheduledMessage, 101)
    healthy = sync_session.get(ScheduledMessage, 202)
    assert failing.status == "failed" and failing.is_enabled is False
    assert failing.failure_count == 3
    assert "network unavailable" in (failing.last_error or "")
    assert healthy.status == "scheduled" and healthy.is_enabled is True
    assert healthy.run_count == 4 and healthy.failure_count == 0
    sync_session.close()


def test_restart_recovers_enabled_and_paused_running_tasks_separately() -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    sync_session = Session(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    sync_session.add(
        TgAccount(
            id=11,
            phone_encrypted="encrypted-11",
            phone_masked="+44****0011",
            status="active",
            login_email_window_hours=0,
        )
    )
    for schedule_id, enabled, schedule_type, due in (
        (101, True, "once", False),
        (102, False, "once", False),
        (103, True, "once", True),
        (104, True, "interval", True),
    ):
        sync_session.add(
            ScheduledMessage(
                id=schedule_id,
                account_id=11,
                target_ref="@target",
                message_text="message",
                schedule_type=schedule_type,
                timezone="Asia/Shanghai",
                interval_minutes=30 if schedule_type == "interval" else None,
                next_run_at=now + timedelta(hours=-1 if due else 1),
                last_run_at=now - timedelta(minutes=20),
                is_enabled=enabled,
                status="running",
                run_count=0,
                failure_count=0,
            )
        )
    sync_session.commit()

    class AsyncSessionAdapter:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def scalars(self, statement):
            return sync_session.scalars(statement)

        async def commit(self):
            sync_session.commit()

    runner = ScheduledMessageRunner(lambda: AsyncSessionAdapter(), SimpleNamespace())

    assert asyncio.run(runner.recover_interrupted()) == 4
    assert sync_session.get(ScheduledMessage, 101).status == "scheduled"
    assert sync_session.get(ScheduledMessage, 102).status == "paused"
    assert "自动恢复" in (sync_session.get(ScheduledMessage, 101).last_error or "")
    once_due = sync_session.get(ScheduledMessage, 103)
    assert once_due.status == "failed" and not once_due.is_enabled
    assert "结果未知" in once_due.last_error
    recurring_due = sync_session.get(ScheduledMessage, 104)
    assert recurring_due.status == "scheduled" and recurring_due.is_enabled
    assert recurring_due.next_run_at.replace(tzinfo=UTC) > now
    sync_session.close()
