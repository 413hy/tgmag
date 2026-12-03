from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db.models import AllowedTarget, Base, Job, JobItem, RateLimit, TgAccount, TgSession
from app.webapp import server


@pytest.fixture
def batch_store(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'batch.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for account_id in (1, 2, 3):
            session.add(TgAccount(id=account_id, phone_encrypted="test", phone_masked="test"))
            session.add(TgSession(account_id=account_id, session_encrypted="test", is_active=True))
        session.add(AllowedTarget(target_type="group", target_ref="@test"))
        session.add(RateLimit(scope="batch", max_actions=100, per_seconds=1,
                              jitter_min=0, jitter_max=0))
        session.commit()

    class Adapter:
        async def __aenter__(self):
            self.session = Session(engine, expire_on_commit=False)
            return self

        async def __aexit__(self, *args):
            self.session.close()

        async def scalar(self, statement):
            return self.session.scalar(statement)

        async def scalars(self, statement):
            return self.session.scalars(statement)

        async def get(self, model, key):
            return self.session.get(model, key)

        def add(self, value):
            self.session.add(value)

        async def flush(self):
            self.session.flush()

        async def commit(self):
            self.session.commit()

    monkeypatch.setattr(server, "authenticated", AsyncMock(return_value=SimpleNamespace(id=123)))
    yield engine, Adapter
    engine.dispose()


def test_batch_returns_before_actions_complete_and_persists_partial_results(batch_store, monkeypatch):
    engine, factory = batch_store

    async def exercise():
        release = asyncio.Event()
        entered = asyncio.Event()

        async def run(pool, job_type, account_id, target, data):
            if account_id == 2:
                entered.set()
                await release.wait()
                raise ValueError("无发送权限 <test>")
            return {"message_id": account_id * 10}

        monkeypatch.setattr(server, "run_batch_call", run)
        app = await server.create_webapp(factory, None)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await asyncio.wait_for(client.post("/mini-app/api/batch/run", json={
                "type": "send", "target": "@test", "text": "hello",
                "account_ids": [1, 2, 3, 1],
            }), timeout=2)
            assert response.status == 202
            job_id = (await response.json())["job_id"]
            await asyncio.wait_for(entered.wait(), timeout=2)
            # The response is delivered while account 2 is still blocked.
            response = await client.get("/mini-app/api/batch/jobs")
            job = (await response.json())["jobs"][0]
            assert job["status"] == "running"
            assert job["total"] == 3
            assert job["items"][0]["result"] == {"message_id": 10}
            assert job["remaining_accounts"] == [2, 3]
            release.set()
            await asyncio.wait_for(asyncio.gather(*app["batch_tasks"]), timeout=2)
            response = await client.get("/mini-app/api/batch/jobs")
            job = (await response.json())["jobs"][0]
            assert job["id"] == job_id
            assert job["status"] == "finished_with_errors"
            assert [item["status"] for item in job["items"]] == ["ok", "failed", "ok"]
            assert job["items"][1]["error"] == "无发送权限 <test>"
            assert job["remaining_accounts"] == []
        finally:
            release.set()
            await client.close()
        with Session(engine) as session:
            assert session.get(Job, job_id).status == "finished_with_errors"

    asyncio.run(exercise())


def test_shutdown_marks_interrupted_batch_without_replaying(batch_store, monkeypatch):
    engine, factory = batch_store

    async def exercise():
        entered = asyncio.Event()

        async def run(*args):
            entered.set()
            await asyncio.Event().wait()

        mock = AsyncMock(side_effect=run)
        monkeypatch.setattr(server, "run_batch_call", mock)
        app = await server.create_webapp(factory, None)
        client = TestClient(TestServer(app))
        await client.start_server()
        response = await client.post("/mini-app/api/batch/run", json={
            "type": "subscribe", "target": "@test", "account_ids": [1, 2],
        })
        job_id = (await response.json())["job_id"]
        await asyncio.wait_for(entered.wait(), timeout=2)
        await client.close()
        with Session(engine) as session:
            job = session.get(Job, job_id)
            assert job.status == "failed"
            assert "任务中断" in job.error
            assert not session.scalars(select(JobItem)).all()
        assert mock.await_count == 1

    asyncio.run(exercise())


def test_startup_closes_stale_job_and_log_keeps_existing_success(batch_store):
    engine, factory = batch_store
    with Session(engine) as session:
        job = Job(type="webapp_send", status="running", params_json={"accounts": [1, 2]})
        session.add(job)
        session.flush()
        session.add(JobItem(job_id=job.id, account_id=1, status="ok", result_json={"message_id": 42}))
        session.commit()

    async def exercise():
        app = await server.create_webapp(factory, None)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.get("/mini-app/api/batch/jobs")
            job = (await response.json())["jobs"][0]
            assert job["status"] == "failed"
            assert "服务重启" in job["error"]
            assert job["items"][0]["result"] == {"message_id": 42}
            assert job["remaining_accounts"] == [2]
            assert not app["batch_tasks"]
        finally:
            await client.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("payload", [
    {"type": "send", "text": ""},
    {"type": "react", "message_id": 0},
    {"type": "subscribe", "account_mode": "range", "start_id": 999, "count": 1},
])
def test_invalid_batch_is_rejected_before_creating_job(batch_store, payload):
    engine, factory = batch_store

    async def exercise():
        app = await server.create_webapp(factory, None)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.post("/mini-app/api/batch/run", json={
                "target": "@test", "account_ids": [1], **payload,
            })
            assert response.status == 400
            assert not app["batch_tasks"]
            with Session(engine) as session:
                assert not session.scalars(select(Job)).all()
        finally:
            await client.close()

    asyncio.run(exercise())
