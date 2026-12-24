"""Software design tools: UML class diagrams from Python code, graph algorithms on dependency graphs, code formatting.

* UML_Class_Extractor_Tool parses Python with ``ast`` (the code is never imported or run) and writes Mermaid
  ``classDiagram`` and PlantUML text plus a JSON model.
* Graph_Algorithms_Tool: topological sort, cycles, shortest paths, components, critical path, degrees and
  reachability on an edge list, in pure Python (at most 5,000 edges).
* Code_Formatter_Tool formats Python with Ruff's formatter (the one subprocess here, the Ruff binary that
  Static_Analysis_Tool uses) and JSON, YAML, XML, HTML and SQL with the standard library, PyYAML and BeautifulSoup.

No network and no keys.
"""

from __future__ import annotations

import ast
import difflib
import heapq
import json
import os
import re
import subprocess
import uuid
from collections import deque
from typing import Any, Dict, List, Optional, Set, Tuple

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result

try:
    from ..static_analysis import ruff_binary
except Exception:  # pragma: no cover - the module is part of tooler, but never let an import break this module
    def ruff_binary(download: bool = False, timeout: float = 30.0) -> Optional[str]:
        return None

BUDGET = 8500
FENCE = re.compile(r"^\s*```([\w+-]*)[^\n]*\n(.*?)\n?```\s*$", re.S)


# --------------------------------------------------------------------------- #
# Input coercion
# --------------------------------------------------------------------------- #
def _bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "n")
    return bool(value)


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _str_list(value: Any) -> List[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except ValueError:
                value = text.strip("[]").split(",")
        else:
            value = re.split(r"[,\n]", text)
    if not isinstance(value, (list, tuple, set)):
        value = [value]
    return [str(v).strip().strip("'\"") for v in value if str(v).strip()]


def _strip_fence(text: str) -> Tuple[str, str]:
    match = FENCE.match(text or "")
    return (match.group(2), match.group(1).lower()) if match else (text or "", "")


def _size(value: Any) -> int:
    return len(json.dumps(value, default=str, ensure_ascii=False))


# --------------------------------------------------------------------------- #
# UML class extraction
# --------------------------------------------------------------------------- #
COLLECTIONS = {"list", "List", "set", "Set", "frozenset", "FrozenSet", "tuple", "Tuple", "Sequence", "Iterable",
               "Iterator", "Collection", "MutableSequence", "Deque", "deque", "dict", "Dict", "Mapping",
               "MutableMapping", "DefaultDict", "defaultdict", "OrderedDict", "Counter", "AbstractSet"}
WRAPPERS = {"ClassVar", "Final", "Required", "NotRequired", "ReadOnly", "Type", "type"}
BUILTIN_CALLS = {"list", "dict", "set", "tuple", "str", "int", "float", "bool", "bytes", "frozenset", "bytearray",
                 "defaultdict", "OrderedDict", "deque", "Counter"}
ENUM_BASES = {"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"}
DATACLASS_DECORATORS = {"dataclass", "define", "frozen", "mutable", "attr.s", "attrs"}
MULT_RANK = {"1": 0, "0..1": 1, "*": 2}


def _dotted(node: Any) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    if isinstance(node, ast.Subscript):
        return _dotted(node.value)
    try:
        return ast.unparse(node)
    except Exception:
        return "?"


def _last(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _is_none(node: Any) -> bool:
    return (isinstance(node, ast.Constant) and node.value is None) or (isinstance(node, ast.Name) and node.id == "None")


def _ann_text(node: Any) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return clip(node.value.strip(), 60)
    try:
        return clip(ast.unparse(node), 60)
    except Exception:
        return "?"


def _type_refs(node: Any, mult: str = "1", depth: int = 0) -> List[Tuple[str, str]]:
    """Class names an annotation refers to, with a UML multiplicity ('1', '0..1' or '*')."""
    if node is None or depth > 8:
        return []
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            try:
                return _type_refs(ast.parse(node.value.strip(), mode="eval").body, mult, depth + 1)
            except SyntaxError:
                return []
        return []
    if isinstance(node, ast.Name):
        return [(node.id, mult)]
    if isinstance(node, ast.Attribute):
        return [(node.attr, mult)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        parts: List[Any] = []
        stack = [node]
        while stack:
            item = stack.pop()
            if isinstance(item, ast.BinOp) and isinstance(item.op, ast.BitOr):
                stack += [item.right, item.left]
            else:
                parts.append(item)
        return _union_refs(parts, mult, depth)
    if isinstance(node, (ast.List, ast.Tuple)):
        return [ref for elt in node.elts for ref in _type_refs(elt, mult, depth + 1)]
    if isinstance(node, ast.Subscript):
        base = _last(_dotted(node.value))
        args = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        if base == "Optional":
            return _union_refs(args + [ast.Constant(None)], mult, depth)
        if base == "Union":
            return _union_refs(args, mult, depth)
        if base == "Annotated":
            return _type_refs(args[0], mult, depth + 1)
        if base == "Literal":
            return []
        inner = "*" if base in COLLECTIONS else mult
        return [(base, mult)] + [ref for arg in args for ref in _type_refs(arg, inner, depth + 1)]
    return []


def _union_refs(parts: List[Any], mult: str, depth: int) -> List[Tuple[str, str]]:
    if any(_is_none(p) for p in parts) and mult == "1":
        mult = "0..1"
    return [ref for p in parts if not _is_none(p) for ref in _type_refs(p, mult, depth + 1)]


def _infer(value: Any, params: Dict[str, Any], known: Set[str]) -> Tuple[Optional[str], List[Tuple[str, str]],
                                                                          Set[str], bool]:
    """(type text, class refs, classes constructed here, is None) for the value assigned to an attribute."""
    if isinstance(value, ast.Constant):
        if value.value is None:
            return None, [], set(), True
        return type(value.value).__name__, [], set(), False
    if isinstance(value, ast.JoinedStr):
        return "str", [], set(), False
    if isinstance(value, (ast.Compare,)) or (isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.Not)):
        return "bool", [], set(), False
    if isinstance(value, ast.Lambda):
        return "Callable", [], set(), False
    if isinstance(value, ast.Name):
        ann = params.get(value.id)
        if ann is not None:
            return _ann_text(ann), _type_refs(ann), set(), False
        return None, [], set(), False
    container = {ast.List: "list", ast.ListComp: "list", ast.Set: "set", ast.SetComp: "set", ast.Tuple: "tuple",
                 ast.GeneratorExp: "Iterator", ast.Dict: "dict", ast.DictComp: "dict"}.get(type(value))
    if container:
        if isinstance(value, (ast.List, ast.Set, ast.Tuple)):
            elements = value.elts
        elif isinstance(value, ast.Dict):
            elements = [v for v in value.values if v is not None]
        elif isinstance(value, ast.DictComp):
            elements = [value.value]
        else:
            elements = [value.elt]
        inferred = [_infer(e, {}, known) for e in elements]
        names = {t for t, _, _, _ in inferred}
        if inferred and len(names) == 1 and None not in names:
            item = names.pop()
            built = set().union(*(c for _, _, c, _ in inferred))
            text = f"dict[str, {item}]" if container == "dict" else f"{container}[{item}]"
            refs = [(name, "*") for _, r, _, _ in inferred for name, _ in r]
            return text, refs, built, False
        return container, [], set(), False
    if isinstance(value, ast.Call):
        func = value.func
        if isinstance(func, ast.Name):
            name = func.id
            if name == "field":
                for kw in value.keywords:
                    if kw.arg == "default_factory":
                        return _infer(ast.Call(func=kw.value, args=[], keywords=[]), params, known)
                    if kw.arg == "default":
                        return _infer(kw.value, params, known)
                return None, [], set(), False
            if name in BUILTIN_CALLS:
                return name, [], set(), False
            if name in known or name[:1].isupper():
                return name, [(name, "1")], {name}, False
            return None, [], set(), False
        if isinstance(func, ast.Attribute):
            owner = _last(_dotted(func.value))
            if owner in known:  # Engine.create(...): a factory classmethod
                return owner, [(owner, "1")], {owner}, False
            if func.attr in BUILTIN_CALLS:
                return func.attr, [], set(), False
            if func.attr[:1].isupper():
                return func.attr, [(func.attr, "1")], {func.attr}, False
        return None, [], set(), False
    if isinstance(value, (ast.BoolOp, ast.IfExp)):
        options = value.values if isinstance(value, ast.BoolOp) else [value.body, value.orelse]
        results = [_infer(v, params, known) for v in options]
        typed = [r for r in results if r[0]]
        if not typed:
            return None, [], set(), any(r[3] for r in results)
        built = set.intersection(*(r[2] for r in results)) if all(r[2] for r in results) else set()
        return typed[0][0], [ref for r in typed for ref in r[1]], built, any(r[3] for r in results)
    return None, [], set(), False


def _visibility(name: str) -> str:
    if name.startswith("__") and name.endswith("__"):
        return "+"
    if name.startswith("__"):
        return "-"
    return "#" if name.startswith("_") else "+"


def _walk_body(nodes: List[Any]):
    """Statements and expressions in source order, not entering nested functions or classes."""
    stack = list(reversed(nodes))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _self_targets(target: Any, self_name: str, value: Any) -> List[Tuple[str, Any]]:
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == self_name:
        return [(target.attr, value)]
    if isinstance(target, (ast.Tuple, ast.List)):
        values = value.elts if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts) \
            else [None] * len(target.elts)
        return [hit for t, v in zip(target.elts, values, strict=False) for hit in _self_targets(t, self_name, v)]
    return []


def _class_nodes(body: List[Any], prefix: str = "") -> List[Tuple[ast.ClassDef, str]]:
    found: List[Tuple[ast.ClassDef, str]] = []
    for node in body:
        if isinstance(node, ast.ClassDef):
            qual = prefix + node.name
            found.append((node, qual))
            found += _class_nodes(node.body, qual + ".")
        elif isinstance(node, (ast.If, ast.Try)) and not prefix:
            found += _class_nodes(node.body + getattr(node, "orelse", []) + getattr(node, "finalbody", []) +
                                  [s for h in getattr(node, "handlers", []) for s in h.body])
    return found


def _analyze_class(node: ast.ClassDef, qual: str, filename: str, known: Set[str]) -> Dict[str, Any]:
    bases = [_ann_text(b) for b in node.bases]
    base_last = {_last(_dotted(b)) for b in node.bases}
    metaclass = next((_dotted(k.value) for k in node.keywords if k.arg == "metaclass"), "")
    decorators = [_dotted(d) for d in node.decorator_list]
    is_dataclass = any(d in DATACLASS_DECORATORS or _last(d) in DATACLASS_DECORATORS for d in decorators)
    is_enum = bool(base_last & ENUM_BASES)
    stereotypes = []
    if "Protocol" in base_last:
        stereotypes.append("interface")
    if is_enum:
        stereotypes.append("enumeration")
    if is_dataclass:
        stereotypes.append("dataclass")
    attrs: Dict[str, Dict[str, Any]] = {}
    methods: List[Dict[str, Any]] = []
    members: List[str] = []

    def add_attr(name: str, kind: str, static: bool = False, ann: Any = None, value: Any = None,
                 params: Optional[Dict[str, Any]] = None) -> None:
        entry = attrs.setdefault(name, {"name": name, "ann": None, "inferred": None, "refs": [], "built": set(),
                                        "none": False, "static": static, "kind": kind})
        if ann is not None and entry["ann"] is None:
            entry["ann"] = _ann_text(ann)
            entry["refs"] += _type_refs(ann)
        if value is not None:
            text, refs, built, is_none = _infer(value, params or {}, known)
            entry["none"] |= is_none
            entry["inferred"] = entry["inferred"] or text
            entry["refs"] += refs
            entry["built"] |= built

    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            outer = _last(_dotted(stmt.annotation)) if isinstance(stmt.annotation, ast.Subscript) else ""
            classvar = outer == "ClassVar"
            kind = "class" if classvar else ("field" if is_dataclass else "declared")
            add_attr(stmt.target.id, kind, classvar, stmt.annotation, stmt.value)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if not isinstance(target, ast.Name) or (target.id.startswith("__") and target.id.endswith("__")):
                    continue
                if is_enum and not target.id.startswith("_"):
                    members.append(target.id)
                else:
                    add_attr(target.id, "class", True, None, stmt.value)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decs = [_dotted(d) for d in stmt.decorator_list]
            last = {_last(d) for d in decs}
            static = bool(last & {"staticmethod", "abstractstaticmethod"})
            classmethod = bool(last & {"classmethod", "abstractclassmethod"})
            abstract = bool(last & {"abstractmethod", "abstractproperty", "abstractclassmethod",
                                    "abstractstaticmethod"})
            prop = bool(last & {"property", "cached_property", "abstractproperty"})
            args = stmt.args
            positional = list(args.posonlyargs) + list(args.args)
            defaults: List[Any] = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
            pairs = list(zip(positional, defaults, strict=False))
            self_name = ""
            if not static and pairs:
                self_name = pairs[0][0].arg
                pairs = pairs[1:]
            params: List[str] = []
            types: Dict[str, Any] = {}
            refs: List[Tuple[str, str]] = []

            every = [(a, d, "") for a, d in pairs] + ([(args.vararg, None, "*")] if args.vararg else []) + \
                [(a, d, "") for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=False)] + \
                ([(args.kwarg, None, "**")] if args.kwarg else [])
            for arg, default, star in every:
                text = star + arg.arg + (f": {_ann_text(arg.annotation)}" if arg.annotation is not None else "")
                if default is not None:
                    text += " = " + clip(_ann_text(default), 25)
                params.append(text)
                if arg.annotation is not None:
                    types[arg.arg] = arg.annotation
                    refs.extend(_type_refs(arg.annotation))
            if self_name:
                for item in _walk_body(stmt.body):
                    hits: List[Tuple[str, Any, Any]] = []
                    if isinstance(item, ast.Assign):
                        hits = [(n, None, v) for t in item.targets for n, v in _self_targets(t, self_name, item.value)]
                    elif isinstance(item, ast.AnnAssign):
                        hits = [(n, item.annotation, v) for n, v in _self_targets(item.target, self_name, item.value)]
                    elif isinstance(item, ast.AugAssign):
                        hits = [(n, None, None) for n, _ in _self_targets(item.target, self_name, None)]
                    for name, ann, value in hits:
                        add_attr(name, "class" if classmethod else "instance", classmethod, ann, value, types)
            if "overload" in last or any(d.endswith((".setter", ".deleter")) for d in decs):
                continue
            returns = _ann_text(stmt.returns) if stmt.returns is not None else ""
            if stmt.returns is not None:
                refs.extend(_type_refs(stmt.returns))
            if prop:
                entry = {"name": stmt.name, "ann": returns or None, "inferred": None, "refs": _type_refs(stmt.returns),
                         "built": set(), "none": False, "static": False, "kind": "property", "abstract": abstract}
                attrs[stmt.name] = entry
                continue
            methods = [m for m in methods if m["name"] != stmt.name]
            flags = [f for f, on in (("static", static), ("classmethod", classmethod), ("abstract", abstract),
                                     ("async", isinstance(stmt, ast.AsyncFunctionDef))) if on]
            methods.append({"name": stmt.name, "params": params, "returns": returns, "flags": flags, "refs": refs})
    abstract_class = "ABC" in base_last or _last(metaclass) == "ABCMeta" or \
        any("abstract" in m["flags"] for m in methods) or any(a.get("abstract") for a in attrs.values())
    if abstract_class and "interface" not in stereotypes:
        stereotypes.insert(0, "abstract")
    doc = ast.get_docstring(node) or ""
    return {"name": qual, "id": re.sub(r"\W", "_", qual), "file": filename, "line": node.lineno, "bases": bases,
            "base_names": [_last(_dotted(b)) for b in node.bases], "metaclass": metaclass,
            "stereotypes": stereotypes, "doc": clip(doc.strip().split("\n")[0], 100), "attrs": list(attrs.values()),
            "methods": methods, "members": members}


def _attr_type(attr: Dict[str, Any]) -> str:
    if attr["ann"]:
        return attr["ann"]
    if attr["inferred"]:
        return attr["inferred"] + (" | None" if attr["none"] else "")
    return ""


def _keep(name: str, include_private: bool, include_dunder: bool) -> bool:
    if name.startswith("__") and name.endswith("__"):
        return include_dunder or name in ("__init__", "__call__")
    return include_private or not name.startswith("_")


def _relationships(classes: List[Dict[str, Any]], include_external: bool) -> List[Dict[str, Any]]:
    by_simple: Dict[str, str] = {}
    for cls in classes:
        by_simple.setdefault(_last(cls["name"]), cls["name"])
        by_simple.setdefault(cls["name"], cls["name"])
    rels: List[Dict[str, Any]] = []
    related: Set[Tuple[str, str]] = set()
    for cls in classes:
        for base in cls["base_names"]:
            parent = by_simple.get(base)
            if parent:
                rels.append({"kind": "inheritance", "from": cls["name"], "to": parent})
            elif include_external and base not in ("object", "Generic", "Protocol"):
                rels.append({"kind": "inheritance", "from": cls["name"], "to": base, "external": True})
            related.add((cls["name"], parent or base))
            related.add((parent or base, cls["name"]))
        for attr in cls["attrs"]:
            targets: Dict[str, str] = {}
            for name, mult in attr["refs"]:
                target = by_simple.get(name)
                if target:
                    if attr["none"] and mult == "1":
                        mult = "0..1"
                    if MULT_RANK[mult] >= MULT_RANK.get(targets.get(target, "1"), 0):
                        targets[target] = mult
            for target, mult in targets.items():
                built = any(by_simple.get(b) == target for b in attr["built"])
                rels.append({"kind": "composition" if built else "association", "from": cls["name"], "to": target,
                             "label": attr["name"], "multiplicity": mult})
                related.add((cls["name"], target))
        for method in cls["methods"]:
            for name, _ in method["refs"]:
                target = by_simple.get(name)
                if target and target != cls["name"] and (cls["name"], target) not in related:
                    rels.append({"kind": "dependency", "from": cls["name"], "to": target})
                    related.add((cls["name"], target))
    return rels[:400]


def _mm(text: str) -> str:
    return re.sub(r"[\"'{}]", "", text).replace("[", "~").replace("]", "~")


def _render_mermaid(classes: List[Dict[str, Any]], rels: List[Dict[str, Any]], detail: str) -> str:
    ids = {c["name"]: c["id"] for c in classes}
    lines = ["classDiagram"]
    for cls in classes:
        body = [f"<<{s}>>" for s in cls["stereotypes"][:1]]
        if detail != "names":
            body += cls["members"][:30]
            for attr in cls["attrs"]:
                kind = _attr_type(attr)
                body.append(f"{_visibility(attr['name'])}{_mm(kind) + ' ' if kind else ''}{attr['name']}"
                            f"{'$' if attr['static'] else ''}")
            for m in cls["methods"]:
                params = ", ".join(_mm(p.split(" = ")[0]) for p in m["params"]) if detail == "full" else ""
                mark = "*" if "abstract" in m["flags"] else ("$" if {"static", "classmethod"} & set(m["flags"]) else "")
                ret = _mm(m["returns"]) if m["returns"] else ""
                body.append(f"{_visibility(m['name'])}{m['name']}({params})" + (f" {ret}{mark}" if ret else mark))
        if body:
            lines.append(f"    class {cls['id']} {{")
            lines += [f"        {b}" for b in body]
            lines.append("    }")
        else:
            lines.append(f"    class {cls['id']}")
    arrows = {"inheritance": "<|--", "composition": "*--", "association": "-->", "dependency": "..>"}
    for rel in rels:
        src, dst = ids.get(rel["from"], re.sub(r"\W", "_", rel["from"])), ids.get(rel["to"], re.sub(r"\W", "_", rel["to"]))
        if rel["kind"] == "inheritance":
            lines.append(f"    {dst} <|-- {src}")
            continue
        mult = f' "{rel["multiplicity"]}"' if rel.get("multiplicity", "1") != "1" else ""
        label = f" : {rel['label']}" if rel.get("label") else (" : uses" if rel["kind"] == "dependency" else "")
        lines.append(f"    {src} {arrows[rel['kind']]}{mult} {dst}{label}")
    return "\n".join(lines)


def _render_plantuml(classes: List[Dict[str, Any]], rels: List[Dict[str, Any]], detail: str) -> str:
    ids = {c["name"]: c["id"] for c in classes}
    lines = ["@startuml", "skinparam classAttributeIconSize 0"]
    for cls in classes:
        st = cls["stereotypes"]
        keyword = "interface" if "interface" in st else "enum" if "enumeration" in st else \
            "abstract class" if "abstract" in st else "class"
        extra = " <<dataclass>>" if "dataclass" in st else ""
        body: List[str] = []
        if detail != "names":
            body += cls["members"][:30]
            for attr in cls["attrs"]:
                kind = re.sub(r"[{}]", "", _attr_type(attr))
                body.append(f"{'{static} ' if attr['static'] else ''}{_visibility(attr['name'])}{attr['name']}"
                            f"{' : ' + kind if kind else ''}")
            for m in cls["methods"]:
                params = ", ".join(p.split(" = ")[0] for p in m["params"]) if detail == "full" else ""
                mod = "{abstract} " if "abstract" in m["flags"] else \
                    "{static} " if {"static", "classmethod"} & set(m["flags"]) else ""
                ret = f" : {m['returns']}" if m["returns"] else ""
                body.append(f"{mod}{_visibility(m['name'])}{m['name']}({re.sub(r'[{}]', '', params)})"
                            f"{re.sub(r'[{}]', '', ret)}")
        head = f"{keyword} {cls['id']}{extra}"
        lines += ([head + " {"] + [f"  {b}" for b in body] + ["}"]) if body else [head]
    arrows = {"composition": "*--", "association": "-->", "dependency": "..>"}
    for rel in rels:
        src, dst = ids.get(rel["from"], re.sub(r"\W", "_", rel["from"])), ids.get(rel["to"], re.sub(r"\W", "_", rel["to"]))
        if rel["kind"] == "inheritance":
            lines.append(f"{dst} <|-- {src}")
            continue
        mult = f' "{rel["multiplicity"]}"' if rel.get("multiplicity", "1") != "1" else ""
        label = f" : {rel['label']}" if rel.get("label") else (" : <<use>>" if rel["kind"] == "dependency" else "")
        lines.append(f"{src} {arrows[rel['kind']]}{mult} {dst}{label}")
    lines.append("@enduml")
    return "\n".join(lines)


def _model(classes: List[Dict[str, Any]], rels: List[Dict[str, Any]], full: bool) -> Dict[str, Any]:
    out = []
    for cls in classes:
        item: Dict[str, Any] = {"name": cls["name"], "file": cls["file"], "line": cls["line"], "bases": cls["bases"]}
        for key in ("stereotypes", "metaclass", "doc", "members"):
            if cls[key]:
                item[key] = cls[key]
        if full:
            item["attributes"] = [{k: v for k, v in (("name", a["name"]), ("type", _attr_type(a)),
                                                     ("visibility", _visibility(a["name"])), ("kind", a["kind"]),
                                                     ("static", a["static"])) if v} for a in cls["attrs"]]
            item["methods"] = [{k: v for k, v in (("name", m["name"]),
                                                  ("signature", f"{m['name']}({', '.join(m['params'])})" +
                                                   (f" -> {m['returns']}" if m["returns"] else "")),
                                                  ("visibility", _visibility(m["name"])), ("flags", m["flags"])) if v}
                               for m in cls["methods"]]
        else:
            item["attribute_count"], item["method_count"] = len(cls["attrs"]), len(cls["methods"])
        out.append(item)
    model: Dict[str, Any] = {"classes": out}
    if full:
        model["relationships"] = rels
    return model


class UML_Class_Extractor_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="UML_Class_Extractor_Tool",
            tool_description="Extracts a UML class diagram from Python source (a snippet or several files), parsed "
                             "with ast and never executed: classes, inheritance, attributes with types (annotations, "
                             "dataclass fields, self.x assignments), methods with signatures, visibility, static/"
                             "abstract members, and composition/association/dependency relationships. Returns "
                             "Mermaid classDiagram and PlantUML text plus a JSON model. Use it for class structure; "
                             "for call graphs or metrics use the Python analysis tools.",
            tool_version="1.0.0",
            input_types={
                "code": "str - Python source of one module (optional if files is given).",
                "files": "dict - {filename: python source} for several modules; relationships cross files.",
                "output": "str - 'all' (default), 'mermaid', 'plantuml' or 'json'.",
                "classes": "list[str] - Only these class names (optional).",
                "include_private": "bool - Show _protected and __private members (default true).",
                "include_dunder": "bool - Show dunder methods other than __init__/__call__ (default false).",
                "include_external": "bool - Draw base classes that are not in the code, e.g. BaseModel "
                                    "(default false).",
            },
            output_type="dict - {'class_count', 'relationship_count', 'mermaid', 'plantuml', 'model': {'classes', "
                        "'relationships'}, 'notes'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(code="class Engine:\\n    def start(self) -> bool: ...\\n\\n'
                            'class Car:\\n    def __init__(self, name: str):\\n        self.name = name\\n'
                            '        self.engine = Engine()")',
                 "description": "Class diagram of a snippet: Car is composed of an Engine."},
                {"command": 'execution = tool.execute(files={"models.py": models_src, "services.py": services_src}, '
                            'output="mermaid", include_private=False)',
                 "description": "Public-API Mermaid diagram across two modules."},
            ],
            user_metadata={
                "limitation": "Static and heuristic: types come from annotations and simple inference (constructor "
                              "calls, literals, annotated parameters); composition means the class constructs the "
                              "object itself, association that it is passed in or only annotated. Dynamic attributes "
                              "(setattr, metaclass magic) are not seen. Python only.",
                "best_practice": "Pass the 'mermaid' (or 'plantuml') text to Diagram_Generator_Tool as source to "
                                 "render a PNG. For large code use classes=[...] or include_private=False.",
            },
        )

    def execute(self, code: str = "", files: Any = None, output: str = "all", classes: Any = None,
                include_private: Any = True, include_dunder: Any = False, include_external: Any = False) -> Dict[str, Any]:
        sources: Dict[str, str] = {}
        if isinstance(files, str) and files.strip():
            try:
                files = json.loads(files)
            except ValueError:
                return error_result("files must be a dict {filename: source}, or JSON of one.")
        if isinstance(files, list):
            files = {str(f.get("name") or f.get("path") or f.get("filename") or f"file{i}.py"):
                     f.get("code") or f.get("content") or "" for i, f in enumerate(files) if isinstance(f, dict)}
        if isinstance(files, dict):
            for name, text in list(files.items())[:60]:
                if isinstance(text, str):
                    sources[str(name)] = _strip_fence(text)[0]
        elif files:
            return error_result("files must be a dict {filename: source}.")
        if code and str(code).strip():
            sources["snippet.py"] = _strip_fence(str(code))[0]
        if not sources:
            return error_result("Give Python source in code, or files={'name.py': source}.")
        if sum(len(s) for s in sources.values()) > 400_000:
            return error_result("The code is too large (over 400,000 characters); pass fewer files.")
        output = (output or "all").strip().lower()
        if output not in ("all", "mermaid", "plantuml", "json"):
            output = "all"
        private, dunder = _bool(include_private, True), _bool(include_dunder, False)
        notes: List[str] = []
        trees: List[Tuple[str, ast.Module]] = []
        for name, text in sources.items():
            try:
                trees.append((name, ast.parse(text)))
            except SyntaxError as exc:
                notes.append(f"{name}: syntax error at line {exc.lineno}: {exc.msg}; skipped.")
        if not trees:
            return error_result("The code could not be parsed. " + " ".join(notes))
        found = [(node, qual, name) for name, tree in trees for node, qual in _class_nodes(tree.body)]
        known = {_last(q) for _, q, _ in found} | {q for _, q, _ in found}
        model: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for node, qual, name in found:
            if qual in seen:
                notes.append(f"Class {qual} is defined more than once; kept the first ({name} skipped).")
                continue
            seen.add(qual)
            model.append(_analyze_class(node, qual, name, known))
        if not model:
            return error_result("No classes were found in the code.", notes=notes)
        wanted = set(_str_list(classes))
        if wanted:
            model = [c for c in model if c["name"] in wanted or _last(c["name"]) in wanted]
            if not model:
                return error_result(f"None of the classes {sorted(wanted)} were found.")
        if len(model) > 150:
            notes.append(f"{len(model)} classes found; the first 150 are shown.")
            model = model[:150]
        for cls in model:
            cls["attrs"] = [a for a in cls["attrs"] if _keep(a["name"], private, dunder)]
            cls["methods"] = [m for m in cls["methods"] if _keep(m["name"], private, dunder)]
        rels = _relationships(model, _bool(include_external, False))
        base = {"class_count": len(model), "relationship_count": len(rels)}
        if len(trees) > 1:
            base["files_parsed"] = [n for n, _ in trees]
        hint = "Pass the mermaid (or plantuml) text to Diagram_Generator_Tool as source to render an image."
        levels: List[Tuple[Dict[str, Any], str]] = []
        if output == "all":
            for full_model, plant, detail in ((True, True, "full"), (False, True, "full"), (False, False, "full"),
                                              (False, False, "compact"), (False, False, "names")):
                item = {"mermaid": _render_mermaid(model, rels, detail)}
                if plant:
                    item["plantuml"] = _render_plantuml(model, rels, detail)
                item["model"] = _model(model, rels, full_model)
                note = "" if full_model else ("Shortened to fit: " + ("member details are only in the diagrams"
                                              if plant else "call with output='plantuml' or 'json' for those views") +
                                              ("" if detail == "full" else f"; diagram detail '{detail}'") + ".")
                levels.append((item, note))
        elif output == "json":
            levels = [({"model": _model(model, rels, True)}, ""),
                      ({"model": _model(model, rels, False)}, "Shortened to class summaries to fit.")]
        else:
            render = _render_mermaid if output == "mermaid" else _render_plantuml
            levels = [({output: render(model, rels, d)}, "" if d == "full" else
                       f"Diagram shortened to fit ('{d}' detail); pass classes=[...] for full detail.")
                      for d in ("full", "compact", "names")]
        for item, note in levels:
            result = {**base, **item, "notes": notes + ([note] if note else []), "render_with": hint}
            if _size(result) <= BUDGET:
                return result
        result["notes"].append("The diagram is still large; pass classes=[...] to narrow it.")
        return result


# --------------------------------------------------------------------------- #
# Graph algorithms
# --------------------------------------------------------------------------- #
MAX_EDGES = 5000
ARROW = re.compile(r"\s*(<->|<-+|-+>|=+>|→|←)\s*|\s+--\s+")
NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
WEIGHT_TAIL = re.compile(rf"\s*(?::\s*({NUM})|\[\s*(?:(?:weight|w|cost|label)\s*=\s*\"?)?({NUM})\"?[^\]]*\]|"
                         rf"\(\s*({NUM})\s*\))\s*$")
ACTIONS = {"topological_sort": ["topological_sort", "toposort", "topo", "topological", "build_order", "order", "sort"],
           "cycles": ["cycles", "cycle", "find_cycles", "simple_cycles"],
           "shortest_path": ["shortest_path", "shortest", "path", "dijkstra", "bfs", "distance"],
           "components": ["components", "scc", "connected_components", "strongly_connected", "weakly_connected"],
           "critical_path": ["critical_path", "critical", "cpm", "schedule", "longest_path"],
           "degrees": ["degrees", "degree", "in_degree", "out_degree", "stats"],
           "reachability": ["reachability", "reachable", "dependents", "descendants", "ancestors", "impact",
                            "downstream", "upstream"]}
ACTION_ALIASES = {alias: name for name, aliases in ACTIONS.items() for alias in aliases}


def _number(value: Any) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{value!r} is not a number.") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise ToolError(f"{value!r} is not a finite number.")
    return number


def _fmt(number: float) -> Any:
    return int(number) if float(number).is_integer() else round(number, 6)


def _name(value: Any) -> str:
    text = str(value).strip().strip("\"'`").strip()
    if not text:
        raise ToolError("An edge has an empty node name.")
    return text[:200]


def _parse_line(line: str) -> List[Tuple[str, str, Optional[float]]]:
    line = line.strip().rstrip(";,").strip()
    if not line or line.startswith(("#", "//", "%%")) or re.match(r"^(strict\s+)?(di)?graph\b.*\{?$|^[{}]$|^(flowchart|graph)\s+\w+$", line, re.I):
        return []
    weight: Optional[float] = None
    tail = WEIGHT_TAIL.search(line) if ARROW.search(line) else None
    if tail:
        weight = _number(next(g for g in tail.groups() if g is not None))
        line = line[:tail.start()]
    line = re.sub(r"\s*\[[^\]]*\]\s*$", "", line)
    parts = ARROW.split(line)
    if len(parts) > 1:
        names = [p for p in parts[0::2]]
        ops = [(p or "--").strip() for p in parts[1::2]]
        edges: List[Tuple[str, str, Optional[float]]] = []
        for i, op in enumerate(ops):
            a, b = _name(names[i]), _name(names[i + 1])
            w = weight if i == len(ops) - 1 else None
            if op.startswith("<-") and op != "<->" or op == "←":
                edges.append((b, a, w))
            else:
                edges.append((a, b, w))
                if op == "<->":
                    edges.append((b, a, w))
        return edges
    if ":" in line:
        head, rest = line.split(":", 1)
        return [(_name(head), _name(t), None) for t in re.split(r"[,\s]+", rest) if t.strip()] or \
            [(_name(head), "", None)]
    tokens = [t for t in re.split(r"\s*,\s*|\t+|\s+", line) if t]
    if len(tokens) == 1:
        return [(_name(tokens[0]), "", None)]
    if len(tokens) == 3:
        return [(_name(tokens[0]), _name(tokens[1]), _number(tokens[2]))]
    if len(tokens) == 2:
        return [(_name(tokens[0]), _name(tokens[1]), None)]
    raise ToolError(f"Could not read the edge {line!r}; write 'a -> b', 'a -> b: 3' or 'a, b'.")


def _parse_edges(edges: Any) -> List[Tuple[str, str, Optional[float]]]:
    if isinstance(edges, str):
        text = edges.strip()
        if text[:1] in "[{":
            try:
                return _parse_edges(json.loads(text))
            except ValueError:
                pass
        out: List[Tuple[str, str, Optional[float]]] = []
        for line in re.split(r"[\n;]", text[:500_000]):
            out += _parse_line(line)
            if len(out) > MAX_EDGES:
                break
        return out
    if isinstance(edges, dict):
        out = []
        for src, targets in edges.items():
            if isinstance(targets, dict):
                out += [(_name(src), _name(t), _number(w)) for t, w in targets.items()]
            elif isinstance(targets, (list, tuple)):
                out += [(_name(src), _name(t), None) for t in targets]
            elif targets not in (None, ""):
                out.append((_name(src), _name(targets), None))
            else:
                out.append((_name(src), "", None))
        return out
    if isinstance(edges, (list, tuple)):
        out = []
        for item in list(edges)[:MAX_EDGES + 1]:
            if isinstance(item, str):
                out += _parse_line(item)
            elif isinstance(item, dict):
                src = next((item[k] for k in ("from", "source", "u", "start", "src") if k in item), None)
                dst = next((item[k] for k in ("to", "target", "v", "end", "dst") if k in item), None)
                if src is None or dst is None:
                    raise ToolError(f"Edge {item!r} needs 'from' and 'to'.")
                weight = next((item[k] for k in ("weight", "w", "cost", "distance", "length") if k in item), None)
                out.append((_name(src), _name(dst), _number(weight)))
            elif isinstance(item, (list, tuple)) and len(item) in (2, 3):
                out.append((_name(item[0]), _name(item[1]), _number(item[2]) if len(item) == 3 else None))
            else:
                raise ToolError(f"Edge {item!r} must be [from, to] or [from, to, weight].")
        return out
    if edges in (None, ""):
        return []
    raise ToolError("edges must be a list of [from, to(, weight)], a dict of adjacency lists, or text lines.")


def _parse_nodes(nodes: Any) -> Tuple[List[str], Dict[str, float], List[Tuple[str, str, Optional[float]]]]:
    """(node names, durations, dependency edges from 'depends_on')."""
    names: List[str] = []
    durations: Dict[str, float] = {}
    deps: List[Tuple[str, str, Optional[float]]] = []
    if isinstance(nodes, str):
        text = nodes.strip()
        try:
            nodes = json.loads(text) if text[:1] in "[{" else None
        except ValueError:
            nodes = None
        if nodes is None:
            nodes = [t for t in re.split(r"[\n,;]", text) if t.strip()]
    if isinstance(nodes, dict):
        nodes = [{"name": k, **(v if isinstance(v, dict) else {"duration": v})} for k, v in nodes.items()]
    for item in list(nodes or [])[:10000]:
        duration: Any = None
        if isinstance(item, dict):
            name = next((item[k] for k in ("name", "id", "task", "node") if k in item), None)
            if name is None:
                raise ToolError(f"Node {item!r} needs a 'name'.")
            duration = next((item[k] for k in ("duration", "time", "weight", "cost", "days", "hours") if k in item),
                            None)
            for key in ("depends_on", "dependencies", "deps", "after", "predecessors", "requires"):
                for dep in _str_list(item.get(key)):
                    deps.append((_name(dep), _name(name), None))
        elif isinstance(item, (list, tuple)) and item:
            name, duration = item[0], (item[1] if len(item) > 1 else None)
        else:
            match = re.match(rf"^\s*(.+?)\s*(?:[:=]\s*|\s+)({NUM})\s*$", str(item))
            name, duration = (match.group(1), match.group(2)) if match else (item, None)
        name = _name(name)
        names.append(name)
        number = _number(duration)
        if number is not None:
            durations[name] = number
    return names, durations, deps


class _Graph:
    def __init__(self, directed: bool) -> None:
        self.directed = directed
        self.index: Dict[str, int] = {}
        self.succ: Dict[str, Dict[str, float]] = {}
        self.pred: Dict[str, Dict[str, float]] = {}
        self.edges = 0
        self.weighted = False
        self.duplicates = 0

    def node(self, name: str) -> None:
        if name not in self.index:
            self.index[name] = len(self.index)
            self.succ[name], self.pred[name] = {}, {}

    def add(self, a: str, b: str, weight: Optional[float]) -> None:
        self.node(a)
        if not b:
            return
        self.node(b)
        if b in self.succ[a]:
            self.duplicates += 1
            return
        self.weighted |= weight is not None
        w = 1.0 if weight is None else weight
        self.succ[a][b], self.pred[b][a] = w, w
        if not self.directed:
            self.succ[b][a], self.pred[a][b] = w, w
        self.edges += 1

    def nodes(self) -> List[str]:
        return list(self.index)

    def resolve(self, name: Any) -> str:
        name = str(name or "").strip().strip("\"'")
        if name in self.index:
            return name
        lowered = {n.lower(): n for n in self.index}
        if name.lower() in lowered:
            return lowered[name.lower()]
        close = difflib.get_close_matches(name, list(self.index), n=3)
        raise ToolError(f"Node {name!r} is not in the graph." + (f" Did you mean {', '.join(close)}?" if close else ""))


def _topo(g: _Graph) -> Tuple[List[str], Dict[str, int]]:
    indegree = {n: len(g.pred[n]) for n in g.index}
    heap = [(g.index[n], n) for n, d in indegree.items() if d == 0]
    heapq.heapify(heap)
    order: List[str] = []
    level = {n: 0 for n, d in indegree.items() if d == 0}
    while heap:
        _, n = heapq.heappop(heap)
        order.append(n)
        for m in g.succ[n]:
            level[m] = max(level.get(m, 0), level[n] + 1)
            indegree[m] -= 1
            if indegree[m] == 0:
                heapq.heappush(heap, (g.index[m], m))
    return order, level


def _find_cycle(g: _Graph, allowed: Set[str]) -> List[str]:
    color: Dict[str, int] = {}
    for start in sorted(allowed, key=g.index.get):
        if start in color:
            continue
        path, pos = [start], {start: 0}
        color[start] = 1
        stack = [iter(g.succ[start])]
        while stack:
            advanced = False
            for v in stack[-1]:
                if v not in allowed:
                    continue
                if color.get(v) == 1:
                    return path[pos[v]:] + [v]
                if v not in color:
                    color[v], pos[v] = 1, len(path)
                    path.append(v)
                    stack.append(iter(g.succ[v]))
                    advanced = True
                    break
            if not advanced:
                color[path[-1]] = 2
                pos.pop(path.pop())
                stack.pop()
    return []


def _tarjan(g: _Graph) -> List[List[str]]:
    index: Dict[str, int] = {}
    low: Dict[str, int] = {}
    on_stack: Set[str] = set()
    stack: List[str] = []
    comps: List[List[str]] = []
    for root in g.index:
        if root in index:
            continue
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        work = [(root, iter(g.succ[root]))]
        while work:
            v, it = work[-1]
            pushed = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = len(index)
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(g.succ[w])))
                    pushed = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], index[w])
            if pushed:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                comps.append(sorted(comp, key=g.index.get))
    return comps


def _weak(g: _Graph) -> List[List[str]]:
    seen: Set[str] = set()
    comps = []
    for start in g.index:
        if start in seen:
            continue
        seen.add(start)
        comp, queue = [], deque([start])
        while queue:
            n = queue.popleft()
            comp.append(n)
            for m in list(g.succ[n]) + list(g.pred[n]):
                if m not in seen:
                    seen.add(m)
                    queue.append(m)
        comps.append(comp)
    return comps


def _cycles(g: _Graph, cap: int) -> Tuple[List[List[str]], bool]:
    group: Dict[str, int] = {}
    for i, comp in enumerate(_tarjan(g) if g.directed else _weak(g)):
        for n in comp:
            group[n] = i
    found: List[List[str]] = []
    steps = 0
    for s in g.index:
        si = g.index[s]
        path, on_path = [s], {s}
        stack = [iter(g.succ[s])]
        while stack:
            steps += 1
            if steps > 300_000 or (steps % 5000 == 0 and time_left(30) < 5):
                return found, True
            pushed = False
            for v in stack[-1]:
                if v == s:
                    if g.directed or len(path) >= 3 and g.index[path[1]] < g.index[path[-1]] or len(path) == 1:
                        found.append(path + [s])
                        if len(found) >= cap:
                            return found, True
                elif v not in on_path and g.index[v] > si and group[v] == group[s]:
                    path.append(v)
                    on_path.add(v)
                    stack.append(iter(g.succ[v]))
                    pushed = True
                    break
            if not pushed:
                stack.pop()
                on_path.discard(path.pop())
    return found, False


def _shortest(g: _Graph, source: str, use_weights: bool) -> Tuple[Dict[str, float], Dict[str, str], str]:
    dist: Dict[str, float] = {source: 0.0}
    prev: Dict[str, str] = {}
    if not (use_weights and g.weighted):
        queue = deque([source])
        while queue:
            n = queue.popleft()
            for m in g.succ[n]:
                if m not in dist:
                    dist[m], prev[m] = dist[n] + 1, n
                    queue.append(m)
        return dist, prev, "bfs (hop count)"
    if any(w < 0 for adj in g.succ.values() for w in adj.values()):
        if not g.directed:
            raise ToolError("An undirected graph with a negative weight has a negative cycle; no shortest path exists.")
        for _ in range(len(g.index)):
            changed = False
            for a in list(dist):
                for b, w in g.succ[a].items():
                    if dist[a] + w < dist.get(b, float("inf")):
                        dist[b], prev[b], changed = dist[a] + w, a, True
            if not changed:
                return dist, prev, "bellman-ford (negative weights)"
        raise ToolError("The graph has a negative-weight cycle reachable from the source; shortest paths are undefined.")
    heap = [(0.0, g.index[source], source)]
    done: Set[str] = set()
    while heap:
        d, _, n = heapq.heappop(heap)
        if n in done:
            continue
        done.add(n)
        for m, w in g.succ[n].items():
            if d + w < dist.get(m, float("inf")):
                dist[m], prev[m] = d + w, n
                heapq.heappush(heap, (d + w, g.index[m], m))
    return dist, prev, "dijkstra (weighted)"


def _trim(value: Any, cap: int) -> Any:
    if isinstance(value, list):
        items = [_trim(v, cap) for v in value[:cap]]
        return items + ([f"… {len(value) - cap} more"] if len(value) > cap else [])
    if isinstance(value, dict):
        return {k: (v if k in ("notes", "cycle", "path", "critical_path") else _trim(v, cap)) for k, v in value.items()}
    return value


def _fit(result: Dict[str, Any]) -> Dict[str, Any]:
    if _size(result) <= BUDGET:
        return result
    for cap in (200, 100, 50, 25, 10, 5):
        trimmed = _trim(result, cap)
        if _size(trimmed) <= BUDGET:
            break
    trimmed.setdefault("notes", []).append(f"Long lists were cut to {cap} items to keep the result small.")
    return trimmed


class Graph_Algorithms_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Graph_Algorithms_Tool",
            tool_description="Runs graph algorithms on an edge list you give (dependencies, build targets, task "
                             "plans, service calls, routes): topological sort/build order with cycle reporting, "
                             "simple cycles, shortest path (BFS or Dijkstra), weakly/strongly connected components, "
                             "critical path with earliest/latest start and slack, in/out degrees, and reachability "
                             "(what depends on a node). Pure computation, exact results; it does not extract graphs "
                             "from code or draw them (use Diagram_Generator_Tool to draw).",
            tool_version="1.0.0",
            input_types={
                "edges": "list|str - [[from, to], [from, to, weight], ...], or text lines 'a -> b', 'a -> b: 3', "
                         "'a, b', 'a: b, c' (a to each of b, c), or a dict {node: [successors]}. An edge a -> b "
                         "means a comes before b. At most 5,000 edges.",
                "action": "str - topological_sort (default), cycles, shortest_path, components, critical_path, "
                          "degrees or reachability.",
                "nodes": "dict|list - Task durations for critical_path, e.g. {'design': 3, 'build': 5} or "
                         "[{'name': 'build', 'duration': 5, 'depends_on': ['design']}]; also adds isolated nodes.",
                "directed": "bool - Directed graph (default true).",
                "source": "str - Start node for shortest_path (or the node for reachability).",
                "target": "str - End node for shortest_path (optional: all distances if empty).",
                "node": "str - The node for reachability.",
                "max_cycles": "int - Most cycles to list (default 20, at most 200).",
                "use_weights": "bool - shortest_path uses edge weights when given (default true); false counts hops.",
            },
            output_type="dict - {'action', 'node_count', 'edge_count', ...action results (order/levels, cycles, "
                        "path/distance, components, schedule/critical_path, degrees, downstream/upstream)}; "
                        "{'error': ...} on bad input.",
            demo_commands=[
                {"command": 'execution = tool.execute(edges="lib -> core\\ncore -> app\\nlib -> tests\\napp -> tests",'
                            ' action="topological_sort")',
                 "description": "Build order of four targets, with parallel levels."},
                {"command": 'execution = tool.execute(edges=[["A", "B", 4], ["A", "C", 1], ["C", "B", 2]], '
                            'action="shortest_path", source="A", target="B")',
                 "description": "Weighted shortest path (Dijkstra): A -> C -> B, distance 3."},
                {"command": 'execution = tool.execute(edges=[["design", "build"], ["build", "test"], '
                            '["design", "docs"]], nodes={"design": 3, "build": 5, "test": 2, "docs": 1}, '
                            'action="critical_path")',
                 "description": "Critical path and slack of a small project plan."},
            ],
            user_metadata={
                "limitation": "At most 5,000 edges; cycle listing is capped and time-bounded. Duplicate edges are "
                              "merged (the first weight is kept). critical_path needs a directed acyclic graph.",
                "best_practice": "Use edge direction 'prerequisite -> dependent' (a -> b: a before b); then "
                                 "reachability's downstream list is what depends on the node. For import graphs "
                                 "written 'a -> b' meaning a uses b, read the upstream list instead.",
            },
        )

    def execute(self, edges: Any = None, action: str = "topological_sort", nodes: Any = None, directed: Any = True,
                source: str = "", target: str = "", node: str = "", max_cycles: Any = 20,
                use_weights: Any = True) -> Dict[str, Any]:
        name = ACTION_ALIASES.get(re.sub(r"[\s-]+", "_", str(action or "topological_sort").strip().lower()))
        if not name:
            return error_result(f"Unknown action {action!r}; use one of {', '.join(ACTIONS)}.")
        try:
            parsed = _parse_edges(edges)
            node_names, durations, deps = _parse_nodes(nodes)
            parsed += deps
            if len(parsed) > MAX_EDGES:
                return error_result(f"Too many edges ({len(parsed)}+); at most {MAX_EDGES} are supported.")
            g = _Graph(_bool(directed, True))
            for n in node_names:
                g.node(n)
            for a, b, w in parsed:
                g.add(a, b, w)
            if not g.index:
                return error_result("Give edges, e.g. edges='a -> b\\nb -> c' or [['a', 'b'], ['b', 'c']].")
            result: Dict[str, Any] = {"action": name, "directed": g.directed, "node_count": len(g.index),
                                      "edge_count": g.edges}
            notes: List[str] = []
            if g.duplicates:
                notes.append(f"{g.duplicates} duplicate edge(s) were merged.")
            result.update(getattr(self, "_" + name)(g, durations=durations, source=source or node,
                                                    target=target, node=node or source, notes=notes,
                                                    max_cycles=_int(max_cycles, 20, 1, 200),
                                                    use_weights=_bool(use_weights, True)))
        except ToolError as exc:
            return error_result(str(exc))
        except RecursionError:
            return error_result("The input is nested too deeply.")
        if notes:
            result["notes"] = notes
        return _fit(result)

    # Actions ----------------------------------------------------------- #
    @staticmethod
    def _topological_sort(g: _Graph, **_: Any) -> Dict[str, Any]:
        if not g.directed:
            raise ToolError("A topological sort needs a directed graph (directed=true).")
        order, level = _topo(g)
        if len(order) == len(g.index):
            levels: List[List[str]] = [[] for _ in range(max(level.values(), default=-1) + 1)]
            for n in order:
                levels[level[n]].append(n)
            return {"is_dag": True, "order": order, "levels": levels,
                    "explanation": "Each node comes after all its predecessors; nodes in one level can run in "
                                   "parallel."}
        blocked = set(g.index) - set(order)
        cycle = _find_cycle(g, blocked)
        return {"is_dag": False, "cycle": cycle, "message": "No topological order exists: the graph has a cycle "
                f"{' -> '.join(cycle)}.", "ordered_before_cycle": order,
                "blocked_nodes": sorted(blocked, key=g.index.get)}

    @staticmethod
    def _cycles(g: _Graph, max_cycles: int = 20, **_: Any) -> Dict[str, Any]:
        found, truncated = _cycles(g, max_cycles)
        out: Dict[str, Any] = {"cycle_count": len(found), "cycles": found, "has_cycles": bool(found)}
        if truncated:
            out["truncated"] = True
            out["note"] = f"Stopped after {len(found)} cycle(s); there may be more (raise max_cycles, at most 200)."
        return out

    @staticmethod
    def _shortest_path(g: _Graph, source: str = "", target: str = "", use_weights: bool = True,
                       **_: Any) -> Dict[str, Any]:
        if not source:
            raise ToolError("shortest_path needs source (and usually target).")
        src = g.resolve(source)
        dist, prev, method = _shortest(g, src, use_weights)
        if target:
            dst = g.resolve(target)
            if dst not in dist:
                return {"source": src, "target": dst, "reachable": False, "method": method,
                        "message": f"There is no path from {src} to {dst}."}
            path = [dst]
            while path[-1] != src:
                path.append(prev[path[-1]])
            path.reverse()
            return {"source": src, "target": dst, "reachable": True, "path": path, "distance": _fmt(dist[dst]),
                    "hops": len(path) - 1, "method": method}
        ranked = sorted(dist.items(), key=lambda kv: (kv[1], g.index[kv[0]]))
        return {"source": src, "method": method, "distances": {n: _fmt(d) for n, d in ranked},
                "unreachable": [n for n in g.index if n not in dist]}

    @staticmethod
    def _components(g: _Graph, **_: Any) -> Dict[str, Any]:
        weak = sorted(_weak(g), key=len, reverse=True)
        if not g.directed:
            return {"component_count": len(weak), "components": weak, "largest": len(weak[0])}
        strong = sorted(_tarjan(g), key=len, reverse=True)
        nontrivial = [c for c in strong if len(c) > 1 or c[0] in g.succ[c[0]]]
        return {"weak_count": len(weak), "weakly_connected": weak, "strong_count": len(strong),
                "strongly_connected": [c for c in strong if len(c) > 1] or "every node is its own component",
                "cyclic_groups": len(nontrivial),
                "explanation": "Strongly connected components with more than one node are groups of mutually "
                               "dependent nodes (cycles)."}

    @staticmethod
    def _critical_path(g: _Graph, durations: Optional[Dict[str, float]] = None, notes: Optional[List[str]] = None,
                       **_: Any) -> Dict[str, Any]:
        durations = durations or {}
        notes = notes if notes is not None else []
        if not g.directed:
            raise ToolError("critical_path needs a directed graph of tasks (directed=true).")
        order, _ = _topo(g)
        if len(order) < len(g.index):
            cycle = _find_cycle(g, set(g.index) - set(order))
            raise ToolError(f"critical_path needs an acyclic graph, but it has the cycle {' -> '.join(cycle)}.")
        if any(d < 0 for d in durations.values()):
            raise ToolError("Durations cannot be negative.")
        if durations:
            missing = [n for n in order if n not in durations]
            if missing:
                notes.append(f"No duration for {len(missing)} node(s), counted as 0: {', '.join(missing[:10])}.")
            dur = {n: durations.get(n, 0.0) for n in order}
            mode = "activity durations on nodes (edge weights ignored)"
            lag = {}
        elif g.weighted:
            dur = {n: 0.0 for n in order}
            mode = "edge weights as durations between events"
            lag = {(a, b): w for a in g.succ for b, w in g.succ[a].items()}
        else:
            dur = {n: 1.0 for n in order}
            mode = "no durations given: each node counts 1"
            lag = {}
        es: Dict[str, float] = {}
        for n in order:
            es[n] = max((es[p] + dur[p] + lag.get((p, n), 0.0) for p in g.pred[n]), default=0.0)
        total = max((es[n] + dur[n] for n in order), default=0.0)
        lf: Dict[str, float] = {}
        for n in reversed(order):
            lf[n] = min((lf[s] - dur[s] - lag.get((n, s), 0.0) for s in g.succ[n]), default=total)
        slack = {n: lf[n] - dur[n] - es[n] for n in order}
        end = max((n for n in order if abs(slack[n]) < 1e-9), key=lambda n: (es[n] + dur[n], -g.index[n]),
                  default=order[0])
        path = [end]
        while True:
            cur = path[-1]
            prev = [p for p in g.pred[cur] if abs(slack[p]) < 1e-9 and
                    abs(es[p] + dur[p] + lag.get((p, cur), 0.0) - es[cur]) < 1e-9]
            if not prev:
                break
            path.append(min(prev, key=g.index.get))
        path.reverse()
        rows = [{"node": n, "duration": _fmt(dur[n]), "earliest_start": _fmt(es[n]),
                 "earliest_finish": _fmt(es[n] + dur[n]), "latest_start": _fmt(lf[n] - dur[n]),
                 "latest_finish": _fmt(lf[n]), "slack": _fmt(slack[n])}
                for n in sorted(order, key=lambda n: (es[n], g.index[n]))]
        return {"mode": mode, "project_duration": _fmt(total), "critical_path": path,
                "critical_nodes": [n for n in order if abs(slack[n]) < 1e-9], "schedule": rows}

    @staticmethod
    def _degrees(g: _Graph, **_: Any) -> Dict[str, Any]:
        if not g.directed:
            deg = {n: len(g.succ[n]) for n in g.index}
            ranked = sorted(g.index, key=lambda n: (-deg[n], g.index[n]))
            return {"degrees": {n: deg[n] for n in ranked}, "leaves": [n for n in g.index if deg[n] == 1],
                    "isolated": [n for n in g.index if deg[n] == 0], "max_degree": deg[ranked[0]]}
        ins = {n: len(g.pred[n]) for n in g.index}
        outs = {n: len(g.succ[n]) for n in g.index}
        ranked = sorted(g.index, key=lambda n: (-(ins[n] + outs[n]), g.index[n]))
        top = lambda d: [[n, d[n]] for n in sorted(g.index, key=lambda n: (-d[n], g.index[n]))[:10] if d[n]]  # noqa: E731
        return {"degrees": {n: {"in": ins[n], "out": outs[n]} for n in ranked},
                "sources": [n for n in g.index if ins[n] == 0 and outs[n]],
                "sinks": [n for n in g.index if outs[n] == 0 and ins[n]],
                "isolated": [n for n in g.index if ins[n] == 0 and outs[n] == 0],
                "top_in_degree": top(ins), "top_out_degree": top(outs),
                "density": round(g.edges / max(1, len(g.index) * (len(g.index) - 1)), 4)}

    @staticmethod
    def _reachability(g: _Graph, node: str = "", **_: Any) -> Dict[str, Any]:
        if not node:
            raise ToolError("reachability needs node, e.g. node='core'.")
        start = g.resolve(node)

        def bfs(adj: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
            dist = {start: 0}
            queue = deque([start])
            while queue:
                n = queue.popleft()
                for m in adj[n]:
                    if m not in dist:
                        dist[m] = dist[n] + 1
                        queue.append(m)
            reached = [n for n in sorted(dist, key=lambda n: (dist[n], g.index[n])) if n != start]
            return {"count": len(reached), "direct": [n for n in reached if dist[n] == 1], "all": reached}

        if not g.directed:
            return {"node": start, "reachable": bfs(g.succ)}
        return {"node": start, "downstream": bfs(g.succ), "upstream": bfs(g.pred),
                "explanation": "downstream: nodes reachable from this node along edges (with edges 'prerequisite "
                               "-> dependent', what depends on it); upstream: nodes with a path to it."}


# --------------------------------------------------------------------------- #
# Code formatting
# --------------------------------------------------------------------------- #
MAX_FORMAT_CHARS = 200_000
SHOWN_CHARS = 6000
LANG_ALIASES = {"py": "python", "python3": "python", "py3": "python", "yml": "yaml", "htm": "html", "xhtml": "xml",
                "svg": "xml", "postgres": "sql", "postgresql": "sql", "mysql": "sql", "sqlite": "sql",
                "jsonc": "json", "": "auto"}
SQL_KEYWORDS = set("""SELECT FROM WHERE GROUP BY ORDER HAVING LIMIT OFFSET UNION ALL INTERSECT EXCEPT INSERT INTO VALUES
UPDATE SET DELETE JOIN INNER LEFT RIGHT FULL OUTER CROSS NATURAL ON USING AND OR NOT IN IS NULL LIKE ILIKE BETWEEN
EXISTS AS DISTINCT CASE WHEN THEN ELSE END WITH RECURSIVE CREATE TABLE VIEW INDEX DROP ALTER ADD COLUMN PRIMARY KEY
FOREIGN REFERENCES DEFAULT UNIQUE CHECK CONSTRAINT IF ASC DESC RETURNING WINDOW OVER PARTITION ROWS RANGE FETCH FIRST
NEXT ONLY LATERAL TRUE FALSE CAST BEGIN COMMIT ROLLBACK TRUNCATE CONFLICT DO NOTHING NULLS ESCAPE INTERVAL FILTER
TEMPORARY TEMP REPLACE SOME ANY QUALIFY""".split())
SQL_FUNCTION_WORDS = {"CAST", "FILTER", "LEFT", "RIGHT", "REPLACE", "ANY", "SOME"}  # keywords written like f(...)
SQL_TOKEN = re.compile(r"(?P<ws>\s+)|(?P<comment>--[^\n]*|/\*.*?\*/)|(?P<string>'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|"
                       r"`[^`]*`|\$\$.*?\$\$)|(?P<number>\d+(?:\.\d*)?(?:[eE][-+]?\d+)?|\.\d+)|"
                       r"(?P<word>[A-Za-z_][A-Za-z0-9_$]*)|(?P<op><>|<=|>=|!=|\|\||::|->>|->|[-+*/%=<>!~^&|.,;()\[\]])|"
                       r"(?P<param>[:@$?][A-Za-z0-9_]*)|(?P<other>.)", re.S)
CLAUSES = {"SELECT", "FROM", "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "UNION", "INTERSECT", "EXCEPT",
           "INSERT", "VALUES", "UPDATE", "SET", "DELETE", "RETURNING", "WINDOW", "FETCH", "QUALIFY"}
JOIN_START = {"JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL"}


def _sql_tokens(code: str) -> List[Tuple[str, str]]:
    return [(m.lastgroup or "other", m.group()) for m in SQL_TOKEN.finditer(code) if m.lastgroup != "ws"]


def _format_sql(code: str, case: str, width: int) -> str:
    tokens = _sql_tokens(code)
    lines = [""]
    stack: List[Dict[str, Any]] = [{"sub": True, "indent": "", "clause": "", "cols": False}]
    first_word = ""
    create_table = False
    prev_kind, prev, before = "", "", ""

    def newline(indent: str) -> None:
        lines[-1] = lines[-1].rstrip()
        if lines[-1].strip():
            lines.append(indent)
        else:
            lines[-1] = indent

    def emit(text: str, space: bool) -> None:
        if not lines[-1].strip():
            lines[-1] += text
        else:
            lines[-1] += (" " if space else "") + text

    for i, (kind, text) in enumerate(tokens):
        ctx = stack[-1]
        upper = text.upper() if kind == "word" else text
        nxt = tokens[i + 1][1].upper() if i + 1 < len(tokens) else ""
        keyword = kind == "word" and upper in SQL_KEYWORDS and prev != "."
        if keyword and case != "preserve":
            text = upper if case == "upper" else text.lower()
        space = not (text in (",", ";", ")", ".", "::", "]", "[") or prev in ("(", ".", "::", "[") or
                     (text == "(" and prev_kind in ("word", "string") and
                      (prev.upper() not in SQL_KEYWORDS or prev.upper() in SQL_FUNCTION_WORDS) and
                      before.upper() not in ("INTO", "TABLE", "EXISTS", "VIEW", "ON", "UPDATE")))
        if keyword and ctx["sub"]:
            p = prev.upper()
            starts = (upper in CLAUSES and not (upper in ("GROUP", "ORDER") and nxt != "BY")
                      and not (upper == "UPDATE" and p in ("DO", "FOR")) and not (upper == "FROM" and p == "DELETE")
                      and not (upper == "SET" and first_word != "UPDATE" and p != "UPDATE" and nxt != "")
                      and not (upper == "VALUES" and p == "DEFAULT"))
            starts |= upper in JOIN_START and (upper == "JOIN" and p not in JOIN_START | {"OUTER"} or
                                               upper != "JOIN" and nxt in JOIN_START | {"OUTER"})
            if upper == "SET" and p == "UPDATE":
                starts = False
            if starts:
                newline(ctx["indent"])
                ctx["clause"] = "JOIN" if upper in JOIN_START else upper
                ctx["between"] = False
            elif upper == "ON":
                ctx["clause"] = "ON"
            elif upper == "BETWEEN":
                ctx["between"] = True
            elif upper in ("AND", "OR") and ctx["clause"] in ("WHERE", "HAVING", "ON", "JOIN", "QUALIFY"):
                if upper == "AND" and ctx.get("between"):
                    ctx["between"] = False
                else:
                    newline(ctx["indent"] + "  ")
        if kind == "word" and not first_word:
            first_word = upper
        if keyword and upper == "TABLE" and first_word == "CREATE":
            create_table = True
        if text == "(":
            emit(text, space)
            if nxt in ("SELECT", "WITH"):
                stack.append({"sub": True, "indent": ctx["indent"] + " " * width, "clause": "", "cols": False})
            elif create_table and len(stack) == 1:
                create_table = False
                stack.append({"sub": False, "indent": ctx["indent"] + " " * width, "clause": "", "cols": True})
                newline(stack[-1]["indent"])
            else:
                stack.append({"sub": False, "indent": ctx["indent"], "clause": "", "cols": False})
        elif text == ")" and len(stack) > 1:
            closing = stack.pop()
            if closing["sub"] or closing["cols"]:
                newline(stack[-1]["indent"])
            emit(text, space)
        elif text == ",":
            emit(text, False)
            if ctx["cols"]:
                newline(ctx["indent"])
            elif ctx["sub"] and ctx["clause"] in ("SELECT", "SET", "VALUES"):
                newline(ctx["indent"] + " " * (len(ctx["clause"]) + 1))
        elif text == ";":
            emit(text, False)
            stack = [{"sub": True, "indent": "", "clause": "", "cols": False}]
            first_word, create_table = "", False
            if i + 1 < len(tokens):
                lines[-1] = lines[-1].rstrip()
                lines += ["", ""]
        elif kind == "comment" and text.startswith("--"):
            emit(text, True)
            lines.append(ctx["indent"])
        else:
            emit(text, space)
        prev_kind, prev, before = kind, text, prev
    return "\n".join(line.rstrip() for line in lines).strip("\n")


def _detect(code: str) -> str:
    text = code.lstrip()
    head = text[:600].lower()
    if text.startswith("<"):
        if head.startswith("<?xml"):
            return "xml"
        if "<!doctype html" in head or re.match(r"(<!--.*?-->\s*)*<(html|head|body|div|span|p|a|ul|ol|li|table|"
                                                r"script|style|meta|link|section|form|button|img|h[1-6])\b", head, re.S):
            return "html"
        return "xml"
    if text[:1] in "{[":
        try:
            json.loads(text)
            return "json"
        except ValueError:
            pass
    if re.match(r"(?i)(select|insert\s+into|update\s+\w+\s+set|delete\s+from|create\s+(table|view|index|or|unique|"
                r"temp)|alter\s+table|drop\s+(table|view|index)|with\s+\w+\s+as\s*\()\b", text):
        return "sql"
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if lines and (text.startswith("---") or all(re.match(r"^\s*(-(\s|$)|[\w\"'.\- /]+:(\s|$))", ln) for ln in lines)):
        return "yaml"
    return "python"


def _format_python(code: str, line_length: int, indent: int, quote_style: str) -> str:
    binary = ruff_binary()
    if not binary:
        raise ToolError("Ruff is not available on this server, so Python cannot be formatted here.")
    command = [binary, "format", "--isolated", "--stdin-filename", "snippet.py"]
    if line_length:
        command += ["--line-length", str(line_length)]
    if indent:
        command += ["--config", f"indent-width={indent}"]
    if quote_style:
        command += ["--config", f"format.quote-style='{quote_style}'"]
    command.append("-")
    try:
        proc = subprocess.run(command, input=code, capture_output=True, text=True, encoding="utf-8",  # noqa: S603
                              timeout=max(2.0, min(15.0, time_left(17.0) - 2.0)))
    except subprocess.TimeoutExpired:
        raise ToolError("Ruff took too long to format the code.") from None
    except OSError as exc:
        raise ToolError(f"Ruff could not be started: {exc}.") from None
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "unknown error").strip().splitlines()[0]
        message = re.sub(r"^error: Failed to parse snippet\.py:(\d+):(\d+): ", r"Syntax error at line \1, column \2: ",
                         message)
        raise ToolError(f"Ruff could not format the code. {clip(message, 300)}")
    return proc.stdout


def _format_xml(code: str, indent: int) -> str:
    from xml.dom import minidom
    from xml.parsers.expat import ExpatError

    if re.search(r"<!ENTITY", code, re.I):
        raise ToolError("XML with entity declarations (<!ENTITY>) is not formatted, for safety.")
    try:
        dom = minidom.parseString(code)
    except ExpatError as exc:
        raise ToolError(f"Invalid XML: {exc}.") from None

    def strip(node: Any) -> None:
        for child in list(node.childNodes):
            if child.nodeType == child.TEXT_NODE and not child.data.strip():
                node.removeChild(child)
            else:
                strip(child)

    strip(dom)
    pretty = dom.toprettyxml(indent=" " * indent)
    first, _, rest = pretty.partition("\n")
    declaration = re.match(r"\s*(<\?xml[^>]*\?>)", code)
    return ((declaration.group(1) + "\n") if declaration else "") + rest.strip("\n")


def _format_yaml(code: str, indent: int, sort_keys: bool, line_length: int, notes: List[str]) -> str:
    import yaml

    try:
        docs = list(yaml.safe_load_all(code))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ToolError(f"Invalid YAML{where}: {getattr(exc, 'problem', None) or exc}.") from None
    if re.search(r"(^|\s)#", code):
        notes.append("YAML comments were removed: PyYAML does not keep them.")
    if re.search(r"(^|\s)[&*][\w-]+", code):
        notes.append("Anchors and aliases may be renamed or expanded.")
    return yaml.safe_dump_all(docs, sort_keys=sort_keys, default_flow_style=False, allow_unicode=True,
                              indent=indent, width=line_length or 88, explicit_start=len(docs) > 1).rstrip("\n")


def _format_json(code: str, indent: int, sort_keys: bool, notes: List[str]) -> str:
    duplicates: List[str] = []

    def pairs(items: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for key, value in items:
            if key in out:
                duplicates.append(key)
            out[key] = value
        return out

    try:
        data = json.loads(code, object_pairs_hook=pairs)
    except json.JSONDecodeError as exc:
        raise ToolError(f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}.") from None
    if duplicates:
        notes.append(f"Duplicate keys kept their last value: {', '.join(sorted(set(duplicates))[:10])}.")
    if indent == 0:
        return json.dumps(data, sort_keys=sort_keys, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(data, indent=indent, sort_keys=sort_keys, ensure_ascii=False)


def _format_html(code: str, indent: int, notes: List[str]) -> str:
    from bs4 import BeautifulSoup
    from bs4.dammit import EntitySubstitution
    from bs4.formatter import HTMLFormatter

    notes.append("Each tag goes on its own line, which can add visible spaces around inline elements.")
    formatter = HTMLFormatter(entity_substitution=EntitySubstitution.substitute_xml, indent=indent)
    return BeautifulSoup(code, "html.parser").prettify(formatter=formatter).strip("\n")


class Code_Formatter_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Code_Formatter_Tool",
            tool_description="Formats code and returns it with a changed flag and a unified diff: Python with Ruff's "
                             "formatter (Black-compatible), JSON (indent, sorted keys, or minified), YAML, XML, HTML "
                             "(BeautifulSoup prettify) and SQL (uppercase keywords, one clause per line). It only "
                             "changes layout; for lint errors and bugs use Static_Analysis_Tool.",
            tool_version="1.0.0",
            input_types={
                "code": "str - The code to format (at most 200,000 characters).",
                "language": "str - python, json, yaml, xml, html or sql (default 'auto': detected).",
                "indent": "int - Indent width (default: 4 for Python and SQL, 2 otherwise; 0 minifies JSON).",
                "sort_keys": "bool - Sort JSON/YAML object keys (default false).",
                "line_length": "int - Python/YAML line length (default 88).",
                "quote_style": "str - Python strings: 'double' (default), 'single' or 'preserve'.",
                "keyword_case": "str - SQL keywords: 'upper' (default), 'lower' or 'preserve'.",
            },
            output_type="dict - {'language', 'changed', 'formatted', 'diff', 'notes', 'file' (when the result is "
                        "long)}; {'error': ...} for invalid code.",
            demo_commands=[
                {"command": 'execution = tool.execute(code="def f(a,b):\\n  return {\'x\':a+b}", language="python")',
                 "description": "Format a Python function with Ruff."},
                {"command": 'execution = tool.execute(code=\'{"b":1,"a":[1,2]}\', language="json", sort_keys=True)',
                 "description": "Pretty-print JSON with sorted keys."},
                {"command": 'execution = tool.execute(code="select id, name from users u join orders o on '
                            'o.user_id = u.id where o.total > 10 and u.active order by name", language="sql")',
                 "description": "Lay out a SQL query one clause per line."},
            ],
            user_metadata={
                "limitation": "YAML round-trips lose comments; HTML prettify can add whitespace around inline "
                              "elements; the SQL formatter is keyword-based (not a full parser, no dialect rules). "
                              "Invalid input is reported, not repaired.",
                "best_practice": "Name the language when you know it. Results over 6,000 characters are written to "
                                 "a file whose path is returned.",
            },
        )

    def execute(self, code: str = "", language: str = "auto", indent: Any = None, sort_keys: Any = False,
                line_length: Any = None, quote_style: str = "", keyword_case: str = "upper") -> Dict[str, Any]:
        original, fence_lang = _strip_fence(str(code or ""))
        if not original.strip():
            return error_result("Give the code to format in code.")
        if len(original) > MAX_FORMAT_CHARS:
            return error_result(f"The code is too long ({len(original)} characters; at most {MAX_FORMAT_CHARS}).")
        lang = str(language or "auto").strip().lower()
        lang = LANG_ALIASES.get(lang, lang)
        if lang == "auto" and fence_lang:
            lang = LANG_ALIASES.get(fence_lang, fence_lang)
        if lang == "auto":
            lang = _detect(original)
        if lang not in ("python", "json", "yaml", "xml", "html", "sql"):
            return error_result(f"Unsupported language {language!r}; use python, json, yaml, xml, html or sql.")
        default_indent = 4 if lang in ("python", "sql") else 2
        width = _int(indent, default_indent, 0, 16) if indent not in (None, "") else default_indent
        length = _int(line_length, 88, 20, 320) if line_length not in (None, "") else 0
        quotes = str(quote_style or "").strip().lower()
        if quotes and quotes not in ("double", "single", "preserve"):
            return error_result("quote_style must be 'double', 'single' or 'preserve'.")
        case = str(keyword_case or "upper").strip().lower()
        case = case if case in ("upper", "lower", "preserve") else "upper"
        notes: List[str] = []
        try:
            if lang == "python":
                formatted = _format_python(original, length, width if indent not in (None, "") else 0, quotes)
            elif lang == "json":
                formatted = _format_json(original, width, _bool(sort_keys, False), notes)
            elif lang == "yaml":
                formatted = _format_yaml(original, max(2, width), _bool(sort_keys, False), length, notes)
            elif lang == "xml":
                formatted = _format_xml(original, width)
            elif lang == "html":
                formatted = _format_html(original, width, notes)
            else:
                formatted = _format_sql(original, case, max(1, width))
                normalize = lambda toks: [(k, v.upper() if k == "word" else v.strip()) for k, v in toks]  # noqa: E731
                if normalize(_sql_tokens(formatted)) != normalize(_sql_tokens(original)):
                    formatted = original
                    notes.append("The SQL could not be reformatted safely; it is returned unchanged.")
        except ToolError as exc:
            return error_result(str(exc), language=lang)
        except (RecursionError, ValueError) as exc:
            return error_result(f"The {lang} code could not be formatted: {clip(exc, 200)}", language=lang)
        if lang != "python" and original.endswith("\n") and not formatted.endswith("\n"):
            formatted += "\n"
        changed = formatted != original
        result: Dict[str, Any] = {"language": lang, "changed": changed, "lines_before": original.count("\n") + 1,
                                  "lines_after": formatted.count("\n") + 1}
        if not changed:
            notes.append("The code was already formatted.")
        a, b = original.splitlines(), formatted.splitlines()
        if changed and len(a) + len(b) <= 10000:
            result["diff"] = clip("\n".join(difflib.unified_diff(a, b, "original", "formatted", lineterm="", n=1)),
                                  2500)
        if len(formatted) > SHOWN_CHARS:
            path = os.path.join(self.ensure_output_dir(), f"formatted_{uuid.uuid4().hex[:8]}."
                                f"{ {'python': 'py', 'yaml': 'yml'}.get(lang, lang) }")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(formatted)
            result["file"] = path
            result["truncated"] = True
        result["formatted"] = clip(formatted, SHOWN_CHARS)
        if notes:
            result["notes"] = notes
        return result
