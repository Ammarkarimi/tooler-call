import json
import os
import tomllib

import pytest

from tooler.tools.extra import se_formats
from tooler.tools.extra._common import CATEGORIES
from tooler.tools.extra.se_formats import (Config_Validator_Tool, Data_Format_Converter_Tool, JSON_Query_Tool,
                                           run_jsonpath)

STORE = {
    "store": {
        "book": [
            {"title": "Sayings", "author": "Rees", "price": 8.95, "category": "reference"},
            {"title": "Sword", "author": "Waugh", "price": 12.99, "category": "fiction", "tags": ["war"]},
            {"title": "Moby Dick", "author": "Melville", "price": 8.99, "isbn": "0-553", "tags": []},
            {"title": "The Lord", "author": "Tolkien", "price": 22.99, "isbn": "0-395", "available": False},
        ],
        "bicycle": {"color": "red", "price": 19.95},
    }
}
STORE_TEXT = json.dumps(STORE, indent=2)


@pytest.mark.parametrize("cls", [JSON_Query_Tool, Config_Validator_Tool, Data_Format_Converter_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in CATEGORIES and tool.tool_category == "Software engineering"
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    meta = tool.get_metadata()
    assert meta["input_types"] and meta["user_metadata"]["limitation"]
    json.dumps(meta)


# --------------------------------------------------------------------------- JSON_Query_Tool
def paths(result):
    return [m["path"] for m in result["matches"]]


@pytest.mark.parametrize("query,expected", [
    ("$.store.book[0].title", ["$.store.book[0].title"]),
    ("store.book[-1].author", ["$.store.book[3].author"]),
    ("$['store']['bicycle']['color']", ["$.store.bicycle.color"]),
    ("$.store.book[*].price", [f"$.store.book[{i}].price" for i in range(4)]),
    ("$..price", [f"$.store.book[{i}].price" for i in range(4)] + ["$.store.bicycle.price"]),
    ("$.store.book[0:2].title", ["$.store.book[0].title", "$.store.book[1].title"]),
    ("$.store.book[::-2].title", ["$.store.book[3].title", "$.store.book[1].title"]),
    ("$.store.book[0,2].title", ["$.store.book[0].title", "$.store.book[2].title"]),
    ("$.store.book[?(@.price < 10)].title", ["$.store.book[0].title", "$.store.book[2].title"]),
    ("$.store.book[?(@.price >= 12.99 && @.category != 'fiction')].title", ["$.store.book[3].title"]),
    ("$.store.book[?(@.isbn)].title", ["$.store.book[2].title", "$.store.book[3].title"]),
    ("$.store.book[?(@.tags)].title", ["$.store.book[1].title", "$.store.book[2].title"]),
    ("$.store.book[?(@.author == \"Melville\" || @.available == false)].title",
     ["$.store.book[2].title", "$.store.book[3].title"]),
    ("$.store.book[?(!@.isbn)].title", ["$.store.book[0].title", "$.store.book[1].title"]),
    ("$..book[?(@.price > $.store.bicycle.price)].title", ["$.store.book[3].title"]),
    ("$.store.*", ["$.store.book", "$.store.bicycle"]),
])
def test_jsonpath_queries(query, expected):
    result = JSON_Query_Tool().execute(json_text=STORE_TEXT, query=query)
    assert paths(result) == expected, result
    assert result["count"] == len(expected)


def test_query_values_and_special_keys():
    result = JSON_Query_Tool().execute(json_text={"a b": [1, None, True], "x": {"y": "z"}}, query="$['a b'][*]")
    assert [m["value"] for m in result["matches"]] == [1, None, True]
    assert result["matches"][0]["path"] == "$['a b'][0]"
    # booleans are not numbers in comparisons
    assert run_jsonpath([1, True, 0], "$[?(@ == 1)]")[0] == [((0,), 1)]


def test_query_no_match_hint_and_limits():
    tool = JSON_Query_Tool()
    result = tool.execute(json_text=STORE_TEXT, query="$.nothing")
    assert result["count"] == 0 and "store" in result["hint"]
    big = json.dumps({"items": [{"id": i, "blob": "x" * 500} for i in range(300)]})
    result = tool.execute(json_text=big, query="$.items[*]", limit="500")
    assert result["count"] == 300 and 20 < result["returned"] <= 200 and result["truncated"]
    assert any("value_preview" in m or "value_type" in m for m in result["matches"])
    assert len(json.dumps(result)) < 9000
    ids = tool.execute(json_text=big, query="$..id")
    assert ids["count"] == 300 and ids["returned"] > 100 and ids["truncated"] and len(json.dumps(ids)) < 9000


def test_query_errors():
    tool = JSON_Query_Tool()
    assert "Invalid JSONPath" in tool.execute(json_text=STORE_TEXT, query="$.store[")["error"]
    assert "Invalid JSONPath" in tool.execute(json_text=STORE_TEXT, query="$[?(@.a =~ 'x')]")["error"]
    assert "Invalid JSONPath" in tool.execute(json_text=STORE_TEXT, query="$[0:1:0]")["error"]
    assert "error" in tool.execute(json_text="", query="$")
    assert "Unknown action" in tool.execute(json_text="{}", action="explode")["error"]
    assert "JSONPath" in tool.execute(json_text="{}", action="query")["error"]
    bad = tool.execute(json_text='{"a": 1', query="$.a")
    assert bad["error"].startswith("Invalid JSON at line 1") and bad["line"] == 1


def test_validate():
    tool = JSON_Query_Tool()
    ok = tool.execute(json_text="```json\n" + STORE_TEXT + "\n```")
    assert ok["valid"] and ok["top_level_keys"] == ["store"]
    bad = tool.execute(json_text='{\n  "a": 1,\n  "b": 2,\n}', action="validate")
    assert not bad["valid"] and bad["error"]["line"] == 3 and bad["error"]["column"] == 9
    assert any("trailing" in h for h in bad["hints"])
    quotes = tool.execute(json_text="{'a': True}", action="check")
    assert not quotes["valid"] and any("double quotes" in h for h in quotes["hints"])
    dup = tool.execute(json_text='{\n "a": 1,\n "a": 2,\n "n": NaN\n}')
    messages = " ".join(w["message"] for w in dup["warnings"])
    assert dup["valid"] and "Duplicate key 'a'" in messages and "NaN" in messages
    assert dup["warnings"][0]["line"] == 3


def test_json_lines_stats_format_minify(tmp_path):
    tool = JSON_Query_Tool()
    lines = '{"level": "error", "id": 1}\n{"level": "info", "id": 2}\n{"level": "error", "id": 3}\n'
    result = tool.execute(json_text=lines, query="$[?(@.level == 'error')].id")
    assert [m["value"] for m in result["matches"]] == [1, 3] and "JSON Lines" in result["note"]
    stats = tool.execute(json_text=STORE_TEXT, action="stats")
    assert stats["depth"] == 5 and stats["arrays"] == 3 and stats["objects"] == 7
    assert stats["top_level_keys"] == ["store"] and stats["common_keys"][0]["key"] in ("price", "title", "author")
    assert tool.execute(json_text='{"b": 1, "a": [1, 2]}', action="minify")["output"] == '{"b":1,"a":[1,2]}'
    pretty = tool.execute(json_text='{"b":1,"a":2}', action="pretty", indent="4", sort_keys="true")
    assert pretty["output"] == '{\n    "a": 2,\n    "b": 1\n}'
    tool.set_custom_output_dir(str(tmp_path))
    long = tool.execute(json_text=json.dumps([{"k": "v" * 50}] * 200), action="format")
    assert long["truncated"] and os.path.exists(long["file"])
    assert json.load(open(long["file"]))[0]["k"] == "v" * 50


# --------------------------------------------------------------------------- Config_Validator_Tool
def test_yaml_duplicates_tabs_and_surprises():
    tool = Config_Validator_Tool()
    result = tool.execute(text="services:\n  web:\n    image: nginx\n    image: httpd\n    debug: no\n"
                               "    mode: 0755\n    quoted: 'no'\n", format="yml")
    assert result["format"] == "yaml" and not result["valid"]
    assert result["errors"][0]["line"] == 4 and "Duplicate key 'image'" in result["errors"][0]["message"]
    surprises = {w["line"]: w["message"] for w in result["warnings"]}
    assert "boolean false" in surprises[5] and "octal" in surprises[6] and 7 not in surprises
    assert '"image": "httpd"' in result["normalized_json"]
    tabs = tool.execute(text="a:\n\tb: 1\n", format="yaml")
    assert not tabs["valid"] and any("Tab character" in e["message"] and e["line"] == 2 for e in tabs["errors"])
    broken = tool.execute(text="a: [1, 2\nb: 3\n", format="yaml")
    assert not broken["valid"] and broken["errors"][0]["line"]


def test_yaml_multi_document_and_autodetect():
    result = Config_Validator_Tool().execute(text="---\nname: a\n---\nname: b\n")
    assert result["valid"] and result["format"] == "yaml" and result["documents"] == 2
    assert result["summary"] == {"type": "array", "length": 2}


def test_toml():
    tool = Config_Validator_Tool()
    ok = tool.execute(text='[project]\nname = "app"\nversion = "1.0"\n[[tool.x]]\na = 1\n')
    assert ok["format"] == "toml" and ok["valid"] and ok["summary"]["top_level_keys"] == ["project", "tool"]
    bad = tool.execute(text='[project]\nname = "app"\nversion = 1.0.0\n')
    assert bad["format"] == "toml" and not bad["valid"]
    assert bad["errors"][0]["line"] == 3 and bad["errors"][0]["column"]
    dup = tool.execute(text='a = 1\na = 2\n', format="toml")
    assert not dup["valid"] and dup["errors"][0]["line"] == 2


def test_ini():
    tool = Config_Validator_Tool()
    ok = tool.execute(text="[server]\nHost = localhost\nport: 8080\n; comment\n[db]\nurl = x ; inline\n")
    assert ok["format"] == "ini" and ok["valid"]
    assert json.loads(ok["normalized_json"])["server"] == {"Host": "localhost", "port": "8080"}
    assert any("inline comments" in w["message"] for w in ok["warnings"])
    dup = tool.execute(text="[s]\na=1\na=2\n[s]\nb=1\n", format="ini")
    lines = sorted(e["line"] for e in dup["errors"])
    assert not dup["valid"] and lines == [3, 4]
    missing = tool.execute(text="a=1\n[s]\n", format="cfg")
    assert not missing["valid"] and missing["errors"][0]["line"] == 1 and "section" in missing["errors"][0]["message"]


def test_env():
    text = ('# settings\nexport API_URL=https://x.org\nDEBUG = true\nNAME=two words\nMSG="a\\nb" # note\n'
            "MULTI='line1\nline2'\nNAME=again\n1BAD=x\nnovalue\nOPEN=\"unterminated\n")
    tool = Config_Validator_Tool()
    assert tool.execute(text="export A=1\nB=two\n# c\n")["format"] == "env"
    result = tool.execute(text=text, format="dotenv")
    assert result["format"] == "env" and not result["valid"]
    data = json.loads(result["normalized_json"])
    assert data["API_URL"] == "https://x.org" and data["MSG"] == "a\nb" and data["MULTI"] == "line1\nline2"
    assert data["NAME"] == "again"
    warnings = {w["line"]: w["message"] for w in result["warnings"]}
    assert "Spaces around" in warnings[3] and "contains spaces" in warnings[4] and "Duplicate key NAME" in warnings[8]
    errors = {e["line"]: e["message"] for e in result["errors"]}
    assert "Invalid key" in errors[9] and "KEY=value" in errors[10] and "Unterminated" in errors[11]


def test_json_and_input_errors():
    tool = Config_Validator_Tool()
    bad = tool.execute(text='{"a": 1 // c\n}')
    assert bad["format"] == "json" and not bad["valid"] and "comments" in bad["errors"][0]["hint"]
    assert tool.execute(text={"a": 1})["valid"]
    assert "Unknown format" in tool.execute(text="a: 1", format="xml")["error"]
    assert "error" in tool.execute(text="   ")
    assert "limit" in tool.execute(text="a" * (se_formats.MAX_INPUT_CHARS + 1))["error"]


# --------------------------------------------------------------------------- Data_Format_Converter_Tool
def convert(text, target, **kw):
    result = Data_Format_Converter_Tool().execute(text=text, target_format=target, **kw)
    assert "error" not in result, result
    return result


def test_json_to_toml_tables_and_nulls():
    data = {"name": "app", "version": 1.5, "nothing": None, "when": "x", "tags": ["a", None, "b"],
            "owner": {"name": "Ada", "odd key": True, "address": {"city": "Paris"}},
            "deps": [{"name": "x", "extras": {"opt": 1}}, {"name": "y", "mixed": [1, {"k": "v"}]}],
            "empty": {}, "text": 'quote " and \\ and\nnewline'}
    result = convert(json.dumps(data), "toml")
    parsed = tomllib.loads(result["output"])
    expected = dict(data)
    expected.pop("nothing")
    expected["tags"] = ["a", "b"]
    assert parsed == expected
    assert "[[deps]]" in result["output"] and '"odd key" = true' in result["output"]
    assert result["lossy"] and any("$.nothing" in n and "$.tags[1]" in n for n in result["notes"])
    wrapped = convert("[1, 2]", "toml")
    assert tomllib.loads(wrapped["output"]) == {"items": [1, 2]}


def test_toml_and_yaml_to_json():
    toml_text = 'title = "x"  # comment\n[owner]\ndob = 1979-05-27T07:32:00-08:00\nday = 1979-05-27\n'
    result = convert(toml_text, "json")
    assert result["source_format"] == "toml"
    assert json.loads(result["output"])["owner"] == {"dob": "1979-05-27T07:32:00-08:00", "day": "1979-05-27"}
    assert any("ISO 8601" in n for n in result["notes"]) and any("Comments" in n for n in result["notes"])
    yaml_result = convert("base: &b {x: 1}\nother: *b\n---\nsecond: doc\n", "json", source_format="yaml")
    assert json.loads(yaml_result["output"]) == [{"base": {"x": 1}, "other": {"x": 1}}, {"second": "doc"}]
    assert any("anchors" in n for n in yaml_result["notes"]) and any("combined" in n for n in yaml_result["notes"])


def test_csv_round_trip():
    result = convert("id,name,active,score,zip\n1,Ada,true,9.5,02134\n2,\"Bob, Jr\",false,,\n", "json")
    rows = json.loads(result["output"])
    assert rows[0] == {"id": 1, "name": "Ada", "active": True, "score": 9.5, "zip": "02134"}
    assert rows[1]["name"] == "Bob, Jr" and rows[1]["score"] == ""
    strings = convert("a,b\n1,2\n", "json", source_format="csv", infer_types="false")
    assert json.loads(strings["output"]) == [{"a": "1", "b": "2"}]
    back = convert(json.dumps({"rows": [{"a": 1, "b": {"c": [1, 2]}}, {"a": None, "d": "x"}]}), "csv")
    assert back["output"] == 'a,b,d\n1,"{""c"": [1, 2]}",\n,,x\n'
    assert back["lossy"] and any("JSON-encoded" in n for n in back["notes"])
    tsv = convert("a\tb\n1\t2\n", "json")
    assert tsv["source_format"] == "tsv" and json.loads(tsv["output"]) == [{"a": 1, "b": 2}]


def test_xml_mapping_and_round_trip():
    xml_text = ('<?xml version="1.0"?>\n<!-- c --><lib xmlns:dc="http://purl.org/dc"><book id="7">'
                '<dc:title>Dune</dc:title><tag>a</tag><tag>b</tag><empty/></book>'
                '<note lang="en">Hi <b>there</b> you</note></lib>')
    result = convert(xml_text, "json")
    data = json.loads(result["output"])
    assert data["lib"]["@xmlns:dc"] == "http://purl.org/dc"
    assert data["lib"]["book"] == {"@id": "7", "dc:title": "Dune", "tag": ["a", "b"], "empty": None}
    assert data["lib"]["note"]["#text"] == "Hi you" and result["lossy"]
    back = convert(result["output"], "xml")
    assert back["output"].startswith('<?xml version="1.0" encoding="UTF-8"?>\n<lib xmlns:dc="http://purl.org/dc">')
    assert '<book id="7">' in back["output"] and "<tag>a</tag>" in back["output"]
    again = json.loads(convert(back["output"], "json")["output"])
    assert again["lib"]["book"] == data["lib"]["book"]
    typed = convert('{"n": 1, "ok": true, "bad key": "x", "list": [[1, 2]]}', "xml", root_tag="cfg")
    assert "<cfg>" in typed["output"] and "<bad_key>x</bad_key>" in typed["output"]
    assert any("no data types" in n for n in typed["notes"]) and any("renamed" in n for n in typed["notes"])


def test_xml_rejects_doctype_and_reports_errors():
    tool = Data_Format_Converter_Tool()
    refused = tool.execute(text='<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>', target_format="json")
    assert "DOCTYPE" in refused["error"]
    broken = tool.execute(text="<a>\n<b></a>", target_format="json", source_format="xml")
    assert "line 2" in broken["error"]


def test_querystring_both_ways():
    result = convert("https://x.org/s?q=tool+er&page=2&tag=a&tag=b&f[x]=1&ids[]=7#top", "json")
    assert result["source_format"] == "querystring"
    assert json.loads(result["output"]) == {"q": "tool er", "page": "2", "tag": ["a", "b"], "f": {"x": "1"},
                                            "ids": ["7"]}
    back = convert(json.dumps({"q": "a b", "tag": ["x", "y"], "f": {"x": 1}, "n": None, "ok": True}),
                   "querystring")
    assert back["output"] == "q=a+b&tag=x&tag=y&f[x]=1&n=&ok=true"
    refused = Data_Format_Converter_Tool().execute(text="[1, 2]", target_format="qs")
    assert "object" in refused["error"]


def test_yaml_output_and_same_format():
    result = convert({"name": "ünï", "items": [1, 2], "on": "yes"}, "yaml")
    assert result["source_format"] == "json" and result["output"].startswith("name: ünï\nitems:\n- 1")
    assert "'on': 'yes'" in result["output"]
    same = convert('{"a":1}', "json", indent=0)
    assert same["output"] == '{"a": 1}' and any("same" in n for n in same["notes"])


def test_converter_errors_and_long_output(tmp_path):
    tool = Data_Format_Converter_Tool()
    assert "target_format" in tool.execute(text="{}", target_format="pdf")["error"]
    assert "source_format" in tool.execute(text="{}", target_format="json", source_format="pdf")["error"]
    assert "error" in tool.execute(text="", target_format="json")
    bad = tool.execute(text='{"a": }', target_format="yaml")
    assert "JSON is invalid (line 1" in bad["error"]
    bad_toml = tool.execute(text="a = \n", source_format="toml", target_format="json")
    assert "TOML is invalid" in bad_toml["error"]
    bomb = "a: &a [x, x, x, x, x, x, x, x, x, x]\n" + "".join(
        f"{chr(98 + i)}: &{chr(98 + i)} [*{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}, "
        f"*{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}]\n"
        for i in range(6))
    assert "too large" in tool.execute(text=bomb, target_format="json")["error"]
    tool.set_custom_output_dir(str(tmp_path))
    long = tool.execute(text=json.dumps([{"id": i, "name": "n" * 40} for i in range(300)]), target_format="csv")
    assert long["truncated"] and len(long["output"]) <= se_formats.OUTPUT_CHARS
    assert open(long["file"]).read().count("\n") == 301
