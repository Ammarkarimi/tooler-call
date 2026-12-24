"""Tools for words and writing: grammar and spelling checks, dictionary definitions and word finding.

* Grammar_Checker_Tool uses LanguageTool's public API (api.languagetool.org, no key). Its free limits are about
  20 requests a minute and 20 KB of text per request per IP address, so texts longer than 18,000 characters are
  checked up to a sentence break before that point and the result says where checking stopped. With a LanguageTool
  Premium account, ``LANGUAGETOOL_USERNAME`` and ``LANGUAGETOOL_API_KEY`` send requests to api.languagetoolplus.com,
  which has higher limits; without them the free API is used.
* Dictionary_Tool uses the Free Dictionary API (api.dictionaryapi.dev, English only, data from Wiktionary) and, for
  other languages or English words it lacks, Wiktionary's REST API (definitions are English glosses). Wikimedia
  answers 429 to busy clients. Spelling suggestions for words without an entry come from Datamuse.
* Datamuse_Word_Tool uses the Datamuse API (api.datamuse.com, no key, 100,000 requests a day). Its scores only rank
  results; they have no absolute meaning.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from bs4 import BeautifulSoup

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, http_get, http_post

LT_PUBLIC = "https://api.languagetool.org/v2/check"
LT_PREMIUM = "https://api.languagetoolplus.com/v2/check"
LT_MAX_CHARS = 18_000
FREE_DICTIONARY = "https://api.dictionaryapi.dev/api/v2/entries/en/"
WIKTIONARY = "https://en.wiktionary.org/api/rest_v1/page/definition/"
DATAMUSE_WORDS = "https://api.datamuse.com/words"
DATAMUSE_SUG = "https://api.datamuse.com/sug"
RESULT_CHARS = 8000

# Language names the model may write instead of codes. LanguageTool wants a variant for spelling (en-US, de-DE).
LT_LANGUAGE_NAMES = {
    "english": "en-US", "american": "en-US", "american english": "en-US", "us english": "en-US",
    "british": "en-GB", "british english": "en-GB", "uk english": "en-GB", "australian english": "en-AU",
    "canadian english": "en-CA", "german": "de-DE", "deutsch": "de-DE", "swiss german": "de-CH",
    "austrian german": "de-AT", "french": "fr", "francais": "fr", "français": "fr", "spanish": "es",
    "espanol": "es", "español": "es", "portuguese": "pt-PT", "brazilian portuguese": "pt-BR", "italian": "it",
    "dutch": "nl", "polish": "pl-PL", "russian": "ru-RU", "ukrainian": "uk-UA", "catalan": "ca-ES",
    "swedish": "sv", "danish": "da-DK", "greek": "el-GR", "japanese": "ja-JP", "chinese": "zh-CN",
    "persian": "fa", "arabic": "ar", "irish": "ga-IE", "galician": "gl-ES", "romanian": "ro-RO",
    "slovak": "sk-SK", "slovenian": "sl-SI", "tamil": "ta-IN", "esperanto": "eo", "breton": "br-FR",
    "belarusian": "be-BY", "tagalog": "tl-PH", "khmer": "km-KH",
}
LT_CATEGORIES = {
    "AMERICAN_ENGLISH_STYLE", "BRITISH_ENGLISH", "CASING", "COLLOCATIONS", "COMPOUNDING", "CONFUSED_WORDS",
    "CREATIVE_WRITING", "FALSE_FRIENDS", "GENDER_NEUTRALITY", "GRAMMAR", "MISC", "NONSTANDARD_PHRASES",
    "PLAIN_ENGLISH", "PUNCTUATION", "REDUNDANCY", "REGIONALISMS", "REPETITIONS", "REPETITIONS_STYLE", "SEMANTICS",
    "STYLE", "TEXT_ANALYSIS", "TYPOGRAPHY", "TYPOS", "WIKIPEDIA",
}
LT_CATEGORY_ALIASES = {"SPELLING": "TYPOS", "TYPO": "TYPOS", "MISSPELLING": "TYPOS", "CAPITALIZATION": "CASING",
                       "CAPITALISATION": "CASING", "PUNCTUATIONS": "PUNCTUATION", "STYLES": "STYLE"}
_LANG_CODE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{1,8}){0,4}$")
_RULE_ID = re.compile(r"^[A-Za-z0-9_:\[\].-]{2,80}$")

# Dictionary_Tool: language names to the codes Wiktionary groups its entries by.
DICT_LANGUAGE_NAMES = {
    "english": "en", "german": "de", "deutsch": "de", "french": "fr", "francais": "fr", "français": "fr",
    "spanish": "es", "espanol": "es", "español": "es", "italian": "it", "portuguese": "pt", "dutch": "nl",
    "swedish": "sv", "danish": "da", "norwegian": "nb", "finnish": "fi", "polish": "pl", "czech": "cs",
    "russian": "ru", "ukrainian": "uk", "greek": "el", "turkish": "tr", "arabic": "ar", "hebrew": "he",
    "hindi": "hi", "japanese": "ja", "chinese": "zh", "mandarin": "zh", "korean": "ko", "latin": "la",
    "irish": "ga", "welsh": "cy", "hungarian": "hu", "romanian": "ro", "catalan": "ca", "esperanto": "eo",
    "indonesian": "id", "vietnamese": "vi", "thai": "th", "persian": "fa", "icelandic": "is",
}


# --------------------------------------------------------------------------- #
# Small coercion helpers
# --------------------------------------------------------------------------- #
def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = [str(item) for item in value]
    else:
        items = re.split(r"[,;\n]", str(value))
    return [item.strip() for item in items if item and item.strip()]


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _is_not_found(exc: ToolError) -> bool:
    return "404" in str(exc)


# --------------------------------------------------------------------------- #
# Grammar_Checker_Tool helpers
# --------------------------------------------------------------------------- #
def lt_language(value: Any, allow_auto: bool = True) -> str:
    """A LanguageTool language code from a code ('en-us', 'de_DE') or a name ('British English')."""
    raw = _one_line(str(value or "")).lower()
    if not raw:
        return "auto" if allow_auto else ""
    if raw in ("auto", "detect", "automatic", "auto-detect", "autodetect"):
        if not allow_auto:
            raise ToolError("mother_tongue must be a language code such as 'de-DE', not 'auto'.")
        return "auto"
    if raw in LT_LANGUAGE_NAMES:
        return LT_LANGUAGE_NAMES[raw]
    code = raw.replace("_", "-")
    if not _LANG_CODE.match(code):
        raise ToolError(f"'{value}' is not a language code. Use 'auto' or a code such as en-US, en-GB, de-DE, fr, "
                        "es, pt-BR, nl, it, pl-PL.")
    parts = code.split("-")
    if len(parts) > 1 and len(parts[1]) == 2:  # region: en-us -> en-US
        parts[1] = parts[1].upper()
    return "-".join(parts)


def utf16_index_map(text: str) -> Callable[[int], int]:
    """LanguageTool counts offsets in UTF-16 code units (Java); map them to Python string indices."""
    if all(ord(ch) < 0x10000 for ch in text):
        return lambda offset: max(0, min(offset, len(text)))
    positions: List[int] = []
    for index, ch in enumerate(text):
        positions.extend([index] * (2 if ord(ch) >= 0x10000 else 1))
    positions.append(len(text))
    return lambda offset: positions[max(0, min(offset, len(positions) - 1))]


def cut_text(text: str, limit: int = LT_MAX_CHARS) -> Tuple[str, bool]:
    """``text`` up to ``limit`` characters, cut after a sentence or line break where possible."""
    if len(text) <= limit:
        return text, False
    head = text[:limit]
    floor = int(limit * 0.8)
    cut = max(head.rfind("\n"), head.rfind(". "), head.rfind("! "), head.rfind("? "))
    if cut >= floor:
        return head[: cut + 1], True
    space = head.rfind(" ")
    return (head[: space + 1] if space >= floor else head), True


def apply_corrections(text: str, edits: List[Tuple[int, int, str]]) -> Tuple[str, int]:
    """Apply (start, end, replacement) edits that do not overlap, right to left. Returns the text and the count."""
    chosen: List[Tuple[int, int, str]] = []
    last_end = -1
    for start, end, replacement in sorted(edits, key=lambda e: (e[0], -(e[1] - e[0]))):
        if start < last_end or (chosen and start == chosen[-1][0]):
            continue
        chosen.append((start, end, replacement))
        last_end = end
    for start, end, replacement in reversed(chosen):
        text = text[:start] + replacement + text[end:]
    return text, len(chosen)


def _split_ignore(values: List[str]) -> Tuple[List[str], List[str]]:
    rules: List[str] = []
    categories: List[str] = []
    for item in values[:30]:
        upper = item.strip().upper().replace(" ", "_").replace("-", "_")
        upper = LT_CATEGORY_ALIASES.get(upper, upper)
        if upper in LT_CATEGORIES:
            categories.append(upper)
        elif _RULE_ID.match(item.strip()):
            rules.append(item.strip())
        else:
            raise ToolError(f"'{item}' is not a LanguageTool rule id or category (e.g. 'TYPOS', 'STYLE', "
                            "'WHITESPACE_RULE').")
    return rules, categories


# --------------------------------------------------------------------------- #
# Dictionary_Tool helpers
# --------------------------------------------------------------------------- #
def dict_language(value: Any) -> str:
    raw = _one_line(str(value or "")).lower()
    if not raw:
        return "en"
    if raw in DICT_LANGUAGE_NAMES:
        return DICT_LANGUAGE_NAMES[raw]
    code = raw.replace("_", "-").split("-", 1)[0]
    if not re.match(r"^[a-z]{2,3}$", code):
        raise ToolError(f"'{value}' is not a language. Use a code such as 'en', 'de', 'fr', 'es' or a name such as "
                        "'German'.")
    return code


def html_text(markup: Any) -> str:
    """Wiktionary's HTML snippets as one line of plain text."""
    if not markup:
        return ""
    return _one_line(BeautifulSoup(str(markup), "html.parser").get_text())


def _uniq(values: List[Any], limit: int) -> List[Any]:
    seen = set()
    out: List[Any] = []
    for value in values:
        key = value.lower() if isinstance(value, str) else json.dumps(value, sort_keys=True)
        if value and key not in seen:
            seen.add(key)
            out.append(value)
        if len(out) >= limit:
            break
    return out


def parse_free_dictionary(entries: List[Dict[str, Any]], max_definitions: int) -> Dict[str, Any]:
    phonetics: List[Dict[str, str]] = []
    groups: Dict[str, Dict[str, Any]] = {}
    sources: List[str] = []
    license_name = ""
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("phonetic"):
            phonetics.append({"text": entry["phonetic"]})
        for ph in entry.get("phonetics") or []:
            item = {k: v for k, v in (("text", ph.get("text")), ("audio", ph.get("audio"))) if v}
            if item:
                phonetics.append(item)
        for meaning in entry.get("meanings") or []:
            pos = (meaning.get("partOfSpeech") or "other").strip()
            group = groups.setdefault(pos, {"definitions": [], "synonyms": [], "antonyms": []})
            for definition in meaning.get("definitions") or []:
                text = _one_line(definition.get("definition") or "")
                if not text:
                    continue
                item: Dict[str, Any] = {"definition": clip(text, 400)}
                if definition.get("example"):
                    item["example"] = clip(_one_line(definition["example"]), 250)
                if definition.get("synonyms"):
                    item["synonyms"] = definition["synonyms"][:5]
                if definition.get("antonyms"):
                    item["antonyms"] = definition["antonyms"][:5]
                group["definitions"].append(item)
                group["synonyms"].extend(definition.get("synonyms") or [])
                group["antonyms"].extend(definition.get("antonyms") or [])
            group["synonyms"].extend(meaning.get("synonyms") or [])
            group["antonyms"].extend(meaning.get("antonyms") or [])
        sources.extend(entry.get("sourceUrls") or [])
        license_name = license_name or ((entry.get("license") or {}).get("name") or "")
    meanings = []
    for pos, group in groups.items():
        if not group["definitions"]:
            continue
        meaning: Dict[str, Any] = {"part_of_speech": pos, "definitions": group["definitions"][:max_definitions]}
        if len(group["definitions"]) > max_definitions:
            meaning["more_definitions"] = len(group["definitions"]) - max_definitions
        synonyms = _uniq(group["synonyms"], 12)
        antonyms = _uniq(group["antonyms"], 12)
        if synonyms:
            meaning["synonyms"] = synonyms
        if antonyms:
            meaning["antonyms"] = antonyms
        meanings.append(meaning)
    word = next((e.get("word") for e in entries if isinstance(e, dict) and e.get("word")), "")
    result: Dict[str, Any] = {"word": word, "language": "en", "phonetics": _merge_phonetics(phonetics),
                              "meanings": meanings, "source_urls": _uniq(sources, 5),
                              "source": "Free Dictionary API (dictionaryapi.dev), data from Wiktionary"}
    if license_name:
        result["license"] = license_name
    return result


def _merge_phonetics(items: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """One entry per IPA text, with an audio URL attached where any entry has one."""
    merged: List[Dict[str, str]] = []
    for item in items:
        text, audio = item.get("text"), item.get("audio")
        same = next((m for m in merged if text and m.get("text") == text), None)
        if same is not None:
            if audio and not same.get("audio"):
                same["audio"] = audio
            continue
        if not text and any(m.get("audio") == audio for m in merged):
            continue
        if not text:  # audio without IPA: attach to an entry that has none yet
            bare = next((m for m in merged if not m.get("audio")), None)
            if bare is not None:
                bare["audio"] = audio
                continue
        merged.append(dict(item))
    return merged[:4]


def parse_wiktionary(data: Dict[str, Any], lang: str, word: str, max_definitions: int) -> Optional[Dict[str, Any]]:
    entries = data.get(lang) if isinstance(data, dict) else None
    if not entries:
        return None
    groups: Dict[str, List[Dict[str, Any]]] = {}
    language_name = ""
    for entry in entries:
        language_name = language_name or entry.get("language", "")
        pos = (entry.get("partOfSpeech") or "other").strip().lower()
        for definition in entry.get("definitions") or []:
            text = html_text(definition.get("definition"))
            if not text:
                continue
            item: Dict[str, Any] = {"definition": clip(text, 400)}
            examples: List[str] = []
            for parsed in definition.get("parsedExamples") or []:
                example = html_text(parsed.get("example"))
                translation = html_text(parsed.get("translation"))
                if example:
                    examples.append(f"{example} ({translation})" if translation else example)
            if not examples:
                examples = [html_text(e) for e in definition.get("examples") or [] if html_text(e)]
            if examples:
                item["examples"] = [clip(e, 250) for e in examples[:2]]
            groups.setdefault(pos, []).append(item)
    meanings = []
    for pos, definitions in groups.items():
        meaning: Dict[str, Any] = {"part_of_speech": pos, "definitions": definitions[:max_definitions]}
        if len(definitions) > max_definitions:
            meaning["more_definitions"] = len(definitions) - max_definitions
        meanings.append(meaning)
    if not meanings:
        return None
    anchor = quote(language_name.replace(" ", "_")) if language_name else ""
    page = f"https://en.wiktionary.org/wiki/{quote(word.replace(' ', '_'))}" + (f"#{anchor}" if anchor else "")
    return {"word": word, "language": lang, "language_name": language_name, "meanings": meanings,
            "source_urls": [page], "source": "Wiktionary (en.wiktionary.org REST API); definitions are English glosses",
            "license": "CC BY-SA 4.0"}


def wiktionary_languages(data: Any) -> List[str]:
    names: List[str] = []
    if isinstance(data, dict):
        for code, entries in data.items():
            for entry in entries or []:
                if isinstance(entry, dict) and entry.get("language"):
                    label = entry["language"] if code == "other" else f"{entry['language']} ({code})"
                    names.append(label)
    return _uniq(names, 15)


# --------------------------------------------------------------------------- #
# Datamuse_Word_Tool helpers
# --------------------------------------------------------------------------- #
RELATIONS: Dict[str, Tuple[str, str]] = {
    "synonyms": ("rel_syn", "Synonyms (WordNet): words with the same meaning."),
    "antonyms": ("rel_ant", "Antonyms (WordNet): words with the opposite meaning."),
    "rhymes": ("rel_rhy", "Perfect rhymes."),
    "near_rhymes": ("rel_nry", "Approximate rhymes."),
    "similar_meaning": ("ml", "Words with a similar meaning; broader than synonyms, and the input may be a phrase."),
    "sounds_like": ("sl", "Words that sound like the input (homophones, close pronunciations)."),
    "spelled_like": ("sp", "Words matching a spelling pattern: * is any letters, ? is one letter."),
    "related": ("rel_trg", "Words that are statistically associated with the input (triggers)."),
    "adjectives_for": ("rel_jjb", "Adjectives that are often used to describe the noun."),
    "nouns_for": ("rel_jja", "Nouns that the adjective often describes."),
    "autocomplete": ("sug", "Completions of a prefix, with misspellings corrected."),
}
RELATION_ALIASES = {
    "synonym": "synonyms", "syn": "synonyms", "same_meaning": "synonyms",
    "antonym": "antonyms", "ant": "antonyms", "opposite": "antonyms", "opposites": "antonyms",
    "rhyme": "rhymes", "rhymes_with": "rhymes", "rhy": "rhymes",
    "near_rhyme": "near_rhymes", "approximate_rhymes": "near_rhymes", "slant_rhymes": "near_rhymes", "nry": "near_rhymes",
    "means_like": "similar_meaning", "meaning": "similar_meaning", "similar": "similar_meaning", "ml": "similar_meaning",
    "similar_to": "similar_meaning", "means": "similar_meaning", "reverse_dictionary": "similar_meaning",
    "sound": "sounds_like", "sounds": "sounds_like", "homophones": "sounds_like", "sl": "sounds_like",
    "spelling": "spelled_like", "spelt_like": "spelled_like", "pattern": "spelled_like", "wildcard": "spelled_like",
    "sp": "spelled_like", "triggers": "related", "trg": "related", "associated": "related",
    "associations": "related", "related_words": "related", "adjectives": "adjectives_for",
    "describe": "adjectives_for", "jjb": "adjectives_for", "nouns": "nouns_for", "described_by": "nouns_for",
    "jja": "nouns_for", "suggest": "autocomplete", "suggestions": "autocomplete", "complete": "autocomplete",
    "completion": "autocomplete", "prefix": "autocomplete", "sug": "autocomplete",
}
POS_TAGS = {"n": "noun", "v": "verb", "adj": "adjective", "adv": "adverb", "prop": "proper noun"}
POS_ALIASES = {"noun": "noun", "nouns": "noun", "n": "noun", "verb": "verb", "verbs": "verb", "v": "verb",
               "adjective": "adjective", "adjectives": "adjective", "adj": "adjective", "adverb": "adverb",
               "adverbs": "adverb", "adv": "adverb"}
VOCABULARIES = {"en": None, "english": None, "": None, "es": "es", "spanish": "es", "español": "es",
                "enwiki": "enwiki", "wikipedia": "enwiki", "wiki": "enwiki"}
_WORD_INPUT = re.compile(r"^[\w*?'.,\s-]{1,100}$")


def normalize_relation(value: Any) -> Optional[str]:
    key = re.sub(r"[\s-]+", "_", _one_line(str(value or "")).lower()) or "similar_meaning"
    key = key[4:] if key.startswith("rel_") else key
    if key in RELATIONS:
        return key
    if key in RELATION_ALIASES:
        return RELATION_ALIASES[key]
    if key.endswith("s") and key[:-1] in RELATION_ALIASES:
        return RELATION_ALIASES[key[:-1]]
    return None


def datamuse_item(raw: Dict[str, Any]) -> Dict[str, Any]:
    item: Dict[str, Any] = {"word": raw.get("word", "")}
    if raw.get("score") is not None:
        item["score"] = raw["score"]
    if raw.get("numSyllables") is not None:
        item["syllables"] = raw["numSyllables"]
    pos = [POS_TAGS[tag] for tag in raw.get("tags") or [] if tag in POS_TAGS]
    if pos:
        item["parts_of_speech"] = pos
    return item


def spelling_suggestions(word: str, vocabulary: Optional[str] = None, limit: int = 8) -> List[str]:
    """Words close to a misspelled ``word``, from Datamuse (sounds-like first, then prefix completions)."""
    found: List[str] = []
    extra = {"v": vocabulary} if vocabulary else {}
    for url, params in ((DATAMUSE_WORDS, {"sl": word, "max": 10, **extra}), (DATAMUSE_SUG, {"s": word, "max": 10, **extra})):
        if time_left(30) < 6:
            break
        try:
            rows = http_get(url, params=params, timeout=6, cache_ttl=3600)
        except ToolError:
            continue
        found.extend(r.get("word", "") for r in rows or [] if isinstance(r, dict))
    return [w for w in _uniq(found, limit + 1) if w.lower() != word.lower()][:limit]


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
class Grammar_Checker_Tool(BaseTool):
    tool_category = "Text"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Grammar_Checker_Tool",
            tool_description="Checks a text for grammar, spelling, punctuation and style problems with LanguageTool "
                             "(30+ languages, language auto-detected by default) and returns each problem with "
                             "suggested replacements, plus a corrected text. Use it to proofread prose; for word "
                             "meanings use Dictionary_Tool, for alternative words Datamuse_Word_Tool.",
            tool_version="1.0.0",
            input_types={
                "text": "str - The text to check (up to 18,000 characters are checked per call; longer text is "
                        "checked up to a sentence break and the result says where it stopped).",
                "language": "str - 'auto' (default) or a code such as 'en-US', 'en-GB', 'de-DE', 'fr', 'es', "
                            "'pt-BR', 'nl'. A variant like en-US is needed for spelling checks.",
                "mother_tongue": "str - Optional native language code of the writer (e.g. 'de-DE') to catch false "
                                 "friends.",
                "level": "str - 'default' or 'picky' (more style and typography rules).",
                "ignore": "list[str] - Optional rule ids or categories to skip, e.g. ['TYPOS'] or "
                          "'WHITESPACE_RULE,STYLE'.",
                "max_matches": "int - Maximum problems listed (default 15, at most 40); corrected_text uses all.",
            },
            output_type="dict - {'language': {'code', 'name', 'detected'}, 'match_count', 'counts_by_category', "
                        "'matches': [{'message', 'short_message', 'error_text', 'context', 'offset', 'length', "
                        "'replacements', 'rule_id', 'category', 'issue_type'}], 'corrected_text', "
                        "'applied_corrections', 'source'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(text="This are a example sentense with mistake.")',
                 "description": "Proofread an English sentence with language auto-detection."},
                {"command": 'execution = tool.execute(text="Ich habe gestern ein neues Auto gekauft, das sehr '
                            'schnell fahrt.", language="de-DE")',
                 "description": "Check German text."},
                {"command": 'execution = tool.execute(text=draft, language="en-GB", level="picky", '
                            'ignore=["TYPOS"])',
                 "description": "Strict British English style check that skips spelling."},
            ],
            user_metadata={
                "limitation": "The free API allows about 20 requests a minute and 20 KB per request, so only the "
                              "first ~18,000 characters are checked per call. Rule-based: it misses some errors and "
                              "flags names, code or jargon as typos. Offsets count characters of the checked text. "
                              "corrected_text applies the first suggestion of every non-overlapping problem "
                              "blindly; review it before using it.",
                "best_practice": "Give the language explicitly for short texts (auto-detection needs a sentence or "
                                 "two). Strip code and markup first. Use ignore=['TYPOS'] for text full of names. "
                                 "For a long document, check it section by section.",
            },
        )

    def execute(self, text: str = "", language: str = "auto", mother_tongue: str = "", level: str = "default",
                ignore: Any = None, max_matches: int = 15) -> Dict[str, Any]:
        original = "" if text is None else str(text)
        if not original.strip():
            return error_result("Give the text to check, e.g. text='This are a test.'.")
        max_matches = _as_int(max_matches, 15, 1, 40)
        try:
            lang = lt_language(language)
            native = lt_language(mother_tongue, allow_auto=False)
            rules, categories = _split_ignore(_as_list(ignore))
        except ToolError as exc:
            return error_result(str(exc))
        level_value = "picky" if str(level or "").strip().lower() in ("picky", "strict", "pedantic", "high") \
            else "default"
        checked, truncated = cut_text(original)
        form: Dict[str, str] = {"text": checked, "language": lang, "level": level_value}
        if native:
            form["motherTongue"] = native
        if rules:
            form["disabledRules"] = ",".join(rules)
        if categories:
            form["disabledCategories"] = ",".join(categories)
        url = LT_PUBLIC
        username, api_key = os.getenv("LANGUAGETOOL_USERNAME", ""), os.getenv("LANGUAGETOOL_API_KEY", "")
        if username and api_key:
            url = LT_PREMIUM
            form.update({"username": username, "apiKey": api_key})
        try:
            data = http_post(url, data=form, timeout=20)
        except ToolError as exc:
            hint = " LanguageTool's free API allows about 20 requests a minute; wait and retry." \
                if "429" in str(exc) else ""
            return error_result(str(exc) + hint)
        if not isinstance(data, dict):
            return error_result("LanguageTool returned an unexpected answer.")
        return self._format(checked, data, truncated, len(original), max_matches)

    @staticmethod
    def _format(checked: str, data: Dict[str, Any], truncated: bool, total: int, max_matches: int) -> Dict[str, Any]:
        to_index = utf16_index_map(checked)
        matches: List[Dict[str, Any]] = []
        edits: List[Tuple[int, int, str]] = []
        counts: Counter = Counter()
        for raw in data.get("matches") or []:
            if not isinstance(raw, dict):
                continue
            try:
                start = to_index(int(raw.get("offset", 0)))
                end = to_index(int(raw.get("offset", 0)) + int(raw.get("length", 0)))
            except (TypeError, ValueError):
                continue
            rule = raw.get("rule") or {}
            category = str((rule.get("category") or {}).get("id") or "MISC").lower()
            counts[category] += 1
            replacements = [str(r.get("value")) for r in raw.get("replacements") or []
                            if isinstance(r, dict) and r.get("value") is not None][:3]
            if replacements:
                edits.append((start, end, replacements[0]))
            left = max(0, start - 30)
            right = min(len(checked), end + 30)
            context = ("…" if left else "") + checked[left:right] + ("…" if right < len(checked) else "")
            item: Dict[str, Any] = {
                "message": clip(_one_line(raw.get("message") or ""), 250),
                "error_text": clip(checked[start:end], 80),
                "context": _one_line(context),
                "offset": start,
                "length": end - start,
                "replacements": [clip(r, 60) for r in replacements],
                "rule_id": rule.get("id", ""),
                "category": category,
                "issue_type": rule.get("issueType", ""),
            }
            if raw.get("shortMessage"):
                item["short_message"] = clip(_one_line(raw["shortMessage"]), 80)
            matches.append(item)
        corrected, applied = apply_corrections(checked, edits)
        lang = data.get("language") or {}
        detected = lang.get("detectedLanguage") or {}
        result: Dict[str, Any] = {
            "language": {"code": lang.get("code", ""), "name": lang.get("name", ""),
                         "detected": {"code": detected.get("code", ""), "name": detected.get("name", ""),
                                      "confidence": detected.get("confidence")}},
            "match_count": len(matches),
            "counts_by_category": dict(counts.most_common()),
            "matches": matches[:max_matches],
            "corrected_text": clip(corrected, 3500),
            "applied_corrections": applied,
            "checked_characters": len(checked),
            "source": "LanguageTool (languagetool.org)",
        }
        notes: List[str] = []
        if not matches:
            notes.append("No problems found.")
        if len(matches) > max_matches:
            notes.append(f"Showing {max_matches} of {len(matches)} problems; corrected_text applies all of them.")
        if len(corrected) > 3500:
            notes.append("corrected_text is cut; check shorter parts to get the whole corrected text.")
        if truncated:
            result["truncated"] = True
            notes.append(f"Only the first {len(checked)} of {total} characters were checked (LanguageTool's free "
                         f"API takes about 20 KB per request). Check the rest in another call, starting at "
                         f"character {len(checked)}.")
        if (data.get("warnings") or {}).get("incompleteResults"):
            notes.append("LanguageTool reported incomplete results (it timed out on part of the text).")
        # Keep the result compact: drop listed problems (never the counts or the corrected text) if too large.
        while len(result["matches"]) > 3 and len(json.dumps(result, ensure_ascii=False)) > RESULT_CHARS:
            result["matches"].pop()
        if len(result["matches"]) < min(max_matches, len(matches)):
            notes.append(f"Listed {len(result['matches'])} problems to keep the result small; use a shorter text "
                         "for the rest.")
        if notes:
            result["note"] = " ".join(notes)
        return result


class Dictionary_Tool(BaseTool):
    tool_category = "Text"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Dictionary_Tool",
            tool_description="Looks up a single word's definitions grouped by part of speech, with examples, "
                             "synonyms, antonyms and pronunciation (IPA and audio URL), from the Free Dictionary "
                             "API for English and Wiktionary for other languages (English glosses). Use it for what a "
                             "word means; for lists of related words or rhymes use Datamuse_Word_Tool, for checking "
                             "a text use Grammar_Checker_Tool.",
            tool_version="1.0.0",
            input_types={
                "word": "str - One word or short phrase, e.g. 'serendipity' or 'Hund'.",
                "language": "str - Language of the word: 'en' (default) or a code/name such as 'de', 'fr', 'es', "
                            "'German'.",
                "max_definitions": "int - Maximum definitions per part of speech (default 5, at most 15).",
            },
            output_type="dict - {'word', 'language', 'phonetics': [{'text', 'audio'}], 'meanings': "
                        "[{'part_of_speech', 'definitions': [{'definition', 'example'|'examples', 'synonyms', "
                        "'antonyms'}], 'synonyms', 'antonyms'}], 'source_urls', 'source', 'license'}; "
                        "{'error': 'No definition found ...', 'suggestions': [...]} when the word is unknown.",
            demo_commands=[
                {"command": 'execution = tool.execute(word="ephemeral")',
                 "description": "Define an English word, with pronunciation and synonyms."},
                {"command": 'execution = tool.execute(word="Schadenfreude", language="de")',
                 "description": "Define a German word (English glosses from Wiktionary)."},
                {"command": 'execution = tool.execute(word="run", max_definitions=3)',
                 "description": "A word with many senses, three per part of speech."},
            ],
            user_metadata={
                "limitation": "One word per call. Non-English entries have no pronunciation and few synonyms. "
                              "Wiktionary titles are case-sensitive (German nouns are capitalized); the tool tries "
                              "the other case once. Wikimedia may rate-limit busy clients (429). Spelling "
                              "suggestions come from Datamuse and are English-centric.",
                "best_practice": "Pass the base form (run, not running) and the right language. If the result is "
                                 "'No definition found', retry with one of the suggestions.",
            },
        )

    def execute(self, word: str = "", language: str = "en", max_definitions: int = 5) -> Dict[str, Any]:
        word = _one_line(str(word or "")).strip(" .,;:!?\"")
        if not word:
            return error_result("Give a word to look up, e.g. word='serendipity'.")
        if len(word) > 60:
            return error_result("Give a single word or short phrase (at most 60 characters).")
        try:
            lang = dict_language(language)
        except ToolError as exc:
            return error_result(str(exc))
        max_definitions = _as_int(max_definitions, 5, 1, 15)
        problems: List[str] = []
        answered = False  # some dictionary gave an answer (an entry or "not found")
        if lang == "en":
            try:
                entries = http_get(FREE_DICTIONARY + quote(word.lower(), safe=""), timeout=8, cache_ttl=86400)
                answered = True
                if isinstance(entries, list) and entries:
                    result = parse_free_dictionary(entries, max_definitions)
                    if result["meanings"]:
                        return result
            except ToolError as exc:
                if _is_not_found(exc):
                    answered = True
                else:
                    problems.append(str(exc))
        available: List[str] = []
        variants = [word]
        other_case = word.lower() if word != word.lower() else word[:1].upper() + word[1:]
        if other_case != word:
            variants.append(other_case)
        for variant in variants:
            if time_left(30) < 8:
                break
            try:
                data = http_get(WIKTIONARY + quote(variant.replace(" ", "_"), safe=""), timeout=8, cache_ttl=86400)
            except ToolError as exc:
                if _is_not_found(exc):
                    answered = True
                    continue
                problems.append(str(exc))
                break
            answered = True
            result = parse_wiktionary(data, lang, variant, max_definitions)
            if result:
                return result
            available = available or wiktionary_languages(data)
        if not answered:
            return error_result("The dictionaries could not be reached: " + " ".join(_uniq(problems, 2)))
        language_label = next((name.title() for name, code in DICT_LANGUAGE_NAMES.items() if code == lang), lang)
        suggestions = spelling_suggestions(word, "es" if lang == "es" else None) if lang in ("en", "es") else []
        extra: Dict[str, Any] = {"found": False, "word": word, "language": lang}
        if suggestions:
            extra["suggestions"] = suggestions
        if available:
            extra["entries_in_other_languages"] = available
        if problems:
            extra["unreachable"] = _uniq(problems, 2)
        message = f"No definition found for '{word}' in {language_label}."
        if available:
            message += " Wiktionary has the word in other languages (listed); retry with one of those languages."
        elif suggestions:
            message += " Check the spelling; did you mean one of the suggestions?"
        else:
            message += " Check the spelling or try the base form of the word."
        return error_result(message, **extra)


class Datamuse_Word_Tool(BaseTool):
    tool_category = "Text"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Datamuse_Word_Tool",
            tool_description="Finds words by relation with the Datamuse API: synonyms, antonyms, rhymes, near "
                             "rhymes, words with a similar meaning (also from a description), sound-alikes, spelling "
                             "patterns with * and ? wildcards, associated words, adjectives for a noun, nouns for an "
                             "adjective, and prefix autocomplete, with scores and syllable counts. Handy for naming "
                             "variables, functions or products and for writing; for definitions use Dictionary_Tool.",
            tool_version="1.0.0",
            input_types={
                "word": "str - The word, phrase or pattern, e.g. 'fast', 'ringing in the ears', 'b*t', 'cod?'.",
                "relation": "str - One of: synonyms, antonyms, rhymes, near_rhymes, similar_meaning (default), "
                            "sounds_like, spelled_like, related, adjectives_for, nouns_for, autocomplete.",
                "topics": "str - Optional topic words to steer results, e.g. 'software' (up to 5 words).",
                "left_context": "str - Optional word that comes right before the result, e.g. 'blue' for "
                                "'blue ___'.",
                "right_context": "str - Optional word that comes right after the result.",
                "spelled_pattern": "str - Optional spelling constraint added to any relation, e.g. 'q*' for "
                                   "words starting with q, '????' for 4 letters.",
                "part_of_speech": "str - Optional filter: noun, verb, adjective or adverb.",
                "syllables": "int - Optional exact syllable count to keep (0 = any).",
                "max_results": "int - Maximum words returned (default 20, at most 100).",
                "vocabulary": "str - 'en' (default), 'es' (Spanish) or 'enwiki' (English Wikipedia terms).",
            },
            output_type="dict - {'word', 'relation', 'description', 'results': [{'word', 'score', 'syllables', "
                        "'parts_of_speech'}], 'count', 'source'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(word="fast", relation="synonyms")',
                 "description": "Synonyms of 'fast'."},
                {"command": 'execution = tool.execute(word="data store", relation="similar_meaning", '
                            'topics="software", spelled_pattern="c*", max_results=10)',
                 "description": "Name ideas: words meaning 'data store' in software that start with c."},
                {"command": 'execution = tool.execute(word="code", relation="rhymes", syllables=1)',
                 "description": "One-syllable rhymes for 'code'."},
                {"command": 'execution = tool.execute(word="ocean", relation="adjectives_for")',
                 "description": "Adjectives often used to describe 'ocean'."},
                {"command": 'execution = tool.execute(word="pyth", relation="autocomplete")',
                 "description": "Complete a prefix."},
            ],
            user_metadata={
                "limitation": "English (or Spanish / Wikipedia vocabularies) only. Synonyms and antonyms come from "
                              "WordNet and can be sparse; scores only rank results. Part-of-speech and syllable "
                              "filters are applied to the top 100 results, so they can return fewer words. "
                              "autocomplete returns no syllable counts.",
                "best_practice": "For naming, combine relation='similar_meaning' with topics and a spelled_pattern; "
                                 "use 'related' for looser associations. If synonyms is empty, retry with "
                                 "similar_meaning.",
            },
        )

    def execute(self, word: str = "", relation: str = "similar_meaning", topics: Any = "", left_context: str = "",
                right_context: str = "", spelled_pattern: str = "", part_of_speech: str = "", syllables: int = 0,
                max_results: int = 20, vocabulary: str = "en") -> Dict[str, Any]:
        word = _one_line(str(word or ""))
        if not word:
            return error_result("Give a word, e.g. word='fast', relation='synonyms'.")
        if not _WORD_INPUT.match(word):
            return error_result("The word must be letters, spaces, hyphens or apostrophes (and * ? wildcards for "
                                "spelled_like), at most 100 characters.")
        name = normalize_relation(relation)
        if name is None:
            return error_result(f"Unknown relation '{relation}'. Use one of: {', '.join(RELATIONS)}.")
        vocab_key = _one_line(str(vocabulary or "")).lower()
        if vocab_key not in VOCABULARIES:
            return error_result("vocabulary must be 'en', 'es' or 'enwiki'.")
        vocab = VOCABULARIES[vocab_key]
        max_results = _as_int(max_results, 20, 1, 100)
        syllables = _as_int(syllables, 0, 0, 20)
        pos_raw = _one_line(str(part_of_speech or "")).lower()
        pos = POS_ALIASES.get(pos_raw) if pos_raw else None
        if pos_raw and pos is None:
            return error_result("part_of_speech must be noun, verb, adjective or adverb.")
        param, description = RELATIONS[name]
        filtering = bool(pos or syllables)
        if name == "autocomplete":
            url = DATAMUSE_SUG
            params: Dict[str, Any] = {"s": word, "max": max_results}
            if pos or syllables:
                return error_result("autocomplete cannot filter by part_of_speech or syllables; use "
                                    "relation='spelled_like' with word='<prefix>*' instead.")
        else:
            url = DATAMUSE_WORDS
            params = {param: word, "max": 100 if filtering else max_results, "md": "sp"}
            pattern = _one_line(str(spelled_pattern or ""))
            if pattern and name != "spelled_like":
                if not _WORD_INPUT.match(pattern):
                    return error_result("spelled_pattern may contain letters and the wildcards * and ?.")
                params["sp"] = pattern
            topic_words = [t for chunk in _as_list(topics) for t in chunk.split()][:5]
            if topic_words:
                params["topics"] = ",".join(topic_words)
            for key, value in (("lc", left_context), ("rc", right_context)):
                value = _one_line(str(value or ""))
                if value:
                    if len(value) > 40:
                        return error_result("left_context and right_context take a single word.")
                    params[key] = value
        if vocab:
            params["v"] = vocab
        try:
            rows = http_get(url, params=params, timeout=10, cache_ttl=3600)
        except ToolError as exc:
            return error_result(str(exc))
        if not isinstance(rows, list):
            return error_result("Datamuse returned an unexpected answer.")
        results = [datamuse_item(r) for r in rows if isinstance(r, dict) and r.get("word")]
        if pos:
            results = [r for r in results if pos in r.get("parts_of_speech", [])]
        if syllables:
            results = [r for r in results if r.get("syllables") == syllables]
        results = results[:max_results]
        result: Dict[str, Any] = {"word": word, "relation": name, "description": description, "results": results,
                                  "count": len(results), "source": "Datamuse API (datamuse.com)"}
        if not results:
            tip = "similar_meaning or related" if name in ("synonyms", "antonyms") else "a looser relation such as " \
                "similar_meaning or near_rhymes, or fewer filters"
            result["note"] = f"No words found; try {tip}."
        return result
