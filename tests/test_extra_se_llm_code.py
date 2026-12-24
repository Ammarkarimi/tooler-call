import pytest

from tooler.tools.extra import se_llm_code as m
from tooler.tools.extra._common import CATEGORIES

TOOLS = [m.Unit_Test_Generator_Tool, m.Code_Explainer_Tool, m.Code_Snippet_Review_Tool]

PY_CODE = '''import math


class Stack:
    def __init__(self):
        self.items = []

    def push(self, item):
        self.items.append(item)

    def pop(self):
        if not self.items:
            raise IndexError("pop from empty stack")
        return self.items.pop()


def divide(a, b):
    if b == 0:
        raise ValueError("b must not be zero")
    return a / b
'''

GOOD_TESTS = '''import pytest
from main import Stack, divide


def test_divide():
    """Divides two numbers."""
    assert divide(6, 3) == 2


def test_divide_by_zero():
    with pytest.raises(ValueError):
        divide(1, 0)


class TestStack:
    def test_push_pop(self):
        s = Stack()
        s.push(1)
        assert s.pop() == 1
        assert s.items == []
'''

BAD_TESTS = '''from main import divide, multiply


def test_multiply():
    s = Stack()
    s.peek()
    assert multiply(2, 3) == 6
'''


def make_tests(code, cases=None):
    return m.UnitTestFile(test_file_name="whatever.py", test_code=code,
                          test_cases=cases or [m.UnitTestCase(name="test_divide", checks="normal division")],
                          how_to_run="pytest", notes=["Assumes float division."])


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in CATEGORIES and tool.tool_category == "Software engineering"
    assert cls.load_with_all is False and cls.require_llm_engine is True
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(")
                                      for d in tool.demo_commands)
    assert cls(model_string="gpt-4o-mini").model_string == "gpt-4o-mini"


@pytest.mark.parametrize("language,code", [
    ("python", "import os\ndef f(x):\n    return x\n"),
    ("javascript", "const fs = require('fs');\nfunction a(b) { console.log(b); }\nmodule.exports = { a };"),
    ("typescript", "export interface A { x: number }\nexport function f(a: string): number { return 1; }"),
    ("java", "import java.util.List;\npublic class A {\n  public static void main(String[] args) {}\n}"),
    ("go", "package main\nimport \"fmt\"\nfunc main() {\n  x := 1\n  fmt.Println(x)\n}"),
    ("csharp", "using System;\nnamespace A {\n public class B { public string Name { get; set; } }\n}"),
    ("ruby", "require 'json'\nclass A\n  attr_accessor :x\n  def f(y)\n    puts y\n  end\nend"),
    ("rust", "use std::io;\nfn main() {\n    let mut x = vec![1];\n    println!(\"{}\", x[0]);\n}"),
    ("php", "<?php\nfunction f($a) { return $a; }"),
])
def test_detect_language(language, code):
    assert m.detect_language(code) == language


def test_detect_language_unclear():
    assert m.detect_language("hello world") == ""


def test_python_outline_and_checks():
    tree, error = m.parse_python(PY_CODE)
    assert error is None
    outline = m.python_outline(tree)
    assert [f["name"] for f in outline["functions"]] == ["divide"]
    stack = outline["classes"][0]
    assert stack["name"] == "Stack" and [x["name"] for x in stack["methods"]] == ["__init__", "push", "pop"]
    assert stack["attributes"] == ["items"] and outline["imports"] == ["math"]
    info = m.module_info(tree)
    assert m.check_python_tests(GOOD_TESTS, "main", info) == []
    problems = m.check_python_tests(BAD_TESTS, "main", info)
    text = " ".join(problems)
    assert "multiply" in text and "Stack" in text
    assert m.check_python_tests("def test_x(:\n", "main", info)[0].startswith("The test file does not parse")


def test_method_check_on_instances():
    info = m.module_info(m.parse_python(PY_CODE)[0])
    code = "from main import Stack\n\ndef test_peek():\n    s = Stack()\n    assert s.peek() is None\n"
    assert m.check_python_tests(code, "main", info) == ["`s.peek`: class `Stack` has no method or attribute `peek`."]


def test_unit_tests_python_happy_path(fake_engine, tmp_path):
    engine = fake_engine(lambda text, fmt, img: make_tests(GOOD_TESTS))
    tool = m.Unit_Test_Generator_Tool()
    tool.set_custom_output_dir(str(tmp_path))
    result = tool.execute(code=PY_CODE)
    assert "error" not in result
    assert result["language"] == "python" and result["framework"] == "pytest"
    assert result["test_file_name"] == "test_main.py" and result["verification"]["status"] == "passed"
    assert "python -m pytest -q test_main.py" in result["how_to_run"]
    names = [c["name"] for c in result["test_cases"]]
    assert names == ["test_divide", "test_divide_by_zero", "TestStack.test_push_pop"]
    assert result["test_cases"][0]["checks"] == "normal division"
    assert open(result["test_file"], encoding="utf-8").read().startswith("import pytest")
    prompt = engine.calls[0]["text"]
    assert "divide(a, b)" in prompt and "method push(self, item)" in prompt and engine.calls[0]["response_format"] \
        is m.UnitTestFile
    assert len(engine.calls) == 1


def test_unit_tests_retry_fixes_problems(fake_engine, tmp_path):
    answers = iter([make_tests(BAD_TESTS), make_tests("```python\n" + GOOD_TESTS + "```")])
    engine = fake_engine(lambda text, fmt, img: next(answers))
    tool = m.Unit_Test_Generator_Tool()
    tool.set_custom_output_dir(str(tmp_path))
    result = tool.execute(code=PY_CODE, module_name="main.py")
    assert len(engine.calls) == 2 and "multiply" in engine.calls[1]["text"]
    assert result["verification"]["status"] == "passed" and not result["test_code"].startswith("```")
    assert any("regenerated" in note for note in result["notes"])


def test_unit_tests_problems_remain(fake_engine, tmp_path):
    fake_engine(lambda text, fmt, img: make_tests(BAD_TESTS))
    tool = m.Unit_Test_Generator_Tool()
    tool.set_custom_output_dir(str(tmp_path))
    result = tool.execute(code=PY_CODE)
    assert result["verification"]["status"] == "problems" and result["verification"]["problems"]


def test_unit_tests_javascript_and_coercion(fake_engine, tmp_path):
    js = "function add(a, b) { return a + b; }\nmodule.exports = { add };"
    test_js = "const { add } = require('./main');\ntest('adds', () => { expect(add(1, 2)).toBe(3); });"
    engine = fake_engine(lambda text, fmt, img: m.UnitTestFile(
        test_file_name="main.test.js", test_code=test_js, test_cases=[m.UnitTestCase(name="adds", checks="sum")],
        how_to_run="npx jest main.test.js", notes=[]))
    tool = m.Unit_Test_Generator_Tool()
    tool.set_custom_output_dir(str(tmp_path))
    result = tool.execute(code=js.split("\n"), language="JS", framework="Jest")
    assert result["language"] == "javascript" and result["framework"] == "jest"
    assert result["test_file_name"] == "main.test.js" and result["verification"]["status"] == "not checked"
    assert "warning" not in result["verification"] and "add" in engine.calls[0]["text"]


def test_unit_tests_errors(fake_engine):
    tool = m.Unit_Test_Generator_Tool()
    assert "error" in tool.execute(code="  ")
    assert "60,000" in tool.execute(code="x = 1\n" * 20000)["error"]
    assert "language" in tool.execute(code="hello world")["error"]
    assert "pytest" in tool.execute(code=PY_CODE, framework="jest")["error"]
    fake_engine(lambda text, fmt, img: "I cannot help with that.")
    assert "cannot help" in tool.execute(code=PY_CODE)["error"]

    def boom(text, fmt, img):
        raise RuntimeError("network down")

    fake_engine(boom)
    assert "network down" in tool.execute(code=PY_CODE)["error"]


def test_framework_alias_sets_language(fake_engine, tmp_path):
    engine = fake_engine(lambda text, fmt, img: m.UnitTestFile(
        test_file_name="CalcTest.java", test_code="class CalcTest {}", test_cases=[], how_to_run="", notes=[]))
    tool = m.Unit_Test_Generator_Tool()
    tool.set_custom_output_dir(str(tmp_path))
    result = tool.execute(code="int add(int a, int b) { return a + b; }", framework="junit")
    assert result["language"] == "java" and result["framework"] == "JUnit 5"
    assert "mvn test" in result["how_to_run"] and "JUnit 5" in engine.calls[0]["text"]


def explanation(**overrides):
    data = dict(
        summary="Defines a `Stack` and a `divide` helper; `frobnicate` is mentioned.",
        walkthrough=[m.WalkthroughStep(start_line=17, end_line=99, explanation="divide checks b."),
                     m.WalkthroughStep(start_line=4, end_line=3, explanation="Stack class."),
                     m.WalkthroughStep(start_line=500, end_line=600, explanation="beyond the code")],
        key_concepts=[m.KeyConcept(name="Exceptions", explanation="raise signals errors")],
        complexity=m.Complexity(time="O(1)", space="O(n)", reasoning="list operations"),
        pitfalls=[m.Pitfall(line=19, issue="float division", suggestion="document it"),
                  m.Pitfall(line=900, issue="bogus line", suggestion="none")])
    data.update(overrides)
    return m.CodeExplanation(**data)


def test_explainer_python(fake_engine):
    engine = fake_engine(lambda text, fmt, img: explanation())
    result = m.Code_Explainer_Tool().execute(code=PY_CODE, audience="Novice")
    assert result["audience"] == "beginner" and result["language"] == "python"
    assert [(s["start_line"], s["end_line"]) for s in result["walkthrough"]] == [(3, 4), (17, 20)]
    assert result["pitfalls"][0]["line"] == 19 and result["pitfalls"][1]["line"] is None
    assert result["outline"]["classes"][0]["name"] == "Stack"
    assert "frobnicate" in result["notes"][0] and "Stack" not in result["notes"][0]
    prompt = engine.calls[0]["text"]
    assert "Outline from Python's parser" in prompt and "17 | def divide(a, b):" in prompt


def test_explainer_other_language_and_audience(fake_engine):
    fake_engine(lambda text, fmt, img: explanation(summary="Prints a number.", walkthrough=[], pitfalls=[]))
    go = "package main\nimport \"fmt\"\nfunc Add(a, b int) int {\n  return a + b\n}"
    result = m.Code_Explainer_Tool().execute(code=go, audience="wizard")
    assert result["language"] == "go" and result["audience"] == "intermediate"
    assert result["outline"]["definitions"] == ["Add"] and "Unknown audience" in result["notes"][0]


def test_explainer_errors(fake_engine):
    assert "error" in m.Code_Explainer_Tool().execute(code="")
    fake_engine(lambda text, fmt, img: "")
    assert "error" in m.Code_Explainer_Tool().execute(code=PY_CODE)


SNIPPET = "def get_user(db, name):\n    return db.execute(f\"SELECT * FROM users WHERE name = '{name}'\")\n"

DIFF = """diff --git a/src/app.py b/src/app.py
index 111..222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -10,3 +10,4 @@ def handler():
     x = 1
-    y = 2
+    y = compute()
+    z = y / 0
     return x
"""


def finding(severity="low", line=None, file="", category="bug"):
    return m.ReviewFinding(severity=severity, category=category, file=file, line=line, issue=f"{severity} issue",
                           fix="change it")


def test_parse_diff():
    files = m.parse_diff(DIFF)
    assert len(files) == 1 and files[0]["file"] == "src/app.py"
    assert [(n, marker) for n, marker, _ in files[0]["lines"]] == [(10, " "), (None, "-"), (11, "+"), (12, "+"),
                                                                  (13, " ")]


def test_review_snippet_orders_and_fixes_verdict(fake_engine):
    engine = fake_engine(lambda text, fmt, img: m.CodeReview(
        summary="SQL built from input.", strengths=["Short"], verdict="approve", verdict_reason="Looks fine.",
        findings=[finding("low", 1, category="readability"), finding("critical", 2, category="security"),
                  finding("medium", 77)]))
    result = m.Code_Snippet_Review_Tool().execute(code=SNIPPET, context="login lookup")
    assert result["kind"] == "snippet" and result["language"] == "python"
    assert [f["severity"] for f in result["findings"]] == ["critical", "medium", "low"]
    assert result["findings"][1]["line"] is None and result["findings"][0]["line"] == 2
    assert result["verdict"] == "request changes" and result["counts"]["critical"] == 1
    assert any("verdict was changed" in n for n in result["notes"])
    assert "login lookup" in engine.calls[0]["text"] and "2 |     return db.execute" in engine.calls[0]["text"]


def test_review_diff(fake_engine):
    engine = fake_engine(lambda text, fmt, img: m.CodeReview(
        summary="Division by zero.", strengths=[], verdict="request changes", verdict_reason="Crashes.",
        findings=[finding("high", 12, file="app.py"), finding("low", 40, file="src/app.py")]))
    result = m.Code_Snippet_Review_Tool().execute(code=DIFF)
    assert result["kind"] == "diff" and result["language"] == "python" and result["files"] == ["src/app.py"]
    assert result["findings"][0] == {"severity": "high", "category": "bug", "file": "src/app.py", "line": 12,
                                     "issue": "high issue", "fix": "change it"}
    assert result["findings"][1]["line"] is None and result["verdict"] == "request changes"
    assert "    12 + |     z = y / 0" in engine.calls[0]["text"]


def test_review_clean_code_and_errors(fake_engine):
    fake_engine(lambda text, fmt, img: m.CodeReview(summary="Fine.", findings=[], strengths=["Clear names"],
                                                   verdict="request changes", verdict_reason="?"))
    result = m.Code_Snippet_Review_Tool().execute(code="def add(a, b):\n    return a + b\n", language="py")
    assert result["verdict"] == "approve" and result["findings"] == [] and result["strengths"] == ["Clear names"]
    assert "error" in m.Code_Snippet_Review_Tool().execute(code=None)
    assert "error" in m.Code_Snippet_Review_Tool().execute(code="a" * 60_001)
