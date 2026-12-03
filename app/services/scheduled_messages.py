from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import ScheduledMessage
from app.services.targets import require_allowed_target
from app.tg import batch_ops
from app.tg.client_pool import ClientPool

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Asia/Shanghai"
MAX_MESSAGE_LENGTH = 4096
MAX_CONSECUTIVE_FAILURES = 3
FAILURE_RETRY_DELAY = timedelta(minutes=5)


@dataclass(frozen=True)
class ScheduleConfiguration:
    schedule_type: str
    timezone: str
    next_run_at: datetime
    interval_minutes: int | None = None
    daily_time: str | None = None


@dataclass(frozen=True)
class ScheduleExecutionClaim:
    schedule_id: int
    account_id: int
    target_ref: str
    message_text: str
    schedule_type: str
    timezone: str
    interval_minutes: int | None
    daily_time: str | None
    scheduled_for: datetime
    consume_scheduled_run: bool
    previous_enabled: bool
    previous_status: str


def aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def parse_aware_datetime(raw: object, field_label: str) -> datetime:
    value = str(raw or "").strip()
    if not value:
        raise ValueError(f"{field_label}不能为空")
    if value.endswith("Z"):
        value = f"{value[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_label}格式无效") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field_label}必须包含时区")
    return parsed.astimezone(UTC)


def parse_daily_time(raw: object) -> str:
    value = str(raw or "").strip()
    try:
        parsed = time.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("每日发送时间必须是 HH:MM") from exc
    if parsed.second or parsed.microsecond:
        raise ValueError("每日发送时间只支持精确到分钟")
    return parsed.strftime("%H:%M")


def next_daily_run(
    daily_time: str,
    timezone_name: str = DEFAULT_TIMEZONE,
    *,
    now: datetime | None = None,
) -> datetime:
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("不支持的时区") from exc
    current = aware_utc(now or datetime.now(UTC)).astimezone(timezone)
    parsed_time = time.fromisoformat(parse_daily_time(daily_time))
    candidate = datetime.combine(current.date(), parsed_time, tzinfo=timezone)
    if candidate <= current:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


def parse_schedule_configuration(
    payload: dict[str, Any],
    *,
    now: datetime | None = None,
) -> ScheduleConfiguration:
    current = aware_utc(now or datetime.now(UTC))
    schedule_type = str(payload.get("schedule_type") or "").strip().lower()
    timezone_name = str(payload.get("timezone") or DEFAULT_TIMEZONE).strip()
    if timezone_name != DEFAULT_TIMEZONE:
        raise ValueError("当前仅支持 Asia/Shanghai 时区")

    if schedule_type == "once":
        next_run_at = parse_aware_datetime(payload.get("run_at"), "发送时间")
        if next_run_at <= current:
            raise ValueError("一次性发送时间必须晚于当前时间")
        return ScheduleConfiguration("once", timezone_name, next_run_at)

    if schedule_type == "interval":
        raw_interval = payload.get("interval_minutes")
        if isinstance(raw_interval, bool) or not isinstance(raw_interval, (int, str)):
            raise ValueError("间隔分钟数必须是整数")
        try:
            interval_minutes = int(raw_interval)
        except (TypeError, ValueError) as exc:
            raise ValueError("间隔分钟数必须是整数") from exc
        if not 1 <= interval_minutes <= 525600:
            raise ValueError("间隔分钟数必须在 1 到 525600 之间")
        raw_start = payload.get("start_at")
        next_run_at = (
            parse_aware_datetime(raw_start, "首次发送时间")
            if raw_start
            else current + timedelta(minutes=interval_minutes)
        )
        if next_run_at <= current:
            raise ValueError("首次发送时间必须晚于当前时间")
        return ScheduleConfiguration(
            "interval",
            timezone_name,
            next_run_at,
            interval_minutes=interval_minutes,
        )

    if schedule_type == "daily":
        daily_time = parse_daily_time(payload.get("daily_time"))
        return ScheduleConfiguration(
            "daily",
            timezone_name,
            next_daily_run(daily_time, timezone_name, now=current),
            daily_time=daily_time,
        )

    raise ValueError("定时类型必须是 once、interval 或 daily")


def next_recurring_run(
    claim: ScheduleExecutionClaim,
    *,
    now: datetime | None = None,
) -> datetime:
    current = aware_utc(now or datetime.now(UTC))
    if claim.schedule_type == "interval" and claim.interval_minutes:
        interval = timedelta(minutes=claim.interval_minutes)
        scheduled_for = aware_utc(claim.scheduled_for)
        if scheduled_for > current:
            return scheduled_for
        skipped = int((current - scheduled_for) // interval) + 1
        return scheduled_for + interval * skipped
    if claim.schedule_type == "daily" and claim.daily_time:
        return next_daily_run(claim.daily_time, claim.timezone, now=current)
    return aware_utc(claim.scheduled_for)


def validate_message_text(raw: object) -> str:
    value = str(raw or "").strip()
    if not value:
        raise ValueError("消息内容不能为空")
    if len(value) > MAX_MESSAGE_LENGTH:
        raise ValueError(f"消息内容不能超过 {MAX_MESSAGE_LENGTH} 个字符")
    return value


class ScheduledMessageRunner:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        client_pool: ClientPool,
        *,
        poll_seconds: float = 10,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.client_pool = client_pool
        self.poll_seconds = max(1.0, poll_seconds)
        self._task: asyncio.Task[None] | None = None
        self._wake_event = asyncio.Event()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        await self.recover_interrupted()
        self._task = asyncio.create_task(self._run_loop(), name="scheduled-message-runner")

    async def recover_interrupted(self) -> int:
        now = datetime.now(UTC)
        async with self.sessionmaker() as session:
            rows = (await session.scalars(
                select(ScheduledMessage)
                .where(ScheduledMessage.status == "running")
                .with_for_update()
            )).all()
            for row in rows:
                claimed_at = aware_utc(row.last_run_at) if row.last_run_at else now
                if not row.is_enabled:
                    row.status = "paused"
                    row.last_error = "服务重启时试跑结果未知，请核对发送记录"
                elif aware_utc(row.next_run_at) > claimed_at:
                    row.status = "scheduled"
                    row.last_error = "服务重启时试跑结果未知，后续计划已自动恢复"
                elif row.schedule_type == "once":
                    row.status = "failed"
                    row.is_enabled = False
                    row.last_error = "服务重启时发送结果未知，请核对发送记录后手动处理"
                else:
                    claim = self._claim_from_row(row, claimed_at, consume_scheduled_run=True)
                    row.next_run_at = next_recurring_run(claim, now=now)
                    row.status = "scheduled"
                    row.last_error = "服务重启时上次发送结果未知，已恢复后续计划"
            await session.commit()
        return len(rows)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    def wake(self) -> None:
        self._wake_event.set()

    async def _run_loop(self) -> None:
        while True:
            self._wake_event.clear()
            try:
                claim = await self._claim_due()
                if claim is not None:
                    await self._execute(claim)
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduled message runner iteration failed")
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass

    async def _claim_due(self) -> ScheduleExecutionClaim | None:
        now = datetime.now(UTC)
        async with self.sessionmaker() as session:
            row = await session.scalar(
                select(ScheduledMessage)
                .where(
                    ScheduledMessage.is_enabled.is_(True),
                    ScheduledMessage.status.in_({"scheduled", "failed"}),
                    ScheduledMessage.next_run_at <= now,
                )
                .order_by(ScheduledMessage.next_run_at, ScheduledMessage.id)
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if row is None:
                return None
            claim = self._claim_from_row(row, now, consume_scheduled_run=True)
            await session.commit()
            return claim

    async def run_now(self, schedule_id: int) -> dict[str, int]:
        now = datetime.now(UTC)
        async with self.sessionmaker() as session:
            row = await session.scalar(
                select(ScheduledMessage)
                .where(ScheduledMessage.id == schedule_id)
                .with_for_update()
            )
            if row is None:
                raise ValueError("定时任务不存在")
            if row.status == "running":
                raise ValueError("该任务正在执行，请稍后再试")
            consume_due = bool(row.is_enabled and aware_utc(row.next_run_at) <= now)
            claim = self._claim_from_row(row, now, consume_scheduled_run=consume_due)
            await session.commit()
        result = await self._execute(claim, raise_error=True)
        return result or {"message_id": 0}

    @staticmethod
    def _claim_from_row(
        row: ScheduledMessage,
        now: datetime,
        *,
        consume_scheduled_run: bool,
    ) -> ScheduleExecutionClaim:
        claim = ScheduleExecutionClaim(
            schedule_id=row.id,
            account_id=row.account_id,
            target_ref=row.target_ref,
            message_text=row.message_text,
            schedule_type=row.schedule_type,
            timezone=row.timezone,
            interval_minutes=row.interval_minutes,
            daily_time=row.daily_time,
            scheduled_for=aware_utc(row.next_run_at),
            consume_scheduled_run=consume_scheduled_run,
            previous_enabled=row.is_enabled,
            previous_status=row.status,
        )
        row.status = "running"
        row.last_run_at = now
        return claim

    async def _execute(
        self,
        claim: ScheduleExecutionClaim,
        *,
        raise_error: bool = False,
    ) -> dict[str, int] | None:
        result: dict[str, int] | None = None
        error: Exception | None = None
        try:
            async with self.sessionmaker() as session:
                await require_allowed_target(session, claim.target_ref)
            result = await batch_ops.send_message(
                self.client_pool,
                claim.account_id,
                claim.target_ref,
                claim.message_text,
            )
        except Exception as exc:  # noqa: BLE001 - persist task failure without stopping runner
            error = exc
            logger.warning(
                "Scheduled message %s failed for account %s: %s",
                claim.schedule_id,
                claim.account_id,
                exc,
            )
        await self._finalize(claim, result, error)
        if error is not None and raise_error:
            raise ValueError(str(error)) from error
        return result

    async def _finalize(
        self,
        claim: ScheduleExecutionClaim,
        result: dict[str, int] | None,
        error: Exception | None,
    ) -> None:
        now = datetime.now(UTC)
        async with self.sessionmaker() as session:
            row = await session.scalar(
                select(ScheduledMessage)
                .where(ScheduledMessage.id == claim.schedule_id)
                .with_for_update()
            )
            if row is None:
                return
            if error is None:
                row.run_count += 1
                row.failure_count = 0
                row.last_error = None
                row.last_message_id = int((result or {}).get("message_id") or 0) or None
                if claim.consume_scheduled_run:
                    if claim.schedule_type == "once":
                        row.is_enabled = False
                        row.status = "completed"
                    else:
                        row.is_enabled = True
                        row.status = "scheduled"
                        row.next_run_at = next_recurring_run(claim, now=now)
                else:
                    row.is_enabled = claim.previous_enabled
                    row.status = claim.previous_status
            else:
                row.failure_count += 1
                row.last_error = f"{type(error).__name__}: {str(error)[:1800]}"
                if claim.consume_scheduled_run:
                    if row.failure_count >= MAX_CONSECUTIVE_FAILURES:
                        row.is_enabled = False
                        row.status = "failed"
                    else:
                        row.is_enabled = True
                        row.status = "scheduled"
                        row.next_run_at = now + FAILURE_RETRY_DELAY
                else:
                    row.is_enabled = claim.previous_enabled
                    row.status = claim.previous_status
            await session.commit()
