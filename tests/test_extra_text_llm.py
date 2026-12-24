import inspect
import json
import os
import re

import pytest

from tooler.tools.extra import text_llm
from tooler.tools.extra._common import CATEGORIES
from tooler.tools.extra.text_llm import Entity_Extractor_Tool, Summarizer_Tool, Translator_Tool

TOOLS = [Translator_Tool, Summarizer_Tool, Entity_Extractor_Tool]


def between(text, start="<<<BEGIN\n", end="\nEND>>>"):
    return text.split(start, 1)[1].rsplit(end, 1)[0]


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls(model_string="fake-model")
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Text" and tool.tool_category in CATEGORIES
    assert cls.load_with_all is False and cls.require_llm_engine is True
    assert tool.model_string == "fake-model"
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    params = set(inspect.signature(tool.execute).parameters)
    assert set(tool.input_types) == params


# --------------------------------------------------------------------------- #
# Translator
# --------------------------------------------------------------------------- #
def test_protected_items_cover_placeholder_kinds_without_false_positives():
    found = text_llm.protected_items("Hi {name}, {{count}} %s %d %(user)s %1$s $1 :param <0>x</0> `code` "
                                     "${var} %{n} https://a.b/c. 50% off at 10:30, Note: ok")
    for item in ["{name}", "{{count}}", "%s", "%d", "%(user)s", "%1$s", "$1", ":param", "<0>", "</0>", "`code`",
                 "${var}", "%{n}", "https://a.b/c"]:
        assert found[item] == 1, item
    assert sum(found.values()) == 14


def test_translate_text_formal_with_glossary(fake_engine):
    def responder(text, fmt, _):
        assert fmt is text_llm.TranslationOut
        return fmt(detected_source_language="English",
                   translation="Hallo {name}, Ihr Arbeitsbereich hat {{count}} Dateien.", notes=[])

    engine = fake_engine(responder)
    result = Translator_Tool().execute(text="Hello {name}, your workspace has {{count}} files.",
                                       target_language="de", formality="Sie",
                                       glossary="workspace=Arbeitsbereich")
    assert result["translation"].startswith("Hallo {name}")
    assert result["source_language"] == "English" and result["source_language_detected"] is True
    assert result["target_language"] == "German (de)" and result["formality"] == "formal"
    assert result["placeholder_check"]["ok"] and result["placeholder_check"]["checked"] == 2
    assert len(engine.calls) == 1
    prompt = engine.calls[0]["text"]
    assert '"workspace" → "Arbeitsbereich"' in prompt and "Sie" in prompt


def test_translate_retries_once_with_missing_items(fake_engine):
    answers = iter(["Bonjour, vous avez des messages.", "Bonjour {name}, vous avez %d messages."])
    engine = fake_engine(lambda text, fmt, _: fmt(detected_source_language="English", translation=next(answers),
                                                  notes=[]))
    result = Translator_Tool().execute(text="Hello {name}, you have %d messages.", target_language="French")
    assert len(engine.calls) == 2
    assert "`{name}`" in engine.calls[1]["text"] and "`%d`" in engine.calls[1]["text"]
    assert result["translation"] == "Bonjour {name}, vous avez %d messages."
    assert result["placeholder_check"]["ok"] and result["placeholder_check"]["retried"]


def test_translate_reports_still_missing_after_retry(fake_engine):
    fake_engine(lambda text, fmt, _: fmt(detected_source_language="English", translation="Hola.", notes=[]))
    check = Translator_Tool().execute(text="Hello {name}", target_language="es")["placeholder_check"]
    assert check["ok"] is False and check["missing"] == ["{name}"] and check["retried"]


def test_translate_json_keeps_keys_and_skips_non_text(fake_engine):
    def responder(text, fmt, _):
        items = json.loads(text.split("STRINGS (JSON):\n", 1)[1])
        return fmt(detected_source_language="English",
                   items=[{"id": i["id"], "translation": "DE " + i["text"]} for i in items], notes=[])

    engine = fake_engine(responder)
    source = {"login": {"title": "Sign in", "count": "{{n}} items"}, "version": 3, "empty": "", "ph": "%s",
              "list": ["Yes", "No"]}
    result = Translator_Tool().execute(text=json.dumps(source), target_language="German")
    out = result["translation"]
    assert out == {"login": {"title": "DE Sign in", "count": "DE {{n}} items"}, "version": 3, "empty": "",
                   "ph": "%s", "list": ["DE Yes", "DE No"]}
    check = result["placeholder_check"]
    assert check["ok"] and check["keys_match"] and check["translated"] == 4
    assert '"key": "login.title"' in engine.calls[0]["text"] and '"%s"' not in engine.calls[0]["text"]


def test_translate_json_missing_id_is_retried_then_left_untranslated(fake_engine):
    engine = fake_engine(lambda text, fmt, _: fmt(detected_source_language="English",
                                                  items=[{"id": "s1", "translation": "Hallo"}], notes=[]))
    result = Translator_Tool().execute(text={"a": "Hello", "b": "Goodbye"}, target_language="de")
    assert len(engine.calls) == 2 and "s2: missing" in engine.calls[1]["text"]
    assert result["translation"] == {"a": "Hallo", "b": "Goodbye"}
    assert result["placeholder_check"]["untranslated_keys"] == ["b"] and not result["placeholder_check"]["ok"]


def test_translate_long_text_in_parallel_chunks_and_file(fake_engine, tmp_path):
    def responder(text, fmt, _):
        return fmt(detected_source_language="English", translation=between(text).replace("Paragraph", "Absatz"),
                   notes=[])

    engine = fake_engine(responder)
    code = "```python\n" + "x = 1\n" * 1100 + "```"  # bigger than a chunk: kept whole, not sent
    text = "\n\n".join([f"Paragraph {i} " + "word " * 200 for i in range(14)] + [code])
    tool = Translator_Tool()
    tool.set_custom_output_dir(str(tmp_path))
    result = tool.execute(text=text, target_language="de")
    assert result["chunks"] >= 3 and len(engine.calls) == result["chunks"] - 1  # the code-only part is not sent
    assert result["translation_truncated"] and os.path.isfile(result["file"])
    full = open(result["file"], encoding="utf-8").read()
    assert "Absatz 13" in full and full.endswith(code) and result["placeholder_check"]["ok"]


@pytest.mark.parametrize("kwargs, message", [
    ({"text": "Hi", "target_language": ""}, "target_language"),
    ({"text": "  ", "target_language": "de"}, "Give the text"),
    ({"text": "Hi", "target_language": "de", "formality": "weird"}, "formality"),
    ({"text": "Hi", "target_language": "de", "source_language": "German"}, "both"),
    ({"text": "x" * 30_001, "target_language": "de"}, "at most 30,000"),
    ({"text": "Hi", "target_language": "de", "glossary": "{bad json"}, "glossary"),
])
def test_translate_input_errors(kwargs, message):
    assert message in Translator_Tool().execute(**kwargs)["error"]


def test_translate_model_failures(fake_engine):
    fake_engine(lambda text, fmt, _: "I can't help with that.")
    assert "structured output" in Translator_Tool().execute(text="Hi", target_language="de")["error"]

    def boom(text, fmt, _):
        raise RuntimeError("quota exceeded")

    fake_engine(boom)
    assert "quota exceeded" in Translator_Tool().execute(text="Hi", target_language="de")["error"]


def test_parse_glossary_forms():
    assert text_llm.parse_glossary("Workspace=Arbeitsbereich; Dashboard: Übersicht") == {
        "Workspace": "Arbeitsbereich", "Dashboard": "Übersicht"}
    assert text_llm.parse_glossary([{"term": "cart", "translation": "panier"}, ["Tooler", "Tooler"]]) == {
        "cart": "panier", "Tooler": "Tooler"}


# --------------------------------------------------------------------------- #
# Summarizer
# --------------------------------------------------------------------------- #
def test_summarize_bullets_flags_numbers_not_in_source(fake_engine):
    engine = fake_engine(lambda text, fmt, _: fmt(title="Q3", bullets=["- Revenue rose 12% to $4.5 million",
                                                                       "Headcount reached 250"]))
    source = {"url": "https://x", "extracted_text": "In Q3 revenue rose 12% to $4.5 million. Headcount grew to 240."}
    result = Summarizer_Tool().execute(text=source, style="bullet points", length="brief", focus="finance")
    assert result["summary"] == "- Revenue rose 12% to $4.5 million\n- Headcount reached 250"
    assert result["style"] == "bullets" and result["chunks_used"] == 1 and result["target_words"] == 80
    assert result["number_check"] == {"ok": False, "checked": 4, "not_in_source": ["250"]}
    assert engine.calls[0]["response_format"] is text_llm.BulletsOut and "Focus on: finance" in engine.calls[0]["text"]


def test_summarize_meeting_minutes_details(fake_engine):
    def responder(text, fmt, _):
        return fmt(summary="Launch planning.", attendees=["Ana", "Ben"], decisions=["Launch on May 3"],
                   action_items=[{"task": "Draft the press release", "owner": "Ana", "due_date": "April 28"},
                                 {"task": "Book venue", "owner": "", "due_date": ""}],
                   open_questions=["Budget for ads?"])

    fake_engine(responder)
    transcript = "Ana: Let's launch on May 3. I'll draft the press release by April 28. Ben: Who books the venue?"
    result = Summarizer_Tool().execute(text=transcript, style="minutes")
    assert "- Draft the press release (owner: Ana, due: April 28)" in result["summary"]
    assert "- Book venue (owner: unassigned)" in result["summary"] and "**Open questions**" in result["summary"]
    assert result["details"]["action_items"][0]["owner"] == "Ana" and result["number_check"]["ok"]


def test_summarize_map_reduce_with_failed_part(fake_engine):
    def responder(text, fmt, _):
        if "PART 2 OF" in text:
            raise RuntimeError("timeout")
        if "NOTES (JSON)" in text:
            notes = json.loads(text.split("NOTES (JSON):\n", 1)[1])
            return fmt(tldr=f"Combined {len(notes)} parts.")
        return fmt(title="", bullets=["a point"])

    engine = fake_engine(responder)
    text = "\n\n".join(f"Paragraph {i}. " + "lorem ipsum " * 150 for i in range(20))
    result = Summarizer_Tool().execute(text=text, style="TL;DR", max_words="30")
    parts = result["chunks_used"]
    assert parts >= 3 and len(engine.calls) == parts + 1
    assert result["summary"] == f"Combined {parts - 1} parts." and result["target_words"] == 30
    assert any("Parts 2 of" in w for w in result["warnings"])


def test_summarize_changelog_and_truncation(fake_engine):
    fake_engine(lambda text, fmt, _: fmt(version="2.1.0", date="", entries=[
        {"type": "fixed", "description": "Crash on empty input"}, {"type": "added", "description": "Dark mode"}]))
    text = "v2.1.0: add dark mode; fix crash on empty input\n\n" + "filler text " * 13_000
    result = Summarizer_Tool().execute(text=text, style="release notes")
    assert result["summary"] == "## [2.1.0]\n\n### Added\n- Dark mode\n\n### Fixed\n- Crash on empty input"
    assert result["input_characters"] == 150_000 and "only the first 150,000" in result["warnings"][0]
    assert result["number_check"]["ok"]


@pytest.mark.parametrize("kwargs, message", [
    ({"text": ""}, "Give the text"),
    ({"text": "abc", "style": "haiku"}, "Unknown style"),
    ({"text": "abc", "length": "enormous"}, "length"),
])
def test_summarize_input_errors(kwargs, message):
    assert message in Summarizer_Tool().execute(**kwargs)["error"]


# --------------------------------------------------------------------------- #
# Entity extractor
# --------------------------------------------------------------------------- #
INVOICE = ("Invoice INV-104 from Acme GmbH, Berlin. Contact: billing@acme.de, +49 30 1234567, https://acme.de/pay.\n"
           "Due 2025-04-30.\n1x Widget  EUR 120.00\n2x Gadget  EUR 80.00\nTotal: EUR 280.00")


def test_pattern_matches_avoid_dates_ips_and_amounts():
    found = text_llm.pattern_matches(INVOICE + " Server 192.168.1.10, born 12.05.1990, paid 1,234,567.")
    assert found == {"emails": ["billing@acme.de"], "urls": ["https://acme.de/pay"],
                     "phone_numbers": ["+49 30 1234567"], "iso_dates": ["2025-04-30"]}


def test_pattern_matches_drop_unbalanced_parentheses():
    found = text_llm.pattern_matches("Maria (maria@acme.io, +1 415 555 0134) or (030) 1234567.")
    assert found["phone_numbers"] == ["+1 415 555 0134", "(030) 1234567"]


def test_default_entities_merge_regex_and_flag_invented(fake_engine):
    def responder(text, fmt, _):
        assert fmt is text_llm.NamedEntities and "billing@acme.de" in text
        return fmt(people=["John Doe"], organizations=["Acme GmbH"], locations=["Berlin"], dates=["2025-04-30"],
                   money=["EUR 280.00"], products=["Widget", "Gadget"], emails=[], urls=[], phone_numbers=[])

    fake_engine(responder)
    result = Entity_Extractor_Tool().execute(text=INVOICE)
    data = result["data"]
    assert result["mode"] == "entities" and data["emails"] == ["billing@acme.de"]
    assert data["phone_numbers"] == ["+49 30 1234567"] and data["dates"] == ["2025-04-30"]
    assert any("John Doe" in w for w in result["warnings"])
    assert not any("Acme GmbH" in w for w in result["warnings"])


def test_custom_fields_record_with_original_names(fake_engine):
    def responder(text, fmt, _):
        fields = fmt.model_fields
        assert set(fields) == {"invoice_number", "total", "json_value", "items"}
        return fmt(invoice_number="INV-104", total="EUR 280,00", json_value=None, items=["Widget", "Gadget"])

    fake_engine(responder)
    result = Entity_Extractor_Tool().execute(text=INVOICE, fields=json.dumps(
        {"Invoice Number": "the invoice id", "total": "amount due", "json": "anything", "items[]": "product names"}))
    assert result["mode"] == "record"
    assert result["data"] == {"Invoice Number": "INV-104", "total": "EUR 280,00", "json": None,
                              "items": ["Widget", "Gadget"]}
    assert "Not found in the text: json." in result["warnings"]


def test_many_records(fake_engine):
    def responder(text, fmt, _):
        record = fmt.model_fields["records"].annotation.__args__[0]
        return fmt(records=[record(description="Widget", quantity="1", price="EUR 120.00"),
                            record(description="Gadget", quantity="2", price="EUR 99.00")])

    fake_engine(responder)
    result = Entity_Extractor_Tool().execute(text=INVOICE, fields="description, quantity, price", many="true")
    assert result["mode"] == "records" and result["count"] == 2
    assert result["data"][1] == {"description": "Gadget", "quantity": "2", "price": "EUR 99.00"}
    assert [w for w in result["warnings"] if re.match(r"record 2 price", w)]


@pytest.mark.parametrize("kwargs, message", [
    ({"text": ""}, "Give the text"),
    ({"text": "x", "many": True}, "many=True needs fields"),
    ({"text": "x", "fields": "{not json"}, "does not parse"),
    ({"text": "x", "fields": [f"f{i}" for i in range(41)]}, "at most 40"),
])
def test_extract_input_errors(kwargs, message):
    assert message in Entity_Extractor_Tool().execute(**kwargs)["error"]


def test_extract_refusal(fake_engine):
    fake_engine(lambda text, fmt, _: "")
    assert "structured output" in Entity_Extractor_Tool().execute(text=INVOICE)["error"]
