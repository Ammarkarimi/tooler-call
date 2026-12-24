import ast

import pytest

from tooler.tools.extra import se_llm_docs as m
from tooler.tools.extra._common import CATEGORIES

FASTAPI = '''
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI()
router = APIRouter(prefix="/users")


class User(BaseModel):
    name: str
    age: int = 0


@router.get("/{user_id}", response_model=User)
async def get_user(user_id: int, verbose: bool = False, me=Depends(current_user)):
    """Fetch one user."""
    if user_id < 0:
        raise HTTPException(status_code=404, detail="missing")
    return User(name="a")


@app.route("/legacy", methods=["GET", "POST"])
def legacy():
    return request.args.get("q")


def helper(x, *args, y=2, **kw):
    return x


app.include_router(router, prefix="/api")
'''


def param(name, location="query", type_="int"):
    return m.DocParameter(name=name, location=location, type=type_, required=False, default="", description="d")


def item(kind="endpoint", name="get_user", method="GET", path="/api/users/{user_id}", params=None):
    return m.DocItem(kind=kind, name=name, http_method=method, path=path, summary="Does things.",
                     parameters=params or [], returns="User", request_example="curl http://localhost:8000/x",
                     response_example='{"name": "a"}', errors=[m.DocError(code="404", when="missing")], auth="none")


@pytest.mark.parametrize("cls", [m.API_Docs_Writer_Tool, m.Regex_Writer_Tool, m.Code_Translator_Tool])
def test_cards(cls):
    tool = cls(model_string="gpt-4o-mini")
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Software engineering" and tool.tool_category in CATEGORIES
    assert cls.load_with_all is False and cls.require_llm_engine is True
    assert tool.model_string == "gpt-4o-mini"
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(")
                                      for d in tool.demo_commands)


# --------------------------------------------------------------------------- API docs
def test_extract_python_routes_and_signatures():
    ex = m.extract_python(FASTAPI)
    routes = {(e["method"], e["path"]) for e in ex["endpoints"]}
    assert routes == {("GET", "/api/users/{user_id}"), ("GET", "/legacy"), ("POST", "/legacy")}
    funcs = {f["name"]: f for f in ex["functions"]}
    assert funcs["get_user"]["raises"] == ["HTTPException(404)"] and funcs["get_user"]["async"]
    assert funcs["get_user"]["params"][2]["location_hint"] == "depends"
    assert funcs["legacy"]["request_fields"] == ["q"]
    assert funcs["helper"]["signature"].startswith("helper(x, *args, y = 2, **kw)")
    assert ex["classes"][0]["fields"][1] == {"name": "age", "annotation": "int", "default": "0"}


def test_extract_django_rest_viewset():
    code = ("from rest_framework import viewsets\nclass UserViewSet(viewsets.ModelViewSet):\n    queryset = None\n"
            "router.register(r'users', UserViewSet)\n")
    routes = {(e["method"], e["path"]) for e in m.extract_python(code)["endpoints"]}
    assert ("GET", "/users/{pk}") in routes and ("POST", "/users") in routes and ("DELETE", "/users/{pk}") in routes


def test_api_docs_drops_invented_items_and_flags_params(fake_engine):
    docs = m.ApiDocumentation(title="Users API", overview="Manage users.", auth_notes="Bearer token", items=[
        item(params=[param("user_id", "path"), param("verbose"), param("invented")]),
        item(name="delete_user", method="DELETE"),
        item(kind="function", name="helper", method="", path="", params=[param("x", "argument")]),
        item(kind="function", name="ghost", method="", path=""),
    ])
    engine = fake_engine(lambda text, fmt, img: docs)
    out = m.API_Docs_Writer_Tool().execute(code=FASTAPI, style="markdown reference")
    assert "error" not in out, out
    assert "EXTRACTED" in engine.calls[0]["text"] and "/api/users/{user_id}" in engine.calls[0]["text"]
    names = {i["name"] for i in out["items"]}
    assert names == {"get_user", "helper"}
    assert {d["item"] for d in out["dropped"]} == {"DELETE /api/users/{user_id}", "ghost"}
    assert "GET /legacy" in out["undocumented"] and "POST /legacy" in out["undocumented"]
    doc = out["documentation"]
    assert "### `GET /api/users/{user_id}`" in doc and "not found in the code: invented" in doc
    assert "helper(x, *args, y = 2, **kw)" in doc and "ghost" not in doc


@pytest.mark.parametrize("style,marker", [("README section", "- **`GET"), ("OpenAPI-like table", "| Method | Path")])
def test_api_docs_styles(fake_engine, style, marker):
    docs = m.ApiDocumentation(title="API", overview="o", auth_notes="", items=[item(path="/users/{id}")])
    fake_engine(lambda text, fmt, img: docs)
    out = m.API_Docs_Writer_Tool().execute(code=FASTAPI, style=style)
    assert marker in out["documentation"] and out["items"][0]["verified"] is True


def test_api_docs_javascript_flags_instead_of_dropping(fake_engine):
    code = "const app = express();\napp.get('/users/:id', (req, res) => res.json({}));\n"
    docs = m.ApiDocumentation(title="API", overview="o", auth_notes="", items=[
        item(name="getUser", path="/users/{id}"), item(name="other", method="POST", path="/other")])
    fake_engine(lambda text, fmt, img: docs)
    out = m.API_Docs_Writer_Tool().execute(code=code, style="openapi")
    assert out["language"] == "javascript"
    verified = {i["path"]: i["verified"] for i in out["items"]}
    assert verified == {"/users/{id}": True, "/other": False}
    assert "Not verified" in out["documentation"]


def test_api_docs_errors(fake_engine):
    assert "error" in m.API_Docs_Writer_Tool().execute(code="  ")
    fake_engine(lambda text, fmt, img: "I cannot help")
    assert "did not return" in m.API_Docs_Writer_Tool().execute(code=FASTAPI)["error"]
    fake_engine(lambda text, fmt, img: m.ApiDocumentation(title="t", overview="", auth_notes="",
                                                          items=[item(name="nope", path="/nope")]))
    out = m.API_Docs_Writer_Tool().execute(code=FASTAPI)
    assert "matched" in out["error"] and out["dropped"]


def test_api_docs_long_output_goes_to_file(fake_engine, tmp_path):
    docs = m.ApiDocumentation(title="API", overview="x" * 9000, auth_notes="", items=[item()])
    fake_engine(lambda text, fmt, img: docs)
    tool = m.API_Docs_Writer_Tool()
    tool.set_custom_output_dir(str(tmp_path))
    out = tool.execute(code=FASTAPI + "#" * 70000)
    assert len(out["documentation"]) <= m.OUTPUT_LIMIT and open(out["file"]).read().count("x") >= 9000
    assert any("cut to the first" in n for n in out["notes"])


# --------------------------------------------------------------------------- regex
def draft(pattern, flags=None, mode="full"):
    return m.RegexDraft(pattern=pattern, flags=flags or [], match_mode=mode,
                        explanation=[m.RegexPart(part=pattern, meaning="all")], usage="re.search(p, s)", caveats=[])


def test_regex_passes_first_time(fake_engine):
    engine = fake_engine(lambda text, fmt, img: draft(r"^\d{5}(?:-\d{4})?$"))
    out = m.Regex_Writer_Tool().execute(description="US ZIP", should_match="12345, 12345-6789",
                                        should_not_match=["1234", "12345-67"])
    assert out["all_passed"] is True and out["tested"] and out["attempts"] == 1 and len(engine.calls) == 1
    assert [r["passed"] for r in out["results"]] == [True] * 4


def test_regex_retries_with_failures(fake_engine):
    replies = iter([draft(r"\d{5}"), draft(r"^\d{5}$")])
    engine = fake_engine(lambda text, fmt, img: next(replies))
    out = m.Regex_Writer_Tool().execute(description="5 digits", should_match=["12345"],
                                        should_not_match='["123456"]')
    assert out["attempts"] == 2 and out["pattern"] == "^\\d{5}$" and out["all_passed"]
    assert "'123456' should not match" in engine.calls[1]["text"]


def test_regex_javascript_translation_and_flags(fake_engine):
    fake_engine(lambda text, fmt, img: draft(r"^#(?<hex>[0-9a-f]{3}){1,2}$", flags=["i", "g"]))
    out = m.Regex_Writer_Tool().execute(description="hex color", should_match=["#FFF", "#a1b2c3"],
                                        should_not_match=["#ffff", "fff"], flavor="js")
    assert out["flavor"] == "javascript" and out["all_passed"], out
    assert "(?P<hex>" in out["tested_as"] and out["flags"] == ["i", "g"]


def test_regex_go_rejects_lookaround_and_untestable_features(fake_engine):
    replies = iter([draft(r"^(?=\d)\d+$"), draft(r"^\d+$")])
    fake_engine(lambda text, fmt, img: next(replies))
    out = m.Regex_Writer_Tool().execute(description="digits", should_match=["42"], flavor="golang")
    assert out["pattern"] == "^\\d+$" and out["all_passed"] and out["attempts"] == 2
    fake_engine(lambda text, fmt, img: draft(r"^\p{L}+$"))
    out = m.Regex_Writer_Tool().execute(description="letters", should_match=["abc"], flavor="java")
    assert out["tested"] is False and out["all_passed"] is False and "Not tested" in " ".join(out["notes"])


def test_regex_rejects_catastrophic_backtracking(fake_engine):
    fake_engine(lambda text, fmt, img: draft(r"^(a+)+$"))
    out = m.Regex_Writer_Tool().execute(description="a's", should_match=["aaa"], should_not_match=["a" * 40 + "b"])
    assert out["tested"] is False and "backtracking" in out["failures"][0]


@pytest.mark.parametrize("pattern,risky", [(r"^(a+)+$", True), (r"^(\w+\s?)*$", True), (r"^(?:[a-z]+|\d+)+$", True),
                                           (r"^[\w.+-]+@([\w-]+\.)+[a-z]{2,}$", False), (r"^(\w+\s+)*$", False),
                                           (r'"(?:[^"\\]|\\.)*"', False), (r"^(\d{1,3}\.){3}\d{1,3}$", False)])
def test_backtracking_risk(pattern, risky):
    assert (m.backtracking_risk(pattern, 0) is not None) is risky


@pytest.mark.parametrize("pattern,flavor,expected", [
    (r"(?<y>\d{4})-\k<y>\z", "pcre", r"(?P<y>\d{4})-(?P=y)\Z"),
    (r"[^]x$", "javascript", r"[\s\S]x\Z"),
    (r"\Qa.b\E[[:digit:]]", "pcre", r"a\.b[0-9]"),
    (r"\x{41}\Z", "java", r"\U00000041(?=\n?\Z)"),
])
def test_to_python_regex(pattern, flavor, expected):
    assert m.to_python_regex(pattern, flavor)[0] == expected


def test_regex_input_errors(fake_engine):
    tool = m.Regex_Writer_Tool()
    assert "error" in tool.execute()
    assert "flavor" in tool.execute(description="x", flavor="cobol")["error"]
    assert "characters" in tool.execute(description="x", should_match=["a" * 3000])["error"]
    fake_engine(lambda text, fmt, img: "refused")
    assert "did not return" in tool.execute(description="x", should_match=["a"])["error"]


# --------------------------------------------------------------------------- translation
def translation(code, lang="javascript"):
    return m.Translation(source_language=lang, translated_code=code, dependencies=[],
                         api_mappings=[m.ApiMapping(source="Math.floor(a / b)", target="a // b", note="floor")],
                         behavior_differences=["Python ints do not overflow"], caveats=[], run_instructions="python x.py")


def test_translate_to_python_retries_on_syntax_error(fake_engine):
    replies = iter([translation("def f(:\n  pass"), translation("```python\ndef f(a, b):\n    return a // b\n```")])
    engine = fake_engine(lambda text, fmt, img: next(replies))
    out = m.Code_Translator_Tool().execute(code="function f(a, b) { return Math.floor(a / b); }",
                                           target_language="py")
    assert out["syntax_check"] == {"checked": True, "ok": True} and out["attempts"] == 2
    assert out["translated_code"] == "def f(a, b):\n    return a // b" and ast.parse(out["translated_code"])
    assert "javascript code to python" in engine.calls[0]["text"] and "syntax error" in engine.calls[1]["text"]
    assert out["next_step"].startswith("Run or test it with Code_Runner_Tool")
    assert out["api_mappings"][0]["target"] == "a // b"


def test_translate_to_go_detects_source(fake_engine):
    engine = fake_engine(lambda text, fmt, img: translation("package main\nfunc f() {}", "python"))
    out = m.Code_Translator_Tool().execute(code="def mean(xs):\n    return sum(xs) // len(xs)\n",
                                           target_language="Golang", instructions="no generics")
    assert out["target_language"] == "go" and out["source_language"] == "python"
    assert out["syntax_check"]["checked"] is False and "no generics" in engine.calls[0]["text"]


def test_translate_errors(fake_engine):
    tool = m.Code_Translator_Tool()
    assert "error" in tool.execute(code="", target_language="go")
    assert "target_language" in tool.execute(code="x = 1", target_language="cobol")["error"]
    assert "already" in tool.execute(code="def f():\n    return 1\n", target_language="python")["error"]
    assert "60,000" in tool.execute(code="x" * 60001, target_language="go")["error"]
    fake_engine(lambda text, fmt, img: "cut off")
    assert "did not return" in tool.execute(code="print(1)", target_language="rust", source_language="python")["error"]


def test_detect_language():
    assert m.detect_language("package main\nimport \"fmt\"\nfunc main() { fmt.Println(1) }") == "go"
    assert m.detect_language("const x: number = 1;\ninterface A { a: string }") == "typescript"
    assert m.detect_language("#include <iostream>\nint main() { std::cout << 1; }") == "cpp"
