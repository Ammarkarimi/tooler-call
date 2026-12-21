"""Offline tests for GitHub_Tool (snapshot download, checks, review merge, agent loop) and the Python sandbox."""

import io
import json
import tarfile
import time
from types import SimpleNamespace

import pytest

from tooler.agents.executor import CommandExecutor
from tooler import BaseTool, Toolbox
from tooler.tools import BUILTIN_TOOLS
from tooler.tools import github as github_module
from tooler.tools import github_audit as audit
from tooler.tools.base import time_left
from tooler.tools.github import AUDIT_INTENT, AuditReview, GitHub_Tool, ReviewIssue, compose_report, locate_quote
from tooler.tools.github_api import (GitHubClient, GitHubError, Snapshot, RepoFile, SnapshotCache, download_snapshot,
                                     find_repo_url, list_matching, parse_repo)
from tooler.tools import python_code_generator as python_module
from tooler.tools.python_code_generator import Python_Code_Generator_Tool

COMMIT = "0123456789abcdef0123456789abcdef01234567"


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
class FakeResponse:
    def __init__(self, status=200, data=None, body=b"", headers=None, url=""):
        self.status_code, self._data, self.headers, self.url = status, data, headers or {}, url
        self.raw = io.BytesIO(body)
        self.content = body
        self.text = body.decode("utf-8", "replace") if body else json.dumps(data)
        self.reason = "OK" if status < 400 else "Error"
        self.closed = False

    def json(self):
        return self._data

    def close(self):
        self.closed = True

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeSession:
    """Routes GET requests by URL prefix; records what was asked."""

    def __init__(self, routes):
        self.routes, self.requests, self.headers = routes, [], {}

    def get(self, url, params=None, headers=None, timeout=None, stream=False):
        self.requests.append((url, params, headers or {}))
        for prefix, response in self.routes.items():
            if url.startswith(prefix):
                return response() if callable(response) else response
        return FakeResponse(404, {"message": "Not Found"}, url=url)


def make_archive(files, root="owner-repo-0123456", commit=COMMIT):
    """A gzipped tar like GitHub's: one top-level folder, the commit in the global pax header."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT,
                      pax_headers={"comment": commit}) as archive:
        folder = tarfile.TarInfo(root)
        folder.type = tarfile.DIRTYPE
        archive.addfile(folder)
        for path, content in files.items():
            data = content if isinstance(content, bytes) else content.encode()
            info = tarfile.TarInfo(f"{root}/{path}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def snapshot_of(files, owner="octo", name="demo"):
    snap = Snapshot(owner, name, "main", commit=COMMIT)
    for path, text in files.items():
        snap.files[path] = RepoFile(path, len(text), text)
    return snap


def client_with(routes, token=""):
    client = GitHubClient(token=token, time_left=lambda: 60.0)
    client.session = FakeSession(routes)
    return client


# Token-shaped test values are built at run time so the repository holds no secret-looking literals.
FAKE_AWS_KEY = "AKIA" + "Z7QW" * 4
FAKE_GITHUB_TOKEN = "ghp_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6"


# --------------------------------------------------------------------------- #
# Parsing and routing
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text,expected", [
    ("psf/requests", ("psf", "requests")),
    ("https://github.com/psf/requests.git", ("psf", "requests")),
    ("git@github.com:psf/requests.git", ("psf", "requests")),
    ("https://github.com/psf/requests/tree/main/src", ("psf", "requests")),
    ("hello world", None),
    ("a/b/c", None),
    ("", None),
    (None, None),
])
def test_parse_repo(text, expected):
    assert parse_repo(text) == expected


def test_find_repo_url_ignores_non_repository_pages():
    assert find_repo_url("see https://github.com/fastapi/fastapi/pull/3") == ("fastapi", "fastapi")
    assert find_repo_url("browse https://github.com/topics/python") is None
    assert find_repo_url("just psf/requests") is None  # too ambiguous without a URL


@pytest.mark.parametrize("query,audit_mode", [
    ("Find the flaws in this repo", True),
    ("Is this repository safe? Check for security problems.", True),
    ("Review the code and find bugs", True),
    ("Analyze this repository", True),
    ("Summarize the last 5 commits", False),
    ("Who are the top contributors?", False),
])
def test_audit_intent(query, audit_mode):
    assert bool(AUDIT_INTENT.search(query)) is audit_mode


def test_list_matching_supports_folders_and_globs():
    paths = ["src/a.py", "src/sub/b.ts", "README.md", "tests/test_a.py"]
    assert list_matching(paths, "src") == ["src/a.py", "src/sub/b.ts"]
    assert list_matching(paths, "*.py") == ["src/a.py", "tests/test_a.py"]
    assert list_matching(paths, "") == paths


def test_registered_as_a_builtin_tool():
    assert GitHub_Tool in BUILTIN_TOOLS
    toolbox = Toolbox(["GitHub_Tool"], model_string="gpt-4o")
    card = toolbox.toolbox_metadata["GitHub_Tool"]
    assert set(card["input_types"]) == {"query", "repo", "mode"}


# --------------------------------------------------------------------------- #
# REST client
# --------------------------------------------------------------------------- #
def test_client_explains_the_rate_limit_and_counts_calls():
    limited = FakeResponse(403, {"message": "API rate limit exceeded"},
                           headers={"x-ratelimit-limit": "60", "x-ratelimit-remaining": "0",
                                    "x-ratelimit-reset": str(int(time.time()) + 600)})
    client = client_with({"https://api.github.com/repos/": limited})
    with pytest.raises(GitHubError) as error:
        client.get("/repos/octo/demo")
    assert "rate limit" in str(error.value) and "GITHUB_TOKEN" in str(error.value)
    assert client.calls == 1 and client.rate["remaining"] == 0


def test_client_refuses_private_repositories(monkeypatch):
    monkeypatch.delenv("TOOLER_GITHUB_ALLOW_PRIVATE", raising=False)
    client = client_with({"https://api.github.com/repos/octo/secret": FakeResponse(200, {"private": True})})
    with pytest.raises(GitHubError, match="private"):
        client.repo("octo", "secret")


def test_token_is_sent_to_the_api_only():
    client = client_with({"https://api.github.com/": FakeResponse(200, {"ok": True}),
                          "https://raw.githubusercontent.com/": FakeResponse(200, body=b"hi")}, token="t0ken")
    client.get("/rate_limit")
    from tooler.tools.github_api import fetch_raw_file
    assert fetch_raw_file(client, "octo", "demo", "main", "README.md") == "hi"
    (api_url, _, api_headers), (raw_url, _, raw_headers) = client.session.requests
    assert api_headers.get("Authorization") == "Bearer t0ken"
    assert "Authorization" not in raw_headers


# --------------------------------------------------------------------------- #
# Snapshot download
# --------------------------------------------------------------------------- #
def test_download_snapshot_reads_text_and_skips_binary_and_vendored_files():
    archive = make_archive({
        "app.py": "print('hi')\n",
        "img.png": b"\x89PNG\x00\x00binary",
        "node_modules/lib/index.js": "module.exports = 1\n",
        "docs/guide.md": "# Guide\n",
    })
    client = client_with({"https://codeload.github.com/octo/demo/tar.gz/main": lambda: FakeResponse(200, body=archive)})
    snap = download_snapshot(client, "octo", "demo", "main")
    assert snap.commit == COMMIT and not snap.truncated
    assert snap.read("app.py") == "print('hi')\n"
    assert snap.files["img.png"].binary and snap.read("img.png") is None
    assert "node_modules/lib/index.js" in snap.files and snap.read("node_modules/lib/index.js") is None
    assert client.calls == 0  # codeload archives do not use the API rate limit
    assert snap.blob_url("app.py", 3) == f"https://github.com/octo/demo/blob/{COMMIT}/app.py#L3"


def test_download_snapshot_stops_at_the_size_limit_and_says_so():
    archive = make_archive({f"f{i}.txt": ("x" * 2000 + str(i)) * 20 for i in range(40)})
    client = client_with({"https://codeload.github.com/": lambda: FakeResponse(200, body=archive)})
    snap = download_snapshot(client, "octo", "demo", "main", max_archive_bytes=len(archive) // 3)
    assert snap.truncated and "larger than" in snap.reason


def test_download_snapshot_reports_missing_repositories():
    client = client_with({})
    with pytest.raises(GitHubError, match="does not exist"):
        download_snapshot(client, "octo", "missing", "HEAD")


def test_snapshot_cache_downloads_once():
    archive = make_archive({"a.py": "x = 1\n"})
    client = client_with({"https://codeload.github.com/": lambda: FakeResponse(200, body=archive)})
    cache = SnapshotCache(size=2)
    first = cache.get(client, "octo", "demo", "main")
    assert cache.get(client, "Octo", "Demo", "main") is first
    assert len(client.session.requests) == 1


# --------------------------------------------------------------------------- #
# Automated checks
# --------------------------------------------------------------------------- #
def test_secrets_are_found_and_masked_in_the_report():
    snap = snapshot_of({
        "config.py": f'AWS_KEY = "{FAKE_AWS_KEY}"\nTOKEN = "{FAKE_GITHUB_TOKEN}"\n',
        "settings.py": 'password = "Tr0ub4dor&3xq"\n',
        "example.py": 'api_key = "your-api-key-here"\n',
        ".env": "DATABASE_PASSWORD=hunter22\n",
        ".env.example": "DATABASE_PASSWORD=\n",
    })
    findings = []
    audit.check_secrets(snap, findings)
    titles = {(f.path, f.title) for f in findings}
    assert ("config.py", "AWS access key ID in the code") in titles
    assert ("config.py", "GitHub token in the code") in titles or any("GitHub" in t for _, t in titles)
    assert ("settings.py", "Possible hard-coded password") in titles
    assert ".env" in {f.path for f in findings} and ".env.example" not in {f.path for f in findings}
    assert "example.py" not in {f.path for f in findings}  # placeholders are not secrets
    for finding in findings:
        assert FAKE_AWS_KEY not in finding.evidence and FAKE_GITHUB_TOKEN not in finding.evidence
        assert "Tr0ub4dor&3xq" not in finding.evidence


def test_keys_in_test_fixtures_are_low_and_marked_for_review():
    key = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"
    snap = snapshot_of({"tests/certs/server.key": key, "deploy/server.key": key,
                        "tests/test_apps/.env": "FOO=bar\n"})
    findings = []
    audit.check_secrets(snap, findings)
    by_path = {f.path: f for f in findings}
    assert by_path["deploy/server.key"].severity == "critical"
    assert by_path["tests/certs/server.key"].severity == "low" and by_path["tests/certs/server.key"].needs_review
    assert by_path["tests/test_apps/.env"].severity == "low"


def test_workflow_injection_and_pwn_request_are_flagged():
    workflow = """name: ci
on:
  pull_request_target:
  issues:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha }}
      - uses: someone/action@main
      - run: |
          echo "Title: ${{ github.event.issue.title }}"
"""
    findings = []
    audit.check_workflows(snapshot_of({".github/workflows/ci.yml": workflow}), False, findings)
    titles = [f.title for f in findings]
    assert "Workflow runs pull-request code with repository secrets" in titles
    assert "Script injection in a workflow" in titles
    assert "Third-party actions pinned to a branch" in titles
    assert "Workflows without a permissions block" in titles
    injection = next(f for f in findings if f.title == "Script injection in a workflow")
    assert injection.severity == "high" and injection.line == 14


def test_safe_workflow_has_no_ci_findings():
    workflow = """on: [push, pull_request]
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo "${{ github.sha }}"
"""
    findings = []
    audit.check_workflows(snapshot_of({".github/workflows/test.yml": workflow}), False, findings)
    assert findings == []


def test_code_rules_skip_tests_and_comments():
    findings = []
    snap = snapshot_of({
        "app/db.py": "def find(name):\n    cursor.execute(f\"SELECT * FROM users WHERE name = '{name}'\")\n",
        "app/run.py": "import subprocess\n# subprocess.call(cmd, shell=True)\n",
        "tests/test_db.py": "cursor.execute(f\"SELECT * FROM t WHERE id = {x}\")\n",
    })
    audit.check_code(snap, findings)
    paths = {f.path for f in findings if f.category == "code"}
    assert "app/db.py" in paths
    assert "tests/test_db.py" not in paths and "app/run.py" not in paths


def test_dependencies_are_parsed_from_lockfiles():
    snap = snapshot_of({
        "requirements.txt": "requests==2.19.0\nflask>=2.0\nDjango[argon2]==3.2.1  # pinned\n",
        "package-lock.json": json.dumps({"packages": {"": {"name": "app"},
                                                      "node_modules/lodash": {"version": "4.17.15"},
                                                      "node_modules/@scope/pkg": {"version": "1.0.0"}}}),
        "go.mod": "module x\n\nrequire (\n\tgithub.com/gin-gonic/gin v1.6.0\n)\n",
        "node_modules/x/requirements.txt": "ignored==1.0\n",
    })
    deps = {(d.ecosystem, d.name, d.version) for d in audit.parse_dependencies(snap)}
    assert deps == {("PyPI", "requests", "2.19.0"), ("PyPI", "Django", "3.2.1"), ("npm", "lodash", "4.17.15"),
                    ("npm", "@scope/pkg", "1.0.0"), ("Go", "github.com/gin-gonic/gin", "v1.6.0")}


def test_vulnerabilities_come_from_osv():
    class OSV:
        def post(self, url, json=None, headers=None, timeout=None):
            results = [{"vulns": [{"id": "GHSA-aaaa"}]} if q["package"]["name"] == "lodash" else {}
                       for q in json["queries"]]
            return FakeResponse(200, {"results": results})

        def get(self, url, headers=None, timeout=None):
            return FakeResponse(200, {"id": "GHSA-aaaa", "summary": "Prototype pollution", "aliases": ["CVE-1"],
                                      "database_specific": {"severity": "HIGH"},
                                      "affected": [{"package": {"name": "lodash"},
                                                    "ranges": [{"events": [{"introduced": "0"},
                                                                           {"fixed": "4.17.21"}]}]}]})

    deps = [audit.Dependency("npm", "lodash", "4.17.15", "package-lock.json"),
            audit.Dependency("npm", "left-pad", "1.3.0", "package-lock.json")]
    findings = []
    info = audit.check_vulnerabilities(deps, lambda: 60.0, findings, OSV())
    assert info["checked"] and info["vulnerable_packages"] == 1
    (finding,) = findings
    assert finding.category == "dependency" and "lodash" in finding.title and "4.17.21" in finding.detail


def test_hygiene_notes_missing_license_tests_and_ci():
    findings = []
    stats = {"source_files": 3, "source_lines": 300}
    audit.check_hygiene(snapshot_of({"main.py": "print(1)\n", "README.md": "# Demo\n"}),
                        {"description": "demo", "pushed_at": "2026-12-01T00:00:00Z"}, stats, findings)
    titles = " ".join(f.title.lower() for f in findings)
    assert "no license" in titles and "no automated tests" in titles and "continuous integration" in titles


# --------------------------------------------------------------------------- #
# Review merge and report
# --------------------------------------------------------------------------- #
def test_locate_quote_finds_real_code_only():
    text = "a = 1\nquery = f\"SELECT * FROM t WHERE id={x}\"\nb = 2\n"
    assert locate_quote(text, 'query = f"SELECT * FROM t WHERE id={x}"', 9) == 2
    assert locate_quote(text, "  2| query = f\"SELECT * FROM t WHERE id={x}\"", 0) == 2  # numbered listing
    assert locate_quote(text, "os.system(user_input)", 2) == 0
    assert locate_quote(None, "anything here", 1) == 0


def test_merge_keeps_facts_drops_reviewed_false_alarms_and_unverifiable_claims():
    snap = snapshot_of({"app.py": "import os\nos.system('ls ' + name)\nprint('ok')\n"})
    fact = audit.Finding("low", "hygiene", "No license", detail="")
    judgment = audit.Finding("medium", "secret", "Possible hard-coded secret", "app.py", 3, needs_review=True)
    findings = [judgment, fact]
    review = AuditReview(summary="s", false_positives=[1, 2], strengths=[], next_steps=[], issues=[
        ReviewIssue(severity="high", category="security", title="Shell injection", path="app.py", line=2,
                    code="os.system('ls ' + name)", explanation="name reaches a shell", fix="use subprocess.run([..])"),
        ReviewIssue(severity="high", category="bug", title="Invented", path="app.py", line=1,
                    code="eval(request.args['x'])", explanation="not in the file", fix="-"),
    ])
    merged, dropped = GitHub_Tool._merge(snap, findings, findings, review)
    titles = [f.title for f in merged]
    assert dropped == 1 and "Possible hard-coded secret" not in titles
    assert "No license" in titles  # facts cannot be dismissed
    assert "Shell injection" in titles and "Invented" not in titles
    injected = next(f for f in merged if f.title == "Shell injection")
    assert injected.source == "review" and injected.line == 2


def test_report_links_findings_and_marks_ai_review():
    snap = snapshot_of({"app.py": "x\n"})
    findings = [audit.Finding("high", "security", "Shell injection", "app.py", 2, detail="d", source="review"),
                audit.Finding("low", "hygiene", "No license")]
    review = AuditReview(summary="A small demo.", false_positives=[], issues=[], strengths=["Short"],
                         next_steps=["Add a license"])
    report = compose_report(snap, {"stargazers_count": 3, "language": "Python"}, findings, review,
                            {"files": 1, "source_files": 1, "source_lines": 1}, 0, ["Note one."])
    assert f"https://github.com/octo/demo/blob/{COMMIT}/app.py#L2" in report
    assert "(AI review)" in report and "A small demo." in report and "Note one." in report


# --------------------------------------------------------------------------- #
# The tool end to end, with fake GitHub and OpenAI
# --------------------------------------------------------------------------- #
def completion(message=None, parsed=None):
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
    msg = message or SimpleNamespace(content="", tool_calls=None, parsed=parsed)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


def tool_call(call_id, name, args):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


class FakeChat:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.completions = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.replies.pop(0)

    parse = create


def install_fakes(monkeypatch, tool, replies, files, meta=None):
    chat = FakeChat(replies)
    tool._client = lambda timeout: SimpleNamespace(chat=chat)
    snap = snapshot_of(files)
    monkeypatch.setattr(github_module.SNAPSHOTS, "get", lambda client, owner, name, ref="HEAD": snap)
    monkeypatch.setattr(GitHubClient, "repo", lambda self, owner, name: dict(
        meta or {"full_name": f"{owner}/{name}", "default_branch": "main", "description": "demo",
                 "stargazers_count": 1, "language": "Python"}))
    monkeypatch.setattr(audit, "check_vulnerabilities",
                        lambda deps, time_left, findings, session=None: {"dependencies": len(deps),
                                                                          "vulnerable_packages": 0, "checked": True})
    return chat


def test_audit_mode_runs_checks_and_the_review(monkeypatch):
    tool = GitHub_Tool(model_string="gpt-4o")
    review = AuditReview(summary="Demo app.", false_positives=[], strengths=["Small"], next_steps=["Fix it"], issues=[
        ReviewIssue(severity="high", category="security", title="Admin check accepts lookalike names", path="auth.py",
                    line=2, code="return user.role == 'admin' or user.name.startswith('adm')", explanation="e",
                    fix="f"),
        ReviewIssue(severity="high", category="security", title="Shell injection", path="app.py", line=2,
                    code="os.system('ls ' + name)", explanation="e", fix="f")])
    chat = install_fakes(monkeypatch, tool, [completion(parsed=review)], {
        "app.py": "import os\nos.system('ls ' + name)\n", "README.md": "# Demo\n",
        "auth.py": "def is_admin(user):\n    return user.role == 'admin' or user.name.startswith('adm')\n"})
    result = tool.execute(query="Find security flaws", repo="https://github.com/octo/demo")
    assert result["repository"] == "octo/demo" and result["commit"] == COMMIT
    assert result["counts"]["high"] == 1 and "Admin check accepts lookalike names" in result["answer"]
    # The rules already flag os.system on that line, so the reviewer's duplicate is not added again.
    assert "Shell injection" not in result["answer"] and "os.system" in result["answer"]
    assert chat.calls[0]["model"] == github_module.REVIEW_MODEL  # the dedicated review model
    assert chat.calls[0]["response_format"] is AuditReview


def test_review_falls_back_to_the_run_model(monkeypatch):
    import httpx
    import openai

    tool = GitHub_Tool(model_string="gpt-4o")
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    missing = openai.NotFoundError("no such model", response=httpx.Response(404, request=request), body=None)
    review = AuditReview(summary="ok", false_positives=[], issues=[], strengths=[], next_steps=[])

    class Chat(FakeChat):
        def create(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs["model"] == github_module.REVIEW_MODEL:
                raise missing
            return completion(parsed=review)
        parse = create

    chat = Chat([])
    install_fakes(monkeypatch, tool, [], {"app.py": "print(1)\n"})
    tool._client = lambda timeout: SimpleNamespace(chat=chat)
    result = tool.execute(query="audit", repo="octo/demo", mode="audit")
    assert [c["model"] for c in chat.calls] == [github_module.REVIEW_MODEL, "gpt-4o"]
    assert "ok" in result["answer"]


def test_ask_mode_calls_functions_then_answers(monkeypatch):
    tool = GitHub_Tool(model_string="gpt-4o")
    first = SimpleNamespace(content="", tool_calls=[
        tool_call("c1", "search_code", {"repo": "octo/demo", "query": "def login"}),
        tool_call("c2", "nope", {}),
    ])
    final = SimpleNamespace(content="Login is in `auth.py` line 2.", tool_calls=None)
    chat = install_fakes(monkeypatch, tool, [completion(first), completion(final)],
                         {"auth.py": "import hmac\ndef login(user, password):\n    return True\n"})
    result = tool.execute(query="Where is login implemented?", repo="octo/demo")
    assert result["answer"] == "Login is in `auth.py` line 2."
    assert result["steps"][0].startswith("search_code(")
    tool_messages = [m for m in chat.calls[1]["messages"] if m["role"] == "tool"]
    found = json.loads(tool_messages[0]["content"])
    assert "auth.py" in json.dumps(found) and "Unknown function" in tool_messages[1]["content"]
    assert chat.calls[0]["tools"] and chat.calls[0]["model"] == "gpt-4o"


def test_bad_repository_and_missing_repository_errors():
    tool = GitHub_Tool(model_string="gpt-4o")
    assert "not a GitHub repository" in tool.execute(query="audit", repo="not a repo")["error"]
    assert "Which repository" in tool.execute(query="find flaws", mode="audit")["error"]


# --------------------------------------------------------------------------- #
# Executor deadline
# --------------------------------------------------------------------------- #
class Clock_Tool(BaseTool):
    def __init__(self):
        super().__init__(tool_name="Clock_Tool", tool_description="Time left", input_types={})

    def execute(self):
        return time_left(-1.0)


def test_executor_tells_tools_their_deadline(tmp_path):
    executor = CommandExecutor(Toolbox(["Clock_Tool"], extra_tools=[Clock_Tool]), root_cache_dir=str(tmp_path),
                               max_time=30)
    (left,) = executor.execute_tool_command("Clock_Tool", "[{}]")
    assert 25 < left <= 30
    assert time_left(-1.0) == -1.0  # outside a tool call there is no deadline


# --------------------------------------------------------------------------- #
# Python sandbox runner
# --------------------------------------------------------------------------- #
class FakeResponses:
    def __init__(self, fail_first=False):
        self.calls, self.fail_first = [], fail_first

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_first and len(self.calls) == 1:
            raise RuntimeError("container expired")
        cell = SimpleNamespace(type="code_interpreter_call", code="print(sum(i*i for i in range(1, 10, 2)))",
                               container_id="cntr_1", outputs=[SimpleNamespace(type="logs", logs="165\n")])
        note = SimpleNamespace(type="container_file_citation", container_id="cntr_1", file_id="file_1",
                               filename="chart.png")
        message = SimpleNamespace(type="message", content=[SimpleNamespace(annotations=[note])])
        return SimpleNamespace(output=[cell, message], usage=SimpleNamespace(input_tokens=50, output_tokens=20),
                               output_text="The sum is 165. [chart](sandbox:/mnt/data/chart.png)")


def sandbox_tool(tmp_path, responses):
    files = SimpleNamespace(content=SimpleNamespace(
        retrieve=lambda file_id, container_id: SimpleNamespace(read=lambda: b"\x89PNG fake")))
    client = SimpleNamespace(responses=responses, containers=SimpleNamespace(files=files))
    tool = Python_Code_Generator_Tool(model_string="gpt-4o")
    tool.set_custom_output_dir(str(tmp_path / "run"))
    tool._client = lambda timeout: client
    return tool


def test_sandbox_runner_runs_code_at_openai_and_saves_images(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLER_PYTHON_RUNNER", "sandbox")
    python_module._containers.clear()
    responses = FakeResponses()
    tool = sandbox_tool(tmp_path, responses)
    assert tool.runner == "sandbox"
    result = tool.execute(query="Sum the squares of the odd numbers below 10")
    assert result["printed_output"] == "165" and "165" in result["result"]
    assert "sandbox:" not in result["result"]  # links into the sandbox are removed
    assert result["runner"].startswith("sandbox") and result["files"][0].endswith("chart.png")
    assert (tmp_path / "run" / "chart.png").read_bytes() == b"\x89PNG fake"
    request = responses.calls[0]
    assert request["tools"][0]["type"] == "code_interpreter" and request["tools"][0]["container"] == {"type": "auto"}

    tool.execute(query="again")  # the same run reuses its container
    assert responses.calls[1]["tools"][0]["container"] == "cntr_1"


def test_sandbox_runner_starts_a_new_container_when_the_old_one_expired(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLER_PYTHON_RUNNER", "sandbox")
    python_module._containers.clear()
    tool = sandbox_tool(tmp_path, FakeResponses())
    tool.execute(query="first")
    tool._client = sandbox_tool(tmp_path, FakeResponses(fail_first=True))._client
    responses = tool._client(1).responses
    result = tool.execute(query="second")
    assert "error" not in result
    assert [c["tools"][0]["container"] for c in responses.calls] == ["cntr_1", {"type": "auto"}]


def test_runner_choice(monkeypatch):
    monkeypatch.delenv("TOOLER_PYTHON_RUNNER", raising=False)
    python_module.set_default_runner("local")
    assert python_module.current_runner() == "local"
    monkeypatch.setenv("TOOLER_PYTHON_RUNNER", "sandbox")
    assert python_module.current_runner() == "sandbox"
    python_module.set_default_runner("sandbox", force=True)
    monkeypatch.setenv("TOOLER_PYTHON_RUNNER", "local")
    assert python_module.current_runner() == "sandbox"  # serverless hosting cannot opt back into local code
    with pytest.raises(ValueError):
        python_module.set_default_runner("docker")
