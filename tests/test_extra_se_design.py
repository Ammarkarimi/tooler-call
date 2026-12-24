import json

import pytest

from tooler.tools.extra import se_design
from tooler.tools.extra._common import CATEGORIES
from tooler.tools.extra.se_design import Code_Formatter_Tool, Graph_Algorithms_Tool, UML_Class_Extractor_Tool

TOOLS = [UML_Class_Extractor_Tool, Graph_Algorithms_Tool, Code_Formatter_Tool]

SAMPLE = '''
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional


class Color(Enum):
    RED = 1
    GREEN = 2


class Engine:
    def start(self) -> bool:
        return True


class Animal(ABC):
    count = 0

    def __init__(self, name: str, owner: "Owner"):
        self.name = name
        self._age = 0
        self.__secret = "x"
        self.owner = owner

    @abstractmethod
    def speak(self) -> str: ...

    @staticmethod
    def create(name: str) -> "Animal": ...

    @property
    def label(self) -> str:
        return self.name


class Dog(Animal):
    def speak(self) -> str:
        return "woof"

    def fetch(self, toy: "Toy", times: int = 1) -> None:
        pass


@dataclass
class Owner:
    name: str
    pets: List[Animal] = field(default_factory=list)
    engine: Engine = field(default_factory=Engine)
    color: Optional[Color] = None


class Toy:
    pass
'''


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert cls.tool_category in CATEGORIES and cls.tool_category == "Software engineering"
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert tool.get_metadata()["user_metadata"]["limitation"]


# UML ------------------------------------------------------------------------ #
def test_uml_model_and_relationships():
    result = UML_Class_Extractor_Tool().execute(code=SAMPLE)
    assert result["class_count"] == 6
    rels = {(r["kind"], r["from"], r["to"]) for r in result["model"]["relationships"]}
    assert ("inheritance", "Dog", "Animal") in rels
    assert ("composition", "Owner", "Engine") in rels          # built by default_factory
    assert ("association", "Owner", "Animal") in rels          # List[Animal], not constructed
    assert ("association", "Animal", "Owner") in rels          # injected through __init__
    assert ("dependency", "Dog", "Toy") in rels                # parameter type
    pets = next(r for r in result["model"]["relationships"] if r.get("label") == "pets")
    assert pets["multiplicity"] == "*"
    animal = next(c for c in result["model"]["classes"] if c["name"] == "Animal")
    attrs = {a["name"]: a for a in animal["attributes"]}
    assert attrs["_age"]["visibility"] == "#" and attrs["_age"]["type"] == "int"
    assert attrs["__secret"]["visibility"] == "-"
    assert attrs["count"]["static"] is True and attrs["label"]["kind"] == "property"
    assert "abstract" in animal["stereotypes"]
    methods = {m["name"]: m for m in animal["methods"]}
    assert methods["speak"]["flags"] == ["abstract"] and methods["create"]["flags"] == ["static"]
    color = next(c for c in result["model"]["classes"] if c["name"] == "Color")
    assert color["members"] == ["RED", "GREEN"]
    mermaid, plantuml = result["mermaid"], result["plantuml"]
    assert mermaid.startswith("classDiagram") and "Animal <|-- Dog" in mermaid
    assert "Owner *-- Engine : engine" in mermaid and 'Owner --> "*" Animal : pets' in mermaid
    assert "+speak() str*" in mermaid and "+List~Animal~ pets" in mermaid and "<<enumeration>>" in mermaid
    assert plantuml.startswith("@startuml") and plantuml.endswith("@enduml")
    assert "abstract class Animal" in plantuml and "enum Color" in plantuml and "{abstract} +speak() : str" in plantuml
    assert "Diagram_Generator_Tool" in result["render_with"]


def test_uml_self_attribute_inference_and_files():
    files = {
        "engine.py": "class Engine:\n    pass\n\nclass Part:\n    pass\n",
        "car.py": ("class Car:\n    def __init__(self, engine: 'Engine' = None):\n        self.engine = engine\n"
                   "        self.parts = [Part(), Part()]\n        self.spare = None\n        self.spare = Engine()\n"
                   "        self.ok, self.n = True, 3\n"),
    }
    result = UML_Class_Extractor_Tool().execute(files=json.dumps(files), output="json")
    assert result["files_parsed"] == ["engine.py", "car.py"]
    car = next(c for c in result["model"]["classes"] if c["name"] == "Car")
    types = {a["name"]: a.get("type") for a in car["attributes"]}
    assert types == {"engine": "Engine", "parts": "list[Part]", "spare": "Engine | None", "ok": "bool", "n": "int"}
    kinds = {(r["kind"], r["to"], r.get("label"), r.get("multiplicity")) for r in result["model"]["relationships"]}
    assert ("association", "Engine", "engine", "1") in kinds
    assert ("composition", "Part", "parts", "*") in kinds
    assert ("composition", "Engine", "spare", "0..1") in kinds
    assert "mermaid" not in result


def test_uml_filters_and_errors():
    tool = UML_Class_Extractor_Tool()
    result = tool.execute(code=SAMPLE, output="mermaid", include_private="false", classes="Animal, Dog")
    assert result["class_count"] == 2 and "_age" not in result["mermaid"] and "__secret" not in result["mermaid"]
    assert "plantuml" not in result
    assert "error" in tool.execute(code="")
    assert "error" in tool.execute(code="def broken(:\n")
    assert "error" in tool.execute(code="x = 1\n")
    assert "error" in tool.execute(code=SAMPLE, classes=["Nope"])
    fenced = tool.execute(code="```python\nclass A:\n    pass\n```")
    assert fenced["class_count"] == 1


def test_uml_shrinks_large_results():
    code = "\n".join(f"class C{i}:\n" + "".join(f"    def method_{j}(self, value: int, other: str) -> int: ...\n"
                                               for j in range(8)) for i in range(40))
    result = UML_Class_Extractor_Tool().execute(code=code)
    assert len(json.dumps(result)) <= se_design.BUDGET
    assert any("Shortened" in n for n in result["notes"])


# Graphs --------------------------------------------------------------------- #
BUILD = "lib -> core\ncore -> app\nlib -> tests\napp -> tests\nlib -> docs"


def test_topological_sort_and_levels():
    result = Graph_Algorithms_Tool().execute(edges=BUILD)
    assert result["is_dag"] and result["order"] == ["lib", "core", "app", "tests", "docs"]
    assert result["levels"] == [["lib"], ["core", "docs"], ["app"], ["tests"]]


def test_topological_sort_reports_cycle():
    result = Graph_Algorithms_Tool().execute(edges=[["a", "b"], ["b", "c"], ["c", "a"], ["x", "a"]], action="toposort")
    assert result["is_dag"] is False and result["cycle"] == ["a", "b", "c", "a"]
    assert result["ordered_before_cycle"] == ["x"]


def test_edge_formats():
    tool = Graph_Algorithms_Tool()
    text = 'digraph G {\n  "a" -> "b" [weight=2];\n  b -> c -> d\n  e <- d\n  f, g, 4\n  h: i, j\n}'
    result = tool.execute(edges=text, action="degrees")
    assert result["node_count"] == 10 and result["edge_count"] == 7
    assert result["sources"] == ["a", "f", "h"]
    dict_edges = tool.execute(edges={"a": ["b", "c"], "b": {"c": 1}}, action="degrees")
    assert dict_edges["edge_count"] == 3
    objects = tool.execute(edges=[{"from": "a", "to": "b", "weight": "2.5"}], action="shortest_path", source="a",
                           target="b")
    assert objects["distance"] == 2.5


def test_cycles_directed_and_undirected():
    tool = Graph_Algorithms_Tool()
    result = tool.execute(edges="a -> b\nb -> c\nc -> a\nb -> a\nd -> d", action="cycles")
    assert result["cycle_count"] == 3 and ["d", "d"] in result["cycles"]
    assert tool.execute(edges=BUILD, action="cycles")["has_cycles"] is False
    undirected = tool.execute(edges="a -- b\nb -- c\nc -- a\nc -- d", directed="false", action="cycles")
    assert undirected["cycles"] == [["a", "b", "c", "a"]]
    capped = tool.execute(edges=[[str(i), str(j)] for i in range(6) for j in range(6) if i != j], action="cycles",
                          max_cycles="5")
    assert capped["cycle_count"] == 5 and capped["truncated"]


def test_shortest_paths():
    tool = Graph_Algorithms_Tool()
    weighted = tool.execute(edges=[["A", "B", 4], ["A", "C", 1], ["C", "B", 2]], action="dijkstra", source="A",
                            target="b")
    assert weighted["path"] == ["A", "C", "B"] and weighted["distance"] == 3 and "dijkstra" in weighted["method"]
    hops = tool.execute(edges=[["A", "B", 4], ["A", "C", 1], ["C", "B", 2]], action="shortest_path", source="A",
                        target="B", use_weights=False)
    assert hops["path"] == ["A", "B"] and hops["hops"] == 1
    negative = tool.execute(edges=[["a", "b", 4], ["a", "c", 5], ["c", "b", -3]], action="shortest_path",
                            source="a", target="b")
    assert negative["distance"] == 2 and "bellman" in negative["method"]
    unreachable = tool.execute(edges="a -> b\nc -> d", action="shortest_path", source="a", target="d")
    assert unreachable["reachable"] is False
    everything = tool.execute(edges="a -> b\nb -> c\nx -> y", action="shortest_path", source="a")
    assert everything["distances"] == {"a": 0, "b": 1, "c": 2} and everything["unreachable"] == ["x", "y"]
    assert "Did you mean" in tool.execute(edges="alpha -> beta", action="shortest_path", source="alpah")["error"]


def test_components():
    result = Graph_Algorithms_Tool().execute(edges="a -> b -> c\nc -> a\nc -> d\nx, y", action="scc")
    assert result["weak_count"] == 2 and result["strongly_connected"] == [["a", "b", "c"]]
    undirected = Graph_Algorithms_Tool().execute(edges="a, b\nc, d\nd, e", directed=False, action="components")
    assert undirected["components"] == [["c", "d", "e"], ["a", "b"]]


def test_critical_path():
    tool = Graph_Algorithms_Tool()
    result = tool.execute(edges=[["design", "build"], ["build", "test"], ["design", "docs"]],
                          nodes={"design": 3, "build": 5, "test": 2, "docs": 1}, action="critical_path")
    assert result["project_duration"] == 10 and result["critical_path"] == ["design", "build", "test"]
    docs = next(r for r in result["schedule"] if r["node"] == "docs")
    assert docs["earliest_start"] == 3 and docs["latest_start"] == 9 and docs["slack"] == 6
    tasks = tool.execute(nodes=[{"name": "a", "duration": "2"}, {"name": "b", "duration": 3, "depends_on": "a"},
                                {"name": "c", "duration": 1, "depends_on": ["a"]}], action="cpm")
    assert tasks["project_duration"] == 5 and tasks["critical_path"] == ["a", "b"]
    events = tool.execute(edges="s -> a: 2\ns -> b: 5\na -> t: 4\nb -> t: 2", action="critical_path")
    assert events["project_duration"] == 7 and events["critical_path"] == ["s", "b", "t"]
    assert "cycle" in tool.execute(edges="a -> b\nb -> a", action="critical_path")["error"]
    assert "negative" in tool.execute(edges="a -> b", nodes={"a": -1}, action="critical_path")["error"]


def test_degrees_and_reachability():
    tool = Graph_Algorithms_Tool()
    degrees = tool.execute(edges="a -> b\na -> c\nd", action="degrees")
    assert degrees["degrees"]["a"] == {"in": 0, "out": 2} and degrees["isolated"] == ["d"]
    assert degrees["sinks"] == ["b", "c"]
    reach = tool.execute(edges=BUILD, action="dependents", node="core")
    assert reach["downstream"]["all"] == ["app", "tests"] and reach["upstream"]["all"] == ["lib"]


def test_graph_errors_and_limits():
    tool = Graph_Algorithms_Tool()
    assert "error" in tool.execute(edges="", action="degrees")
    assert "Unknown action" in tool.execute(edges=BUILD, action="pagerank")["error"]
    assert "error" in tool.execute(edges=[["a"]])
    assert "error" in tool.execute(edges=[["a", "b", "heavy"]])
    assert "error" in tool.execute(edges=BUILD, action="shortest_path")
    assert "error" in tool.execute(edges="a -- b", directed=False, action="topological_sort")
    many = [[f"n{i}", f"n{i + 1}"] for i in range(5001)]
    assert "Too many edges" in tool.execute(edges=many)["error"]
    big = tool.execute(edges=[[f"node{i}", f"node{i + 1}"] for i in range(3000)], action="topological_sort")
    assert len(json.dumps(big)) <= se_design.BUDGET + 200 and any("cut" in n for n in big["notes"])


# Formatter ------------------------------------------------------------------ #
def test_format_python_with_ruff():
    result = Code_Formatter_Tool().execute(code="def f(a,b):\n  return {'x':a+b}", language="py")
    assert result["formatted"] == 'def f(a, b):\n    return {"x": a + b}\n'
    assert result["changed"] and result["diff"].startswith("--- original")
    single = Code_Formatter_Tool().execute(code='x = "a"\n', quote_style="single", language="python")
    assert single["formatted"] == "x = 'a'\n"
    same = Code_Formatter_Tool().execute(code="x = 1\n", language="python")
    assert same["changed"] is False and "diff" not in same


def test_format_python_errors(monkeypatch):
    tool = Code_Formatter_Tool()
    error = tool.execute(code="def f(:\n", language="python")["error"]
    assert "Syntax error at line 1" in error
    monkeypatch.setattr(se_design, "ruff_binary", lambda *a, **k: None)
    assert "Ruff is not available" in tool.execute(code="x=1", language="python")["error"]


def test_format_json_yaml():
    tool = Code_Formatter_Tool()
    result = tool.execute(code='{"b":1,"a":[1,2],"b":3}', sort_keys="true")
    assert result["language"] == "json" and result["formatted"].startswith('{\n  "a": [')
    assert '"b": 3' in result["formatted"] and "Duplicate" in result["notes"][0]
    assert tool.execute(code='{"a": [1, 2]}', language="json", indent=0)["formatted"] == '{"a":[1,2]}'
    assert "line 1, column" in tool.execute(code='{"a": }', language="json")["error"]
    yaml_result = tool.execute(code="b:   1\na:\n    - x   # note\n", language="yml", sort_keys=True)
    assert yaml_result["formatted"] == "a:\n- x\nb: 1\n" and "comments" in yaml_result["notes"][0]
    assert "Invalid YAML" in tool.execute(code="a: [1, 2\n", language="yaml")["error"]


def test_format_xml_html():
    tool = Code_Formatter_Tool()
    xml = tool.execute(code='<?xml version="1.0"?><root><a x="1">t</a><b/></root>')
    assert xml["language"] == "xml"
    assert xml["formatted"] == '<?xml version="1.0"?>\n<root>\n  <a x="1">t</a>\n  <b/>\n</root>'
    assert "Invalid XML" in tool.execute(code="<a><b></a>", language="xml")["error"]
    assert "entity" in tool.execute(code='<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>', language="xml")["error"]
    html = tool.execute(code="<div><p>a &lt; b</p></div>", language="html")
    assert html["formatted"] == "<div>\n  <p>\n    a &lt; b\n  </p>\n</div>"


def test_format_sql():
    tool = Code_Formatter_Tool()
    query = ("select id, name, count(*) as n from users u left join orders o on o.user_id = u.id where o.total > 10 "
             "and o.day between 1 and 2 group by id, name order by name")
    result = tool.execute(code=query)
    assert result["language"] == "sql"
    assert result["formatted"] == ("SELECT id,\n       name,\n       count(*) AS n\nFROM users u\n"
                                   "LEFT JOIN orders o ON o.user_id = u.id\nWHERE o.total > 10\n"
                                   "  AND o.day BETWEEN 1 AND 2\nGROUP BY id, name\nORDER BY name")
    sub = tool.execute(code="select * from t where id in (select id from u); insert into t (a) values (1), (2)",
                       language="sql", keyword_case="lower")
    assert sub["formatted"] == ("select *\nfrom t\nwhere id in (\n    select id\n    from u\n);\n\n"
                                "insert into t (a)\nvalues (1),\n       (2)")
    strings = tool.execute(code="select 'from x where' as s -- keep where\nfrom t", language="sql")
    assert "'from x where'" in strings["formatted"] and "-- keep where\nFROM t" in strings["formatted"]


def test_format_inputs_and_long_output(tmp_path):
    tool = Code_Formatter_Tool()
    tool.set_custom_output_dir(str(tmp_path))
    assert "error" in tool.execute(code="")
    assert "Unsupported" in tool.execute(code="x", language="cobol")["error"]
    assert "quote_style" in tool.execute(code="x=1", language="python", quote_style="backtick")["error"]
    assert "too long" in tool.execute(code="x" * 200_001)["error"]
    fenced = tool.execute(code='```json\n{"a":1}\n```')
    assert fenced["language"] == "json"
    big = tool.execute(code=json.dumps({f"key{i}": list(range(5)) for i in range(300)}), language="json")
    assert big["truncated"] and len(big["formatted"]) <= se_design.SHOWN_CHARS
    with open(big["file"], encoding="utf-8") as handle:
        assert json.loads(handle.read())["key299"] == [0, 1, 2, 3, 4]
