"""Offline tests for the software engineering tools: Code_Runner, Package_Intelligence, Static_Analysis,
StackOverflow_Search, Diagram_Generator and GitHub_Tool's pull request review."""

import io
import re
import tarfile
from types import SimpleNamespace

import pytest
import requests

from tooler.tools import diagram, github_review, packages, sandbox, stackoverflow
from tooler.tools import github as github_module
from tooler.tools.code_runner import Code_Runner_Tool, file_name_for, guess_language
from tooler.tools.diagram import DiagramFix, DiagramSource, Diagram_Generator_Tool, detect_language, repair_dot
from tooler.tools.github import GitHub_Tool, PullRequestReview, ReviewIssue
from tooler.tools.github_api import GitHubClient
from tooler.tools.github_audit import Finding
from tooler.tools.github_review import FileChange, find_pull_request, parse_patch, render_change
from tooler.tools.packages import Package_Intelligence_Tool, parse_spec, python_range_dependencies, split_specs
from tooler.tools.stackoverflow import StackOverflow_Search_Tool, clean_query, html_to_text
from tooler.tools.static_analysis import Static_Analysis_Tool, ruff_binary, severity

from test_github_tool import COMMIT, FAKE_AWS_KEY, FakeChat, FakeResponse, client_with, completion, snapshot_of

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


# --------------------------------------------------------------------------- #
# A fake OpenAI client for the code-interpreter sandbox
# --------------------------------------------------------------------------- #
class FakeSandboxClient:
    """``turns``: one (cells, text) per response, cells being (code, printed output) pairs."""

    def __init__(self, turns):
        self.turns, self.requests, self.uploads, self.stored = list(turns), [], [], {}
        self.responses = SimpleNamespace(create=self._create)
        files = SimpleNamespace(create=self._upload, list=self._list,
                                content=SimpleNamespace(retrieve=self._retrieve))
        self.containers = SimpleNamespace(create=lambda **kwargs: SimpleNamespace(id="cntr_9"), files=files)

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        for path in re.findall(r"/mnt/data/diagram_\w+\.png", str(kwargs.get("input"))):
            self.stored[path] = PNG  # the render command "creates" its image
        cells, text = self.turns.pop(0)
        output = [SimpleNamespace(type="code_interpreter_call", code=code, container_id="cntr_9",
                                  outputs=[SimpleNamespace(type="logs", logs=logs)]) for code, logs in cells]
        output.append(SimpleNamespace(type="message", content=[SimpleNamespace(annotations=[])]))
        return SimpleNamespace(id=f"resp_{len(self.requests)}", output=output, output_text=text,
                               usage=SimpleNamespace(input_tokens=5, output_tokens=5))

    def _upload(self, container_id, file):
        name, data = file
        self.uploads.append((name, data))
        return SimpleNamespace(path=f"/mnt/data/abc123-{name}")

    def _list(self, container_id, order="desc", limit=50):
        return [SimpleNamespace(id=f"file_{i}", path=path) for i, path in enumerate(self.stored)]

    def _retrieve(self, file_id, container_id):
        data = list(self.stored.values())[int(file_id.split("_")[1])]
        return SimpleNamespace(read=lambda: data)


@pytest.fixture(autouse=True)
def fresh_sandbox(monkeypatch):
    sandbox._containers.clear()
    monkeypatch.delenv("TOOLER_SANDBOX_MODEL", raising=False)
    monkeypatch.delenv("TOOLER_KROKI_URL", raising=False)
    monkeypatch.delenv("STACKEXCHANGE_KEY", raising=False)
    yield
    sandbox._containers.clear()


# --------------------------------------------------------------------------- #
# Code_Runner_Tool
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("code,language", [
    ("package main\nfunc main() {}", "go"),
    ("public class Stats { public static void main(String[] a) {} }", "java"),
    ("#include <stdio.h>\nint main(){}", "c"),
    ("#include <vector>\nint main(){ std::vector<int> v; }", "cpp"),
    ("def f():\n    return 1", "python"),
])
def test_code_runner_guesses_the_language(code, language):
    assert guess_language(code) == language


def test_java_files_are_named_after_their_public_class():
    assert file_name_for("java", "public final class Stats {}") == "Stats.java"
    assert file_name_for("python", "x = 1") == "main.py"


def test_code_runner_uploads_the_code_and_continues_until_the_result(tmp_path):
    client = FakeSandboxClient([
        ([("setup()", "exit code: 0\n2")], "The program printed 2. Now I will write tests."),
        ([("run('python -m pytest -q')", "1 failed, 2 passed")], "RESULT: Found a bug: mean([]) divides by zero."),
    ])
    tool = Code_Runner_Tool(model_string="gpt-4o")
    tool.set_custom_output_dir(str(tmp_path))
    tool._client = lambda timeout: client
    result = tool.execute(task="Test this function", code="def mean(xs):\n    return sum(xs) / len(xs)\n")
    assert result["result"] == "Found a bug: mean([]) divides by zero."
    assert result["language"] == "python" and [s["output"] for s in result["steps"]] == ["exit code: 0\n2",
                                                                                        "1 failed, 2 passed"]
    name, data = client.uploads[0]
    assert name == "work.tar.gz"
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        assert archive.extractfile("main.py").read().decode().startswith("def mean")
    first, second = client.requests
    assert first["model"] == sandbox.SANDBOX_MODEL and first["tools"][0]["container"] == "cntr_9"
    assert "/mnt/data/abc123-work.tar.gz" in first["input"]  # the setup code uses the uploaded path
    assert second["previous_response_id"] == "resp_1"


def test_code_runner_needs_a_task_and_code():
    tool = Code_Runner_Tool(model_string="gpt-4o")
    assert "error" in tool.execute(task="", code="print(1)")
    assert "error" in tool.execute(task="run it")


# --------------------------------------------------------------------------- #
# Package_Intelligence_Tool
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text,expected", [
    ("requests", ("", "requests", "")),
    ("requests==2.19.0", ("", "requests", "2.19.0")),
    ("npm:lodash@4.17.15", ("npm", "lodash", "4.17.15")),
    ("@angular/core@17.0.1", ("", "@angular/core", "17.0.1")),
    ("pkg:pypi/django@4.2", ("pypi", "django", "4.2")),
    ("org.apache.logging.log4j:log4j-core:2.14.1", ("maven", "org.apache.logging.log4j:log4j-core", "2.14.1")),
    ("flask>=2.0", ("", "flask", "")),
    ("python 3.8", ("", "python", "3.8")),
])
def test_package_specs_are_parsed(text, expected):
    assert parse_spec(text) == expected


DEPS = packages.DEPSDEV
PACKAGE_ROUTES = {
    f"{DEPS}/systems/pypi/packages/requests": {
        "packageKey": {"name": "requests"},
        "versions": [{"versionKey": {"version": "2.19.0"}, "publishedAt": "2018-06-14T00:00:00Z"},
                     {"versionKey": {"version": "2.32.3"}, "publishedAt": "2024-05-29T00:00:00Z", "isDefault": True}]},
    f"{DEPS}/systems/pypi/packages/requests/versions/2.19.0": {
        "licenses": ["Apache-2.0"], "advisoryKeys": [{"id": "GHSA-x84v-xcm2-53pg"}]},
    f"{DEPS}/systems/pypi/packages/requests/versions/2.32.3": {"licenses": ["Apache-2.0"], "advisoryKeys": []},
    packages.OSV_VULN + "GHSA-x84v-xcm2-53pg": {
        "id": "GHSA-x84v-xcm2-53pg", "summary": "Insufficiently Protected Credentials", "aliases": ["CVE-2018-18074"],
        "database_specific": {"severity": "HIGH"},
        "affected": [{"package": {"name": "requests", "ecosystem": "PyPI"},
                      "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2.20.0"}]}]}]},
    f"{packages.EOL_API}/all.json": ["python", "nodejs"],
    f"{packages.EOL_API}/python.json": [
        {"cycle": "3.13", "releaseDate": "2024-10-07", "eol": "2029-10-31", "support": "2026-10-01",
         "latest": "3.13.9"},
        {"cycle": "3.8", "releaseDate": "2019-10-14", "eol": "2024-10-07", "support": "2021-05-03",
         "latest": "3.8.20"}],
}


@pytest.fixture
def fake_registries(monkeypatch):
    asked = []

    def get(self, url):
        asked.append(url)
        return PACKAGE_ROUTES.get(url)  # None: not found

    monkeypatch.setattr(packages.Http, "get", get)
    monkeypatch.setattr(packages, "_products", (0.0, []))
    return asked


def test_package_lookup_reports_vulnerabilities_and_the_smallest_fix(fake_registries):
    result = Package_Intelligence_Tool().execute(packages="requests==2.19.0")["results"][0]
    assert result["name"] == "requests" and result["ecosystem"] == "PyPI"
    assert result["version"] == "2.19.0" and result["latest_version"] == "2.32.3"
    assert result["licenses"] == ["Apache-2.0"]
    vuln = result["vulnerabilities"][0]
    assert vuln["cve"] == "CVE-2018-18074" and vuln["severity"] == "high" and vuln["fixed_in"] == "2.20.0"
    assert result["upgrade_to"] == "2.20.0"
    assert result["registry_page"] == "https://pypi.org/project/requests/"


def test_runtimes_get_their_support_dates(fake_registries):
    result = Package_Intelligence_Tool().execute(packages="python 3.8")["results"][0]
    assert result["lifecycle"]["cycle"]["status"] == "end of life"
    assert "3.13" in result["lifecycle"]["supported_cycles"]
    assert not any("/systems/" in url for url in fake_registries)  # a runtime is not looked up as a package


def test_unknown_packages_and_ecosystems_are_reported(fake_registries):
    tool = Package_Intelligence_Tool()
    assert "No package named" in tool.execute(packages="surely-not-a-package")["results"][0]["error"]
    assert "Unknown ecosystem" in tool.execute(packages="x", ecosystem="cobol")["error"]


@pytest.mark.parametrize("text,expected", [
    ("requests, flask==2.0; numpy", ["requests", "flask==2.0", "numpy"]),
    ("idna>=2.5,<4, urllib3>=1.26,<3", ["idna>=2.5,<4", "urllib3>=1.26,<3"]),
    ("PySocks>=1.5.6, !=1.5.7\ncertifi>=2023.5.7", ["PySocks>=1.5.6, !=1.5.7", "certifi>=2023.5.7"]),
])
def test_package_lists_keep_version_ranges_together(text, expected):
    assert split_specs(text) == expected


def test_python_ranges_are_read_at_the_lowest_version_they_allow():
    pyproject = """[project]
requires-python = ">=3.9"
dependencies = ["charset_normalizer>=2,<4", "idna>=2.5,<4", "certifi>=2023.5.7", "anything"]
"""
    assert python_range_dependencies(pyproject) == [("charset_normalizer", "2"), ("idna", "2.5"),
                                                    ("certifi", "2023.5.7")]
    assert python_range_dependencies("werkzeug (>=2.2)\nnumpy==1.2.*\nfoo<3") == [("werkzeug", "2.2"),
                                                                                  ("numpy", "1.2")]


def test_a_pyproject_with_ranges_is_checked_at_the_lowest_allowed_version(fake_registries):
    result = Package_Intelligence_Tool().execute(manifest='dependencies = ["requests>=2.19.0,<3"]',
                                                 manifest_name="pyproject.toml")
    assert result["dependencies_checked"] == 1
    assert "requests 2.19.0" in result["vulnerable"][0]["package"]
    assert "lowest version it allows" in result["note"]


# --------------------------------------------------------------------------- #
# Static_Analysis_Tool
# --------------------------------------------------------------------------- #
needs_ruff = pytest.mark.skipif(ruff_binary() is None, reason="Ruff is not installed")

RISKY = """import os, subprocess, yaml
def load(data, items=[]):
    items.append(eval(data))
    subprocess.run("ls " + data, shell=True)
    return yaml.load(data), undefined_name
"""


def test_severity_mapping():
    assert severity("F821") == severity("S602") == severity("syntax-error") == "high"
    assert severity("B006") == severity("S105") == "medium"
    assert severity("F401") == "low" and severity("UP006") == "style"


@needs_ruff
def test_static_analysis_finds_bugs_and_security_problems_in_code():
    result = Static_Analysis_Tool().execute(code=RISKY)
    rules = {f["rule"]: f for f in result["findings"]}
    assert {"F821", "S307", "S602", "S506", "B006", "F401"} <= set(rules)
    assert rules["S307"]["severity"] == "high" and rules["S307"]["line"] == 3
    assert rules["S307"]["source"] == "items.append(eval(data))"
    assert result["findings"][0]["severity"] == "high"  # most severe first
    assert result["summary"]["files_checked"] == 1 and result["summary"]["analyzer"].startswith("ruff")


@needs_ruff
def test_static_analysis_reports_syntax_errors_and_focus():
    result = Static_Analysis_Tool().execute(code="def f(:\n    pass\n")
    assert result["findings"][0]["rule"] == "syntax-error" and result["findings"][0]["severity"] == "high"
    security = Static_Analysis_Tool().execute(code=RISKY, focus="security")
    assert {f["rule"][0] for f in security["findings"]} == {"S"}
    assert "Unknown focus" in Static_Analysis_Tool().execute(code="x = 1", focus="everything")["error"]


@needs_ruff
def test_static_analysis_reads_repositories_and_skips_security_rules_in_tests(monkeypatch):
    test_file = "import subprocess\nsubprocess.run('x', shell=True)\n"
    snap = snapshot_of({"app/main.py": RISKY, "tests/test_main.py": test_file,
                        "README.md": "eval(", "ruff.toml": "lint.ignore = ['ALL']\n"})
    monkeypatch.setattr("tooler.tools.static_analysis.SNAPSHOTS.get", lambda client, owner, name, ref="HEAD": snap)
    monkeypatch.setattr(GitHubClient, "repo", lambda self, owner, name: {"full_name": "octo/demo",
                                                                          "default_branch": "main"})
    result = Static_Analysis_Tool().execute(repo="octo/demo")
    assert result["repository"] == "octo/demo" and result["summary"]["files_checked"] == 2
    paths = {f["path"] for f in result["findings"]}
    assert "app/main.py" in paths and "tests/test_main.py" not in paths  # S rules are off in tests
    finding = next(f for f in result["findings"] if f["rule"] == "S307")
    assert finding["url"] == f"https://github.com/octo/demo/blob/{COMMIT}/app/main.py#L3"
    only = Static_Analysis_Tool().execute(repo="octo/demo", paths="tests")
    assert only["summary"]["files_checked"] == 1
    assert "No Python files" in Static_Analysis_Tool().execute(repo="octo/demo", paths="docs")["error"]


# --------------------------------------------------------------------------- #
# StackOverflow_Search_Tool
# --------------------------------------------------------------------------- #
def test_queries_keep_the_error_and_drop_local_details():
    traceback = ('Traceback (most recent call last):\n  File "/home/me/app/main.py", line 42, in <module>\n'
                 '    x = data["items"][0]\nTypeError: \'NoneType\' object is not subscriptable')
    assert clean_query(traceback) == "TypeError 'NoneType' object is not subscriptable"
    assert clean_query("ModuleNotFoundError: No module named 'numpy' at /usr/lib/x/y.py:12") == \
        "ModuleNotFoundError No module named 'numpy'"
    assert clean_query("segfault at 0x7ffd5e8c3a10") == "segfault"


def test_answer_html_becomes_text_with_code_blocks():
    text = html_to_text('<p>Use <code>git reset</code>:</p><pre><code>git reset --soft HEAD~1\n</code></pre>'
                        '<ol><li>one</li><li>two</li></ol>', 1000)
    assert text == "Use `git reset`:\n\n```\ngit reset --soft HEAD~1\n```\n\n1. one\n2. two"
    cut = html_to_text("<p>" + "word " * 40 + "</p><pre><code>" + "x = 1\n" * 50 + "</code></pre>", 300)
    assert cut.count("```") == 2  # a code block cut short is closed again


class FakeStackExchange:
    def __init__(self, routes):
        self.routes, self.requests, self.headers = routes, [], {}

    def get(self, url, params=None, timeout=None):
        self.requests.append((url, dict(params or {})))
        for suffix, data in self.routes.items():
            if url.endswith(suffix):
                return FakeResponse(200, data)
        return FakeResponse(404, {"error_id": 404, "error_name": "no_method", "error_message": "no route"})


QUESTIONS = {"items": [
    {"question_id": 1, "title": "Same error, no answers", "link": "https://stackoverflow.com/q/1", "score": 0,
     "answer_count": 0, "is_answered": False, "tags": ["python"], "body": "<p>Help</p>", "creation_date": 1600000000},
    {"question_id": 2, "title": "Why does sort() return None?", "link": "https://stackoverflow.com/q/2",
     "score": 120, "answer_count": 2, "is_answered": True, "accepted_answer_id": 21, "tags": ["python"],
     "body": "<p>x = [3, 1].sort()</p>", "creation_date": 1300000000}], "quota_remaining": 280}
ANSWERS = {"items": [
    {"answer_id": 22, "question_id": 2, "score": 300, "is_accepted": False, "owner": {"display_name": "B &amp; C"},
     "body": "<p>Use <code>sorted()</code>.</p>", "creation_date": 1300000100},
    {"answer_id": 21, "question_id": 2, "score": 90, "is_accepted": True, "owner": {"display_name": "A"},
     "body": "<p>sort() works in place:</p><pre><code>xs.sort()\n</code></pre>", "creation_date": 1300000050}]}


def search_tool(monkeypatch, routes):
    session = FakeStackExchange(routes)
    monkeypatch.setattr(stackoverflow.requests, "Session", lambda: session)
    stackoverflow.StackExchange._cache.clear()
    stackoverflow.StackExchange._backoff_until = 0.0
    return StackOverflow_Search_Tool(), session


def test_stack_overflow_search_returns_ranked_questions_with_answers(monkeypatch):
    tool, session = search_tool(monkeypatch, {"/search/advanced": QUESTIONS, "/questions/2;1/answers": ANSWERS})
    monkeypatch.setenv("STACKEXCHANGE_KEY", "key123")
    result = tool.execute(query="TypeError: 'NoneType' object is not subscriptable", tags="Python", max_results=2)
    first = result["results"][0]
    assert first["title"] == "Why does sort() return None?"  # answered and well-voted beats unanswered
    assert [a["accepted"] for a in first["answers"]] == [True, False]  # accepted first, then a higher-voted one
    assert first["answers"][0]["text"] == "sort() works in place:\n\n```\nxs.sort()\n```"
    assert first["answers"][0]["link"] == "https://stackoverflow.com/a/21" and first["answers"][1]["author"] == "B & C"
    assert "CC BY-SA" in result["license"] and result["tags"] == ["python"]
    search = session.requests[0][1]
    assert search["tagged"] == "python" and search["key"] == "key123" and search["filter"] == "withbody"
    # Cached: the same search again sends no request.
    tool.execute(query="TypeError: 'NoneType' object is not subscriptable", tags="Python", max_results=2)
    assert len(session.requests) == 2


def test_stack_overflow_rate_limit_is_explained(monkeypatch):
    throttled = {"error_id": 502, "error_name": "throttle_violation", "error_message": "too many requests"}
    tool, _ = search_tool(monkeypatch, {"/search/advanced": throttled})
    error = tool.execute(query="KeyError in pandas")["error"]
    assert "rate limit" in error and "STACKEXCHANGE_KEY" in error


# --------------------------------------------------------------------------- #
# Diagram_Generator_Tool
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("source,language", [
    ("digraph G { a -> b }", "graphviz"),
    ("strict graph { a -- b }", "graphviz"),
    ("sequenceDiagram\n  A->>B: hi", "mermaid"),
    ("flowchart LR\n  A --> B", "mermaid"),
    ("@startuml\nA -> B\n@enduml", "plantuml"),
    ("a -> b", None),
])
def test_diagram_language_is_detected(source, language):
    assert detect_language(source) == language


@pytest.mark.parametrize("source, repaired", [
    ('graph [fontname="Helvetica"] {\n  "A" -> "B";\n}', 'digraph G {\n  graph [fontname="Helvetica"];\n  "A" -> "B";\n}'),
    ('node [shape=box];\n"A" -> "B";', 'digraph G {\nnode [shape=box];\n"A" -> "B";\n}'),
    ("digraph G {\n  a -> b\n}", "digraph G {\n  a -> b\n}"),
    ('strict digraph "x y" { a -> b }', 'strict digraph "x y" { a -> b }'),
    ("graph { a -- b }", "graph { a -- b }"),
])
def test_model_slips_in_dot_headers_are_repaired(source, repaired):
    assert repair_dot(source) == repaired


class FakeKroki:
    def __init__(self, replies):
        self.replies, self.bodies = list(replies), []

    def __call__(self, url, data=None, timeout=None, headers=None):
        self.bodies.append((url, data.decode()))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def diagram_tool(tmp_path, fake_engine, replies):
    engine = fake_engine(lambda text, response_format, has_image: replies.pop(0))
    tool = Diagram_Generator_Tool(model_string="gpt-4o")
    tool.set_custom_output_dir(str(tmp_path))
    return tool, engine


def test_diagram_is_written_rendered_and_fixed(tmp_path, fake_engine, monkeypatch):
    kroki = FakeKroki([FakeResponse(400, body=b"Error: syntax error in line 3 near '->'"),
                       FakeResponse(200, body=PNG)])
    monkeypatch.setattr(diagram.requests, "post", kroki)
    tool, engine = diagram_tool(tmp_path, fake_engine, [
        DiagramSource(language="graphviz", title="Web App", source='digraph G {\n "web" -> ;\n}'),
        DiagramFix(source='digraph G {\n "web" -> "db";\n}', change="Completed the edge.")])
    result = tool.execute(description="web app talking to a database", context="web.py uses db.py")
    assert result["image"].endswith("web_app.png") and open(result["image"], "rb").read() == PNG
    assert result["source"] == 'digraph G {\n "web" -> "db";\n}' and result["renderer"] == "Kroki"
    assert "fixed: Completed the edge." in result["notes"][0]
    assert kroki.bodies[0][0] == "https://kroki.io/graphviz/png" and "dpi=144" in kroki.bodies[0][1]
    assert "web.py uses db.py" in engine.calls[0]["text"] and engine.calls[0]["response_format"] is DiagramSource
    kroki.replies.append(FakeResponse(200, body=PNG))
    again = tool.execute(source="sequenceDiagram\n  A->>B: hi")
    assert kroki.bodies[-1] == ("https://kroki.io/mermaid/png", "sequenceDiagram\n  A->>B: hi")
    assert again["language"] == "mermaid" and again["image"].endswith("diagram.png")


def test_diagram_falls_back_to_graphviz_in_the_sandbox(tmp_path, fake_engine, monkeypatch):
    monkeypatch.setattr(diagram.requests, "post", FakeKroki([requests.ConnectionError("down")]))
    client = FakeSandboxClient([([("render", "exit 0\n")], "RESULT: exit 0")])
    monkeypatch.setattr(sandbox, "openai_client", lambda timeout: client)
    tool, _ = diagram_tool(tmp_path, fake_engine, [])
    result = tool.execute(source='digraph G { "a" -> "b" }')
    assert result["renderer"] == "Graphviz in the OpenAI sandbox" and open(result["image"], "rb").read() == PNG
    assert client.uploads[0][0].startswith("diagram_") and "Kroki could not be reached" in result["notes"][0]


def test_mermaid_cannot_render_without_kroki(tmp_path, fake_engine, monkeypatch):
    monkeypatch.setenv("TOOLER_KROKI_URL", "off")
    tool, _ = diagram_tool(tmp_path, fake_engine, [])
    result = tool.execute(source="sequenceDiagram\n  A->>B: hi")
    assert "Could not render the mermaid diagram" in result["error"] and result["source"].startswith("sequence")


# --------------------------------------------------------------------------- #
# GitHub_Tool: pull request review
# --------------------------------------------------------------------------- #
def test_pull_requests_are_found_in_urls_and_text():
    assert find_pull_request("", "Review https://github.com/psf/requests/pull/6912") == (("psf", "requests"), 6912)
    assert find_pull_request("psf/requests", "Is PR #12 safe to merge?") == (None, 12)
    assert find_pull_request("psf/requests", "Summarize issue #5") == (None, None)


def test_patches_are_mapped_to_head_lines():
    change = FileChange("a.py", "modified", patch="@@ -1,3 +1,4 @@\n import os\n-x = 1\n+x = 2\n+y = 3\n def f():")
    parse_patch(change)
    assert change.added == {2: "x = 2", 3: "y = 3"} and change.removed_before == {2: ["x = 1"]}
    change.head = "import os\nx = 2\ny = 3\ndef f():\n    pass\n"
    text, shown = render_change(change)
    assert text.splitlines()[:4] == ["1 | import os", "  -| x = 1", "2+| x = 2", "3+| y = 3"]
    assert shown == {1, 2, 3, 4, 5}


HEAD, BASE = "a" * 40, "b" * 40
HEAD_APP = """import os
import subprocess


def convert(name):
    data = eval(open(name).read())
    subprocess.run("convert " + name, shell=True)
    key = "%s"
    return data
""" % FAKE_AWS_KEY
APP_PATCH = """@@ -4,4 +4,6 @@ import subprocess

 def convert(name):
     data = eval(open(name).read())
+    subprocess.run("convert " + name, shell=True)
+    key = "%s"
     return data""" % FAKE_AWS_KEY


def pr_routes(check_conclusion="failure"):
    api = "https://api.github.com/repos/octo/demo"
    raw = "https://raw.githubusercontent.com/octo/demo"
    return {
        f"{api}/pulls/5/files": FakeResponse(200, [
            {"filename": "app.py", "status": "modified", "additions": 2, "deletions": 0, "patch": APP_PATCH},
            {"filename": "requirements.txt", "status": "modified", "additions": 1, "deletions": 0,
             "patch": "@@ -1 +1,2 @@\n flask==2.0.0\n+requests==2.19.0"},
            {"filename": "package-lock.json", "status": "modified", "additions": 900, "deletions": 3}]),
        f"{api}/pulls/5": FakeResponse(200, {
            "number": 5, "title": "Add conversion", "body": "Converts uploaded files.", "state": "open",
            "user": {"login": "dev"}, "head": {"sha": HEAD, "label": "dev:convert", "repo": {"full_name": "octo/demo"}},
            "base": {"sha": BASE, "ref": "main"}, "changed_files": 3, "additions": 903, "deletions": 3,
            "html_url": "https://github.com/octo/demo/pull/5"}),
        f"{api}/commits/{HEAD}/check-runs": FakeResponse(200, {"check_runs": [
            {"name": "tests", "status": "completed", "conclusion": check_conclusion, "html_url": "https://ci/1"},
            {"name": "lint", "status": "completed", "conclusion": "success", "html_url": "https://ci/2"}]}),
        f"{api}/commits/{HEAD}/status": FakeResponse(200, {"statuses": []}),
        f"{raw}/{HEAD}/app.py": FakeResponse(200, body=HEAD_APP.encode()),
        f"{raw}/{HEAD}/requirements.txt": FakeResponse(200, body=b"flask==2.0.0\nrequests==2.19.0\n"),
        f"{raw}/{BASE}/requirements.txt": FakeResponse(200, body=b"flask==2.0.0\n"),
    }


def run_review(monkeypatch, review, query="Review https://github.com/octo/demo/pull/5", mode="auto"):
    client = client_with(pr_routes())
    monkeypatch.setattr(github_module, "GitHubClient", lambda time_left=None: client)
    monkeypatch.setattr(GitHubClient, "repo", lambda self, owner, name: {
        "full_name": "octo/demo", "default_branch": "main", "description": "demo", "language": "Python"})
    checked = []

    def fake_osv(deps, time_left, findings, session=None):
        checked.extend(deps)
        findings.append(Finding("high", "dependency", "requests 2.19.0 has 1 known vulnerability",
                                "requirements.txt", source="osv"))
        return {"dependencies": len(deps), "vulnerable_packages": 1, "checked": True}

    monkeypatch.setattr(github_review, "check_vulnerabilities", fake_osv)
    tool = GitHub_Tool(model_string="gpt-4o")
    chat = FakeChat([completion(parsed=review)])
    tool._client = lambda timeout: SimpleNamespace(chat=chat)
    return tool.execute(query=query, mode=mode), chat, checked, client


def test_pull_request_review_checks_changed_lines_and_verifies_the_ai_review(monkeypatch):
    review = PullRequestReview(
        summary="Adds a convert() helper that shells out.", verdict="comment", verdict_reason="Minor issues.",
        false_positives=[], suggestions=["Add a test for file names with spaces."], issues=[
            ReviewIssue(severity="medium", category="bug", title="Return value of subprocess ignored", path="app.py",
                        line=7, code='   7+| subprocess.run("convert " + name, shell=True)', explanation="e",
                        fix="check=True"),
            ReviewIssue(severity="high", category="bug", title="Invented problem", path="app.py", line=3,
                        code="os.remove(name)", explanation="e", fix="f")])
    result, chat, checked, client = run_review(monkeypatch, review)
    answer = result["answer"]
    assert result["pull_request"] == 5 and result["repository"] == "octo/demo" and result["head_commit"] == HEAD
    assert result["verdict"] == "request_changes"  # a leaked key and a vulnerable new dependency are high or worse
    assert "AWS" in answer and "Invented problem" not in answer
    assert "requests 2.19.0" in answer and [d.name for d in checked] == ["requests"]  # only the added dependency
    assert "eval" not in answer.split("### What was checked")[0]  # eval() is on an unchanged line
    # The reviewer quoted line 7 with the gutter; it was matched to the code, and duplicates the rule finding there.
    assert "Return value of subprocess ignored" not in answer and "subprocess" in answer
    assert f"/blob/{HEAD}/app.py#L8" in answer and "failing: [tests](https://ci/1)" in answer
    assert "Add a test for file names with spaces." in answer
    assert chat.calls[0]["model"] == github_module.REVIEW_MODEL
    assert chat.calls[0]["response_format"] is PullRequestReview
    prompt = chat.calls[0]["messages"][1]["content"]
    assert "package-lock.json" in prompt and "+900" in prompt and '"lockfileVersion"' not in prompt
    assert not any("package-lock.json" in url for url, _, _ in client.session.requests)  # lockfiles aren't read
    assert sum(1 for url, _, _ in client.session.requests if "api.github.com" in url) == 4


def test_review_mode_needs_a_pull_request_number(monkeypatch):
    tool = GitHub_Tool(model_string="gpt-4o")
    assert "Which pull request" in tool.execute(query="review it", repo="octo/demo", mode="review")["error"]


def test_the_ask_agent_can_start_a_review(monkeypatch):
    assert any(f["function"]["name"] == "review_pull_request" for f in github_module.FUNCTIONS)
    assert hasattr(GitHub_Tool, "_fn_review_pull_request")


class FakePyPI:
    def __init__(self, wheel, digest):
        self.wheel, self.digest, self.asked = wheel, digest, []

    def get(self, url, timeout=None):
        self.asked.append(url)
        if url.endswith("/json"):
            return FakeResponse(200, {"urls": [
                {"filename": "ruff-0.0.1-py3-none-musllinux_1_2_aarch64.whl", "url": "https://files/arm",
                 "size": 10, "digests": {"sha256": "x"}},
                {"filename": "ruff-0.0.1-py3-none-musllinux_1_2_x86_64.whl", "url": "https://files/x86",
                 "size": len(self.wheel), "digests": {"sha256": self.digest}}]})
        return FakeResponse(200, body=self.wheel)


def fake_wheel():
    import hashlib
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ruff-0.0.1.data/scripts/ruff", "#!/bin/sh\necho ruff 0.0.1\n")
    data = buffer.getvalue()
    return data, hashlib.sha256(data).hexdigest()


@pytest.fixture
def no_installed_ruff(monkeypatch, tmp_path):
    from tooler.tools import static_analysis as module

    monkeypatch.setattr(module, "_find_ruff", lambda: None)
    monkeypatch.setattr(module, "_ruff_version", lambda: "0.0.1")
    monkeypatch.setattr(module, "_wheel_arch", lambda: "x86_64")
    monkeypatch.setattr(module.tempfile, "gettempdir", lambda: str(tmp_path))
    return module


def test_ruff_is_downloaded_from_pypi_when_the_host_dropped_it(no_installed_ruff, tmp_path):
    module = no_installed_ruff
    data, digest = fake_wheel()
    pypi = FakePyPI(data, digest)
    path = module.download_ruff(session=pypi)
    assert path == str(tmp_path / "tooler-ruff-0.0.1") and open(path).read().startswith("#!/bin/sh")
    assert pypi.asked == ["https://pypi.org/pypi/ruff/0.0.1/json", "https://files/x86"]
    assert module.download_ruff(session=pypi) == path and len(pypi.asked) == 2  # cached


def test_a_ruff_download_with_the_wrong_checksum_is_refused(no_installed_ruff, monkeypatch):
    module = no_installed_ruff
    data, _ = fake_wheel()
    assert module.download_ruff(session=FakePyPI(data, "0" * 64)) is None
    assert "SHA-256" in module._download_error
    monkeypatch.setenv("TOOLER_RUFF_DOWNLOAD", "0")
    assert Static_Analysis_Tool.check_available()[0] is False
    monkeypatch.setenv("TOOLER_RUFF_DOWNLOAD", "1")
    assert Static_Analysis_Tool.check_available() == (True, "")
