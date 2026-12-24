import json

import pytest

from tooler.tools.extra import se_ci_api_lint as module
from tooler.tools.extra._common import CATEGORIES

TOOLS = [module.GitHub_Actions_Linter_Tool, module.OpenAPI_Spec_Linter_Tool, module.Env_File_Checker_Tool]


def rules(result, severity=None):
    return {f["rule"] for f in result["findings"] if severity is None or f["severity"] == severity}


def find(result, rule, text=""):
    return [f for f in result["findings"] if f["rule"] == rule and text in f["message"]]


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert tool.user_metadata["limitation"] and tool.input_types


# --------------------------------------------------------------------------- #
# GitHub Actions
# --------------------------------------------------------------------------- #
PWN = """name: PR bot
on:
  pull_request_target:
    types: [opened]
env:
  NPM: ${{ secrets.NPM_TOKEN }}
jobs:
  build:
    runs-on: [self-hosted, linux]
    steps:
      - uses: actions/checkout@v3
        with:
          ref: ${{ github.event.pull_request.head.sha }}
      - uses: tj-actions/changed-files@v35
        with:
          token: ${{ secrets.GH_PAT }}
      - uses: some/action@main
      - name: Greet
        run: |
          # ${{ github.event.issue.title }}
          echo "${{ github.event.pull_request.title }}"
          curl -sSL https://get.example.com/install.sh | bash
          echo "::set-output name=x::1"
          echo ${{ secrets.GH_PAT }}
      - name: Run tests
        run: pytest -q
        continue-on-error: true
      - uses: actions/upload-artifact@v3
      - uses: ./local-action
  call:
    uses: org/repo/.github/workflows/x.yml@v1
    secrets: inherit
"""

CLEAN = """name: CI
on: [push, pull_request]
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@08eba0b27e820071cde6df949e0beb9ba4906955 # v4.3.0
      - uses: astral-sh/setup-uv@e92bafb6253dcd438e0484186d7669ea7a8ca1cc # v6
      - run: uv run pytest
"""


def test_workflow_finds_the_classic_problems():
    result = module.GitHub_Actions_Linter_Tool().execute(workflow=PWN)
    assert result["triggers"] == ["pull_request_target"]
    pwn = find(result, "GHA002")[0]
    assert pwn["severity"] == "critical" and pwn["line"] == 13
    injections = find(result, "GHA003")
    assert {f["line"] for f in injections} == {20, 21}  # a shell comment is interpolated too
    assert all(f["severity"] == "critical" for f in injections)
    assert find(result, "GHA001", "some/action")[0]["severity"] == "high"
    assert find(result, "GHA001", "Third-party tj-actions")[0]["severity"] == "medium"
    assert find(result, "GHA009", "upload-artifact")[0]["severity"] == "high"
    assert find(result, "GHA009", "checkout@v3")[0]["line"] == 11
    assert find(result, "GHA007")[0]["severity"] == "high"
    assert find(result, "GHA006", "unpinned third-party")[0]["line"] == 16
    assert find(result, "GHA006", "printed") and find(result, "GHA006", "inherit") and find(result, "GHA006", "env NPM")
    assert {"GHA005", "GHA008", "GHA010", "GHA011", "GHA012"} <= rules(result)
    assert not [f for f in result["findings"] if "local-action" in f.get("evidence", "")]
    assert {"id": "call", "uses": "org/repo/.github/workflows/x.yml@v1"} in result["jobs"]
    assert result["summary"]["total"] >= len(result["findings"])
    assert len(json.dumps(result)) <= 8000


def test_clean_workflow_has_only_info():
    result = module.GitHub_Actions_Linter_Tool().execute(workflow=CLEAN)
    assert not [f for f in result["findings"] if f["severity"] != "info"], result["findings"]
    assert find(result, "GHA009", "Node 20")  # checkout v4 (from the SHA comment) runs on Node 20


def test_workflow_private_repo_and_write_all_and_secret():
    text = ("on:\n  pull_request:\npermissions: write-all\njobs:\n  b:\n    runs-on: self-hosted\n"
            "    timeout-minutes: 5\n    steps:\n      - run: echo hi\n        env:\n"
            "          GH: ghp\x5fabcdefghijklmnopqrstuvwxyz0123456789AB\n")
    result = module.GitHub_Actions_Linter_Tool().execute(workflow=text, repo_visibility="private")
    assert find(result, "GHA007")[0]["severity"] == "low"
    assert find(result, "GHA005", "write-all")[0]["line"] == 3
    secret = find(result, "GHA017")[0]
    assert secret["severity"] == "critical" and "ghp_abcdefghijklmnop" not in json.dumps(result)


def test_workflow_coercion_and_errors():
    tool = module.GitHub_Actions_Linter_Tool()
    fenced = "```yaml\n" + CLEAN.replace("permissions:\n  contents: read\n", "") + "```"
    result = tool.execute(workflow=fenced)
    assert find(result, "GHA005")[0]["line"] == 4  # line numbers count the fence line
    as_dict = tool.execute(workflow={"on": "push", "jobs": {"a": {"runs-on": "ubuntu-latest",
                                                                  "steps": [{"uses": "foo/bar@main"}]}}})
    assert as_dict["triggers"] == ["push"] and find(as_dict, "GHA001", "foo/bar")
    broken = tool.execute(workflow="on: push\njobs:\n  a:\n    steps:\n  - run: x\n   bad: [\n")
    assert find(broken, "GHA000") and find(broken, "GHA000")[0]["line"]
    assert "error" in tool.execute(workflow="")
    assert "error" in tool.execute(workflow="- just\n- a list\n")
    assert "error" in tool.execute(workflow="x" * 200_001)


# --------------------------------------------------------------------------- #
# OpenAPI
# --------------------------------------------------------------------------- #
SPEC = """openapi: 3.0.3
info:
  title: Pets
  version: 1.0.0
servers:
  - url: http://api.pets.example.com
paths:
  /pets/{id}:
    get:
      operationId: getPet
      parameters:
        - name: petId
          in: path
          schema: {type: string}
      responses:
        404:
          description: Not found
          content:
            application/json:
              schema: {$ref: '#/components/schemas/Missing'}
    post:
      operationId: getPet
      tags: [pets]
      summary: Make pet
      security: [{oauth: []}]
      responses:
        '201': {description: created}
  pets:
    gett: {}
components:
  schemas:
    Pet: {type: object}
  securitySchemes:
    key: {type: apiKey, in: query, name: k}
"""


def test_openapi_findings_and_endpoints():
    result = module.OpenAPI_Spec_Linter_Tool().execute(spec=SPEC)
    assert result["format"] == "OpenAPI 3.0.3" and result["operations"] == 2 and result["paths"] == 2
    assert find(result, "OAS003", "'id' is not declared")
    assert find(result, "OAS003", "'petId', which is not in the path")
    assert find(result, "OAS003", "required: true")[0]["line"] == 12
    assert find(result, "OAS006", "Missing")[0]["line"] == 20
    assert find(result, "OAS004", "getPet")[0]["severity"] == "high"
    assert find(result, "OAS008", "undefined scheme 'oauth'")
    assert find(result, "OAS008", "query string") and find(result, "OAS008", "never required")
    assert find(result, "OAS002") and find(result, "OAS013", "gett")
    assert find(result, "OAS005", "no 2xx/3xx")[0]["severity"] == "medium"
    assert find(result, "OAS009", "http://")[0]["line"] == 6
    assert find(result, "OAS007", "Pet")
    assert result["endpoints"][1] == {"method": "POST", "path": "/pets/{id}", "operationId": "getPet",
                                      "summary": "Make pet"}


def test_openapi_clean_json_and_swagger():
    spec = {"openapi": "3.1.0", "info": {"title": "T", "version": "1", "description": "d"},
            "servers": [{"url": "https://api.example.com"}], "security": [{"bearer": []}],
            "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
                           "schemas": {"User": {"type": ["string", "null"]}}},
            "paths": {"/users/{id}": {"get": {"operationId": "getUser", "summary": "Get", "tags": ["u"],
                                              "parameters": [{"name": "id", "in": "path", "required": True,
                                                              "schema": {"type": "string"}}],
                                              "responses": {"200": {"description": "ok", "content": {
                                                  "application/json": {"schema": {
                                                      "$ref": "#/components/schemas/User"}}}}}}}}}
    tool = module.OpenAPI_Spec_Linter_Tool()
    result = tool.execute(spec=json.dumps(spec, indent=2))
    assert result["findings"] == [], result["findings"]
    assert tool.execute(spec=spec)["findings"] == []  # a dict is accepted too
    swagger = tool.execute(spec='{"swagger": "2.0", "info": {"title": "S", "version": "1"}, "schemes": ["http"],'
                                ' "host": "api.example.com", "paths": {"/a": {"get": {"parameters": ['
                                '{"name": "q", "in": "query"}], "responses": {"default": {"description": "x"}}}}}}',
                           max_endpoints="1")
    assert swagger["format"] == "Swagger 2.0"
    assert find(swagger, "OAS011", "no type") and find(swagger, "OAS009", "http")
    assert find(swagger, "OAS005", "only default")[0]["severity"] == "low"
    assert len(swagger["endpoints"]) == 1


def test_openapi_errors():
    tool = module.OpenAPI_Spec_Linter_Tool()
    assert "error" in tool.execute(spec="")
    assert "error" in tool.execute(spec="{not json")
    assert "error" in tool.execute(spec="just a string")
    result = tool.execute(spec="info: {title: x, version: '1'}\npaths: {}\n")
    assert find(result, "OAS001")[0]["severity"] == "critical"


# --------------------------------------------------------------------------- #
# .env
# --------------------------------------------------------------------------- #
ENV = """export DB_HOST = localhost
API_KEY=ghp\x5fabcdefghijklmnopqrstuvwxyz0123456789AB
GREETING=hello world
PASS=abc#def
DEBUG=true
DEBUG=false
EMPTY=
QUOTED="unterminated
bad-key=1
SECRET_KEY=Zx9qL2mN8vB4cR7tY1uW
PRIVATE="-----BEGIN RSA PRIVATE\x20KEY-----
MIIabc
-----END RSA PRIVATE KEY-----"
PWD2='pa$word'
URL=http://x/$HOME
"""


def test_env_syntax_and_secrets_are_masked():
    result = module.Env_File_Checker_Tool().execute(env=ENV)
    by_rule = {f["rule"]: f for f in reversed(result["findings"])}
    assert by_rule["ENV001"]["line"] == 1 and by_rule["ENV006"]["severity"] == "info"
    assert find(result, "ENV002", "GREETING") and find(result, "ENV003", "PASS")
    assert find(result, "ENV004", "DEBUG")[0]["line"] == 6
    assert find(result, "ENV008", "EMPTY") and find(result, "ENV005", "bad-key")[0]["severity"] == "high"
    assert find(result, "ENV007", "never closed")[0]["line"] == 8
    assert find(result, "ENV007", "multi-line")[0]["line"] == 11
    assert find(result, "ENV014", "$HOME") and not find(result, "ENV014", "PWD2")
    secrets = {f["key"]: f["severity"] for f in find(result, "ENV010")}
    assert secrets == {"API_KEY": "critical", "SECRET_KEY": "high", "PRIVATE": "critical"}
    text = json.dumps(result)
    for value in ("ghp\x5fabcdefghijklmnopqrstuvwxyz0123456789AB", "Zx9qL2mN8vB4cR7tY1uW", "hello world", "MIIabc"):
        assert value not in text
    assert any(".gitignore" in a for a in result["advice"]) and any("Rotate" in a for a in result["advice"])


def test_env_against_example():
    result = module.Env_File_Checker_Tool().execute(
        env="```\nPORT=3000\nSECRET_KEY='s3cr3t-Value-91x'\nLOCAL_ONLY=1\n```",
        example="PORT=\nSECRET_KEY=\nREDIS_URL=\nSTRIPE=sk\x5flive_abcdefghijklmnopqrstuvwx\n")
    assert result["compared_with_example"] is True
    assert result["missing_keys"] == ["REDIS_URL", "STRIPE"] and result["extra_keys"] == ["LOCAL_ONLY"]
    missing = find(result, "ENV011", "REDIS_URL")[0]
    assert missing["file"] == "example" and missing["line"] == 3
    assert find(result, "ENV012", "LOCAL_ONLY")[0]["line"] == 4  # counts the fence line
    leak = find(result, "ENV015")[0]
    assert leak["severity"] == "critical" and "sk\x5flive_abcdefghijkl" not in json.dumps(result)
    assert find(result, "ENV010", "SECRET_KEY")


def test_env_placeholders_and_errors():
    tool = module.Env_File_Checker_Tool()
    quiet = tool.execute(env="# comment\nAPP_ENV=production\nDB_PASSWORD=changeme\nAPI_TOKEN=${TOKEN_FROM_CI}\n"
                             "DATABASE_URL=postgres://user:pass@localhost:5432/app\nPORT=8080\n")
    assert not find(quiet, "ENV010"), quiet["findings"]
    assert tool.execute(env={"A": "1", "B": "2"})["keys"] == ["A", "B"]
    assert find(tool.execute(env="NAME: value\njust text\n"), "ENV009")
    assert "error" in tool.execute(env="")
    assert "error" in tool.execute(env="A=1\n" * 60_000)
