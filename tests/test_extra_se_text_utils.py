import difflib
import hashlib
import hmac
import json

import pytest

from tooler.tools.extra import se_text_utils as mod
from tooler.tools.extra._common import CATEGORIES
from tooler.tools.extra.se_text_utils import Hash_Encode_Tool, Regex_Tester_Tool, Text_Diff_Tool


@pytest.mark.parametrize("cls", [Regex_Tester_Tool, Text_Diff_Tool, Hash_Encode_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in CATEGORIES and tool.tool_category == "Software engineering"
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert tool.get_metadata()["user_metadata"]["limitation"]


# --------------------------------------------------------------------- regex
def test_regex_named_groups_and_spans():
    out = Regex_Tester_Tool().execute(pattern=r"(?P<year>\d{4})-(\d{2})",
                                      test_strings=["Released 2024-05-01 and 2025-01-02", "no date"])
    first, second = out["results"]
    assert first["match_count"] == 2 and first["matches"][0]["span"] == [9, 16]
    assert first["matches"][0]["groups"] == ["2024", "05"]
    assert first["matches"][0]["named_groups"] == {"year": "2024"}
    assert second["matched"] is False
    assert out["summary"] == {"strings": 2, "matched": 1, "timed_out": 0}
    assert any("(?P<name>" in n for n in out["dialect_notes"])
    json.dumps(out)


def test_regex_flags_modes_and_coercion():
    tool = Regex_Tester_Tool()
    out = tool.execute(pattern="^error:.*$", test_strings='["Error: disk\\nok", "x"]', flags="re.I | MULTILINE",
                       mode="FindAll")
    assert out["flags"] == ["IGNORECASE", "MULTILINE"] and out["mode"] == "findall"
    assert out["results"][0]["findall"] == ["Error: disk"]
    js = tool.execute(pattern="a", test_strings="A\nb", flags="gi")
    assert js["results"][0]["matched"] and any("'g'" in n for n in js["notes"])
    assert "error" in tool.execute(pattern="a", test_strings="a", flags="BOGUS")
    assert "error" in tool.execute(pattern="a", test_strings="a", mode="scan")
    hint = tool.execute(pattern="b", test_strings=["ab"], mode="match")["results"][0]["hint"]
    assert "search() finds 'b'" in hint
    full = tool.execute(pattern=r"\d+", test_strings=["12a"], mode="fullmatch")["results"][0]
    assert full["matched"] is False and "first 2 characters" in full["hint"]


def test_regex_replacement_and_findall_groups_note():
    out = Regex_Tester_Tool().execute(pattern=r"(\w+)@(\w+)\.com", test_strings="alice@example.com\nbob@test.com",
                                      replacement="$1 at \\2", mode="findall")
    assert out["results"][0]["replaced"] == "$1 at example"
    assert out["results"][1]["findall"] == [["bob", "test"]]
    assert any("$1" in n for n in out["notes"]) and any("returns the groups" in n for n in out["notes"])
    bad = Regex_Tester_Tool().execute(pattern="(a)", test_strings="a", replacement=r"\3")
    assert "replacement does not compile" in bad["error"]


def test_regex_compile_errors_explained():
    tool = Regex_Tester_Tool()
    out = tool.execute(pattern="(?<name>a)", test_strings="a")
    assert out["position"] == 1 and "(?P<name>" in out["hint"] and out["pointer"].endswith(" ^")
    assert "Unicode property" in tool.execute(pattern=r"\p{L}+")["hint"]
    assert "unterminated" in tool.execute(pattern="(ab")["error"]
    assert "limit" in tool.execute(pattern="a" * 2001)["error"]
    assert "limit" in tool.execute(pattern="a", test_strings=["a" * 10_001])["error"]
    assert "error" in tool.execute(pattern="")


def test_regex_without_strings_and_string_cap():
    tool = Regex_Tester_Tool()
    assert tool.execute(pattern=r"\d+")["results"] == []
    many = tool.execute(pattern="x", test_strings=["x"] * 60)
    assert many["summary"]["strings"] == 50 and any("first 50" in n for n in many["notes"])
    big = tool.execute(pattern="a", test_strings=["a" * 10_000] * 10)
    assert len(json.dumps(big)) < 9000 and big["results"][0]["match_count"] == 10_000


def test_regex_backtracking_timeout(monkeypatch):
    monkeypatch.setattr(mod, "MATCH_TIMEOUT", 0.5)
    out = Regex_Tester_Tool().execute(pattern=r"(a+)+$", test_strings=["a" * 40 + "b", "aaa"])
    assert out["results"][0]["timed_out"] and "catastrophic" in out["results"][0]["error"]
    assert out["results"][1]["matched"] is True
    assert any("Nested quantifiers" in w for w in out["warnings"])


@pytest.mark.parametrize("pattern,risky", [(r"(a+)+$", True), (r"(\w+\s?)*$", True), (r"(.|\s)*x", True),
                                           (r"(a+b)+", False), (r"\d+-\d+", False), (r"(?>a+)+", False)])
def test_backtracking_heuristic(pattern, risky):
    assert bool(mod._backtracking_warnings(pattern, 0)) is risky


def test_regex_thread_fallback(monkeypatch):
    monkeypatch.setattr(mod, "_fork_supported", lambda: False)
    tool = Regex_Tester_Tool()
    assert tool.execute(pattern=r"\d", test_strings=["a1"])["results"][0]["matches"][0]["match"] == "1"
    refused = tool.execute(pattern=r"(a+)+$", test_strings=["aab"])
    assert "Not run" in refused["results"][0]["error"]


# ---------------------------------------------------------------------- diff
def test_diff_matches_difflib_and_counts():
    old = "a\nb\nc\nd\ne\n"
    new = "a\nB\nc\ne\nf\n"
    out = Text_Diff_Tool().execute(old=old, new=new, context_lines="1")
    expected = "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), "old", "new", n=1, lineterm=""))
    assert out["unified_diff"] == expected
    stats = out["stats"]
    assert (stats["changed"], stats["removed"], stats["added"], stats["unchanged"]) == (1, 1, 1, 3)
    assert stats["insertions"] == 2 and stats["deletions"] == 2
    assert 0 < out["similarity"]["lines"] < 1 and "characters" in out["similarity"]


def test_diff_word_level_and_identical():
    out = Text_Diff_Tool().execute(old="The quick brown fox", new="The quick red fox")
    assert out["word_diff"] == "The quick [-brown-]{+red+} fox"
    assert out["word_changes"] == [{"op": "replace", "old": "brown", "new": "red"}]
    same = Text_Diff_Tool().execute(old="x\ny", new="x\ny")
    assert same["identical"] and same["unified_diff"] == "" and same["similarity"]["lines"] == 1.0


def test_diff_ignore_options_and_notes():
    tool = Text_Diff_Tool()
    out = tool.execute(old="if x:\n    y = 1\n", new="if x:\n\ty  =  1\n")
    assert not out["identical"] and any("whitespace" in n for n in out["notes"])
    assert tool.execute(old="if x:\n    y = 1\n", new="if x:\n\ty  =  1\n", ignore_whitespace="true")["identical"]
    assert tool.execute(old="Hello", new="hello", ignore_case=True)["identical"]
    crlf = tool.execute(old="a\r\nb\r\n", new="a\nb")
    assert crlf["identical"] and any("CRLF" in n for n in crlf["notes"])
    assert "error" in tool.execute(old="", new="")
    assert "limit" in tool.execute(old="x\n" * 5001, new="y")["error"]


# ---------------------------------------------------------------------- hash
def test_hashes_and_checksums():
    tool = Hash_Encode_Tool()
    out = tool.execute(operation="hash", text="hello world")
    assert out["algorithm"] == "sha256" and out["hex"] == hashlib.sha256(b"hello world").hexdigest()
    md5 = tool.execute(operation="MD5", text="hello world", expected="5EB63BBBE01EEED093CB22BB8F5ACDC3")
    assert md5["matches_expected"] is True and "bcrypt" in md5["warning"]
    assert tool.execute(operation="hash", text="abc", algorithm="SHA3-256")["hex"] == hashlib.sha3_256(b"abc").hexdigest()
    assert tool.execute(operation="hash", text="abc", algorithm="crc32")["hex"] == "352441c2"
    every = tool.execute(operation="hash", text="abc", algorithm="all")
    assert set(every["hex"]) == set(mod.HASHES)
    assert "error" in tool.execute(operation="hash", text="abc", algorithm="sha999")
    assert any("newline" in n for n in tool.execute(text="abc\n")["notes"])


def test_hmac_never_echoes_key():
    tool = Hash_Encode_Tool()
    out = tool.execute(operation="hmac", text="payload", key="s3cr3t-key")
    assert out["hex"] == hmac.new(b"s3cr3t-key", b"payload", "sha256").hexdigest()
    assert "s3cr3t-key" not in json.dumps(out)
    assert "error" in tool.execute(operation="hmac", text="payload")
    assert "error" in tool.execute(operation="hmac", text="p", key="k", algorithm="crc32")
    bad = tool.execute(operation="hmac", text="p", key="kéy-secret", encoding="ascii")
    assert "error" in bad and "secret" not in bad["error"]


@pytest.mark.parametrize("operation,text,expected", [
    ("base64_encode", "hello", "aGVsbG8="), ("base64 decode", "aGVsbG8", "hello"),
    ("base64url_decode", "eyJhbGciOiJIUzI1NiJ9", '{"alg":"HS256"}'), ("base32_encode", "hi", "NBUQ===="),
    ("b32decode", "nbuq====", "hi"), ("hex_encode", "hi", "6869"), ("hex_decode", "0x68:69", "hi"),
    ("url_encode", "a b&é", "a%20b%26%C3%A9"), ("url_decode", "a%20b", "a b"),
    ("html_escape", "<a href='x'>", "&lt;a href=&#x27;x&#x27;&gt;"), ("html_unescape", "&lt;b&gt;", "<b>"),
])
def test_codecs(operation, text, expected):
    assert Hash_Encode_Tool().execute(operation=operation, text=text)["output"] == expected


def test_codec_errors_and_binary():
    tool = Hash_Encode_Tool()
    assert "base64url" in tool.execute(operation="base64_decode", text="ab-_")["error"]
    assert "odd number" in tool.execute(operation="hex_decode", text="abc")["error"]
    assert "length" in tool.execute(operation="base64_decode", text="abcde")["error"]
    binary = tool.execute(operation="hex_decode", text="ff00")
    assert binary["output_hex"] == "ff00" and "output" not in binary
    assert "not valid" in tool.execute(operation="url_decode", text="%ff")["error"]
    assert "Unknown operation" in tool.execute(operation="rot13", text="x")["error"]
    assert "encoding" in tool.execute(operation="hex_encode", text="x", encoding="rot13")["error"]
    unpadded = tool.execute(operation="base64url_encode", text="hi")
    assert unpadded["output"] == "aGk=" and any("aGk" in n and "=" not in n.split(": ")[1] for n in unpadded["notes"])
