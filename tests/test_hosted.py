"""Serverless hosting: several app instances that share one store (a DirRemote stands in for Vercel Blob)."""

import asyncio
import json
import sys
import threading
import time
import types

import pytest
from fastapi.testclient import TestClient

from tooler.server import create_app, routes_runs
from tooler.server import runs as runs_mod
from tooler.server import settings as settings_mod
from tooler.server.cloud import DirRemote, create_if_absent, vercel_hosting
from tooler.server.runs import DEADLINE_MESSAGE, STOPPED_MESSAGE

from test_server import (STORED_KEY, auth, parse_sse, png_bytes, scripted, setup_admin, start_run,  # noqa: F401
                         wait_for)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("OPENAI_API_KEY", "NCBI_API_KEY", "TOOLER_ADMIN_PASSWORD", "TOOLER_MODEL", "TOOLER_PUBLIC_URL",
                 "TOOLER_HOME", "TOOLER_SETUP_CODE", "TOOLER_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def fast_timings(monkeypatch):
    monkeypatch.setattr(settings_mod, "REFRESH_INTERVAL", 0.0)
    monkeypatch.setattr(runs_mod, "REMOTE_INTERVAL", 0.05)
    monkeypatch.setattr(runs_mod, "INDEX_INTERVAL", 0.0)
    monkeypatch.setattr(runs_mod, "CANCEL_POLL", 0.0)
    monkeypatch.setattr(runs_mod, "TICK_INTERVAL", 0.1)
    monkeypatch.setattr(runs_mod, "FOREIGN_POLL", 0.0)
    monkeypatch.setattr(routes_runs, "FOREIGN_POLL", 0.0)


@pytest.fixture
def remote(tmp_path):
    return DirRemote(tmp_path / "shared")


@pytest.fixture
def instance(tmp_path, remote):
    """``instance()`` starts another app instance: its own data folder, the shared store."""
    clients = []

    def make(hosting=None):
        kwargs = {"remote": remote}
        if hosting is not None:
            kwargs["hosting"] = hosting
        app = create_app(tmp_path / f"instance{len(clients)}", load_env=False, **kwargs)
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


def set_key(client, token):
    response = client.put("/api/admin/secrets/OPENAI_API_KEY", json={"value": STORED_KEY, "validate": False},
                          headers=auth(token))
    assert response.status_code == 200, response.text


def settled(client, run_id):
    run = client.get(f"/api/runs/{run_id}").json()
    return run if run["status"] in ("completed", "failed", "cancelled") else None


def test_admin_setup_and_tokens_work_on_every_instance(instance, remote):
    a, b = instance(), instance()
    code = a.app.state.ctx.auth.setup_code
    assert code and b.app.state.ctx.auth.setup_code == code  # one setup code, shared through the store
    token = setup_admin(a)
    assert remote.get("setup_code.txt") is None
    # b learns about the password from the store and accepts a's token (same signing key).
    assert b.get("/api/config").json()["admin_setup_required"] is False
    assert b.get("/api/admin/secrets", headers=auth(token)).status_code == 200
    assert b.post("/api/admin/login", json={"password": "correct horse"}).status_code == 200
    c = instance()  # a new instance after setup
    assert c.app.state.ctx.auth.setup_code is None
    assert c.get("/api/admin/settings", headers=auth(token)).status_code == 200


def test_setup_code_from_the_environment(instance, monkeypatch):
    monkeypatch.setenv("TOOLER_SETUP_CODE", "abcd efgh")
    a = instance()
    assert a.app.state.ctx.auth.setup_code == "ABCD-EFGH"
    response = a.post("/api/admin/setup", json={"setup_code": "abcdefgh", "password": "correct horse"})
    assert response.status_code == 200


def test_create_if_absent_keeps_the_first_value(remote):
    assert create_if_absent(remote, "k", lambda: b"one") == b"one"
    assert create_if_absent(remote, "k", lambda: b"two") == b"one"
    assert remote.put("k", b"three", overwrite=False) is False and remote.get("k") == b"one"


def test_settings_and_keys_reach_other_instances(instance, remote):
    a = instance()
    token = setup_admin(a)
    b = instance()
    set_key(a, token)
    assert b.get("/api/config").json()["api_key_configured"] is True
    response = a.patch("/api/admin/settings", json={"app_name": "Shared"}, headers=auth(token))
    assert response.status_code == 200, response.text
    assert b.get("/api/config").json()["app_name"] == "Shared"
    # Changes start from the newest shared copy: b's edit keeps a's.
    response = b.patch("/api/admin/settings", json={"max_steps_default": 5}, headers=auth(token))
    assert response.status_code == 200
    stored = json.loads(remote.get("settings.json"))
    assert stored["config"]["app_name"] == "Shared" and stored["config"]["max_steps_default"] == 5
    assert STORED_KEY in remote.get("settings.json").decode()  # the store is private; values never leave it masked
    assert STORED_KEY not in json.dumps(b.get("/api/admin/secrets", headers=auth(token)).json())


def test_a_run_is_visible_on_another_instance(fake_engine, instance, remote):
    fake_engine(scripted())
    a = instance()
    set_key(a, setup_admin(a))
    b = instance()
    run = start_run(a)
    done = wait_for(lambda: settled(a, run["id"]))
    assert done["status"] == "completed"
    wait_for(lambda: json.loads(remote.get(f"runs/{run['id']}/run.json") or b"{}").get("status") == "completed")
    listed = b.get("/api/runs").json()
    assert listed["total"] == 1 and listed["items"][0]["status"] == "completed"
    detail = b.get(f"/api/runs/{run['id']}").json()
    assert detail["direct_output"] == done["direct_output"] and len(detail["messages"]) == len(done["messages"])
    # Files the tools wrote are served by the other instance too.
    files = [f for m in detail["messages"] for f in m["files"]]
    assert files
    wait_for(lambda: remote.list(f"runs/{run['id']}/files/"))
    image = b.get(files[0])
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"
    assert b.get(f"/api/runs/{run['id']}/transcript.md").status_code == 200


class YoungClock:
    """``time`` as a freshly booted serverless instance sees it: ``monotonic()`` starts near zero."""

    def __init__(self, age: float = 2.0) -> None:
        self._offset = time.monotonic() - age

    def monotonic(self) -> float:
        return time.monotonic() - self._offset

    def __getattr__(self, name):
        return getattr(time, name)


def test_a_new_instance_lists_runs_right_after_it_starts(fake_engine, instance, remote, monkeypatch):
    fake_engine(scripted())
    a = instance()
    set_key(a, setup_admin(a))
    run = start_run(a)
    assert wait_for(lambda: settled(a, run["id"]))["status"] == "completed"
    wait_for(lambda: json.loads(remote.get(f"runs/{run['id']}/run.json") or b"{}").get("status") == "completed")
    # Real intervals, and a monotonic clock only two seconds old (as on a new Vercel instance).
    monkeypatch.setattr(runs_mod, "INDEX_INTERVAL", 15.0)
    monkeypatch.setattr(settings_mod, "REFRESH_INTERVAL", 10.0)
    monkeypatch.setattr(runs_mod, "time", YoungClock())
    monkeypatch.setattr(settings_mod, "time", YoungClock())
    b = instance()
    listed = b.get("/api/runs").json()
    assert listed["total"] == 1 and listed["items"][0]["id"] == run["id"]


def test_another_instance_follows_a_live_run_and_can_cancel_it(fake_engine, instance):
    gate = threading.Event()
    fake_engine(scripted(gate=gate, stop_after=99))
    a = instance()
    set_key(a, setup_admin(a))
    b = instance()
    run = start_run(a, max_steps=5)
    wait_for(lambda: b.get(f"/api/runs/{run['id']}").json()["status"] == "running")
    assert b.app.state.ctx.runs.is_foreign(run["id"])
    response = b.post(f"/api/runs/{run['id']}/cancel")
    assert response.status_code == 200
    gate.set()
    with b.stream("GET", f"/api/runs/{run['id']}/events") as stream:
        events = parse_sse("".join(stream.iter_text()))
    assert events[-1]["event"] == "done" and events[-1]["data"]["status"] == "cancelled", events[-1]
    assert any(e["event"] == "message" for e in events)
    assert a.get(f"/api/runs/{run['id']}").json()["status"] == "cancelled"


def test_a_run_whose_instance_stopped_is_marked_failed(instance, remote):
    a = instance()
    record = {"id": "0123456789abcdef", "question": "q", "image_id": None, "model": "gpt-4o-mini", "tools": [],
              "max_steps": 3, "max_time": 60, "share_verifier_feedback": False, "source": "app",
              "created_at": "2026-12-16T10:00:00Z", "created_ts": time.time() - 500, "status": "running",
              "updated_ts": time.time() - 500, "messages": []}
    remote.put("runs/0123456789abcdef/run.json", json.dumps(record).encode())
    run = a.get("/api/runs/0123456789abcdef").json()
    assert run["status"] == "failed" and run["error"] == STOPPED_MESSAGE
    assert json.loads(remote.get("runs/0123456789abcdef/run.json"))["status"] == "failed"


def test_uploads_are_shared(fake_engine, instance):
    fake_engine(scripted())
    a = instance()
    set_key(a, setup_admin(a))
    b = instance()
    upload = a.post("/api/uploads", files={"file": ("x.png", png_bytes(), "image/png")}).json()
    assert b.get(f"/api/uploads/{upload['id']}").status_code == 200
    run = start_run(b, image_id=upload["id"])
    assert wait_for(lambda: settled(b, run["id"]))["status"] == "completed"


def test_deleting_a_run_removes_it_everywhere(fake_engine, instance, remote):
    fake_engine(scripted())
    a = instance()
    token = setup_admin(a)
    set_key(a, token)
    b = instance()
    run = start_run(a)
    wait_for(lambda: settled(a, run["id"]))
    assert b.get("/api/runs").json()["total"] == 1
    assert b.delete(f"/api/runs/{run['id']}", headers=auth(token)).status_code == 204
    assert remote.list(f"runs/{run['id']}/") == []
    assert b.get("/api/runs").json()["total"] == 0
    assert a.get("/api/runs").json()["total"] == 0
    assert a.get(f"/api/runs/{run['id']}").status_code == 404


def test_vercel_limits(instance):
    a = instance(vercel_hosting(300))
    token = setup_admin(a)
    hosting = a.get("/api/health").json()["hosting"]
    assert hosting == {"name": "vercel", "jobs": False, "max_time": 195}
    limits = a.get("/api/config").json()["limits"]
    assert limits["max_time_cap"] == 195 and limits["max_time_default"] == 195
    assert a.get("/api/admin/settings", headers=auth(token)).json()["tool_timeout"] == 60
    response = a.patch("/api/admin/settings", json={"max_time_cap": 600}, headers=auth(token))
    assert response.status_code == 422 and "at most 195" in response.json()["error"]["message"]
    set_key(a, token)
    response = a.post("/api/admin/jobs", json={"kind": "benchmark", "task": "gameof24", "n": 1},
                      headers=auth(token))
    assert response.status_code == 400 and response.json()["error"]["code"] == "not_available"


def test_runs_keep_the_function_alive_and_stop_before_its_deadline(fake_engine, instance, monkeypatch):
    collected = []
    context = types.ModuleType("vercel.cache.context")
    context.get_context = lambda: types.SimpleNamespace(wait_until=collected.append)
    monkeypatch.setitem(sys.modules, "vercel.cache.context", context)
    gate = threading.Event()
    fake_engine(scripted(gate=gate, stop_after=99))
    monkeypatch.setattr(routes_runs, "invocation_deadline", lambda: time.time() + runs_mod.DEADLINE_MARGIN + 0.5)
    a = instance(vercel_hosting(300))
    set_key(a, setup_admin(a))
    run = start_run(a, max_steps=5)
    assert len(collected) == 1  # the invocation waits for the run
    threading.Timer(1.5, gate.set).start()
    done = wait_for(lambda: settled(a, run["id"]), timeout=15)
    assert done["status"] == "failed" and done["error"] == DEADLINE_MESSAGE
    asyncio.run(asyncio.wait_for(collected[0], 10))  # returns once the final state is stored
