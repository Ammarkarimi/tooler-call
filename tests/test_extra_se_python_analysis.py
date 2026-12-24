import json

import pytest

from tooler.tools.extra import se_python_analysis as mod
from tooler.tools.extra._common import CATEGORIES
from tooler.tools.extra.se_python_analysis import (
    Docstring_Coverage_Tool,
    Python_Complexity_Tool,
    Python_Import_Graph_Tool,
)

TOOLS = [Python_Complexity_Tool, Docstring_Coverage_Tool, Python_Import_Graph_Tool]

COMPLEX = '''
def f(x, y=1, *args, **kw):
    if x and y or x:
        for i in range(3):
            if i:
                pass
        else:
            pass
    elif y:
        return 2
    else:
        try:
            pass
        except ValueError:
            pass
        except KeyError:
            pass
    with open(x) as fh:
        assert fh
    a = [i for i in x if i if i]
    b = 1 if x else 2
    match x:
        case 1:
            pass
        case _:
            pass
    return a, b


class C:
    def m(self, a, b):
        def inner():
            return 1
        return inner

    async def am(self):
        return None
'''


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert cls.tool_category in CATEGORIES and cls.tool_category == "Software engineering"
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert tool.user_metadata["limitation"] and tool.input_types["code"]


@pytest.mark.parametrize("cls", TOOLS)
def test_input_errors(cls, monkeypatch):
    tool = cls()
    assert "error" in tool.execute()
    assert "error" in tool.execute(files="not json at all")
    broken = tool.execute(code="def f(:\n    pass\n")
    assert "error" in broken and broken["syntax_errors"][0]["line"] == 1
    monkeypatch.setattr(mod, "MAX_TOTAL_BYTES", 100)
    assert "too large" in tool.execute(code="x = 1\n" * 50)["error"]


def test_grades():
    assert [mod._grade(n) for n in (1, 5, 6, 10, 11, 20, 21, 30, 31, 40, 41)] == list("AABBCCDDEEF")


def test_complexity_counts_like_radon():
    result = Python_Complexity_Tool().execute(code=COMPLEX)
    by_name = {f["name"]: f for f in result["functions"]}
    f = by_name["f"]
    # 1 + if 1 + bool ops 2 + for/else 2 + inner if 1 + elif 1 + 2 excepts + with 1 + assert 1
    # + comprehension with two ifs 3 + ternary 1 + match (one non-wildcard case) 1
    assert f["complexity"] == 17 and f["grade"] == "C"
    assert f["nesting"] == 3 and f["params"] == 4 and f["returns"] == 2 and f["lines"] == 26
    assert f["flags"] and result["functions"][0]["name"] == "f"
    assert by_name["C.m"]["params"] == 2 and by_name["C.m"]["kind"] == "method"
    assert by_name["C.m.inner"]["kind"] == "nested function"
    assert by_name["C.am"]["kind"] == "async method"
    summary = result["summary"]
    assert summary["functions"] == 4 and summary["total_complexity"] == 20 and summary["max_complexity"] == 17
    assert summary["grades"]["C"] == 1 and summary["grades"]["A"] == 3
    hints = result["refactoring_hints"]
    assert hints[0]["name"] == "f" and hints[0]["breakdown"]["except"] == 2 and hints[0]["hints"]


def test_complexity_elif_does_not_nest_and_options_coerce():
    code = "def g(v):\n    if v == 1:\n        return 1\n    elif v == 2:\n        return 2\n    elif v == 3:\n" \
           "        return 3\n    return 0\n\ndef h():\n    pass\n"
    files = json.dumps({"pkg/a.py": code, "pkg/bad.py": "def x(:\n", "README.md": "# hi"})
    result = Python_Complexity_Tool().execute(files=files, min_complexity="2", limit="5")
    assert [f["name"] for f in result["functions"]] == ["g"]
    assert result["functions"][0]["nesting"] == 1 and result["functions"][0]["complexity"] == 4
    assert result["syntax_errors"][0]["file"] == "pkg/bad.py"
    assert any("README.md" in n for n in result["notes"])
    assert "error" in Python_Complexity_Tool().execute(code="x = 1", sort_by="colour")
    by_lines = Python_Complexity_Tool().execute(code=COMPLEX, sort_by="lines", limit=1)
    assert by_lines["functions"][0]["name"] == "f" and len(by_lines["functions"]) == 1


def test_complexity_result_is_compact():
    code = "\n".join(f"def f{i}(a, b):\n    if a and b:\n        return a\n    return b\n" for i in range(400))
    result = Python_Complexity_Tool().execute(code=code, limit=100)
    assert len(json.dumps(result)) < 9000 and result["summary"]["functions"] == 400


DOCS = {
    "pkg/__init__.py": "",
    "pkg/core.py": '''"""Core module."""


def add(a: int, b: int) -> int:
    """Add two numbers.

    Args:
        a (int): First.
        c: Stale name.

    Returns:
        int: The sum.
    """
    return a + b


def numpy_style(x, y):
    """Scale.

    Parameters
    ----------
    x : float
        Value.
    y : float
        Factor.
    """
    print(x, y)


def rest_style(p):
    """Log it.

    :param p: the thing
    :returns: nothing really
    """
    print(p)


def _private():
    pass


class Widget:
    """A widget.

    Args:
        size: Size.
        colour: Not a real parameter.
    """

    def __init__(self, size):
        self.size = size

    def render(self):
        return str(self.size)
''',
    "tests/test_core.py": "def test_add():\n    assert True\n",
}


def test_docstring_coverage_and_issues():
    result = Docstring_Coverage_Tool().execute(files=DOCS)
    coverage = result["coverage"]
    assert coverage["modules"] == {"documented": 1, "total": 2, "percent": 50.0}  # empty __init__.py not counted
    assert coverage["functions"]["documented"] == 3 and coverage["functions"]["total"] == 5
    assert coverage["methods"] == {"documented": 0, "total": 1, "percent": 0.0}  # __init__ skipped by default
    assert coverage["classes"]["documented"] == 1
    missing = {(m["name"], m["line"]) for m in result["missing_docstrings"]}
    assert ("_private", 39) in missing and ("Widget.render", 54) in missing and ("test_add", 1) in missing
    issues = {i["name"]: i for i in result["docstring_issues"]}
    assert issues["add"]["documented_not_in_signature"] == ["c"] and issues["add"]["undocumented_params"] == ["b"]
    assert issues["rest_style"]["returns"].startswith("documents a return value")
    assert issues["Widget"]["documented_not_in_signature"] == ["colour"] and issues["Widget"]["against"] == "__init__"
    assert "numpy_style" not in issues
    styles = result["docstring_styles"]
    assert styles["counts"]["google"] == 2 and styles["counts"]["numpy"] == 1 and styles["counts"]["rest"] == 1
    assert styles["dominant"] == "google"
    assert {s["name"] for s in styles["other_style"]} == {"numpy_style", "rest_style"}
    annotations = result["type_annotations"]
    assert annotations["parameters"]["annotated"] == 2
    assert any(m["name"] == "numpy_style" and m["params"] == ["x", "y"] and m["return"]
               for m in annotations["missing"])


def test_docstring_skip_options():
    result = Docstring_Coverage_Tool().execute(files=json.dumps(DOCS), skip_private="true", skip_tests=True,
                                               skip_dunder="no")
    names = {m["name"] for m in result["missing_docstrings"]}
    assert "_private" not in names and "test_add" not in names and "Widget.__init__" in names
    assert result["coverage"]["methods"]["total"] == 2
    assert any("test file" in n for n in result["notes"])


def test_import_graph_cycles_classification_and_unused():
    files = {
        "pkg/__init__.py": "from .a import x\n",
        "pkg/a.py": "from . import b\nx = 1\nprint(b)\n",
        "pkg/b.py": "from pkg import a\nimport json\nimport yaml\n\ndef later():\n    from pkg.c import y\n"
                    "    return y, a, json\n",
        "pkg/c.py": "import pkg.b\nimport cv2 as cv\ny = pkg.b\n",
        "main.py": "import os, sys\nimport pkg.a\nfrom typing import TYPE_CHECKING, List\n"
                   "if TYPE_CHECKING:\n    from collections import OrderedDict\n"
                   "try:\n    import ujson as fastjson\nexcept ImportError:\n    fastjson = None\n"
                   "__all__ = ['sys']\n\ndef run(d: 'OrderedDict') -> None:\n    print(os.getcwd(), pkg, fastjson)\n",
    }
    result = Python_Import_Graph_Tool().execute(files=files)
    rows = {r["file"]: r for r in result["files"]}
    assert rows["main.py"]["stdlib"] == ["os", "sys", "typing", "collections"]
    assert rows["main.py"]["local"] == ["pkg.a"] and rows["main.py"]["third_party"] == ["ujson"]
    assert rows["pkg/a.py"]["local"] == ["pkg.b"] and rows["pkg/b.py"]["local"] == ["pkg.a", "pkg.c"]
    cycles = result["cycles"]
    assert cycles[0]["path"] == ["pkg.a", "pkg.b", "pkg.a"] and cycles[0]["import_time"] is True
    assert cycles[0]["lines"] == ["pkg/a.py:1", "pkg/b.py:1"]
    deferred = [c for c in cycles if not c["import_time"]]
    assert deferred and set(deferred[0]["path"]) == {"pkg.b", "pkg.c"}
    packages = {p["import"]: p for p in result["third_party_packages"]}
    assert packages["yaml"]["pypi"] == "PyYAML" and packages["cv2"]["pypi"] == "opencv-python"
    assert packages["ujson"].get("optional") is True and packages["yaml"].get("optional") is None
    assert result["requirements"] == ["opencv-python", "PyYAML", "ujson"]
    unused = {(u["file"], u["name"]) for u in result["unused_imports"]}
    assert ("pkg/b.py", "yaml") in unused and ("pkg/c.py", "cv") in unused and ("main.py", "List") in unused
    assert ("main.py", "sys") not in unused and ("main.py", "OrderedDict") not in unused
    assert ("pkg/__init__.py", "x") in unused and ("main.py", "TYPE_CHECKING") not in unused
    mermaid = result["mermaid"]
    assert mermaid.startswith("graph LR") and '["pkg.a"]' in mermaid and "-.->" in mermaid and "class " in mermaid


def test_import_graph_snippet_reexport_and_unresolved():
    code = "import readline as readline\nfrom .missing import thing\nimport sklearn.linear_model\n" \
           "import google.cloud.storage\nprint(sklearn, google)\n"
    result = Python_Import_Graph_Tool().execute(code=code, include_mermaid="false")
    assert "mermaid" not in result
    assert [u["name"] for u in result["unused_imports"]] == ["thing"]  # 'readline as readline' is a re-export
    assert result["files"][0]["unresolved"] == [".missing (beyond the top-level package)"] or \
        result["files"][0]["unresolved"] == [".missing"]
    packages = {p["import"]: p["pypi"] for p in result["third_party_packages"]}
    assert packages == {"google": "google-cloud-storage", "sklearn": "scikit-learn"}


def test_import_graph_shadowing_and_src_layout():
    files = {"src/app/__init__.py": "", "src/app/main.py": "from app import util\nutil.go()\n",
             "src/app/util.py": "def go():\n    pass\n", "scripts/run.py": "import helper\nhelper.x()\n",
             "scripts/helper.py": "x = print\n", "json.py": "", "tool.py": "import json\njson.dumps(1)\n"}
    result = Python_Import_Graph_Tool().execute(files=files)
    rows = {r["file"]: r for r in result["files"]}
    assert rows["src/app/main.py"]["local"] == ["app.util"]
    assert rows["scripts/run.py"]["local"] == ["scripts.helper"]
    assert rows["tool.py"]["local"] == ["json"]
    assert any("shadows the standard library" in n for n in result["notes"])
    assert result["summary"]["cycles"] == 0
