"""Web server: auth, secrets, settings, uploads, runs (incl. SSE), jobs, usage, static files."""

import io
import json
import os
import stat
import threading
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tooler import BaseTool, register_tool
from tooler.engine import USAGE
from tooler.formatters import MemoryVerification, NextStep, QueryAnalysis, ToolCommand
from tooler.server import create_app
from tooler.server import routes_runs
from tooler.server.cloud import vercel_hosting
from tooler.server import secrets as secrets_mod
from tooler.server.runs import STOPPED_MESSAGE, Run
from tooler.server.settings import cost_usd, price_for
from tooler.server.storage import write_json

STORED_KEY = "sk-stored-secret-value-2222"
ENV_KEY = "sk-env-original-key-1111"


class Multiplier_Tool(BaseTool):
    """Multiplies two numbers and saves a small picture of the result."""

    load_with_all = False

    def __init__(self):
        super().__init__(tool_name="Multiplier_Tool", tool_description="Multiplies two integers.",
                         input_types={"a": "int - first number", "b": "int - second number"},
                         output_type="int - the product",
                         demo_commands=[{"command": "execution = tool.execute(a=2, b=3)", "description": "2 * 3"}])

    def execute(self, a, b):
        Image.new("RGB", (4, 4), (a * 10 % 256, b * 10 % 256, 0)).save(
            os.path.join(self.ensure_output_dir(), f"product_{a}x{b}.png"))
        return a * b


register_tool(Multiplier_Tool)


def scripted(gate=None, fail=None, stop_after=1, answer="The answer is 6."):
    """A fake LLM that drives one Multiplier_Tool step; it records usage like the real engine."""
    state = {"verifications": 0}

    def respond(text, fmt, has_image):
        USAGE.add("gpt-4o-mini", 100, 20)
        if fail is not None:
            raise fail
        if fmt is QueryAnalysis:
            return QueryAnalysis(concise_summary="Multiply 2 by 3.", required_skills="arithmetic",
                                 relevant_tools="Multiplier_Tool", additional_considerations="none")
        if fmt is NextStep:
            if gate is not None:
                gate.wait(10)
            return NextStep(justification="It multiplies.", context="a=2, b=3", sub_goal="Multiply 2 and 3",
                            tool_name="Multiplier_Tool")
        if fmt is ToolCommand:
            return ToolCommand(analysis="ints", explanation="call once", command='[{"a": 2, "b": 3}]')
        if fmt is MemoryVerification:
            state["verifications"] += 1
            return MemoryVerification(analysis="The product is known.", stop_signal=state["verifications"] >= stop_after)
        return answer

    return respond


def wait_for(predicate, timeout=10.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not met in time")


def png_bytes(size=(8, 8), fmt="PNG"):
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buffer, format=fmt)
    return buffer.getvalue()


def parse_sse(text):
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        if block.startswith(":"):
            events.append({"event": "comment", "data": block})
            continue
        event = {}
        for line in block.split("\n"):
            key, _, value = line.partition(": ")
            event[key] = value
        event["data"] = json.loads(event["data"])
        events.append(event)
    return events


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("OPENAI_API_KEY", "NCBI_API_KEY", "TOOLER_ADMIN_PASSWORD", "TOOLER_MODEL", "TOOLER_PUBLIC_URL",
                 "TOOLER_HOME"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path / "data"


@pytest.fixture
def make_client(data_dir):
    clients = []

    def make(**kwargs):
        app = create_app(kwargs.pop("data_dir", data_dir), load_env=False, **kwargs)
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client):
    return make_client()


def setup_admin(client, password="correct horse"):
    code = client.app.state.ctx.auth.setup_code
    response = client.post("/api/admin/setup", json={"setup_code": code, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["token"]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def admin(client):
    return auth(setup_admin(client))


@pytest.fixture
def with_key(client, admin):
    response = client.put("/api/admin/secrets/OPENAI_API_KEY", json={"value": STORED_KEY, "validate": False},
                          headers=admin)
    assert response.status_code == 200
    return admin


def start_run(client, **body):
    payload = {"question": "What is 2 * 3?", "model": "gpt-4o-mini", "tools": ["Multiplier_Tool"], **body}
    response = client.post("/api/runs", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def finished(client, run_id):
    run = client.get(f"/api/runs/{run_id}").json()
    return run if run["status"] in ("completed", "failed", "cancelled") else None


# --------------------------------------------------------------------------- #
# Public endpoints
# --------------------------------------------------------------------------- #
def test_health_config_and_tools(client):
    assert client.get("/api/health").json() == {"ok": True, "version": "0.1.0",
                                                "hosting": {"name": "server", "jobs": True, "max_time": None}}
    config = client.get("/api/config").json()
    assert set(config) == {"app_name", "version", "api_key_configured", "user_access", "admin_setup_required",
                           "default_model", "models", "default_tools", "tools", "limits", "share_verifier_feedback",
                           "python_runner"}
    assert config["python_runner"] == "sandbox"
    assert config["api_key_configured"] is False and config["admin_setup_required"] is True
    assert config["user_access"] == "open" and config["default_model"] in config["models"]
    assert config["limits"] == {"max_steps_default": 10, "max_steps_cap": 20, "max_time_default": 300,
                                "max_time_cap": 1200}
    tools = {t["name"]: t for t in config["tools"]}
    assert tools["Image_Captioner_Tool"]["accepts_image"] and not tools["Wikipedia_Knowledge_Searcher_Tool"]["accepts_image"]
    # The server runs model-written code in OpenAI's sandbox, so the Python tool is on by default.
    assert tools["Python_Code_Generator_Tool"]["load_with_all"] is False
    assert tools["Python_Code_Generator_Tool"]["available"] and not tools["Python_Code_Generator_Tool"]["disabled_by_admin"]
    assert "Python_Code_Generator_Tool" in config["default_tools"]
    assert set(tools["Multiplier_Tool"]) == {"name", "description", "category", "available", "unavailable_reason",
                                             "load_with_all", "requires_llm", "accepts_image", "disabled_by_admin"}
    assert tools["Multiplier_Tool"]["category"] == "General"
    assert tools["GitHub_Tool"]["category"] == "Software engineering"
    assert tools["Image_Captioner_Tool"]["category"] == "Vision"

    cards = {c["name"]: c for c in client.get("/api/tools").json()}
    card = cards["Multiplier_Tool"]
    assert card["input_types"] == {"a": "int - first number", "b": "int - second number"}
    assert card["demo_commands"][0]["command"].startswith("execution =")
    assert card["user_metadata"] is None and card["enabled_by_default"] is False
    assert cards["Generalist_Solution_Generator_Tool"]["enabled_by_default"] is True


def test_python_tool_with_the_local_runner_is_off_until_the_admin_allows_it(monkeypatch, data_dir):
    monkeypatch.setenv("TOOLER_PYTHON_RUNNER", "local")
    with TestClient(create_app(data_dir, load_env=False)) as local:
        config = local.get("/api/config").json()
        tools = {t["name"]: t for t in config["tools"]}
        assert config["python_runner"] == "local"
        assert tools["Python_Code_Generator_Tool"]["disabled_by_admin"] is True
        assert "Python_Code_Generator_Tool" not in config["default_tools"]
    # Serverless hosting never runs it locally, whatever the environment says.
    with TestClient(create_app(data_dir, load_env=False, hosting=vercel_hosting(300))) as hosted:
        assert hosted.get("/api/config").json()["python_runner"] == "sandbox"


def test_examples_and_their_images(client):
    examples = client.get("/api/examples").json()
    assert len(examples) >= 5
    baseball = next(e for e in examples if e["image_id"] == "example-baseball")
    assert baseball["question"] == "How many baseballs are there?"
    assert baseball["tools"] == ["Object_Detector_Tool", "Image_Captioner_Tool"]
    assert {e["category"] for e in examples} >= {"Vision", "Math", "Research", "Medicine"}
    image = client.get(baseball["image_url"])
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"
    assert client.get("/api/examples/example-nope/image").status_code == 404


def test_unknown_api_routes_and_validation_errors_use_the_error_format(client):
    for method in ("get", "post", "delete"):
        response = getattr(client, method)("/api/does-not-exist")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
    response = client.post("/api/runs", json={"question": ""})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert "question" in response.json()["error"]["message"]
    response = client.post("/api/runs", content=b"{not json", headers={"Content-Type": "application/json"})
    assert response.status_code == 422 and response.json()["error"]["code"] == "validation_error"
    assert client.get("/api/runs/nope").json() == {"error": {"code": "not_found", "message": "Run not found."}}


# --------------------------------------------------------------------------- #
# Admin auth
# --------------------------------------------------------------------------- #
def test_admin_setup_login_password_change_and_token_invalidation(client, data_dir):
    assert client.get("/api/admin/status").json() == {"setup_required": True, "password_from_env": False}
    code = client.app.state.ctx.auth.setup_code
    assert len(code) == 9 and code[4] == "-"
    code_file = data_dir / "setup_code.txt"
    assert code_file.read_text().strip() == code and stat.S_IMODE(code_file.stat().st_mode) == 0o600

    bad = client.post("/api/admin/setup", json={"setup_code": "AAAA-AAAA", "password": "long enough"})
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "invalid_setup_code"
    short = client.post("/api/admin/setup", json={"setup_code": code, "password": "short"})
    assert short.status_code == 422 and short.json()["error"]["code"] == "validation_error"
    assert client.post("/api/admin/login", json={"password": "x"}).status_code == 409

    response = client.post("/api/admin/setup", json={"setup_code": code.lower(), "password": "first password"})
    assert response.status_code == 200
    token = response.json()["token"]
    assert response.json()["role"] == "admin" and response.json()["expires_at"].endswith("Z")
    assert not code_file.exists()
    assert client.get("/api/admin/status").json()["setup_required"] is False
    again = client.post("/api/admin/setup", json={"setup_code": code, "password": "second password"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "conflict"

    for name in ("settings.json", "secret.key"):
        assert stat.S_IMODE((data_dir / name).stat().st_mode) == 0o600
    assert "first password" not in (data_dir / "settings.json").read_text()

    assert client.get("/api/admin/me", headers=auth(token)).json()["role"] == "admin"
    assert client.get("/api/admin/me").status_code == 401
    assert client.get("/api/admin/me", headers=auth("garbage.token")).status_code == 401
    assert client.get("/api/admin/me", headers=auth(token[:-2] + "xx")).status_code == 401
    assert client.get("/api/admin/me", headers={"Authorization": "Bearer ab.\u00e9t\u00e9".encode("latin-1")}).status_code == 401
    assert client.get("/api/admin/settings").json()["error"]["code"] == "unauthorized"

    wrong = client.post("/api/admin/login", json={"password": "nope"})
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "invalid_password"
    assert client.post("/api/admin/login", json={"password": "first password"}).status_code == 200

    change = client.post("/api/admin/password", json={"current_password": "wrong", "new_password": "new password"},
                         headers=auth(token))
    assert change.status_code == 401 and change.json()["error"]["code"] == "invalid_password"
    change = client.post("/api/admin/password",
                         json={"current_password": "first password", "new_password": "new password"},
                         headers=auth(token))
    assert change.status_code == 200
    new_token = change.json()["token"]
    assert client.get("/api/admin/me", headers=auth(token)).status_code == 401  # old tokens revoked
    assert client.get("/api/admin/me", headers=auth(new_token)).status_code == 200
    assert client.post("/api/admin/login", json={"password": "first password"}).status_code == 401
    assert client.post("/api/admin/login", json={"password": "new password"}).status_code == 200

    expired, _ = client.app.state.ctx.auth.issue("admin", ttl=-5)
    assert client.get("/api/admin/me", headers=auth(expired)).status_code == 401
    user_token, _ = client.app.state.ctx.auth.issue("user")
    forbidden = client.get("/api/admin/settings", headers=auth(user_token))
    assert forbidden.status_code == 403 and forbidden.json()["error"]["code"] == "forbidden"


def test_tokens_survive_a_restart(make_client, data_dir):
    first = make_client()
    token = setup_admin(first)
    second = make_client()
    assert second.get("/api/admin/me", headers=auth(token)).status_code == 200
    assert second.app.state.ctx.auth.setup_code is None
    assert not (data_dir / "setup_code.txt").exists()


def test_login_is_rate_limited(client, admin):
    for _ in range(10):
        assert client.post("/api/admin/login", json={"password": "wrong"}).status_code == 401
    blocked = client.post("/api/admin/login", json={"password": "correct horse"})
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "rate_limited"
    assert "Retry-After" in blocked.headers


def test_admin_password_from_environment(monkeypatch, make_client, data_dir):
    monkeypatch.setenv("TOOLER_ADMIN_PASSWORD", "env password 1")
    client = make_client()
    assert client.get("/api/admin/status").json() == {"setup_required": False, "password_from_env": True}
    assert client.app.state.ctx.auth.setup_code is None and not (data_dir / "setup_code.txt").exists()
    assert client.post("/api/admin/setup", json={"setup_code": "AAAA-AAAA", "password": "whatever1"}).status_code == 409
    token = client.post("/api/admin/login", json={"password": "env password 1"}).json()["token"]
    change = client.post("/api/admin/password", json={"current_password": "env password 1",
                                                      "new_password": "another one"}, headers=auth(token))
    assert change.status_code == 409
    monkeypatch.setenv("TOOLER_ADMIN_PASSWORD", "env password 2")
    assert client.get("/api/admin/me", headers=auth(token)).status_code == 401


def test_setup_banner_prints_the_setup_url(make_client, capsys):
    client = make_client(public_url="http://127.0.0.1:8100")
    out = capsys.readouterr().out
    assert f"http://127.0.0.1:8100/admin/setup?code={client.app.state.ctx.auth.setup_code}" in out
    assert "http://127.0.0.1:8100/admin/" in out


# --------------------------------------------------------------------------- #
# Secrets
# --------------------------------------------------------------------------- #
def test_secrets_are_masked_exported_and_fall_back_to_the_environment(monkeypatch, make_client, data_dir):
    monkeypatch.setenv("OPENAI_API_KEY", ENV_KEY)
    client = make_client()
    admin = auth(setup_admin(client))
    bodies = []

    def call(method, url, **kwargs):
        response = getattr(client, method)(url, headers=admin, **kwargs)
        bodies.append(response.text)
        return response

    status = {s["name"]: s for s in call("get", "/api/admin/secrets").json()}
    openai = status["OPENAI_API_KEY"]
    assert openai["source"] == "environment" and openai["masked"] == "sk-…1111" and openai["required"] is True
    assert openai["docs_url"] == "https://platform.openai.com/api-keys"
    assert status["NCBI_API_KEY"]["configured"] is False
    assert status["NCBI_API_KEY"]["docs_url"] == "https://www.ncbi.nlm.nih.gov/account/settings/"

    saved = call("put", "/api/admin/secrets/OPENAI_API_KEY", json={"value": STORED_KEY, "validate": False}).json()
    assert saved["source"] == "settings" and saved["masked"] == "sk-…2222" and saved["updated_at"]
    assert os.environ["OPENAI_API_KEY"] == STORED_KEY
    assert stat.S_IMODE((data_dir / "settings.json").stat().st_mode) == 0o600

    restarted = make_client()  # a stored key wins over the environment after a restart too
    assert restarted.get("/api/config").json()["api_key_configured"] is True
    assert {s["name"]: s for s in restarted.get("/api/admin/secrets", headers=admin).json()}[
        "OPENAI_API_KEY"]["source"] == "settings"

    for url in ("/api/config", "/api/admin/settings", "/api/admin/secrets", "/api/tools"):
        call("get", url)
    deleted = call("delete", "/api/admin/secrets/OPENAI_API_KEY").json()
    assert deleted["source"] == "environment" and deleted["masked"] == "sk-…1111"
    assert os.environ["OPENAI_API_KEY"] == ENV_KEY
    assert all(STORED_KEY not in body and ENV_KEY not in body for body in bodies)

    call("put", "/api/admin/secrets/NCBI_API_KEY", json={"value": "ncbi-free-key-123456"})
    assert os.environ["NCBI_API_KEY"] == "ncbi-free-key-123456"
    call("delete", "/api/admin/secrets/NCBI_API_KEY")
    assert "NCBI_API_KEY" not in os.environ
    assert call("put", "/api/admin/secrets/OTHER_KEY", json={"value": "x"}).status_code == 404
    assert call("put", "/api/admin/secrets/NCBI_API_KEY", json={"value": "two words"}).status_code == 422


def test_secret_validation_and_key_test(monkeypatch, client, admin):
    checks = []

    def fake_check(value, timeout=15.0):
        checks.append(value)
        if value.endswith("bad"):
            return secrets_mod.KeyCheck(False, "OpenAI rejected this key (HTTP 401).", 5, [], rejected=True)
        return secrets_mod.KeyCheck(True, "The key works. 2 chat models available.", 7, ["gpt-4o", "gpt-4o-mini"])

    monkeypatch.setattr(secrets_mod, "check_openai_key", fake_check)
    test = client.post("/api/admin/secrets/OPENAI_API_KEY/test", headers=admin).json()
    assert test["ok"] is False and "No OpenAI API key" in test["message"]

    rejected = client.put("/api/admin/secrets/OPENAI_API_KEY", json={"value": "sk-this-key-is-bad"}, headers=admin)
    assert rejected.status_code == 400 and rejected.json()["error"]["code"] == "invalid_api_key"
    assert "sk-this-key-is-bad" not in rejected.text
    assert client.get("/api/config").json()["api_key_configured"] is False

    saved = client.put("/api/admin/secrets/OPENAI_API_KEY", json={"value": STORED_KEY}, headers=admin).json()
    assert saved["configured"] and saved["last_test"]["ok"] is True
    test = client.post("/api/admin/secrets/OPENAI_API_KEY/test", headers=admin).json()
    assert test == {"ok": True, "message": "The key works. 2 chat models available.", "latency_ms": 7,
                    "models": ["gpt-4o", "gpt-4o-mini"]}
    assert checks == ["sk-this-key-is-bad", STORED_KEY, STORED_KEY]


def test_chat_model_filter():
    ids = ["gpt-4o", "gpt-4o-mini-2024-07-18", "o3", "o4-mini", "o1-preview", "chatgpt-4o-latest", "gpt-4o-audio-preview",
           "gpt-4o-realtime-preview", "gpt-4o-mini-transcribe", "gpt-4o-mini-tts", "gpt-image-1", "text-embedding-3-small",
           "whisper-1", "dall-e-3", "babbage-002", "gpt-3.5-turbo-instruct"]
    assert secrets_mod.chat_models(ids) == ["chatgpt-4o-latest", "gpt-4o", "gpt-4o-mini-2024-07-18", "o1-preview",
                                            "o3", "o4-mini"]
    assert secrets_mod.mask("sk-abcdefghijklmnopXy9Z") == "sk-…Xy9Z"


def test_pricing_matches_dated_models_by_longest_prefix():
    pricing = {"gpt-4o": {"input_per_million": 2.5, "output_per_million": 10},
               "gpt-4o-mini": {"input_per_million": 0.15, "output_per_million": 0.6}}
    assert price_for("gpt-4o-mini-2024-07-18", pricing)["input_per_million"] == 0.15
    assert price_for("gpt-4o-2024-08-06", pricing)["input_per_million"] == 2.5
    assert cost_usd("gpt-4o", 1_000_000, 100_000, pricing) == pytest.approx(3.5)
    assert cost_usd("mystery-model", 1000, 1000, pricing) == 0


# --------------------------------------------------------------------------- #
# Settings and user access
# --------------------------------------------------------------------------- #
def test_settings_validation_and_persistence(client, admin, make_client):
    settings = client.get("/api/admin/settings", headers=admin).json()
    assert settings["allowed_models"] == ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini", "o4-mini", "gpt-6-luna"]
    assert settings["access_code_set"] is False and "access_code" not in settings
    assert settings["pricing"]["gpt-4o-mini"] == {"input_per_million": 0.15, "output_per_million": 0.6}

    def patch(body):
        return client.patch("/api/admin/settings", json=body, headers=admin)

    assert patch({"default_model": "gpt-9"}).status_code == 422
    assert patch({"allowed_models": []}).json()["error"]["code"] == "validation_error"
    assert patch({"default_tools": ["Nope_Tool"]}).json()["error"]["code"] == "unknown_tool"
    assert patch({"max_steps_cap": 51}).status_code == 422
    assert patch({"max_steps_default": 30}).status_code == 422  # above the cap of 20
    assert patch({"max_concurrent_runs": 0}).status_code == 422
    assert patch({"user_access": "code"}).status_code == 422  # needs an access code first
    assert patch({"access_code": "abc"}).status_code == 422
    assert patch({"pricing": {"gpt-4o": {"input_per_million": -1, "output_per_million": 1}}}).status_code == 422

    updated = patch({"app_name": "Lab Tooler", "allowed_models": ["gpt-4o-mini", "gpt-4.1"],
                     "default_model": "gpt-4o-mini", "default_tools": ["Multiplier_Tool"], "max_steps_cap": 30,
                     "max_steps_default": 12, "tool_timeout": 60, "share_verifier_feedback": True,
                     "access_code_set": True, "pricing": {"gpt-4o-mini": {"input_per_million": 1,
                                                                          "output_per_million": 2}}})
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["app_name"] == "Lab Tooler" and body["default_model"] == "gpt-4o-mini"
    assert body["access_code_set"] is False and body["max_steps_default"] == 12

    config = make_client().get("/api/config").json()  # persisted
    assert config["app_name"] == "Lab Tooler" and config["models"] == ["gpt-4o-mini", "gpt-4.1"]
    assert config["default_tools"] == ["Multiplier_Tool"] and config["share_verifier_feedback"] is True
    assert config["limits"]["max_steps_cap"] == 30


def test_access_code_mode(client, admin, data_dir):
    open_token = client.post("/api/auth/user", json={}).json()
    assert open_token["role"] == "user" and open_token["token"]

    response = client.patch("/api/admin/settings", json={"user_access": "code", "access_code": "letmein"},
                            headers=admin)
    assert response.json()["access_code_set"] is True
    assert "letmein" not in (data_dir / "settings.json").read_text()
    assert client.get("/api/config").json()["user_access"] == "code"

    denied = client.get("/api/tools")
    assert denied.status_code == 401 and denied.json()["error"]["code"] == "unauthorized"
    assert client.get("/api/tools", headers=auth(open_token["token"])).status_code == 401  # issued before the code

    wrong = client.post("/api/auth/user", json={"access_code": "wrong"})
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "invalid_access_code"
    user = client.post("/api/auth/user", json={"access_code": "letmein"}).json()
    assert user["role"] == "user"
    assert client.get("/api/tools", headers=auth(user["token"])).status_code == 200
    assert client.get("/api/runs", headers=admin).status_code == 200  # admin tokens work everywhere
    image = "/api/examples/example-baseball/image"
    assert client.get(image).status_code == 401
    assert client.get(f"{image}?token={user['token']}").status_code == 200
    assert client.get(f"/api/tools?token={user['token']}").status_code == 401  # ?token= only where documented

    client.patch("/api/admin/settings", json={"access_code": "newcode"}, headers=admin)
    assert client.get("/api/tools", headers=auth(user["token"])).status_code == 401

    for _ in range(10):
        client.post("/api/auth/user", json={"access_code": "wrong"})
    assert client.post("/api/auth/user", json={"access_code": "newcode"}).status_code == 429


# --------------------------------------------------------------------------- #
# Uploads and files
# --------------------------------------------------------------------------- #
def test_uploads_are_verified_and_served(client, monkeypatch):
    data = png_bytes((12, 7))
    response = client.post("/api/uploads", files={"file": ("../../evil name.png", data, "image/png")})
    assert response.status_code == 201, response.text
    upload = response.json()
    assert upload["width"] == 12 and upload["height"] == 7 and upload["size_bytes"] == len(data)
    assert upload["url"] == f"/api/uploads/{upload['id']}" and "/" not in upload["filename"]
    served = client.get(upload["url"])
    assert served.content == data and served.headers["content-type"] == "image/png"
    assert served.headers["x-content-type-options"] == "nosniff"

    jpeg = client.post("/api/uploads", files={"file": ("photo.jpg", png_bytes(fmt="JPEG"), "image/jpeg")})
    assert jpeg.status_code == 201 and client.get(jpeg.json()["url"]).headers["content-type"] == "image/jpeg"

    not_image = client.post("/api/uploads", files={"file": ("x.png", b"<svg onload=alert(1)>", "image/png")})
    assert not_image.status_code == 400 and not_image.json()["error"]["code"] == "invalid_image"
    truncated = client.post("/api/uploads", files={"file": ("x.png", data[:30], "image/png")})
    assert truncated.status_code == 400
    assert client.post("/api/uploads", json={"file": "x"}).status_code == 400
    assert client.post("/api/uploads", files={"other": ("x.png", data, "image/png")}).status_code == 400

    from tooler.server import media
    monkeypatch.setattr(media, "MAX_UPLOAD_BYTES", 100)
    too_large = client.post("/api/uploads", files={"file": ("big.png", png_bytes((64, 64)), "image/png")})
    assert too_large.status_code == 413 and too_large.json()["error"]["code"] == "too_large"

    for bad in ("nope", "0123456789abcdef", "..%2Fsettings.json"):
        assert client.get(f"/api/uploads/{bad}").status_code == 404


def test_run_files_are_confined_to_the_run_directory(fake_engine, client, with_key, data_dir):
    fake_engine(scripted())
    run = start_run(client)
    wait_for(lambda: finished(client, run["id"]))
    run_dir = data_dir / "runs" / run["id"]
    (run_dir / "cache" / "link.png").symlink_to(data_dir / "settings.json")
    base = f"/api/runs/{run['id']}/files"
    for path in ("run.json", "..%2F..%2Fsettings.json", "%2Fetc%2Fpasswd", "cache/link.png", "cache/missing.png",
                 "cache/..%2F..%2F..%2Fsettings.json", "cache"):
        response = client.get(f"{base}/{path}")
        assert response.status_code == 404, path
        assert "error" in response.json()


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #
def test_run_lifecycle(fake_engine, client, with_key, data_dir):
    fake_engine(scripted())
    assert client.post("/api/runs", json={"question": "hi", "model": "gpt-99"}).json()["error"]["code"] == "unknown_model"
    assert client.post("/api/runs", json={"question": "hi", "tools": ["Nope_Tool"]}).json()["error"]["code"] == "unknown_tool"
    bad_image = client.post("/api/runs", json={"question": "hi", "image_id": "0123456789abcdef"})
    assert bad_image.json()["error"]["code"] == "invalid_image"

    summary = start_run(client, max_steps=99, max_time=1, source="admin")
    assert summary["status"] in ("queued", "running")
    assert summary["max_steps"] == 20 and summary["max_time"] == 10 and summary["source"] == "admin"
    run = wait_for(lambda: finished(client, summary["id"]))

    assert run["status"] == "completed", run["error"]
    assert run["answer_preview"] == "The answer is 6." and run["direct_output"] == "The answer is 6."
    assert run["final_output"] == "The answer is 6." and run["error"] is None
    assert run["step_count"] == 1 and run["current_role"] is None
    assert run["query_analysis"].startswith("Concise Summary: Multiply 2 by 3.")
    assert run["memory"]["Action Step 1"]["result"] == [6]
    assert run["started_at"] and run["finished_at"] and run["execution_time"] is not None

    messages = run["messages"]
    assert [m["index"] for m in messages] == list(range(len(messages))) and run["message_count"] == len(messages)
    assert [m["sender"] for m in messages] == ["User", "Query Analyzer", "Action Predictor", "Command Generator",
                                               "Command Executor", "Context Verifier", "Solution Summarizer",
                                               "Solution Summarizer"]
    assert [m["team"] for m in messages[:5]] == ["User", "Planner", "Planner", "Executor", "Executor"]
    result = next(m for m in messages if m["kind"] == "result")
    assert len(result["files"]) == 1 and result["files"][0].startswith(f"/api/runs/{run['id']}/files/cache/")
    image = client.get(result["files"][0])
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"
    assert all(m["files"] == [] for m in messages if m["kind"] != "result")
    assert messages[5]["data"]["conclusion"] == "STOP"

    assert run["usage"]["calls"] >= 5 and run["usage"]["prompt_tokens"] == 100 * run["usage"]["calls"]
    assert run["usage"]["cost_usd"] == pytest.approx(run["usage"]["calls"] * (100 * 0.15 + 20 * 0.6) / 1e6)
    assert run["usage_by_model"]["gpt-4o-mini"]["calls"] == run["usage"]["calls"]

    listing = client.get("/api/runs").json()
    assert listing["total"] == 1 and listing["items"][0]["id"] == run["id"]
    assert "messages" not in listing["items"][0]
    assert client.get("/api/runs?q=2%20*%203").json()["total"] == 1
    assert client.get("/api/runs?q=nothing-like-this").json()["total"] == 0
    assert client.get("/api/runs?status=completed").json()["total"] == 1
    assert client.get("/api/runs?status=failed").json()["total"] == 0
    assert client.get("/api/runs?status=bogus").status_code == 422

    transcript = client.get(f"/api/runs/{run['id']}/transcript.md")
    assert transcript.status_code == 200 and "attachment" in transcript.headers["content-disposition"]
    assert f"# Tooler run {run['id']}" in transcript.text and "Command Executor" in transcript.text

    stored = json.loads((data_dir / "runs" / run["id"] / "run.json").read_text())
    assert stored["status"] == "completed" and len(stored["messages"]) == len(messages)
    assert client.post(f"/api/runs/{run['id']}/cancel").status_code == 409


def test_runs_need_an_api_key(client):
    response = client.post("/api/runs", json={"question": "What is 2 * 3?"})
    assert response.status_code == 400 and response.json()["error"]["code"] == "no_api_key"


def test_run_with_example_image(fake_engine, client, with_key):
    engine = fake_engine(scripted())
    run = start_run(client, image_id="example-baseball")
    assert run["image_url"] == "/api/examples/example-baseball/image"
    run = wait_for(lambda: finished(client, run["id"]))
    assert run["status"] == "completed"
    assert "(Image: examples/baseball.png)" in run["messages"][0]["content"]
    assert any(call["has_image"] for call in engine.calls)
    # The agents got the real path, but no server folder shows up in what the API returns.
    assert "/tooler/server/examples/" not in json.dumps(run)


def test_event_stream_replays_then_follows_live(fake_engine, client, with_key):
    gate = threading.Event()
    fake_engine(scripted(gate=gate))
    run = start_run(client)
    wait_for(lambda: client.get(f"/api/runs/{run['id']}").json()["message_count"] >= 2)
    threading.Timer(0.4, gate.set).start()  # release the agents while the stream is open

    response = client.get(f"/api/runs/{run['id']}/events?after=0")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache" and response.headers["x-accel-buffering"] == "no"
    events = parse_sse(response.text)
    messages = [e for e in events if e["event"] == "message"]
    assert [m["data"]["index"] for m in messages] == list(range(1, 8))  # no gaps, no duplicates
    assert all(m["id"] == str(m["data"]["index"]) for m in messages)
    assert any(e["event"] == "status" for e in events)
    assert events[-1]["event"] == "done" and events[-1]["data"]["status"] == "completed"
    assert events[-1]["data"]["message_count"] == 8

    replay = parse_sse(client.get(f"/api/runs/{run['id']}/events?after=5").text)
    assert [e["data"]["index"] for e in replay if e["event"] == "message"] == [6, 7]
    assert [e["event"] for e in replay][-1] == "done" and "status" not in [e["event"] for e in replay]
    full = parse_sse(client.get(f"/api/runs/{run['id']}/events").text)
    assert len([e for e in full if e["event"] == "message"]) == 8
    resumed = parse_sse(client.get(f"/api/runs/{run['id']}/events", headers={"Last-Event-ID": "6"}).text)
    assert [e["data"]["index"] for e in resumed if e["event"] == "message"] == [7]
    assert client.get("/api/runs/nope/events").status_code == 404


def test_event_stream_sends_pings(fake_engine, client, with_key, monkeypatch):
    monkeypatch.setattr(routes_runs, "PING_INTERVAL", 0.05)
    gate = threading.Event()
    fake_engine(scripted(gate=gate))
    run = start_run(client)
    threading.Timer(0.5, gate.set).start()
    text = client.get(f"/api/runs/{run['id']}/events").text
    assert ": ping" in text and parse_sse(text)[-1]["event"] == "done"


def test_cancel_queued_and_running_runs(fake_engine, client, with_key):
    gate = threading.Event()
    fake_engine(scripted(gate=gate, stop_after=99))
    client.patch("/api/admin/settings", json={"max_concurrent_runs": 1}, headers=with_key)
    try:
        first = start_run(client)
        second = start_run(client)
        assert second["status"] == "queued"
        wait_for(lambda: client.get(f"/api/runs/{first['id']}").json()["status"] == "running")

        cancelled = client.post(f"/api/runs/{second['id']}/cancel").json()
        assert cancelled["status"] == "cancelled" and cancelled["finished_at"]
        assert client.get(f"/api/runs/{second['id']}").json()["messages"][-1]["kind"] == "cancelled"
        assert client.post(f"/api/runs/{second['id']}/cancel").status_code == 409

        assert client.delete(f"/api/runs/{first['id']}", headers=with_key).status_code == 409
        assert client.post(f"/api/runs/{first['id']}/cancel").json()["status"] == "running"
    finally:
        gate.set()
    run = wait_for(lambda: finished(client, first["id"]))
    assert run["status"] == "cancelled"
    assert run["messages"][-1]["kind"] == "cancelled" and run["messages"][-1]["sender"] == "User"
    assert "result" not in [m["kind"] for m in run["messages"]]

    assert client.delete(f"/api/runs/{first['id']}").status_code == 401
    assert client.delete(f"/api/runs/{first['id']}", headers=with_key).status_code == 204
    assert client.get(f"/api/runs/{first['id']}").status_code == 404
    assert client.get("/api/runs").json()["total"] == 1


def test_queued_runs_start_when_a_slot_frees(fake_engine, client, with_key):
    gate = threading.Event()
    fake_engine(scripted(gate=gate))
    client.patch("/api/admin/settings", json={"max_concurrent_runs": 1}, headers=with_key)
    try:
        runs = [start_run(client) for _ in range(3)]
        assert [r["status"] for r in runs] == ["running", "queued", "queued"]
        client.patch("/api/admin/settings", json={"max_concurrent_runs": 2}, headers=with_key)
        wait_for(lambda: client.get(f"/api/runs/{runs[1]['id']}").json()["status"] == "running")
        assert client.get(f"/api/runs/{runs[2]['id']}").json()["status"] == "queued"
    finally:
        gate.set()
    for run in runs:
        assert wait_for(lambda: finished(client, run["id"]))["status"] == "completed"


def test_failed_run(fake_engine, client, with_key):
    fake_engine(scripted(fail=RuntimeError(f"engine exploded with {STORED_KEY}")))
    run = start_run(client)
    run = wait_for(lambda: finished(client, run["id"]))
    assert run["status"] == "failed" and "engine exploded" in run["error"]
    assert STORED_KEY not in json.dumps(run)
    last = run["messages"][-1]
    assert (last["sender"], last["recipient"], last["team"], last["kind"]) == ("System", "User", "System", "error")
    assert last["content"] == run["error"]


def test_restart_marks_unfinished_runs_and_jobs_failed(make_client, data_dir):
    first = make_client()
    record = Run(id="0123456789abcdef", question="Unfinished?", image_id=None, model="gpt-4o", tools=["Multiplier_Tool"],
                 max_steps=10, max_time=300, share_verifier_feedback=False, source="app",
                 created_at="2026-12-16T10:00:00Z", created_ts=1.0, status="running",
                 started_at="2026-12-16T10:00:01Z").record()
    write_json(data_dir / "runs" / record["id"] / "run.json", record)
    write_json(data_dir / "jobs" / "fedcba9876543210" / "job.json",
               {"id": "fedcba9876543210", "kind": "benchmark", "params": {}, "created_at": "2026-12-16T10:00:00Z",
                "status": "running", "progress": {"done": 1, "total": 4}})
    first.close()

    client = make_client()
    run = client.get(f"/api/runs/{record['id']}").json()
    assert run["status"] == "failed" and run["error"] == STOPPED_MESSAGE and run["finished_at"]
    assert run["messages"][-1]["kind"] == "error"
    admin = auth(setup_admin(client))
    job = client.get("/api/admin/jobs/fedcba9876543210", headers=admin).json()
    assert job["status"] == "failed" and "server stopped" in job["error"]
    assert job["progress"] == {"done": 1, "total": 4}


# --------------------------------------------------------------------------- #
# Admin tool runner, jobs, usage
# --------------------------------------------------------------------------- #
def test_admin_tool_runner(client, admin):
    response = client.post("/api/admin/tools/Multiplier_Tool/run", json={"arguments": {"a": 4, "b": 5}}, headers=admin)
    body = response.json()
    assert body["ok"] is True and body["result"] == 20 and body["error"] is None and body["elapsed_ms"] >= 0
    assert len(body["files"]) == 1 and body["files"][0].startswith("/api/admin/tool-runs/")
    assert client.get(body["files"][0]).status_code == 401
    token = admin["Authorization"].split()[1]
    image = client.get(f"{body['files'][0]}?token={token}")
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"

    bad = client.post("/api/admin/tools/Multiplier_Tool/run", json={"arguments": {"c": 1}}, headers=admin)
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "bad_request"
    assert client.post("/api/admin/tools/Nope_Tool/run", json={}, headers=admin).status_code == 404
    no_key = client.post("/api/admin/tools/Generalist_Solution_Generator_Tool/run",
                         json={"arguments": {"prompt": "hi"}}, headers=admin)
    assert no_key.json()["error"]["code"] == "no_api_key"
    assert client.get("/api/admin/tool-runs/..%2F..%2Fsettings.json/files/x?token=" + token).status_code == 404


def test_admin_can_turn_tools_off_for_web_runs(fake_engine, client, with_key, monkeypatch):
    # With the local runner the Python tool runs model-written code on the server, so it starts switched off.
    monkeypatch.setenv("TOOLER_PYTHON_RUNNER", "local")
    config = client.get("/api/config").json()
    python = next(t for t in config["tools"] if t["name"] == "Python_Code_Generator_Tool")
    assert python["available"] is False and python["disabled_by_admin"] is True
    assert python["unavailable_reason"] == "Turned off by the admin"
    examples = client.get("/api/examples").json()
    assert all("Python_Code_Generator_Tool" not in (e["tools"] or []) for e in examples)
    assert client.get("/api/admin/settings", headers=with_key).json()["disabled_tools"] == ["Python_Code_Generator_Tool"]

    fake_engine(scripted())
    response = client.patch("/api/admin/settings", json={"disabled_tools": ["Multiplier_Tool"]}, headers=with_key)
    assert response.status_code == 200 and response.json()["disabled_tools"] == ["Multiplier_Tool"]
    refused = client.post("/api/runs", json={"question": "2 * 3?", "tools": ["Multiplier_Tool"]})
    assert refused.status_code == 400 and refused.json()["error"]["code"] == "unknown_tool"
    # The admin can still try the tool by hand.
    tried = client.post("/api/admin/tools/Multiplier_Tool/run", json={"arguments": {"a": 2, "b": 3}}, headers=with_key)
    assert tried.json()["result"] == 6

    assert client.patch("/api/admin/settings", json={"disabled_tools": ["Nope_Tool"]},
                        headers=with_key).json()["error"]["code"] == "unknown_tool"
    client.patch("/api/admin/settings", json={"disabled_tools": []}, headers=with_key)
    run = start_run(client)
    assert wait_for(lambda: finished(client, run["id"]))["status"] == "completed"


def test_benchmark_job_and_usage_report(fake_engine, client, with_key):
    def respond(text, fmt, has_image):
        USAGE.add("gpt-4o-mini", 50, 10)
        return "The expression is (1+1+1)*8 = 24."

    fake_engine(respond)
    benchmarks = client.get("/api/admin/benchmarks", headers=with_key).json()
    assert [b["task"] for b in benchmarks] == ["gameof24", "medqa", "mmlu-pro"]
    assert [b["title"] for b in benchmarks] == ["Game of 24", "MedQA", "MMLU-Pro"]
    assert benchmarks[0]["num_validation"] == 100 and benchmarks[0]["num_test"] == 200

    bad = client.post("/api/admin/jobs", json={"kind": "benchmark", "task": "gameof24", "method": "zero_shot",
                                               "split": "validation", "n": 500}, headers=with_key)
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "validation_error"
    unknown = client.post("/api/admin/jobs", json={"kind": "benchmark", "task": "chess", "method": "zero_shot",
                                                   "split": "validation", "n": 2}, headers=with_key)
    assert unknown.status_code == 400
    assert client.post("/api/admin/jobs", json={"kind": "dance"}, headers=with_key).status_code == 422

    created = client.post("/api/admin/jobs", json={"kind": "benchmark", "task": "gameof24", "method": "zero_shot",
                                                   "split": "validation", "n": 2, "model": "gpt-4o-mini"},
                          headers=with_key)
    assert created.status_code == 201, created.text
    job = created.json()
    assert job["params"]["tools"] == ["Python_Code_Generator_Tool", "Generalist_Solution_Generator_Tool"]
    assert job["params"]["workers"] == 2
    job = wait_for(lambda: (lambda j: j if j["status"] in ("completed", "failed", "cancelled") else None)(
        client.get(f"/api/admin/jobs/{job['id']}", headers=with_key).json()))
    assert job["status"] == "completed", job["error"]
    assert job["progress"] == {"done": 2, "total": 2} and job["accuracy"] == 50.0
    assert sorted((r["pid"], r["correct"]) for r in job["results"]) == [("0", True), ("1", False)]
    assert job["results"][0]["answer_preview"].startswith("The expression")
    assert job["summary"]["n"] == 2 and job["usage"]["calls"] == 2 and job["usage"]["cost_usd"] > 0
    assert any("Accuracy 50.0%" in line for line in job["log"])
    assert client.get("/api/admin/jobs", headers=with_key).json()[0]["id"] == job["id"]
    assert client.post(f"/api/admin/jobs/{job['id']}/cancel", headers=with_key).status_code == 409

    fake_engine(scripted())
    run = start_run(client)
    wait_for(lambda: finished(client, run["id"]))
    report = client.get("/api/admin/usage?days=7", headers=with_key).json()
    assert len(report["by_day"]) == 7 and report["by_day"][0]["runs"] == 0
    assert report["by_day"][-1]["runs"] == 1
    run_calls = client.get(f"/api/runs/{run['id']}").json()["usage"]["calls"]
    assert report["totals"]["calls"] == run_calls + 2
    assert report["by_model"][0]["model"] == "gpt-4o-mini"
    assert report["runs"] == {"total": 1, "completed": 1, "failed": 0, "cancelled": 0, "running": 0, "queued": 0}
    assert report["avg_steps"] == 1 and report["tool_usage"] == [{"tool": "Multiplier_Tool", "count": 1}]
    assert client.get("/api/admin/usage", headers=auth("bad.token")).status_code == 401


def test_optimize_job(fake_engine, client, with_key, data_dir):
    fake_engine(scripted())
    missing = client.post("/api/admin/jobs", json={"kind": "optimize", "task": "gameof24", "candidates": [], "n": 1},
                          headers=with_key)
    assert missing.status_code == 422
    created = client.post("/api/admin/jobs", json={"kind": "optimize", "task": "gameof24", "n": 1, "workers": 1,
                                                   "candidates": ["Multiplier_Tool", "Generalist_Solution_Generator_Tool"],
                                                   "max_steps": 2}, headers=with_key)
    assert created.status_code == 201, created.text
    job = created.json()
    assert job["kind"] == "optimize" and job["params"]["candidates"] == ["Multiplier_Tool"]
    assert job["params"]["base_tools"] == ["Generalist_Solution_Generator_Tool"] and job["params"]["max_steps"] == 2
    job = wait_for(lambda: (lambda j: j if j["status"] in ("completed", "failed", "cancelled") else None)(
        client.get(f"/api/admin/jobs/{job['id']}", headers=with_key).json()))
    assert job["status"] == "completed", job["error"]
    assert job["progress"] == {"done": 2, "total": 2}
    assert sorted(r["pid"] for r in job["results"]) == ["0 [+Multiplier_Tool]", "0 [base]"]
    assert job["summary"]["optimized_toolset"] == ["Generalist_Solution_Generator_Tool"]
    assert job["accuracy"] == job["summary"]["baseline_accuracy"] == 0
    assert (data_dir / "jobs" / job["id"] / "job.json").exists()
    assert any((data_dir / "jobs" / job["id"] / "cache").iterdir())  # tool outputs stay in the data dir


def test_benchmark_job_can_be_cancelled(fake_engine, client, with_key):
    gate = threading.Event()

    def respond(text, fmt, has_image):
        gate.wait(10)
        return "(1+1+1)*8"

    fake_engine(respond)
    try:
        job = client.post("/api/admin/jobs", json={"kind": "benchmark", "task": "gameof24", "method": "zero_shot",
                                                   "split": "validation", "n": 3, "workers": 1}, headers=with_key).json()
        wait_for(lambda: client.get(f"/api/admin/jobs/{job['id']}", headers=with_key).json()["status"] == "running")
        assert client.post(f"/api/admin/jobs/{job['id']}/cancel", headers=with_key).json()["status"] == "running"
    finally:
        gate.set()
    job = wait_for(lambda: (lambda j: j if j["status"] in ("completed", "failed", "cancelled") else None)(
        client.get(f"/api/admin/jobs/{job['id']}", headers=with_key).json()))
    assert job["status"] == "cancelled" and job["progress"]["done"] < 3 and job["progress"]["total"] == 3


# --------------------------------------------------------------------------- #
# Static files
# --------------------------------------------------------------------------- #
def test_static_files_and_spa_fallback(make_client, tmp_path):
    static = tmp_path / "static"
    (static / "admin").mkdir(parents=True)
    (static / "assets").mkdir()
    (static / "index.html").write_text("<html>user app</html>")
    (static / "admin" / "index.html").write_text("<html>admin app</html>")
    (static / "assets" / "app-1a2b3c.js").write_text("console.log(1)")
    (static / "favicon.svg").write_text("<svg></svg>")
    client = make_client(static_dir=static)

    for path in ("/", "/runs/abc123", "/history", "/about/"):
        response = client.get(path)
        assert response.text == "<html>user app</html>", path
        assert response.headers["cache-control"] == "no-cache"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "same-origin"
    for path in ("/admin", "/admin/", "/admin/settings", "/admin/setup?code=ABCD-EFGH"):
        assert client.get(path).text == "<html>admin app</html>", path
    asset = client.get("/assets/app-1a2b3c.js")
    assert asset.status_code == 200 and "immutable" in asset.headers["cache-control"]
    assert client.get("/favicon.svg").status_code == 200
    missing = client.get("/assets/missing.js")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"
    assert client.get("/api/whatever").json()["error"]["code"] == "not_found"
    assert client.head("/").status_code == 200
    not_allowed = client.post("/runs/abc")
    assert not_allowed.status_code == 405 and not_allowed.json()["error"]["code"] == "method_not_allowed"


def test_unbuilt_static_shows_build_instructions(make_client, tmp_path):
    client = make_client(static_dir=tmp_path / "empty")
    for path in ("/", "/admin"):
        response = client.get(path)
        assert response.status_code == 200 and "npm run build" in response.text
        assert response.headers["content-type"].startswith("text/html")


def test_serve_command_runs_uvicorn(monkeypatch, tmp_path):
    from tooler import cli
    from tooler.server import serve

    configs = []

    def fake_run(self, sockets=None):
        configs.append(self.config)
        self.started = True

    monkeypatch.setattr(serve.Server, "run", fake_run)
    assert cli.main(["serve", "--port", "8123", "--host", "0.0.0.0", "--data-dir", str(tmp_path / "d")]) == 0
    config = configs[0]
    assert config.app == "tooler.server.app:create_app" and config.factory is True
    assert config.port == 8123 and config.host == "0.0.0.0" and config.reload is False
    assert os.environ["TOOLER_PUBLIC_URL"] == "http://127.0.0.1:8123"
    assert os.environ["TOOLER_HOME"] == str(tmp_path / "d")


def test_event_streams_end_when_the_server_stops(fake_engine, client, with_key):
    from tooler.server import serve

    gate = threading.Event()
    fake_engine(scripted(gate=gate))
    run = start_run(client)
    threading.Timer(0.3, serve.STOPPING.set).start()
    try:
        text = client.get(f"/api/runs/{run['id']}/events").text
    finally:
        serve.STOPPING.clear()
        gate.set()
    events = parse_sse(text)
    assert events and events[-1]["event"] != "done"
    wait_for(lambda: finished(client, run["id"]))
