"""Tests for tooler/tools/extra/text_lang_api.py (no network: the HTTP helpers are monkeypatched)."""

import json

import pytest

from tooler.tools.extra import _common
from tooler.tools.extra import text_lang_api as mod
from tooler.tools.extra._common import CATEGORIES, ToolError

TOOLS = [mod.Grammar_Checker_Tool, mod.Dictionary_Tool, mod.Datamuse_Word_Tool]


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    _common.clear_cache()
    monkeypatch.delenv("LANGUAGETOOL_USERNAME", raising=False)
    monkeypatch.delenv("LANGUAGETOOL_API_KEY", raising=False)
    yield
    _common.clear_cache()


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Text" and tool.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.require_llm_engine is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert tool.input_types and tool.output_type and tool.tool_description
    assert {"limitation", "best_practice"} <= set(tool.user_metadata)
    json.dumps(tool.get_metadata())


def test_registered_as_extra_tools():
    from tooler.tools.extra import EXTRA_TOOLS, LOAD_ERRORS

    assert "text_lang_api" not in LOAD_ERRORS
    names = {cls.__name__ for cls in EXTRA_TOOLS}
    assert {"Grammar_Checker_Tool", "Dictionary_Tool", "Datamuse_Word_Tool"} <= names


# --------------------------------------------------------------------------- #
# Grammar_Checker_Tool
# --------------------------------------------------------------------------- #
TEXT = "This are a test sentense. I has went home."


def lt_match(offset, length, replacements, category="GRAMMAR", rule_id="RULE", issue="grammar", message="Problem."):
    return {"message": message, "shortMessage": "Short", "replacements": [{"value": r} for r in replacements],
            "offset": offset, "length": length, "context": {"text": TEXT, "offset": offset, "length": length},
            "rule": {"id": rule_id, "issueType": issue, "category": {"id": category, "name": category.title()}}}


LT_RESPONSE = {
    "language": {"name": "English (US)", "code": "en-US",
                 "detectedLanguage": {"name": "English (US)", "code": "en-US", "confidence": 0.99}},
    "warnings": {"incompleteResults": False},
    "matches": [
        lt_match(0, 4, ["These"], rule_id="THIS_NNS"),
        lt_match(5, 3, ["is"], rule_id="PLURAL_VERB_AFTER_THIS"),
        lt_match(16, 8, ["sentence", "sen tense", "sentences", "extra"], category="TYPOS",
                 rule_id="MORFOLOGIK_RULE_EN_US", issue="misspelling"),
        lt_match(28, 3, ["have"], rule_id="BASE_FORM"),
        lt_match(28, 8, ["have gone"], rule_id="HAS_WENT"),   # overlaps the previous match
        lt_match(37, 4, [], category="STYLE", rule_id="NO_SUGGESTION", issue="style"),
    ],
}


def fake_post_factory(response, calls):
    def fake_post(url, data=None, json_body=None, **kwargs):
        calls.append({"url": url, "data": dict(data or {})})
        if isinstance(response, Exception):
            raise response
        return response
    return fake_post


def test_grammar_happy_path(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_post", fake_post_factory(LT_RESPONSE, calls))
    result = mod.Grammar_Checker_Tool().execute(text=TEXT)
    assert calls[0]["url"] == mod.LT_PUBLIC
    assert calls[0]["data"] == {"text": TEXT, "language": "auto", "level": "default"}
    assert result["language"]["code"] == "en-US"
    assert result["language"]["detected"]["confidence"] == 0.99
    assert result["match_count"] == 6
    assert result["counts_by_category"] == {"grammar": 4, "typos": 1, "style": 1}
    first = result["matches"][0]
    assert first["error_text"] == "This" and first["replacements"] == ["These"]
    assert first["rule_id"] == "THIS_NNS" and first["category"] == "grammar"
    assert first["short_message"] == "Short"
    assert "This are a test" in first["context"]
    typo = result["matches"][2]
    assert typo["error_text"] == "sentense" and len(typo["replacements"]) == 3
    assert typo["issue_type"] == "misspelling"
    # Non-overlapping first replacements, applied right to left; the longer match at 28 wins over the shorter one.
    assert result["corrected_text"] == "These is a test sentence. I have gone home."
    assert result["applied_corrections"] == 4
    assert "truncated" not in result
    assert result["source"].startswith("LanguageTool")
    assert len(json.dumps(result)) < 9000


def test_grammar_options_are_sent(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_post", fake_post_factory(LT_RESPONSE, calls))
    mod.Grammar_Checker_Tool().execute(text=TEXT, language="british english", mother_tongue="de_de", level="Picky",
                                       ignore="typos, WHITESPACE_RULE", max_matches="2")
    sent = calls[0]["data"]
    assert sent["language"] == "en-GB"
    assert sent["motherTongue"] == "de-DE"
    assert sent["level"] == "picky"
    assert sent["disabledCategories"] == "TYPOS"
    assert sent["disabledRules"] == "WHITESPACE_RULE"


def test_grammar_max_matches_and_note(monkeypatch):
    monkeypatch.setattr(mod, "http_post", fake_post_factory(LT_RESPONSE, []))
    result = mod.Grammar_Checker_Tool().execute(text=TEXT, language="en-US", max_matches="2")
    assert len(result["matches"]) == 2
    assert "Showing 2 of 6" in result["note"]
    assert result["corrected_text"] == "These is a test sentence. I have gone home."


def test_grammar_premium_credentials(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_post", fake_post_factory(LT_RESPONSE, calls))
    monkeypatch.setenv("LANGUAGETOOL_USERNAME", "me@example.org")
    monkeypatch.setenv("LANGUAGETOOL_API_KEY", "key")
    mod.Grammar_Checker_Tool().execute(text=TEXT)
    assert calls[0]["url"] == mod.LT_PREMIUM
    assert calls[0]["data"]["apiKey"] == "key"


def test_grammar_no_problems(monkeypatch):
    clean = {"language": {"name": "French", "code": "fr", "detectedLanguage": {"code": "fr", "name": "French"}},
             "matches": []}
    monkeypatch.setattr(mod, "http_post", fake_post_factory(clean, []))
    result = mod.Grammar_Checker_Tool().execute(text="Bonjour tout le monde.", language="French")
    assert result["match_count"] == 0
    assert result["corrected_text"] == "Bonjour tout le monde."
    assert "No problems found" in result["note"]


def test_grammar_utf16_offsets(monkeypatch):
    text = "I love 😀😀 this sentense."
    response = {"language": {"code": "en-US", "name": "English (US)"},
                "matches": [lt_match(17, 8, ["sentence"], category="TYPOS")]}  # UTF-16 offsets, as Java counts
    monkeypatch.setattr(mod, "http_post", fake_post_factory(response, []))
    result = mod.Grammar_Checker_Tool().execute(text=text, language="en-US")
    match = result["matches"][0]
    assert match["error_text"] == "sentense"
    assert match["offset"] == text.index("sentense") and match["length"] == 8
    assert result["corrected_text"] == "I love 😀😀 this sentence."


def test_grammar_long_text_is_cut(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_post", fake_post_factory({"language": {}, "matches": []}, calls))
    text = "This is a sentence. " * 1200  # 24,000 characters
    result = mod.Grammar_Checker_Tool().execute(text=text)
    sent = calls[0]["data"]["text"]
    assert len(sent) <= mod.LT_MAX_CHARS and sent.endswith(".")
    assert result["truncated"] is True
    assert result["checked_characters"] == len(sent)
    assert f"first {len(sent)} of 24000" in result["note"]


def test_grammar_result_stays_compact(monkeypatch):
    text = "word " * 2000
    response = {"language": {"code": "en-US"},
                "matches": [lt_match(i * 5, 4, ["Word"], message="A long explanation. " * 12) for i in range(40)]}
    monkeypatch.setattr(mod, "http_post", fake_post_factory(response, []))
    result = mod.Grammar_Checker_Tool().execute(text=text, max_matches=40)
    assert len(json.dumps(result, ensure_ascii=False)) <= mod.RESULT_CHARS + 200
    assert result["match_count"] == 40
    assert len(result["matches"]) < 40 and "keep the result small" in result["note"]


@pytest.mark.parametrize("kwargs, needle", [
    ({"text": ""}, "Give the text"),
    ({"text": "   "}, "Give the text"),
    ({"text": "Hi there.", "language": "not a language!"}, "not a language code"),
    ({"text": "Hi there.", "mother_tongue": "auto"}, "mother_tongue"),
    ({"text": "Hi there.", "ignore": ["bad rule!"]}, "rule id"),
])
def test_grammar_input_errors(monkeypatch, kwargs, needle):
    monkeypatch.setattr(mod, "http_post", lambda *a, **k: pytest.fail("no request expected"))
    result = mod.Grammar_Checker_Tool().execute(**kwargs)
    assert needle in result["error"]


def test_grammar_service_errors(monkeypatch):
    tool = mod.Grammar_Checker_Tool()
    monkeypatch.setattr(mod, "http_post", fake_post_factory(
        ToolError("api.languagetool.org is rate limiting requests (429). Try again in a minute."), []))
    assert "20 requests a minute" in tool.execute(text="Hello there.")["error"]
    monkeypatch.setattr(mod, "http_post", fake_post_factory(ToolError("api.languagetool.org answered 400: x"), []))
    assert "400" in tool.execute(text="Hello there.")["error"]
    monkeypatch.setattr(mod, "http_post", fake_post_factory(["unexpected"], []))
    assert "unexpected" in tool.execute(text="Hello there.")["error"]


# --------------------------------------------------------------------------- #
# Dictionary_Tool
# --------------------------------------------------------------------------- #
FREE_DICT = [
    {"word": "hello", "phonetic": "/həˈləʊ/",
     "phonetics": [{"audio": "https://api.dictionaryapi.dev/media/pronunciations/en/hello-au.mp3"},
                   {"text": "/həˈləʊ/", "audio": "https://api.dictionaryapi.dev/media/pronunciations/en/hello-uk.mp3"},
                   {"text": "/həˈloʊ/", "audio": ""}],
     "meanings": [
         {"partOfSpeech": "noun", "definitions": [{"definition": "\"Hello!\" or an equivalent greeting.",
                                                   "synonyms": [], "antonyms": []}],
          "synonyms": ["greeting"], "antonyms": []},
         {"partOfSpeech": "interjection", "definitions": [
             {"definition": "A greeting said when meeting someone.", "example": "Hello, everyone.",
              "synonyms": ["hi"], "antonyms": []},
             {"definition": "A greeting used when answering the telephone.", "example": "Hello? How may I help?"},
             {"definition": "A call for response.", "example": "Hello? Is anyone there?"},
         ], "synonyms": [], "antonyms": ["bye", "goodbye"]},
     ],
     "license": {"name": "CC BY-SA 3.0"}, "sourceUrls": ["https://en.wiktionary.org/wiki/hello"]},
    {"word": "hello", "phonetics": [],
     "meanings": [{"partOfSpeech": "noun", "definitions": [{"definition": "A second noun sense."}],
                   "synonyms": ["Greeting", "salutation"]}],
     "sourceUrls": ["https://en.wiktionary.org/wiki/hello"]},
]

WIKTIONARY_HUND = {
    "de": [{"partOfSpeech": "Noun", "language": "German", "definitions": [
        {"definition": '<a rel="mw:WikiLink" href="/wiki/dog" title="dog">dog</a>, '
                       '<a rel="mw:WikiLink" href="/wiki/hound">hound</a>',
         "parsedExamples": [{"example": "Der <b>Hund</b> bellt.", "translation": "The <b>dog</b> barks."}]},
        {"definition": '<span class="usage-label-sense"></span> <a href="/wiki/scoundrel">scoundrel</a>; dog '
                       '(mean person)', "examples": ["Du <b>Hund</b>!"]},
        {"definition": "<span></span>"},
    ]}],
    "bar": [{"partOfSpeech": "Noun", "language": "Bavarian", "definitions": [{"definition": "dog"}]}],
}
WIKTIONARY_HUND_LOWER = {
    "da": [{"partOfSpeech": "Noun", "language": "Danish", "definitions": [{"definition": "dog"}]}],
    "sv": [{"partOfSpeech": "Noun", "language": "Swedish", "definitions": [{"definition": "dog"}]}],
}


def fake_get_factory(routes, calls):
    """routes: list of (url_prefix_or_exact, value or exception); first match wins."""
    def fake_get(url, params=None, **kwargs):
        calls.append({"url": url, "params": dict(params or {})})
        for prefix, value in routes:
            if url == prefix or url.startswith(prefix):
                if isinstance(value, Exception):
                    raise value
                return value(url, params) if callable(value) else value
        raise ToolError("Not found (example.org answered 404).")
    return fake_get


NOT_FOUND = ToolError("Not found (api.dictionaryapi.dev answered 404).")


def test_dictionary_english(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.FREE_DICTIONARY + "hello", FREE_DICT)], calls))
    result = mod.Dictionary_Tool().execute(word="  Hello ")
    assert calls[0]["url"] == mod.FREE_DICTIONARY + "hello"
    assert result["word"] == "hello" and result["language"] == "en"
    assert result["phonetics"][0] == {"text": "/həˈləʊ/",
                                      "audio": "https://api.dictionaryapi.dev/media/pronunciations/en/hello-au.mp3"}
    assert {"text": "/həˈloʊ/"} in result["phonetics"]
    pos = [m["part_of_speech"] for m in result["meanings"]]
    assert pos == ["noun", "interjection"]  # grouped across entries
    noun = result["meanings"][0]
    assert len(noun["definitions"]) == 2
    assert noun["synonyms"] == ["greeting", "salutation"]  # deduplicated case-insensitively
    interjection = result["meanings"][1]
    assert interjection["definitions"][0]["example"] == "Hello, everyone."
    assert interjection["definitions"][0]["synonyms"] == ["hi"]
    assert interjection["antonyms"] == ["bye", "goodbye"]
    assert result["source_urls"] == ["https://en.wiktionary.org/wiki/hello"]
    assert result["license"] == "CC BY-SA 3.0"
    assert "Free Dictionary" in result["source"]


def test_dictionary_max_definitions(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.FREE_DICTIONARY, FREE_DICT)], []))
    result = mod.Dictionary_Tool().execute(word="hello", max_definitions="1")
    interjection = result["meanings"][1]
    assert len(interjection["definitions"]) == 1 and interjection["more_definitions"] == 2


def test_dictionary_other_language_via_wiktionary(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.WIKTIONARY + "Hund", WIKTIONARY_HUND)], calls))
    result = mod.Dictionary_Tool().execute(word="Hund", language="German")
    assert [c["url"] for c in calls] == [mod.WIKTIONARY + "Hund"]  # no Free Dictionary call for German
    assert result["language"] == "de" and result["language_name"] == "German"
    noun = result["meanings"][0]
    assert noun["part_of_speech"] == "noun"
    assert noun["definitions"][0]["definition"] == "dog, hound"  # HTML stripped
    assert noun["definitions"][0]["examples"] == ["Der Hund bellt. (The dog barks.)"]
    assert noun["definitions"][1]["definition"] == "scoundrel; dog (mean person)"
    assert noun["definitions"][1]["examples"] == ["Du Hund!"]
    assert len(noun["definitions"]) == 2  # the empty definition is dropped
    assert result["source_urls"] == ["https://en.wiktionary.org/wiki/Hund#German"]
    assert "Wiktionary" in result["source"]


def test_dictionary_wiktionary_tries_other_case(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get_factory([
        (mod.WIKTIONARY + "hund", WIKTIONARY_HUND_LOWER), (mod.WIKTIONARY + "Hund", WIKTIONARY_HUND)], calls))
    result = mod.Dictionary_Tool().execute(word="hund", language="de-DE")
    assert [c["url"] for c in calls] == [mod.WIKTIONARY + "hund", mod.WIKTIONARY + "Hund"]
    assert result["word"] == "Hund" and result["language"] == "de"


def test_dictionary_english_falls_back_to_wiktionary(monkeypatch):
    wiki = {"en": [{"partOfSpeech": "Noun", "language": "English",
                    "definitions": [{"definition": "A rare <i>word</i>."}]}]}
    monkeypatch.setattr(mod, "http_get", fake_get_factory([
        (mod.FREE_DICTIONARY, NOT_FOUND), (mod.WIKTIONARY + "zyzzyva", wiki)], []))
    result = mod.Dictionary_Tool().execute(word="zyzzyva")
    assert result["meanings"][0]["definitions"][0]["definition"] == "A rare word."
    assert result["language"] == "en"


def test_dictionary_not_found_with_suggestions(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get_factory([
        (mod.FREE_DICTIONARY, NOT_FOUND),
        (mod.WIKTIONARY, ToolError("Not found (en.wiktionary.org answered 404).")),
        (mod.DATAMUSE_WORDS, [{"word": "recieve", "score": 100}, {"word": "receive", "score": 90}]),
        (mod.DATAMUSE_SUG, [{"word": "recieved"}, {"word": "receive"}, {"word": "relieve"}]),
    ], calls))
    result = mod.Dictionary_Tool().execute(word="recieve")
    assert result["error"].startswith("No definition found for 'recieve' in English")
    assert result["found"] is False
    assert result["suggestions"] == ["receive", "recieved", "relieve"]
    datamuse = [c for c in calls if "datamuse" in c["url"]]
    assert datamuse[0]["params"]["sl"] == "recieve" and datamuse[1]["params"]["s"] == "recieve"


def test_dictionary_word_only_in_other_languages(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.WIKTIONARY + "hund", WIKTIONARY_HUND_LOWER)], []))
    result = mod.Dictionary_Tool().execute(word="hund", language="fr")
    assert "No definition found for 'hund' in French" in result["error"]
    assert result["entries_in_other_languages"] == ["Danish (da)", "Swedish (sv)"]
    assert "suggestions" not in result  # Datamuse suggestions are for English and Spanish only


def test_dictionary_unreachable(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get_factory([
        (mod.FREE_DICTIONARY, ToolError("api.dictionaryapi.dev had a server error (502). Try again later.")),
        (mod.WIKTIONARY, ToolError("en.wiktionary.org is rate limiting requests (429). Try again in a minute.")),
    ], []))
    result = mod.Dictionary_Tool().execute(word="hello")
    assert "could not be reached" in result["error"] and "429" in result["error"]


def test_dictionary_partly_unreachable_still_reports_not_found(monkeypatch):
    monkeypatch.setattr(mod, "http_get", fake_get_factory([
        (mod.FREE_DICTIONARY, NOT_FOUND),
        (mod.WIKTIONARY, ToolError("en.wiktionary.org is rate limiting requests (429). Try again in a minute.")),
        (mod.DATAMUSE_WORDS, []), (mod.DATAMUSE_SUG, []),
    ], []))
    result = mod.Dictionary_Tool().execute(word="qwzx")
    assert result["error"].startswith("No definition found")
    assert "429" in result["unreachable"][0]


@pytest.mark.parametrize("kwargs, needle", [
    ({"word": ""}, "Give a word"),
    ({"word": "x" * 61}, "at most 60"),
    ({"word": "hello", "language": "Klingon!!"}, "not a language"),
])
def test_dictionary_input_errors(monkeypatch, kwargs, needle):
    monkeypatch.setattr(mod, "http_get", lambda *a, **k: pytest.fail("no request expected"))
    assert needle in mod.Dictionary_Tool().execute(**kwargs)["error"]


def test_dictionary_language_codes():
    assert mod.dict_language("pt-BR") == "pt"
    assert mod.dict_language("Spanish") == "es"
    assert mod.dict_language(None) == "en"


# --------------------------------------------------------------------------- #
# Datamuse_Word_Tool
# --------------------------------------------------------------------------- #
DATAMUSE_ROWS = [
    {"word": "quick", "score": 3000, "numSyllables": 1, "tags": ["syn", "adj"]},
    {"word": "rapid", "score": 2500, "numSyllables": 2, "tags": ["syn", "adj", "results_type:primary_rel"]},
    {"word": "speed", "score": 2000, "numSyllables": 1, "tags": ["n", "v"]},
    {"word": "swiftly", "score": 1500, "numSyllables": 2, "tags": ["adv"]},
]


def test_datamuse_synonyms(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.DATAMUSE_WORDS, DATAMUSE_ROWS)], calls))
    result = mod.Datamuse_Word_Tool().execute(word="fast", relation="Synonyms")
    assert calls[0]["params"] == {"rel_syn": "fast", "max": 20, "md": "sp"}
    assert result["relation"] == "synonyms" and result["count"] == 4
    assert result["results"][0] == {"word": "quick", "score": 3000, "syllables": 1, "parts_of_speech": ["adjective"]}
    assert result["results"][2]["parts_of_speech"] == ["noun", "verb"]
    assert result["source"].startswith("Datamuse")


@pytest.mark.parametrize("relation, param", [
    ("antonyms", "rel_ant"), ("rhymes", "rel_rhy"), ("near rhymes", "rel_nry"), ("similar_meaning", "ml"),
    ("means like", "ml"), ("sounds-like", "sl"), ("spelled_like", "sp"), ("related", "rel_trg"),
    ("triggers", "rel_trg"), ("adjectives_for", "rel_jjb"), ("nouns_for", "rel_jja"), ("rel_rhy", "rel_rhy"),
    ("", "ml"),
])
def test_datamuse_relation_mapping(monkeypatch, relation, param):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.DATAMUSE_WORDS, [])], calls))
    result = mod.Datamuse_Word_Tool().execute(word="b*t" if param == "sp" else "ocean", relation=relation)
    assert param in calls[0]["params"]
    assert result["count"] == 0 and "note" in result


def test_datamuse_naming_query(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.DATAMUSE_WORDS, DATAMUSE_ROWS)], calls))
    mod.Datamuse_Word_Tool().execute(word="data store", relation="similar_meaning", topics="software, databases",
                                     spelled_pattern="c*", left_context="blue", right_context="engine",
                                     max_results="7", vocabulary="Wikipedia")
    assert calls[0]["params"] == {"ml": "data store", "max": 7, "md": "sp", "sp": "c*",
                                  "topics": "software,databases", "lc": "blue", "rc": "engine", "v": "enwiki"}


def test_datamuse_filters(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.DATAMUSE_WORDS, DATAMUSE_ROWS)], calls))
    tool = mod.Datamuse_Word_Tool()
    result = tool.execute(word="fast", relation="synonyms", part_of_speech="adjectives", max_results=1)
    assert calls[0]["params"]["max"] == 100  # filters ask for more and cut afterwards
    assert [r["word"] for r in result["results"]] == ["quick"]
    result = tool.execute(word="fast", relation="synonyms", syllables="2")
    assert [r["word"] for r in result["results"]] == ["rapid", "swiftly"]


def test_datamuse_autocomplete(monkeypatch):
    calls = []
    rows = [{"word": "python", "score": 900}, {"word": "pythonic", "score": 300}]
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.DATAMUSE_SUG, rows)], calls))
    result = mod.Datamuse_Word_Tool().execute(word="pyth", relation="autocomplete", max_results=5, vocabulary="es")
    assert calls[0]["url"] == mod.DATAMUSE_SUG
    assert calls[0]["params"] == {"s": "pyth", "max": 5, "v": "es"}
    assert result["results"] == [{"word": "python", "score": 900}, {"word": "pythonic", "score": 300}]


@pytest.mark.parametrize("kwargs, needle", [
    ({"word": ""}, "Give a word"),
    ({"word": "fast", "relation": "telepathy"}, "Unknown relation"),
    ({"word": "<script>"}, "letters"),
    ({"word": "fast", "vocabulary": "klingon"}, "vocabulary"),
    ({"word": "fast", "part_of_speech": "pronoun"}, "part_of_speech"),
    ({"word": "fast", "spelled_pattern": "a/b"}, "spelled_pattern"),
    ({"word": "fast", "left_context": "x" * 41}, "single word"),
    ({"word": "pyt", "relation": "autocomplete", "syllables": 2}, "autocomplete cannot filter"),
])
def test_datamuse_input_errors(monkeypatch, kwargs, needle):
    monkeypatch.setattr(mod, "http_get", lambda *a, **k: pytest.fail("no request expected"))
    assert needle in mod.Datamuse_Word_Tool().execute(**kwargs)["error"]


def test_datamuse_service_errors(monkeypatch):
    tool = mod.Datamuse_Word_Tool()
    monkeypatch.setattr(mod, "http_get", fake_get_factory(
        [(mod.DATAMUSE_WORDS, ToolError("api.datamuse.com did not answer in time."))], []))
    assert "did not answer" in tool.execute(word="fast")["error"]
    monkeypatch.setattr(mod, "http_get", fake_get_factory([(mod.DATAMUSE_WORDS, {"oops": 1})], []))
    assert "unexpected" in tool.execute(word="fast")["error"]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def test_helpers():
    assert mod.lt_language("en_us") == "en-US"
    assert mod.lt_language("ca-es-valencia") == "ca-ES-valencia"
    assert mod.lt_language("") == "auto"
    assert mod.lt_language("", allow_auto=False) == ""
    assert mod.cut_text("short") == ("short", False)
    assert mod.apply_corrections("ab cd", [(3, 5, "CD"), (0, 2, "AB"), (0, 0, "x")]) == ("AB CD", 2)
    assert mod.apply_corrections("abc", [(1, 1, ","), (1, 2, "B")]) == ("aBc", 1)
    assert mod._as_list("a, b;c") == ["a", "b", "c"]
    assert mod._as_int("abc", 5, 1, 10) == 5 and mod._as_int("99", 5, 1, 10) == 10
    assert mod.normalize_relation("Opposites") == "antonyms"
    assert mod.html_text("<b>a</b>  <i>b</i>") == "a b"
