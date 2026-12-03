from __future__ import annotations

import asyncio
import base64
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import Admin, Base, ScheduledMessage, TgAccount, TgSession
from app.services.crypto import encrypt_text
from app.services.login_email_protection import parse_login_email_window_hours
from app.services.pagination import require_account_capacity
from app.webapp import server
from app.webapp.server import (
    account_matches_query,
    account_pagination,
    account_payload,
    create_webapp,
    qr_login_payload,
    reusable_phone_login,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0, 0), (24, 24), ("8", 8), (720, 720)],
)
def test_parse_login_email_window_hours(raw: object, expected: int) -> None:
    assert parse_login_email_window_hours(raw) == expected


@pytest.mark.parametrize("raw", [None, True, -1, 721, 1.5, "abc"])
def test_parse_login_email_window_hours_rejects_invalid_values(raw: object) -> None:
    with pytest.raises(ValueError, match="0–720"):
        parse_login_email_window_hours(raw)


def test_qr_login_payload_contains_local_png_and_expiry() -> None:
    expires = datetime.now(UTC) + timedelta(seconds=30)
    payload = qr_login_payload(
        SimpleNamespace(url="tg://login?token=test-token", expires=expires)
    )

    prefix = "data:image/png;base64,"
    assert payload["qr_image"].startswith(prefix)
    assert base64.b64decode(payload["qr_image"][len(prefix) :]).startswith(
        b"\x89PNG\r\n\x1a\n"
    )
    assert payload["expires_at"] == expires.isoformat()


def test_recent_phone_login_is_reused_without_requesting_another_code() -> None:
    app = {
        "pending_logins": {
            "7:recent": {
                "method": "phone",
                "phone": "+447700900123",
                "created_at": time.time() - 10,
                "delivery": {"timeout": 60, "label": "Telegram App 内验证码"},
            },
            "7:expired": {
                "method": "phone",
                "phone": "+441234567890",
                "created_at": time.time() - 120,
                "delivery": {"timeout": 60},
            },
        }
    }

    reusable = reusable_phone_login(app, 7, "+447700900123")
    assert reusable is not None and reusable[0] == "recent"
    assert reusable_phone_login(app, 7, "+441234567890") is None
    assert reusable_phone_login(app, 8, "+447700900123") is None


@pytest.mark.parametrize(
    ("total", "requested", "expected"),
    [
        (0, 1, (1, 0, 0)),
        (10, 1, (1, 1, 0)),
        (11, 2, (2, 2, 10)),
        (25, 99, (3, 3, 20)),
    ],
)
def test_account_pagination_uses_ten_accounts_per_page(
    total: int,
    requested: int,
    expected: tuple[int, int, int],
) -> None:
    assert account_pagination(total, requested) == expected


def test_system_account_limit_is_fifty() -> None:
    require_account_capacity(49)
    with pytest.raises(ValueError, match="50 个"):
        require_account_capacity(50)


def test_account_payload_returns_decrypted_complete_phone() -> None:
    account = TgAccount(
        id=7,
        phone_encrypted=encrypt_text("+447700900123"),
        phone_masked="+447****123",
        status="normal",
        login_email_window_hours=0,
    )

    payload = account_payload(account)

    assert payload["phone"] == "+447700900123"
    assert "*" not in payload["phone"]
    assert account_matches_query(account, "+44 7700 900123")


def test_mini_app_registers_account_delete_route() -> None:
    app = asyncio.run(create_webapp(None, None))
    delete_routes = [
        route
        for route in app.router.routes()
        if route.method == "DELETE" and route.handler.__name__ == "api_account_delete"
    ]

    assert len(delete_routes) == 1


def test_mini_app_registers_scheduled_message_crud_routes() -> None:
    app = asyncio.run(create_webapp(None, None, None))
    handlers = {(route.method, route.handler.__name__) for route in app.router.routes()}

    assert {
        ("GET", "api_scheduled_messages"),
        ("POST", "api_scheduled_message_create"),
        ("PUT", "api_scheduled_message_update"),
        ("POST", "api_scheduled_message_action"),
        ("DELETE", "api_scheduled_message_delete"),
    } <= handlers


def test_scheduled_message_api_crud_keeps_account_data_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    sync_session = Session(engine, expire_on_commit=False)
    sync_session.add_all(
        [
            Admin(id=1, telegram_user_id=123456789, role="owner", is_active=True),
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
        ]
    )
    sync_session.commit()

    class AsyncSessionAdapter:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            if exc_type is not None:
                sync_session.rollback()
            return False

        async def scalar(self, statement):
            return sync_session.scalar(statement)

        async def scalars(self, statement):
            return sync_session.scalars(statement)

        async def get(self, model, key, **kwargs):
            return sync_session.get(model, key, **kwargs)

        def add(self, value):
            sync_session.add(value)

        async def delete(self, value):
            sync_session.delete(value)

        async def flush(self):
            sync_session.flush()

        async def commit(self):
            sync_session.commit()

    scheduler = SimpleNamespace(
        running=True,
        wake=Mock(),
        run_now=AsyncMock(return_value={"message_id": 909}),
    )
    monkeypatch.setattr(
        server,
        "authenticated",
        AsyncMock(return_value=SimpleNamespace(id=123456789)),
    )
    future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()

    async def exercise() -> None:
        app = await create_webapp(lambda: AsyncSessionAdapter(), None, scheduler)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            create_response = await client.post(
                "/mini-app/api/scheduled-messages",
                json={
                    "account_id": 11,
                    "target_ref": "https://t.me/+cfK5R8euPJA4Yjhl",
                    "message_text": "scheduled hello",
                    "authorize_target": True,
                    "schedule_type": "once",
                    "run_at": future,
                    "timezone": "Asia/Shanghai",
                },
            )
            assert create_response.status == 200
            schedule_id = (await create_response.json())["schedule"]["id"]

            list_response = await client.get("/mini-app/api/scheduled-messages")
            payload = await list_response.json()
            assert list_response.status == 200
            assert len(payload["schedules"]) == 1
            assert payload["runner_running"] is True
            assert payload["schedules"][0]["account_id"] == 11
            assert payload["schedules"][0]["target_ref"].startswith("https://t.me/+")

            update_response = await client.put(
                f"/mini-app/api/scheduled-messages/{schedule_id}",
                json={
                    "account_id": 11,
                    "target_ref": "@sgkboxbot",
                    "message_text": "updated hello",
                    "authorize_target": True,
                    "schedule_type": "daily",
                    "daily_time": "09:30",
                    "timezone": "Asia/Shanghai",
                },
            )
            assert update_response.status == 200

            pause_response = await client.post(
                f"/mini-app/api/scheduled-messages/{schedule_id}/action",
                json={"action": "pause"},
            )
            assert pause_response.status == 200
            assert sync_session.get(ScheduledMessage, schedule_id).status == "paused"

            resume_response = await client.post(
                f"/mini-app/api/scheduled-messages/{schedule_id}/action",
                json={"action": "resume"},
            )
            assert resume_response.status == 200
            assert sync_session.get(ScheduledMessage, schedule_id).status == "scheduled"

            run_response = await client.post(
                f"/mini-app/api/scheduled-messages/{schedule_id}/action",
                json={"action": "run_now"},
            )
            assert run_response.status == 200
            scheduler.run_now.assert_awaited_once_with(schedule_id)

            delete_response = await client.delete(
                f"/mini-app/api/scheduled-messages/{schedule_id}"
            )
            assert delete_response.status == 200
        finally:
            await client.close()

    asyncio.run(exercise())

    assert sync_session.get(ScheduledMessage, 1) is None
    assert sync_session.get(TgAccount, 11) is not None
    assert sync_session.get(TgAccount, 22) is not None
    assert sync_session.query(TgAccount).count() == 2
    assert scheduler.wake.call_count >= 4
    sync_session.close()


def test_mini_app_actions_enable_compact_view_specific_layout() -> None:
    index = Path("app/webapp/static/index.html").read_text(encoding="utf-8")
    script = Path("app/webapp/static/app.js").read_text(encoding="utf-8")
    styles = Path("app/webapp/static/styles.css").read_text(encoding="utf-8")

    assert '<body data-view="dashboard">' in index
    assert "/mini-app/static/app.js?v=" in index
    assert 'account.phone || "完整号码不可用"' in script
    assert "完整手机号" in script
    assert "document.body.dataset.view = view" in script
    assert "tg.disableVerticalSwipes?.()" in script
    assert 'height: var(--tg-viewport-stable-height, 100dvh)' in styles
    assert "overflow-y: auto" in styles
    assert 'const shell = qs(".shell")' in script
    assert 'body[data-view="actions"] .action-pane .panel' in styles
    assert "const ACCOUNT_PAGE_SIZE = 10" in script
    assert 'id="accountPagination"' in index
    assert 'id="deleteAccountBtn"' in script
    assert 'method: "DELETE"' in script
    assert script.count("await confirmAction(`") >= 2
    assert ".account-danger-zone" in styles
    assert 'data-action-pane="schedule"' in index
    assert 'id="scheduleForm"' in index
    assert "https://t.me/+" in index
    assert 'api("/scheduled-messages")' in script
    assert "立即试跑" in script
    assert ".schedule-card" in styles
