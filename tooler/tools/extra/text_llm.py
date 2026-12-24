"""Text tools that call the solver's model: translation, summarization and structured extraction.

* Translator_Tool translates plain text, Markdown or a JSON object of UI strings and checks locally that code,
  URLs, tags and placeholders ({name}, {{count}}, %s, %(name)s, $1, :param, <0></0>, ...) survived; when one is
  missing it asks the model once more, naming what is missing.
* Summarizer_Tool summarizes up to 150,000 characters in one of six styles (bullets, executive, tldr, outline,
  meeting_minutes, changelog). Long texts are split on paragraph boundaries, the parts are summarized in parallel
  and the part summaries are combined (map-reduce). Numbers in the summary are checked against the source.
* Entity_Extractor_Tool extracts named entities, or fields you define (one record or a list of records), as JSON.
  Emails, URLs, phone numbers and ISO dates are found with regular expressions first, and every value the model
  returns is checked against the text.

No service other than the solver's own model is used and no extra key is needed. Inputs are capped (Translator
30,000 characters, Summarizer 150,000, Entity_Extractor 60,000). Long inputs are sent to the model in parallel
parts so one call fits the 60-second tool budget. Results longer than about 7,000 characters are written in full
to a file in the tool output directory and returned as a preview plus the file's path.
"""

from __future__ import annotations

import contextvars
import json
import keyword
import os
import re
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, Callable, Dict, Iterator, List, Literal, Optional, Sequence, Tuple, Type

from pydantic import BaseModel, Field, create_model

from ..base import BaseTool, time_left
from ._common import ToolError, ask_llm, clip, error_result

MAX_WORKERS = 6
RESULT_CHARS = 7000  # longer results go to a file, with a preview in the result

# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
TEXT_KEYS = ("extracted_text", "text", "content", "body", "transcript", "summary", "result")


def _as_text(value: Any) -> str:
    """Text from whatever the model passed: a string, another tool's result dict, or a list of either."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in TEXT_KEYS:
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key]
        return json.dumps(value, ensure_ascii=False, indent=1)
    if isinstance(value, (list, tuple)):
        return "\n\n".join(_as_text(item) for item in value)
    return str(value)


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "y", "on", "many", "list", "multiple"):
        return True
    if text in ("0", "false", "no", "n", "off", "none", "single", "one"):
        return False
    return default


def _as_int(value: Any, default: int) -> int:
    if value is None or value == "" or isinstance(value, bool):
        return default
    try:
        return int(float(str(value).strip().replace(",", "")))
    except (TypeError, ValueError):
        return default


def _slug(value: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(value or "").strip().lower())


def _deadline(default: float = 55.0) -> float:
    """When this call should be done (monotonic clock), from the executor's budget or ``default`` seconds."""
    return time.monotonic() + max(5.0, min(time_left(default), default + 120.0) - 2.0)


def _ask(model_string: Optional[str], prompt: str, schema: Type[BaseModel], system_prompt: str,
         max_tokens: int) -> Any:
    """One structured model call; failures and refusals become :class:`ToolError`."""
    try:
        result = ask_llm(model_string, prompt, schema=schema, system_prompt=system_prompt, max_tokens=max_tokens)
    except ToolError:
        raise
    except Exception as exc:  # the API's errors (key, rate limit, network, bad request) as a readable message
        raise ToolError(f"The model call failed: {type(exc).__name__}: {clip(str(exc), 300)}") from None
    if isinstance(result, schema):
        return result
    detail = clip(result, 300) if isinstance(result, str) and result.strip() else "no parsable answer"
    raise ToolError(f"The model did not return structured output ({detail}).")


def _run_parallel(func: Callable[[Any], Any], items: Sequence[Any], deadline: float,
                  reserve: float = 0.0) -> List[Tuple[Any, Optional[str]]]:
    """``func(item)`` for every item, on threads that each get a copy of the caller's context.

    Returns ``(result, None)`` or ``(None, error message)`` per item, in order. Items still running when the
    deadline (minus ``reserve`` seconds) passes are reported as not finished.
    """
    if len(items) == 1:
        try:
            return [(func(items[0]), None)]
        except ToolError as exc:
            return [(None, str(exc))]
        except Exception as exc:  # keep the tool from raising to the executor
            return [(None, f"{type(exc).__name__}: {clip(str(exc), 200)}")]
    pool = ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(items)))
    futures = [pool.submit(contextvars.copy_context().run, func, item) for item in items]
    wait(futures, timeout=max(1.0, deadline - reserve - time.monotonic()))
    pool.shutdown(wait=False, cancel_futures=True)
    results: List[Tuple[Any, Optional[str]]] = []
    for future in futures:
        if future.cancelled() or not future.done():
            results.append((None, "did not finish in time"))
            continue
        exc = future.exception()
        if exc is None:
            results.append((future.result(), None))
        elif isinstance(exc, ToolError):
            results.append((None, str(exc)))
        else:
            results.append((None, f"{type(exc).__name__}: {clip(str(exc), 200)}"))
    return results


FENCE_LINE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")


def _blocks(text: str) -> List[str]:
    """Paragraphs (split on blank lines), keeping each fenced code block whole."""
    blocks: List[str] = []
    current: List[str] = []
    fence: Optional[str] = None
    for line in text.split("\n"):
        marker = FENCE_LINE.match(line)
        if fence is not None:
            current.append(line)
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence) \
                    and not line.strip()[len(marker.group(1)):].strip():
                fence = None
            continue
        if marker:
            fence = marker.group(1)
            current.append(line)
            continue
        if not line.strip():
            if current:
                blocks.append("\n".join(current))
                current = []
            continue
        current.append(line)
    if current:
        blocks.append("\n".join(current))
    return blocks


def _split_long(block: str, size: int) -> List[str]:
    """An oversized paragraph cut at line ends, else sentence ends, else spaces, else hard."""
    pieces: List[str] = []
    while len(block) > size:
        window = block[:size]
        cut = window.rfind("\n")
        if cut < size // 2:
            ends = [m.end() for m in re.finditer(r"[.!?\u3002\uff01\uff1f][\"')\]]*\s", window)]
            cut = ends[-1] if ends else -1
        if cut < size // 2:
            cut = window.rfind(" ")
        if cut < size // 2:
            cut = size
        pieces.append(block[:cut].rstrip())
        block = block[cut:].lstrip()
    if block:
        pieces.append(block)
    return pieces


def _chunks(text: str, size: int, keep_code_whole: bool = False) -> List[str]:
    """``text`` in parts of at most about ``size`` characters, split on paragraph boundaries."""
    if len(text) <= size:
        return [text]
    chunks: List[str] = []
    current: List[str] = []
    length = 0
    for block in _blocks(text):
        if len(block) <= size or (keep_code_whole and FENCE_LINE.match(block)):
            pieces = [block]
        else:
            pieces = _split_long(block, size)
        for piece in pieces:
            if current and length + len(piece) + 2 > size:
                chunks.append("\n\n".join(current))
                current, length = [], 0
            current.append(piece)
            length += len(piece) + 2
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def _save(tool: BaseTool, prefix: str, content: str, extension: str) -> Optional[str]:
    try:
        path = os.path.join(tool.ensure_output_dir(), f"{prefix}_{uuid.uuid4().hex[:10]}.{extension}")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path
    except OSError:
        return None


def _bulleted(items: Sequence[str], limit: int = 25) -> str:
    lines = [f"- {clip(item, 300)}" for item in items[:limit]]
    if len(items) > limit:
        lines.append(f"- ... and {len(items) - limit} more")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Translator_Tool
# --------------------------------------------------------------------------- #
MAX_TRANSLATE_CHARS = 30_000
TRANSLATE_CHUNK = 6_000
JSON_BATCH_CHARS = 5_000
MAX_JSON_STRINGS = 1_500
MAX_GLOSSARY = 200

LANGUAGE_NAMES = {
    "en": "English", "en-us": "English (US)", "en-gb": "English (UK)", "de": "German", "de-ch": "Swiss German",
    "fr": "French", "es": "Spanish", "es-mx": "Mexican Spanish", "it": "Italian", "pt": "Portuguese",
    "pt-br": "Brazilian Portuguese", "pt-pt": "European Portuguese", "nl": "Dutch", "pl": "Polish", "ru": "Russian",
    "uk": "Ukrainian", "cs": "Czech", "sk": "Slovak", "sv": "Swedish", "da": "Danish", "no": "Norwegian",
    "nb": "Norwegian Bokmal", "fi": "Finnish", "el": "Greek", "hu": "Hungarian", "ro": "Romanian", "bg": "Bulgarian",
    "hr": "Croatian", "sr": "Serbian", "sl": "Slovenian", "et": "Estonian", "lv": "Latvian", "lt": "Lithuanian",
    "tr": "Turkish", "ar": "Arabic", "he": "Hebrew", "fa": "Persian", "hi": "Hindi", "bn": "Bengali", "ur": "Urdu",
    "ta": "Tamil", "te": "Telugu", "mr": "Marathi", "zh": "Chinese (Simplified)", "zh-cn": "Chinese (Simplified)",
    "zh-hans": "Chinese (Simplified)", "zh-tw": "Chinese (Traditional)", "zh-hant": "Chinese (Traditional)",
    "zh-hk": "Chinese (Traditional, Hong Kong)", "ja": "Japanese", "ko": "Korean", "th": "Thai", "vi": "Vietnamese",
    "id": "Indonesian", "ms": "Malay", "tl": "Tagalog", "fil": "Filipino", "sw": "Swahili", "ca": "Catalan",
    "eu": "Basque", "gl": "Galician", "ga": "Irish", "cy": "Welsh", "is": "Icelandic", "af": "Afrikaans",
}
FORMALITY_ALIASES = {
    "": "default", "default": "default", "auto": "default", "neutral": "default", "normal": "default",
    "standard": "default", "formal": "formal", "polite": "formal", "more": "formal", "prefer_more": "formal",
    "business": "formal", "professional": "formal", "sie": "formal", "vous": "formal", "usted": "formal",
    "informal": "informal", "casual": "informal", "less": "informal", "prefer_less": "informal",
    "friendly": "informal", "colloquial": "informal", "du": "informal", "tu": "informal",
}
FORMALITY_RULES = {
    "default": "keep the register of the source; where the target language must choose a form of address, use the "
               "one usual for this kind of text.",
    "formal": "formal and polite. Where the target language has a formal 'you' (German Sie, French vous, Spanish "
              "usted, Italian Lei, Dutch u, Russian вы, Japanese です/ます, Korean 합니다/해요), use it consistently.",
    "informal": "informal and friendly. Where the target language has an informal 'you' (German du, French tu, "
                "Spanish tú, Italian tu, Dutch jij, Russian ты) or plain forms (Japanese plain form, Korean 해체), use "
                "them consistently.",
}

TRANSLATOR_SYSTEM = """You are a professional translator and localizer. Translate faithfully and naturally: do not \
summarize, explain, censor or add anything.

Keep these exactly as they are, character for character (never translate, rename, reformat, drop or add them):
- fenced code blocks and inline code (`like this`);
- URLs and e-mail addresses (translate the text of a Markdown link, keep its URL);
- HTML, XML and JSX tags such as <b>, </a>, <br/>, <0></0> and their attributes (alt and title text may be \
translated);
- placeholders and variables such as {name}, {0}, {{count}}, ${value}, %s, %d, %1$s, %(name)s, %{name}, $1, :param.
You may move a placeholder or tag to where the grammar of the target language needs it.
Keep the Markdown structure: headings, list markers and numbering, emphasis, tables, block quotes and line breaks."""


class TranslationOut(BaseModel):
    detected_source_language: str = Field(description="The source text's language as an English name, e.g. 'German'.")
    translation: str = Field(description="The complete translation, with the same structure as the source.")
    notes: List[str] = Field(description="Short remarks for the user (ambiguities, terms kept in the source "
                                         "language). Empty list if none.")


class TranslatedString(BaseModel):
    id: str = Field(description="The id of the string, unchanged.")
    translation: str


class TranslationBatchOut(BaseModel):
    detected_source_language: str = Field(description="The strings' language as an English name, e.g. 'English'.")
    items: List[TranslatedString] = Field(description="One entry per input id, each id exactly once.")
    notes: List[str] = Field(description="Short remarks for the user. Empty list if none.")


FENCED_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[^\n]*\n.*?^[ \t]{0,3}\1[ \t]*$", re.M | re.S)
INLINE_CODE_RE = re.compile(r"``(?!`)[^\n]+?``|`[^`\n]+`")
URL_RE = re.compile(r"(?:https?|ftp)://[^\s<>\"'`)\]]+|www\.[A-Za-z0-9-]+\.[^\s<>\"'`)\]]+|"
                    r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
TAG_RE = re.compile(r"</?[A-Za-z0-9][A-Za-z0-9:_.-]*(?:\s[^<>]{0,500})?/?>")
PLACEHOLDER_RE = re.compile(
    r"\{\{\{?\s*[\w.\-\[\]]+\s*\}?\}\}"                         # {{count}}, {{{raw}}}
    r"|%\{\w+\}"                                                 # %{name} (Ruby)
    r"|\$\{[\w.]+\}"                                             # ${name}
    r"|\{\s*[\w.\-]*(?:![rsa])?(?::[^{}\s]{0,20})?\s*\}"        # {name}, {0}, {}, {price:.2f}
    r"|%\([\w.]+\)[-+#0]*\d*(?:\.\d+)?[sdifuxXeEgGcr]"          # %(name)s
    r"|%(?:\d+\$)?[-+#0]*\d*(?:\.\d+)?(?:ll|l|h)?[sdifuxXeEgGcp@]"  # %s, %d, %1$s, %.2f, %@, %ld
    r"|(?<![\w$])\$\d(?![\d.,])"                                  # $1
    r"|(?<![\w:/.]):[A-Za-z_]\w*"                                 # :param
)
CODE_ONLY_RE = re.compile(r"\s*(?:^[ \t]{0,3}(`{3,}|~{3,})[^\n]*\n.*?^[ \t]{0,3}\1[ \t]*$\s*)+", re.M | re.S)
LETTER_RE = re.compile(r"[^\W\d_]")


def _code_key(block: str) -> str:
    return "\n".join(line.rstrip() for line in block.strip().splitlines())


def _tag_key(tag: str) -> str:
    match = re.match(r"<(/?)([A-Za-z0-9][A-Za-z0-9:_.-]*)", tag)
    closing, name = (match.group(1), match.group(2)) if match else ("", tag)
    return f"<{closing}{name}{'/' if tag.rstrip().endswith('/>') else ''}>"


def _strip_protected(text: str, found: Optional[Counter] = None) -> str:
    """``text`` without its code, URLs, tags and placeholders; each one is counted in ``found``."""
    def taker(normalize: Callable[[str], str]) -> Callable[[re.Match], str]:
        def replace(match: re.Match) -> str:
            if found is not None:
                found[normalize(match.group(0))] += 1
            return " "
        return replace

    rest = FENCED_RE.sub(taker(_code_key), text)
    rest = INLINE_CODE_RE.sub(taker(lambda s: s), rest)
    rest = URL_RE.sub(taker(lambda s: s.rstrip(".,;:!?")), rest)
    rest = TAG_RE.sub(taker(_tag_key), rest)
    return PLACEHOLDER_RE.sub(taker(lambda s: re.sub(r"\s+", "", s)), rest)


def protected_items(text: str) -> Counter:
    """Every code block, inline code span, URL, tag and placeholder in ``text``, with counts."""
    found: Counter = Counter()
    _strip_protected(text, found)
    return found


def check_translation(source: str, translation: str, glossary: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Which protected items of ``source`` are missing from ``translation``, and which glossary terms."""
    wanted, got = protected_items(source), protected_items(translation)
    missing = [item for item, count in wanted.items() if got.get(item, 0) < count]
    unexpected = [item for item in got if item not in wanted]
    glossary_missing = []
    low_source, low_translation = source.lower(), translation.lower()
    for term, fixed in (glossary or {}).items():
        if term.lower() in low_source and fixed.lower() not in low_translation:
            glossary_missing.append(f"{term} → {fixed}")
    return {"checked": sum(wanted.values()), "missing": missing, "unexpected": unexpected,
            "glossary_missing": glossary_missing}


def _problems(check: Dict[str, Any]) -> int:
    return len(check["missing"]) * 10 + len(check["glossary_missing"])


def _language(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    code = text.lower().replace("_", "-")
    if code in LANGUAGE_NAMES:
        return f"{LANGUAGE_NAMES[code]} ({text})"
    base = code.split("-", 1)[0]
    if len(code) <= 7 and re.fullmatch(r"[a-z]{2,3}(-[a-z0-9]{2,4})?", code) and base in LANGUAGE_NAMES:
        return f"{LANGUAGE_NAMES[base]} ({text})"
    return clip(text, 60)


def _same_language(a: str, b: str) -> bool:
    def key(value: str) -> str:
        return re.sub(r"\s*\(.*\)$", "", value).strip().lower()
    return bool(a and b) and key(a) == key(b)


def parse_glossary(value: Any) -> Dict[str, str]:
    """A glossary from a dict, a JSON string, 'term=translation; term2: translation2' text or a list of pairs."""
    if value is None or value == "" or value == {} or value == []:
        return {}
    pairs: List[Tuple[Any, Any]] = []
    if isinstance(value, dict):
        pairs = list(value.items())
    elif isinstance(value, str):
        text = value.strip()
        if text[:1] in "{[":
            try:
                return parse_glossary(json.loads(text))
            except ValueError:
                raise ToolError("The glossary looks like JSON but does not parse; give it as "
                                "{\"term\": \"translation\"}.") from None
        separator = r"[;\n]" if re.search(r"[;\n]", text) else r","
        for part in re.split(separator, text):
            match = re.match(r"\s*(.+?)\s*(?:=>|->|→|=|:)\s*(.+?)\s*$", part)
            if match:
                pairs.append((match.group(1), match.group(2)))
            elif part.strip():
                raise ToolError(f"Could not read the glossary entry {part.strip()!r}; write 'term=translation'.")
    elif isinstance(value, (list, tuple)):
        for entry in value:
            if isinstance(entry, dict):
                term = entry.get("term", entry.get("source", entry.get("from")))
                fixed = entry.get("translation", entry.get("target", entry.get("to")))
                if term is None and len(entry) == 1:
                    term, fixed = next(iter(entry.items()))
                pairs.append((term, fixed))
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                pairs.append((entry[0], entry[1]))
            elif isinstance(entry, str):
                pairs.extend(parse_glossary(entry).items())
    else:
        raise ToolError("Give the glossary as a dict of term → fixed translation.")
    glossary: Dict[str, str] = {}
    for term, fixed in pairs:
        term, fixed = str(term or "").strip(), str(fixed or "").strip()
        if term and fixed:
            glossary[clip(term, 200)] = clip(fixed, 200)
    if len(glossary) > MAX_GLOSSARY:
        raise ToolError(f"The glossary has {len(glossary)} entries; at most {MAX_GLOSSARY} are supported.")
    return glossary


def _flatten(value: Any, path: Tuple[Any, ...] = ()) -> Iterator[Tuple[Tuple[Any, ...], str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _flatten(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _flatten(item, path + (index,))


def _rebuild(value: Any, translations: Dict[Tuple[Any, ...], str], path: Tuple[Any, ...] = ()) -> Any:
    if isinstance(value, str):
        return translations.get(path, value)
    if isinstance(value, dict):
        return {key: _rebuild(item, translations, path + (key,)) for key, item in value.items()}
    if isinstance(value, list):
        return [_rebuild(item, translations, path + (index,)) for index, item in enumerate(value)]
    return value


def _key_paths(value: Any, path: Tuple[Any, ...] = ()) -> List[Tuple[Any, ...]]:
    if isinstance(value, dict):
        paths = [path + (key,) for key in value]
        for key, item in value.items():
            paths.extend(_key_paths(item, path + (key,)))
        return paths
    if isinstance(value, list):
        paths = []
        for index, item in enumerate(value):
            paths.extend(_key_paths(item, path + (index,)))
        return paths
    return []


def _path_label(path: Tuple[Any, ...]) -> str:
    return ".".join(str(part) for part in path) or "(root)"


class Translator_Tool(BaseTool):
    tool_category = "Text"
    load_with_all = False
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Translator_Tool",
            tool_description="Translates text, Markdown or a JSON object of UI strings (keys kept, values translated) "
                             "into a target language with the solver's model, with a chosen formality and an "
                             "optional glossary of fixed term translations. Code, URLs, HTML/JSX tags and "
                             "placeholders ({name}, {{count}}, %s, %(name)s, $1, :param, <0></0>) are kept and "
                             "checked locally; missing ones trigger one corrected retry. For summarizing use "
                             "Summarizer_Tool instead.",
            tool_version="1.0.0",
            input_types={
                "text": "str - The text to translate (plain text or Markdown, at most 30,000 characters), or a JSON "
                        "object of UI strings (as a JSON string or a dict); its values are translated, keys, "
                        "nesting and non-string values stay the same.",
                "target_language": "str - Language to translate into, as a name or code, e.g. 'German', 'de', "
                                   "'pt-BR', 'ja'.",
                "source_language": "str - Language of the text (default '': detect it).",
                "formality": "str - 'default' (keep the source's register), 'formal' (e.g. German Sie, French "
                             "vous) or 'informal' (du, tu).",
                "glossary": "dict - Optional fixed translations, term → translation, e.g. {'Workspace': "
                            "'Arbeitsbereich'}; also 'term=translation; term2=translation2'. Map a term to itself "
                            "to keep it untranslated.",
            },
            output_type="dict - {'translation': str (or the translated dict for JSON input), 'source_language', "
                        "'target_language', 'formality', 'placeholder_check': {'ok', 'checked', 'missing', "
                        "'unexpected', 'glossary_missing', 'retried'}, 'notes': [...], 'chunks': int, 'file' (only "
                        "when the translation is too long to return in full)}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(text="Hello {name}, you have {{count}} new messages.", '
                            'target_language="German", formality="informal")',
                 "description": "Translate a UI message into German with the informal 'du', keeping placeholders."},
                {"command": 'execution = tool.execute(text=\'{"login": {"title": "Sign in", "forgot": "Forgot '
                            'your password?"}, "items": "%d items in your cart"}\', target_language="fr", '
                            'formality="formal", glossary={"cart": "panier"})',
                 "description": "Translate a JSON resource file of UI strings into formal French with a glossary; "
                                "keys stay the same."},
                {"command": 'execution = tool.execute(text="## Install\\n\\nRun `pip install tooler` and open '
                            'https://example.com/docs.", target_language="ja")',
                 "description": "Translate Markdown documentation into Japanese, keeping code and links."},
            ],
            user_metadata={
                "limitation": "Model translation: good for UI strings, docs and messages, but not certified for "
                              "legal or medical use. At most 30,000 characters per call (split longer texts). The "
                              "local check confirms code, URLs, tags and placeholders survived, not that the meaning "
                              "is right. ICU plural/select messages are translated as text and their structure is "
                              "not checked.",
                "best_practice": "Give the target language as a name or ISO code and set formality for languages "
                                 "with formal and informal 'you'. Put product names and agreed terms in the glossary "
                                 "(term → itself keeps it untranslated). Pass resource files as a JSON object so "
                                 "keys are guaranteed to match. Look at 'placeholder_check.ok' and 'notes' before "
                                 "using the result.",
            },
            model_string=model_string,
        )

    # ------------------------------------------------------------------ #
    def execute(self, text: Any = "", target_language: str = "", source_language: str = "",
                formality: str = "default", glossary: Any = None) -> Dict[str, Any]:
        target = _language(target_language)
        if not target:
            return error_result("Give target_language, e.g. target_language='German' or 'de'.")
        source = _language(source_language)
        if _same_language(source, target):
            return error_result(f"source_language and target_language are both {target}.")
        register = FORMALITY_ALIASES.get(_slug(formality))
        if register is None:
            return error_result("formality must be 'default', 'formal' or 'informal'.")
        try:
            terms = parse_glossary(glossary)
        except ToolError as exc:
            return error_result(str(exc))

        notes: List[str] = []
        data: Any = None
        if isinstance(text, (dict, list)) and not isinstance(text, str):
            data = text
        else:
            text = "" if text is None else str(text)
            stripped = text.strip()
            if stripped[:1] in "{[" and stripped[-1:] in "}]":
                try:
                    data = json.loads(stripped)
                except ValueError as exc:
                    notes.append(f"The text looked like JSON but did not parse ({exc}); it was translated as "
                                 "plain text.")
        if data is not None and not isinstance(data, (dict, list)):
            data = None
        size = len(json.dumps(data, ensure_ascii=False)) if data is not None else len(text)
        if size > MAX_TRANSLATE_CHARS:
            return error_result(f"The text has {size:,} characters; at most {MAX_TRANSLATE_CHARS:,} can be "
                                "translated in one call. Split it (e.g. by section) and translate the parts.")
        settings = {"source": source, "target": target, "register": register, "glossary": terms,
                    "deadline": _deadline()}
        try:
            if data is not None:
                result = self._translate_json(data, settings)
            else:
                if not text.strip():
                    return error_result("Give the text to translate, e.g. text='Hello world'.")
                result = self._translate_text(text, settings)
        except ToolError as exc:
            return error_result(str(exc))
        result["notes"] = notes + result.get("notes", [])
        return result

    # ------------------------------------------------------------------ #
    def _instructions(self, settings: Dict[str, Any], part: str = "") -> str:
        source = f"from {settings['source']}" if settings["source"] else "from its language (detect it)"
        lines = [f"Translate {source} into {settings['target']}.",
                 f"Register: {FORMALITY_RULES[settings['register']]}"]
        if settings["glossary"]:
            lines.append("Glossary - always translate these terms exactly as given (a term mapped to itself stays "
                         "untranslated; inflect only where the grammar requires it):")
            lines.extend(f'- "{term}" → "{fixed}"' for term, fixed in settings["glossary"].items())
        if part:
            lines.append(part)
        return "\n".join(lines)

    def _translate_text(self, text: str, settings: Dict[str, Any]) -> Dict[str, Any]:
        chunks = _chunks(text, TRANSLATE_CHUNK, keep_code_whole=True)
        total = len(chunks)

        def work(index: int) -> Dict[str, Any]:
            return self._translate_chunk(chunks[index], index, total, settings)

        outcomes = _run_parallel(work, list(range(total)), settings["deadline"])
        if all(error for _, error in outcomes):
            raise ToolError(outcomes[0][1] or "The translation failed.")
        pieces: List[str] = []
        notes: List[str] = []
        missing: List[str] = []
        unexpected: List[str] = []
        glossary_missing: List[str] = []
        detected = ""
        checked = 0
        retried = False
        for index, (outcome, error) in enumerate(outcomes):
            if error:
                pieces.append(chunks[index])
                notes.append(f"Part {index + 1} of {total} was left untranslated: {error}")
                missing.append(f"(part {index + 1} untranslated)")
                continue
            pieces.append(outcome["translation"])
            detected = detected or outcome["detected"]
            notes.extend(outcome["notes"])
            checked += outcome["check"]["checked"]
            missing.extend(outcome["check"]["missing"])
            unexpected.extend(outcome["check"]["unexpected"])
            glossary_missing.extend(outcome["check"]["glossary_missing"])
            retried = retried or outcome["retried"]
        translation = "\n\n".join(pieces) if total > 1 else pieces[0]
        notes.extend(self._structure_notes(text, translation))
        result: Dict[str, Any] = {
            "translation": translation,
            "source_language": settings["source"] or detected or "unknown",
            "source_language_detected": not settings["source"],
            "target_language": settings["target"],
            "formality": settings["register"],
            "placeholder_check": {"ok": not missing, "checked": checked,
                                  "missing": [clip(item, 200) for item in missing[:30]],
                                  "unexpected": [clip(item, 200) for item in unexpected[:20]],
                                  "glossary_missing": glossary_missing[:30], "retried": retried},
            "notes": list(dict.fromkeys(notes))[:20],
            "chunks": total,
            "characters": len(text),
        }
        if len(translation) > RESULT_CHARS:
            path = _save(self, "translation", translation, "md" if "```" in text or "#" in text else "txt")
            result["translation"] = clip(translation, RESULT_CHARS)
            result["translation_truncated"] = True
            if path:
                result["file"] = path
                result["notes"].append(f"The translation has {len(translation):,} characters; the full text is in "
                                       f"{path}.")
        return result

    def _translate_chunk(self, chunk: str, index: int, total: int, settings: Dict[str, Any]) -> Dict[str, Any]:
        empty_check = {"checked": 0, "missing": [], "unexpected": [], "glossary_missing": []}
        if CODE_ONLY_RE.fullmatch(chunk) or not LETTER_RE.search(_strip_protected(chunk)):
            return {"translation": chunk, "detected": "", "notes": [], "check": empty_check, "retried": False}
        part = f"This is part {index + 1} of {total} of a longer document; translate only this part." \
            if total > 1 else ""
        base = self._instructions(settings, part)
        prompt = (f"{base}\nReturn the detected source language, the complete translation and notes (empty list if "
                  f"none).\n\nTEXT TO TRANSLATE (between the markers):\n<<<BEGIN\n{chunk}\nEND>>>")
        max_tokens = max(1200, min(16000, int(len(chunk) / 2) + 800))
        out = _ask(self.model_string, prompt, TranslationOut, TRANSLATOR_SYSTEM, max_tokens)
        translation = (out.translation or "").strip("\n")
        notes = [note for note in out.notes if note.strip()]
        check = check_translation(chunk, translation, settings["glossary"])
        retried = False
        if _problems(check) and settings["deadline"] - time.monotonic() > 12:
            retried = True
            fix = ["Your previous translation (below) dropped or changed items that must appear exactly as in the "
                   "source. Return the complete corrected translation."]
            if check["missing"]:
                fix.append("Missing or changed - copy each one exactly, as often as it occurs in the source:")
                fix.append(_bulleted([f"`{item}`" if "\n" not in item else item for item in check["missing"]]))
            if check["glossary_missing"]:
                fix.append("Glossary terms not translated as required:")
                fix.append(_bulleted(check["glossary_missing"]))
            retry_prompt = (f"{base}\n\n" + "\n".join(fix) + f"\n\nSOURCE TEXT:\n<<<BEGIN\n{chunk}\nEND>>>\n\n"
                            f"YOUR PREVIOUS TRANSLATION:\n<<<BEGIN\n{translation}\nEND>>>")
            try:
                again = _ask(self.model_string, retry_prompt, TranslationOut, TRANSLATOR_SYSTEM, max_tokens)
            except ToolError as exc:
                notes.append(f"The corrective retry failed: {exc}")
            else:
                second = (again.translation or "").strip("\n")
                second_check = check_translation(chunk, second, settings["glossary"])
                if second.strip() and _problems(second_check) <= _problems(check):
                    translation, check = second, second_check
                    notes = [note for note in again.notes if note.strip()] or notes
        return {"translation": translation, "detected": out.detected_source_language.strip(), "notes": notes,
                "check": check, "retried": retried}

    @staticmethod
    def _structure_notes(source: str, translation: str) -> List[str]:
        def counts(text: str) -> Tuple[int, int, int]:
            body = FENCED_RE.sub("", text)
            return (len(re.findall(r"^\s{0,3}#{1,6}\s", body, re.M)),
                    len(re.findall(r"^\s*(?:[-*+]|\d+[.)])\s", body, re.M)),
                    len(re.findall(r"^\s*\|", body, re.M)))
        names = ("headings", "list items", "table rows")
        notes = []
        for name, want, got in zip(names, counts(source), counts(translation), strict=True):
            if want != got:
                notes.append(f"Markdown {name}: {want} in the source, {got} in the translation; check the layout.")
        return notes

    def _translate_json(self, data: Any, settings: Dict[str, Any]) -> Dict[str, Any]:
        leaves = list(_flatten(data))
        if not leaves:
            raise ToolError("The JSON has no string values to translate.")
        if len(leaves) > MAX_JSON_STRINGS:
            raise ToolError(f"The JSON has {len(leaves):,} strings; at most {MAX_JSON_STRINGS:,} per call.")
        items: List[Dict[str, Any]] = []
        paths: Dict[str, Tuple[Any, ...]] = {}
        for number, (path, value) in enumerate(leaves, 1):
            if not LETTER_RE.search(_strip_protected(value)):
                continue  # empty strings, bare placeholders, numbers and symbols stay as they are
            item_id = f"s{number}"
            paths[item_id] = path
            items.append({"id": item_id, "key": _path_label(path), "text": value})
        batches: List[List[Dict[str, Any]]] = []
        current: List[Dict[str, Any]] = []
        length = 0
        for item in items:
            if current and length + len(item["text"]) > JSON_BATCH_CHARS:
                batches.append(current)
                current, length = [], 0
            current.append(item)
            length += len(item["text"]) + len(item["key"]) + 20
        if current:
            batches.append(current)

        translations: Dict[Tuple[Any, ...], str] = {}
        notes: List[str] = []
        missing: List[str] = []
        unexpected: List[str] = []
        glossary_missing: List[str] = []
        untranslated: List[str] = []
        detected = ""
        retried = False
        checked = 0
        outcomes = _run_parallel(lambda batch: self._translate_batch(batch, settings), batches, settings["deadline"])
        if batches and all(error for _, error in outcomes):
            raise ToolError(outcomes[0][1] or "The translation failed.")
        for batch, (outcome, error) in zip(batches, outcomes, strict=True):
            if error:
                notes.append(f"{len(batch)} strings were left untranslated: {error}")
                untranslated.extend(item["key"] for item in batch)
                continue
            detected = detected or outcome["detected"]
            notes.extend(outcome["notes"])
            retried = retried or outcome["retried"]
            for item in batch:
                text = outcome["translations"].get(item["id"])
                if text is None:
                    untranslated.append(item["key"])
                    continue
                translations[paths[item["id"]]] = text
                check = outcome["checks"][item["id"]]
                checked += check["checked"]
                missing.extend(f"{item['key']}: {clip(entry, 120)}" for entry in check["missing"])
                unexpected.extend(f"{item['key']}: {clip(entry, 120)}" for entry in check["unexpected"])
                glossary_missing.extend(f"{item['key']}: {entry}" for entry in check["glossary_missing"])
        if untranslated:
            notes.append(f"{len(untranslated)} strings kept their source text because the model did not return "
                         f"them: {', '.join(untranslated[:15])}{' ...' if len(untranslated) > 15 else ''}")
        rebuilt = _rebuild(data, translations)
        keys_match = _key_paths(rebuilt) == _key_paths(data)
        result: Dict[str, Any] = {
            "translation": rebuilt,
            "source_language": settings["source"] or detected or "unknown",
            "source_language_detected": not settings["source"],
            "target_language": settings["target"],
            "formality": settings["register"],
            "placeholder_check": {"ok": not missing and not untranslated and keys_match, "checked": checked,
                                  "keys_match": keys_match, "strings": len(leaves),
                                  "translated": len(translations), "untranslated_keys": untranslated[:30],
                                  "missing": missing[:30], "unexpected": unexpected[:20],
                                  "glossary_missing": glossary_missing[:30], "retried": retried},
            "notes": list(dict.fromkeys(notes))[:20],
            "chunks": len(batches),
        }
        serialized = json.dumps(rebuilt, ensure_ascii=False, indent=2)
        if len(serialized) > RESULT_CHARS:
            path = _save(self, "translation", serialized, "json")
            preview: Dict[str, Any] = {}
            size = 0
            for path_key, value in _flatten(rebuilt):
                size += len(value) + len(_path_label(path_key)) + 6
                if size > RESULT_CHARS - 500:
                    break
                preview[_path_label(path_key)] = value
            result["translation"] = preview
            result["translation_truncated"] = True
            if path:
                result["file"] = path
                result["notes"].append(f"The translated JSON has {len(serialized):,} characters; 'translation' "
                                       f"shows the first strings by key path and the full file is {path}.")
        return result

    def _translate_batch(self, batch: List[Dict[str, Any]], settings: Dict[str, Any]) -> Dict[str, Any]:
        base = self._instructions(settings)
        intro = ("Translate the 'text' of each UI string below. 'key' is the string's key in the app's resource "
                 "file: use it as context only. Return one item per id with the id unchanged, every id exactly once.")
        payload = json.dumps(batch, ensure_ascii=False, indent=0)
        max_tokens = max(1200, min(16000, int(len(payload) / 2) + 800))
        out = _ask(self.model_string, f"{base}\n{intro}\n\nSTRINGS (JSON):\n{payload}", TranslationBatchOut,
                   TRANSLATOR_SYSTEM, max_tokens)
        known = {item["id"]: item for item in batch}
        translations: Dict[str, str] = {}
        for entry in out.items:
            if entry.id in known and entry.id not in translations:
                translations[entry.id] = entry.translation
        checks = {item_id: check_translation(known[item_id]["text"], text, settings["glossary"])
                  for item_id, text in translations.items()}
        notes = [note for note in out.notes if note.strip()]
        redo = [item for item in batch if item["id"] not in translations or _problems(checks[item["id"]])]
        retried = False
        if redo and settings["deadline"] - time.monotonic() > 12:
            retried = True
            lines = []
            for item in redo:
                if item["id"] not in translations:
                    lines.append(f"- {item['id']}: missing from your answer")
                else:
                    check = checks[item["id"]]
                    problems = [f"`{entry}` missing" for entry in check["missing"]]
                    problems += [f"glossary {entry}" for entry in check["glossary_missing"]]
                    lines.append(f"- {item['id']} (you wrote {json.dumps(translations[item['id']], ensure_ascii=False)})"
                                 f": {'; '.join(problems)}")
            retry_prompt = (f"{base}\n{intro}\nYour previous answer had these problems; translate these strings "
                            "again, copying placeholders, tags, code and URLs exactly:\n" + "\n".join(lines[:60])
                            + "\n\nSTRINGS (JSON):\n" + json.dumps(redo, ensure_ascii=False, indent=0))
            try:
                again = _ask(self.model_string, retry_prompt, TranslationBatchOut, TRANSLATOR_SYSTEM, max_tokens)
            except ToolError as exc:
                notes.append(f"The corrective retry failed: {exc}")
            else:
                redo_ids = {item["id"] for item in redo}
                for entry in again.items:
                    if entry.id not in redo_ids:
                        continue
                    check = check_translation(known[entry.id]["text"], entry.translation, settings["glossary"])
                    if entry.id not in translations or _problems(check) <= _problems(checks[entry.id]):
                        translations[entry.id], checks[entry.id] = entry.translation, check
                    redo_ids.discard(entry.id)
                notes.extend(note for note in again.notes if note.strip())
        return {"translations": translations, "checks": checks, "notes": notes, "retried": retried,
                "detected": out.detected_source_language.strip()}


# --------------------------------------------------------------------------- #
# Summarizer_Tool
# --------------------------------------------------------------------------- #
MAX_SUMMARY_INPUT = 150_000
SUMMARY_CHUNK = 12_000
STYLES = ("bullets", "executive", "tldr", "outline", "meeting_minutes", "changelog")
STYLE_ALIASES = {
    "bullet": "bullets", "bullet_points": "bullets", "bulletpoints": "bullets", "points": "bullets",
    "key_points": "bullets", "list": "bullets", "exec": "executive", "executive_summary": "executive",
    "paragraph": "executive", "paragraphs": "executive", "prose": "executive", "abstract": "executive",
    "summary": "executive", "tl;dr": "tldr", "tl_dr": "tldr", "tl,dr": "tldr", "one_liner": "tldr",
    "oneliner": "tldr", "one_line": "tldr", "sentence": "tldr", "headline": "tldr", "headings": "outline",
    "structure": "outline", "toc": "outline", "sections": "outline", "minutes": "meeting_minutes",
    "meeting": "meeting_minutes", "meeting_notes": "meeting_minutes", "action_items": "meeting_minutes",
    "release_notes": "changelog", "changes": "changelog", "change_log": "changelog", "release": "changelog",
}
LENGTH_ALIASES = {"": "medium", "short": "short", "brief": "short", "s": "short", "concise": "short",
                  "medium": "medium", "m": "medium", "normal": "medium", "default": "medium", "long": "long",
                  "l": "long", "detailed": "long", "full": "long", "comprehensive": "long"}
LENGTH_WORDS = {"short": 80, "medium": 200, "long": 450}
TLDR_WORDS = {"short": 25, "medium": 40, "long": 60}
STYLE_RULES = {
    "bullets": "a list of bullet points, one fact or idea each, most important first. Put an optional short title "
               "in 'title'.",
    "executive": "an executive summary in 1 to 3 short paragraphs: the bottom line first, then the key evidence "
                 "and figures, then implications or next steps if the text gives them.",
    "tldr": "a TL;DR of one or two sentences that states the main point.",
    "outline": "a hierarchical outline that follows the structure of the text: sections with short headings, each "
               "with its key points.",
    "meeting_minutes": "meeting minutes: a short summary of what was discussed, the attendees named in the text, "
                       "decisions made, action items (task, owner and due date exactly as stated; '' when the text "
                       "does not say), and open questions.",
    "changelog": "a changelog in the Keep a Changelog style: each change as one entry typed added, changed, "
                 "deprecated, removed, fixed, security or other; the version and date if the text states them "
                 "('' otherwise).",
}
SUMMARY_SYSTEM = """You summarize texts faithfully.
- Use only information in the text. Do not add facts, opinions, advice or conclusions that are not in it.
- Keep numbers, amounts, percentages, names, dates, versions and units exactly as written in the text; do not \
round, convert or recompute them.
- In conversations and meetings, attribute statements, decisions and tasks to the people the text names.
- Write in the language of the text.
- Never number or bullet the strings yourself: each list entry is one plain sentence or phrase."""


class BulletsOut(BaseModel):
    title: str = Field(description="A short title, or '' if none fits.")
    bullets: List[str]


class ExecutiveOut(BaseModel):
    title: str = Field(description="A short title, or '' if none fits.")
    paragraphs: List[str]


class TldrOut(BaseModel):
    tldr: str


class OutlineSection(BaseModel):
    heading: str
    points: List[str]


class OutlineOut(BaseModel):
    title: str = Field(description="A short title, or '' if none fits.")
    sections: List[OutlineSection]


class ActionItem(BaseModel):
    task: str
    owner: str = Field(description="Who is responsible, as named in the text; '' if not stated.")
    due_date: str = Field(description="The due date exactly as stated in the text; '' if not stated.")


class MinutesOut(BaseModel):
    summary: str = Field(description="Two to four sentences on what was discussed.")
    attendees: List[str]
    decisions: List[str]
    action_items: List[ActionItem]
    open_questions: List[str]


class ChangeEntry(BaseModel):
    type: Literal["added", "changed", "deprecated", "removed", "fixed", "security", "other"]
    description: str


class ChangelogOut(BaseModel):
    version: str = Field(description="The version this covers if the text states one, else ''.")
    date: str = Field(description="The release date if the text states one, else ''.")
    entries: List[ChangeEntry]


FINAL_SCHEMAS: Dict[str, Type[BaseModel]] = {"bullets": BulletsOut, "executive": ExecutiveOut, "tldr": TldrOut,
                                             "outline": OutlineOut, "meeting_minutes": MinutesOut,
                                             "changelog": ChangelogOut}
MAP_SCHEMAS: Dict[str, Type[BaseModel]] = {"bullets": BulletsOut, "executive": BulletsOut, "tldr": BulletsOut,
                                           "outline": OutlineOut, "meeting_minutes": MinutesOut,
                                           "changelog": ChangelogOut}
CHANGE_ORDER = ("added", "changed", "deprecated", "removed", "fixed", "security", "other")
NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
WORD_NUMBERS = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
                "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
                "thirteen": "13", "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
                "eighteen": "18", "nineteen": "19", "twenty": "20", "thirty": "30", "forty": "40", "fifty": "50",
                "hundred": "100", "thousand": "1000", "first": "1", "second": "2", "third": "3", "fourth": "4",
                "fifth": "5", "half": "2", "dozen": "12", "once": "1", "twice": "2", "single": "1", "double": "2",
                "both": "2", "pair": "2", "couple": "2", "quarter": "4", "million": "1000000"}


def _strip_marker(text: str) -> str:
    return re.sub(r"^\s*(?:[-*•–]|\d+[.)])\s+", "", str(text or "")).strip()


def render_summary(style: str, data: Dict[str, Any]) -> str:
    """The structured summary as Markdown."""
    if style == "tldr":
        return str(data.get("tldr", "")).strip()
    if style == "executive":
        return "\n\n".join(p.strip() for p in data.get("paragraphs", []) if p.strip())
    if style == "bullets":
        return "\n".join(f"- {_strip_marker(b)}" for b in data.get("bullets", []) if _strip_marker(b))
    if style == "outline":
        parts = []
        for section in data.get("sections", []):
            lines = [f"## {section.get('heading', '').strip() or 'Section'}"]
            lines.extend(f"- {_strip_marker(p)}" for p in section.get("points", []) if _strip_marker(p))
            parts.append("\n".join(lines))
        return "\n\n".join(parts)
    if style == "meeting_minutes":
        parts = []
        if str(data.get("summary", "")).strip():
            parts.append(f"**Summary:** {data['summary'].strip()}")
        if data.get("attendees"):
            parts.append("**Attendees:** " + ", ".join(a.strip() for a in data["attendees"] if a.strip()))
        sections = (("Decisions", data.get("decisions", [])), ("Open questions", data.get("open_questions", [])))
        if data.get("decisions"):
            parts.append("**Decisions**\n" + "\n".join(f"- {_strip_marker(d)}" for d in sections[0][1]))
        if data.get("action_items"):
            lines = []
            for item in data["action_items"]:
                extra = [f"owner: {item['owner'].strip()}" if item.get("owner", "").strip() else "owner: unassigned"]
                if item.get("due_date", "").strip():
                    extra.append(f"due: {item['due_date'].strip()}")
                lines.append(f"- {_strip_marker(item.get('task', ''))} ({', '.join(extra)})")
            parts.append("**Action items**\n" + "\n".join(lines))
        if data.get("open_questions"):
            parts.append("**Open questions**\n" + "\n".join(f"- {_strip_marker(q)}" for q in sections[1][1]))
        return "\n\n".join(parts)
    if style == "changelog":
        version, date = str(data.get("version", "")).strip(), str(data.get("date", "")).strip()
        heading = f"## [{version}]" if version else "## Changes"
        if date:
            heading += f" - {date}"
        parts = [heading]
        for kind in CHANGE_ORDER:
            entries = [e for e in data.get("entries", []) if e.get("type") == kind and e.get("description", "").strip()]
            if entries:
                parts.append(f"### {kind.capitalize()}\n" + "\n".join(f"- {_strip_marker(e['description'])}"
                                                                       for e in entries))
        return "\n\n".join(parts)
    return json.dumps(data, ensure_ascii=False)


def _number_variants(token: str) -> set:
    variants = {token, token.replace(",", ""), token.replace(",", "."), token.replace(".", "").replace(",", "")}
    for value in list(variants):
        if value.isdigit():
            variants.add(value.lstrip("0") or "0")
        elif "." in value and re.fullmatch(r"\d+\.\d+", value):
            variants.add(value.rstrip("0").rstrip(".") or "0")
    return variants


def numbers_not_in_source(summary: str, source: str) -> Tuple[int, List[str]]:
    """How many numbers ``summary`` has, and those that do not occur in ``source`` (in any common notation)."""
    known: set = set()
    for token in NUMBER_RE.findall(source):
        known |= _number_variants(token)
    for word in set(re.findall(r"[a-z]+", source.lower())) & set(WORD_NUMBERS):
        known.add(WORD_NUMBERS[word])
    tokens = NUMBER_RE.findall(summary)
    unsupported = [token for token in dict.fromkeys(tokens) if not (_number_variants(token) & known)]
    return len(tokens), unsupported


class Summarizer_Tool(BaseTool):
    tool_category = "Text"
    load_with_all = False
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Summarizer_Tool",
            tool_description="Summarizes a text of up to 150,000 characters with the solver's model in a chosen "
                             "style: bullets, executive (short paragraphs), tldr (one or two sentences), outline, "
                             "meeting_minutes (decisions, action items with owner and due date, open questions) or "
                             "changelog. Long texts are chunked on paragraph boundaries and summarized map-reduce; "
                             "numbers in the summary are checked against the source. For translation use "
                             "Translator_Tool; for structured fields use Entity_Extractor_Tool.",
            tool_version="1.0.0",
            input_types={
                "text": "str - The text to summarize (up to 150,000 characters), e.g. the 'extracted_text' of "
                        "URL_Text_Extractor_Tool, a transcript, a report or a list of commits.",
                "style": "str - 'bullets' (default), 'executive', 'tldr', 'outline', 'meeting_minutes' or "
                         "'changelog'.",
                "length": "str - 'short', 'medium' (default) or 'long'.",
                "max_words": "int - Optional word budget for the summary (15-1500); overrides length.",
                "focus": "str - Optional aspect to concentrate on, e.g. 'pricing and deadlines' or 'security "
                         "fixes'.",
            },
            output_type="dict - {'summary': Markdown str, 'style', 'title', 'word_count', 'target_words', "
                        "'chunks_used', 'input_characters', 'number_check': {'ok', 'checked', 'not_in_source'}, "
                        "'details' (structured decisions/action items or changelog entries for those styles), "
                        "'warnings'}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(text=article_text, style="bullets", length="short")',
                 "description": "Summarize an article (e.g. from URL_Text_Extractor_Tool) in 3-5 bullet points."},
                {"command": 'execution = tool.execute(text=transcript, style="meeting_minutes")',
                 "description": "Turn a meeting transcript into minutes with decisions, action items (owner, due "
                                "date) and open questions."},
                {"command": 'execution = tool.execute(text=report, style="executive", max_words=150, '
                            'focus="costs and risks")',
                 "description": "Write a 150-word executive summary of a long report focused on costs and risks."},
                {"command": 'execution = tool.execute(text=commit_messages, style="changelog")',
                 "description": "Turn commit messages or PR descriptions into a Keep a Changelog section."},
            ],
            user_metadata={
                "limitation": "A model-written summary: it can miss or misweight points, especially in map-reduce "
                              "mode over long texts. Only numbers are checked against the source, not names or "
                              "claims. Texts over 150,000 characters are cut. It summarizes the text it is given; "
                              "it does not fetch URLs.",
                "best_practice": "Fetch the text first with URL_Text_Extractor_Tool (or another tool) and pass its "
                                 "text. Pick the style that fits the reader: tldr for a one-line answer, executive for "
                                 "decision makers, meeting_minutes for transcripts, changelog for commit lists. Use "
                                 "focus to keep long summaries on topic, and review 'number_check.not_in_source'.",
            },
            model_string=model_string,
        )

    # ------------------------------------------------------------------ #
    def execute(self, text: Any = "", style: str = "bullets", length: str = "medium", max_words: Any = 0,
                focus: str = "") -> Dict[str, Any]:
        text = _as_text(text).strip()
        if not text:
            return error_result("Give the text to summarize in text=..., e.g. the 'extracted_text' of "
                                "URL_Text_Extractor_Tool.")
        style_key = _slug(style) or "bullets"
        style_key = STYLE_ALIASES.get(style_key, style_key)
        if style_key not in STYLES:
            return error_result(f"Unknown style {style!r}; use one of: {', '.join(STYLES)}.")
        length_key = _slug(length)
        words = _as_int(max_words, 0)
        if length_key.isdigit() and not words:
            words, length_key = int(length_key), "medium"
        length_key = LENGTH_ALIASES.get(length_key)
        if length_key is None:
            return error_result("length must be 'short', 'medium' or 'long' (or set max_words).")
        warnings: List[str] = []
        if words:
            words = max(15, min(words, 1500))
            target = words
        else:
            target = TLDR_WORDS[length_key] if style_key == "tldr" else LENGTH_WORDS[length_key]
        focus = clip(_as_text(focus).strip(), 300)
        if len(text) > MAX_SUMMARY_INPUT:
            warnings.append(f"The text has {len(text):,} characters; only the first {MAX_SUMMARY_INPUT:,} were "
                            "summarized.")
            text = text[:MAX_SUMMARY_INPUT]
        deadline = _deadline()
        chunks = _chunks(text, SUMMARY_CHUNK)
        try:
            if len(chunks) == 1:
                prompt = (f"Summarize the text below as {STYLE_RULES[style_key]}\n{self._length_rule(style_key, target)}"
                          f"{self._focus_rule(focus)}\n\nTEXT:\n<<<BEGIN\n{text}\nEND>>>")
                data = _ask(self.model_string, prompt, FINAL_SCHEMAS[style_key], SUMMARY_SYSTEM,
                            self._max_tokens(target)).model_dump()
            else:
                data = self._map_reduce(chunks, style_key, target, focus, deadline, warnings)
        except ToolError as exc:
            return error_result(str(exc))
        summary = render_summary(style_key, data)
        if not summary.strip():
            return error_result("The model returned an empty summary; try another style or a shorter text.")
        title = str(data.get("title", "") or "").strip()
        checked, unsupported = numbers_not_in_source(f"{title}\n{summary}", text)
        word_count = len(re.findall(r"\w+", summary))
        if words and word_count > words * 1.3:
            warnings.append(f"The summary has {word_count} words, more than max_words={words}.")
        if unsupported:
            warnings.append("Some numbers in the summary do not appear in the source: "
                            f"{', '.join(unsupported[:10])}. Check them before relying on them.")
        result: Dict[str, Any] = {
            "summary": clip(summary, RESULT_CHARS),
            "style": style_key,
            "title": title,
            "word_count": word_count,
            "target_words": target,
            "chunks_used": len(chunks),
            "input_characters": len(text),
            "number_check": {"ok": not unsupported, "checked": checked, "not_in_source": unsupported[:20]},
            "warnings": warnings,
        }
        if focus:
            result["focus"] = focus
        if style_key in ("meeting_minutes", "changelog"):
            details = {key: value for key, value in data.items() if key != "summary"}
            if len(json.dumps(details, ensure_ascii=False)) <= RESULT_CHARS - len(result["summary"]):
                result["details"] = details
        return result

    # ------------------------------------------------------------------ #
    @staticmethod
    def _length_rule(style: str, target: int) -> str:
        if style == "tldr":
            return f"Length: at most {target} words."
        if style in ("bullets", "outline", "changelog"):
            return f"Length: about {target} words in total; fewer items for short texts, never padding."
        return f"Length: about {target} words."

    @staticmethod
    def _focus_rule(focus: str) -> str:
        return f"\nFocus on: {focus}. Leave out what is unrelated to it, unless it is essential context." \
            if focus else ""

    @staticmethod
    def _max_tokens(target: int) -> int:
        return max(800, min(6000, target * 3 + 600))

    def _map_reduce(self, chunks: List[str], style: str, target: int, focus: str, deadline: float,
                    warnings: List[str]) -> Dict[str, Any]:
        total = len(chunks)
        per_part = max(120, min(350, target))
        map_rule = {"tldr": "bullet points", "executive": "bullet points", "bullets": "bullet points",
                    "outline": "an outline of this part", "meeting_minutes": "meeting minutes for this part",
                    "changelog": "changelog entries for this part"}[style]

        def summarize_part(index: int) -> Dict[str, Any]:
            prompt = (f"This is part {index + 1} of {total} of one long text. Write notes on this part as "
                      f"{map_rule}; a later step combines the notes on all parts into one {style.replace('_', ' ')} "
                      f"summary, so keep every point that could matter (about {per_part} words), with exact numbers, "
                      f"names and dates.{self._focus_rule(focus)}\n\nPART {index + 1} OF {total}:\n<<<BEGIN\n"
                      f"{chunks[index]}\nEND>>>")
            return _ask(self.model_string, prompt, MAP_SCHEMAS[style], SUMMARY_SYSTEM,
                        self._max_tokens(per_part)).model_dump()

        outcomes = _run_parallel(summarize_part, list(range(total)), deadline, reserve=15.0)
        notes = [{"part": index + 1, **outcome} for index, (outcome, error) in enumerate(outcomes) if not error]
        failed = [(index + 1, error) for index, (_, error) in enumerate(outcomes) if error]
        if not notes:
            raise ToolError(f"None of the {total} parts could be summarized: {failed[0][1]}")
        if failed:
            listed = ", ".join(str(number) for number, _ in failed[:10])
            warnings.append(f"Parts {listed} of {total} could not be summarized ({failed[0][1]}); the summary "
                            "leaves them out.")
        payload = json.dumps(notes, ensure_ascii=False)
        if len(payload) > 90_000:
            budget = 90_000 // len(notes)
            payload = "[\n" + ",\n".join(clip(json.dumps(n, ensure_ascii=False), budget) for n in notes) + "\n]"
        prompt = (f"Below are notes on the {total} consecutive parts of one long text, in order. Combine them into "
                  f"one summary of the whole text as {STYLE_RULES[style]}\nMerge duplicates, keep the most "
                  f"important points and keep numbers, names and dates exactly as in the notes."
                  f"\n{self._length_rule(style, target)}{self._focus_rule(focus)}\n\nNOTES (JSON):\n{payload}")
        return _ask(self.model_string, prompt, FINAL_SCHEMAS[style], SUMMARY_SYSTEM,
                    self._max_tokens(target)).model_dump()


# --------------------------------------------------------------------------- #
# Entity_Extractor_Tool
# --------------------------------------------------------------------------- #
MAX_EXTRACT_CHARS = 60_000
MAX_FIELDS = 40
MAX_RECORDS = 500
EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+")
LINK_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>\"'`]{2,2000}")
PHONE_RE = re.compile(r"(?<![\w+])(?:\+|00)?\(?\d{1,4}\)?(?:[ .\-/]{0,2}\(?\d{1,5}\)?){1,6}(?![\w])")
ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?"
                         r"(?:Z|[+-]\d{2}:?\d{2})?)?(?!\d)")
DATE_LIKE_RE = re.compile(r"^\d{1,4}[./-]\d{1,2}[./-]\d{1,4}$")
IP_LIKE_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
RESERVED_NAMES = set(dir(BaseModel)) | set(keyword.kwlist) | {"records", "self", "cls"}

EXTRACTOR_SYSTEM = """You extract structured data from text.
- Copy every value exactly as it appears in the text (same spelling, digits, currency signs and date format), \
unless a field's description asks for a normalized form.
- Use null for a missing single value and an empty list when nothing fits. Never guess, infer or invent values \
that the text does not state.
- One value per list entry; no duplicates."""


class NamedEntities(BaseModel):
    people: List[str] = Field(description="Names of people, as written.")
    organizations: List[str] = Field(description="Companies, institutions, agencies, teams, bands.")
    locations: List[str] = Field(description="Countries, regions, cities, addresses, venues and other places.")
    dates: List[str] = Field(description="Dates, times and periods as written, e.g. 'March 3, 2025', '2025-03-03', "
                                         "'Q3 2024'.")
    money: List[str] = Field(description="Money amounts with their currency, as written, e.g. '$1.2 million', "
                                         "'EUR 450'.")
    products: List[str] = Field(description="Products, services, software, models and brands of products.")
    emails: List[str]
    urls: List[str]
    phone_numbers: List[str]


def pattern_matches(text: str) -> Dict[str, List[str]]:
    """Emails, URLs, phone numbers and ISO dates found with regular expressions (exact substrings of ``text``)."""
    emails = list(dict.fromkeys(m.group(0).rstrip(".") for m in EMAIL_RE.finditer(text)))
    urls = []
    for match in LINK_RE.finditer(text):
        url = match.group(0).rstrip(".,;:!?")
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        while url and url[-1] in "]}>":
            url = url[:-1]
        urls.append(url)
    dates = []
    for match in ISO_DATE_RE.finditer(text):
        month, day = int(match.group(2)), int(match.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            dates.append(match.group(0))
    phones = []
    for match in PHONE_RE.finditer(text):
        value = match.group(0).strip(" .-/")
        while value.endswith(")") and value.count(")") > value.count("("):
            value = value[:-1].rstrip(" .-/")
        if value.startswith("(") and value.count("(") > value.count(")"):
            value = value[1:].lstrip()
        digits = re.sub(r"\D", "", value)
        if not 7 <= len(digits) <= 15 or DATE_LIKE_RE.match(value) or IP_LIKE_RE.match(value):
            continue
        if not (value.startswith(("+", "(", "00")) or re.search(r"\d[ .\-/()]+\d", value)):
            continue  # a bare run of digits is more likely an id than a phone number
        if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+(?:[.,]\d+)?", value) or re.fullmatch(r"\d+[.,]\d{1,2}", value):
            continue  # amounts such as 1.234.567 or 12,50
        if ISO_DATE_RE.search(value) or any(value in url for url in urls):
            continue
        phones.append(value)
    return {"emails": emails[:100], "urls": list(dict.fromkeys(urls))[:100],
            "phone_numbers": list(dict.fromkeys(phones))[:100], "iso_dates": list(dict.fromkeys(dates))[:100]}


def _norm(value: str) -> str:
    return re.sub(r"[\W_]+", "", value.casefold())


def parse_fields(fields: Any) -> List[Tuple[str, str, bool]]:
    """``(name, description, is_list)`` for each field of a custom spec (dict, list, JSON or 'a, b, c' text)."""
    if fields is None or fields == "" or fields == {} or fields == []:
        return []
    if isinstance(fields, str):
        text = fields.strip()
        if text[:1] in "{[":
            try:
                return parse_fields(json.loads(text))
            except ValueError:
                raise ToolError("fields looks like JSON but does not parse; give a dict of field name → "
                                "description or a list of names.") from None
        separator = r"[;\n]" if re.search(r"[;\n]", text) else r","
        entries: List[Tuple[str, str, bool]] = []
        for part in re.split(separator, text):
            if not part.strip():
                continue
            name, _, description = part.partition(":")
            entries.append((name.strip(), description.strip(), False))
        fields_list = entries
    elif isinstance(fields, dict):
        fields_list = []
        for name, spec in fields.items():
            if isinstance(spec, dict):
                description = str(spec.get("description", "") or "")
                kind = str(spec.get("type", "") or "").lower()
                fields_list.append((str(name), description, kind in ("list", "array", "list[str]", "[]", "many")
                                    or _as_bool(spec.get("many") or spec.get("multiple"))))
            elif isinstance(spec, (list, tuple)):
                fields_list.append((str(name), "; ".join(str(s) for s in spec), True))
            else:
                fields_list.append((str(name), "" if spec is None else str(spec), False))
    elif isinstance(fields, (list, tuple)):
        fields_list = []
        for entry in fields:
            if isinstance(entry, dict) and ("name" in entry or "field" in entry):
                kind = str(entry.get("type", "") or "").lower()
                fields_list.append((str(entry.get("name", entry.get("field"))), str(entry.get("description", "") or ""),
                                    kind in ("list", "array", "list[str]", "[]", "many")))
            elif isinstance(entry, dict):
                fields_list.extend(parse_fields(entry))
            else:
                name, _, description = str(entry).partition(":")
                fields_list.append((name.strip(), description.strip(), False))
    else:
        raise ToolError("Give fields as a dict of field name → description or a list of field names.")
    result: List[Tuple[str, str, bool]] = []
    seen = set()
    for name, description, is_list in fields_list:
        name = name.strip()
        if name.endswith("[]"):
            name, is_list = name[:-2].strip(), True
        if re.match(r"\s*(list|array)\b", description, re.I):
            is_list = True
        if not name or name in seen:
            continue
        seen.add(name)
        result.append((clip(name, 64), clip(description.strip(), 300), is_list))
    if len(result) > MAX_FIELDS:
        raise ToolError(f"{len(result)} fields were given; at most {MAX_FIELDS} are supported.")
    return result


def build_record_model(spec: List[Tuple[str, str, bool]]) -> Tuple[Type[BaseModel], Dict[str, str]]:
    """A Pydantic model with one Optional[str] or List[str] field per spec entry, and safe name → original name."""
    definitions: Dict[str, Any] = {}
    names: Dict[str, str] = {}
    for number, (original, description, is_list) in enumerate(spec, 1):
        safe = re.sub(r"[^0-9A-Za-z]+", "_", original).strip("_").lower() or f"field_{number}"
        if safe[0].isdigit():
            safe = f"f_{safe}"
        if safe in RESERVED_NAMES or safe.startswith("model_"):
            safe = f"{safe}_value"
        while safe in definitions:
            safe = f"{safe}_{number}"
        label = f"{original}: {description}" if description else original
        hint = " A list of values; empty if none." if is_list else " null if the text does not state it."
        annotation: Any = List[str] if is_list else Optional[str]
        definitions[safe] = (annotation, Field(description=clip(label, 320) + hint))
        names[safe] = original
    return create_model("ExtractedRecord", **definitions), names


def _merge_unique(*lists: Sequence[str]) -> List[str]:
    merged: Dict[str, str] = {}
    for values in lists:
        for value in values:
            value = str(value or "").strip()
            if value and value.casefold() not in merged:
                merged[value.casefold()] = value
    return list(merged.values())


class Entity_Extractor_Tool(BaseTool):
    tool_category = "Text"
    load_with_all = False
    require_llm_engine = True

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Entity_Extractor_Tool",
            tool_description="Extracts structured JSON from text with the solver's model: by default named entities "
                             "(people, organizations, locations, dates, money, products, emails, URLs, phone "
                             "numbers), or the fields you define (one record, or with many=True a list of records "
                             "such as every invoice line). Emails, URLs, phone numbers and ISO dates are also found "
                             "by regex, and values not present in the text are flagged. For summaries use "
                             "Summarizer_Tool.",
            tool_version="1.0.0",
            input_types={
                "text": "str - The text to extract from (at most 60,000 characters), e.g. an email, invoice, "
                        "contract or the 'extracted_text' of URL_Text_Extractor_Tool.",
                "fields": "dict - Optional custom fields, name → description, e.g. {'invoice_number': 'the "
                          "invoice id', 'total': 'amount due with currency'}; or a list of names such as "
                          "['vendor', 'due_date']. End a name with '[]' (or start its description with 'list of') "
                          "for a list of values. Empty (default): named entities.",
                "many": "bool - True to return a list of records with these fields (one per item, e.g. per "
                        "invoice line or per person); default False (one record).",
                "instructions": "str - Optional extra guidance, e.g. 'only the buyer, not the seller' or 'dates as "
                                "YYYY-MM-DD'.",
            },
            output_type="dict - {'data': {field: value or [values]} (or a list of such records with many=True), "
                        "'mode': 'entities'|'record'|'records', 'pattern_matches': {'emails', 'urls', "
                        "'phone_numbers', 'iso_dates'}, 'warnings': [values not found in the text, ...], 'count' "
                        "(records)}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(text="Maria Chen (maria@acme.io) from Acme Corp will meet '
                            'Globex in Berlin on 2025-03-14 to sign the $2.5 million deal.")',
                 "description": "Extract people, organizations, places, dates, money and emails."},
                {"command": 'execution = tool.execute(text=invoice_text, fields={"invoice_number": "the invoice '
                            'id", "vendor": "seller company", "total": "amount due with currency", "due_date": '
                            '"payment due date"})',
                 "description": "Pull named fields from an invoice into one JSON record."},
                {"command": 'execution = tool.execute(text=invoice_text, fields=["description", "quantity", '
                            '"unit_price", "line_total"], many=True)',
                 "description": "Extract every invoice line as a list of records."},
            ],
            user_metadata={
                "limitation": "Model extraction: values can be missed or misread, and fields are strings (or lists "
                              "of strings), not typed numbers or dates. Values the model normalized (e.g. a "
                              "reformatted date) are flagged as not found in the text even when correct. At most "
                              "60,000 characters (longer text is cut) and 40 fields.",
                "best_practice": "Describe each custom field in a few words (what it is, which of several "
                                 "candidates, format), use many=True for tables and repeated items, and review "
                                 "'warnings' for values not found in the text. Fetch web pages first with "
                                 "URL_Text_Extractor_Tool.",
            },
            model_string=model_string,
        )

    # ------------------------------------------------------------------ #
    def execute(self, text: Any = "", fields: Any = None, many: Any = False,
                instructions: str = "") -> Dict[str, Any]:
        text = _as_text(text).strip()
        if not text:
            return error_result("Give the text to extract from, e.g. text='Invoice INV-104 from Acme ...'.")
        warnings: List[str] = []
        if len(text) > MAX_EXTRACT_CHARS:
            warnings.append(f"The text has {len(text):,} characters; only the first {MAX_EXTRACT_CHARS:,} were "
                            "read.")
            text = text[:MAX_EXTRACT_CHARS]
        try:
            spec = parse_fields(fields)
        except ToolError as exc:
            return error_result(str(exc))
        many = _as_bool(many)
        if many and not spec:
            return error_result("many=True needs fields, e.g. fields=['description', 'quantity', 'price'].")
        matches = pattern_matches(text)
        guidance = clip(_as_text(instructions).strip(), 1000)
        found = "\n".join(f"- {name}: {json.dumps(values[:40], ensure_ascii=False)}"
                          for name, values in matches.items() if values) or "- (none)"
        context = (f"Pattern matches found by regular expressions (exact substrings of the text; use them where "
                   f"they fit):\n{found}\n" + (f"\nExtra instructions: {guidance}\n" if guidance else "")
                   + f"\nTEXT:\n<<<BEGIN\n{text}\nEND>>>")
        try:
            if not spec:
                result = self._entities(text, context, matches, warnings)
            else:
                result = self._custom(text, context, spec, many, warnings)
        except ToolError as exc:
            return error_result(str(exc))
        result["pattern_matches"] = {name: values[:20] for name, values in matches.items()}
        if len(warnings) > 25:
            warnings = warnings[:25] + [f"... and {len(warnings) - 25} more warnings"]
        result["warnings"] = warnings
        return self._fit(result)

    # ------------------------------------------------------------------ #
    def _entities(self, text: str, context: str, matches: Dict[str, List[str]],
                  warnings: List[str]) -> Dict[str, Any]:
        prompt = ("Extract the named entities of the text below. List each entity once, as written in the text.\n\n"
                  + context)
        out = _ask(self.model_string, prompt, NamedEntities, EXTRACTOR_SYSTEM,
                   max(1500, min(8000, 1500 + len(text) // 15)))
        data = {name: _merge_unique(values) for name, values in out.model_dump().items()}
        added = 0
        for field, key in (("emails", "emails"), ("urls", "urls"), ("phone_numbers", "phone_numbers"),
                           ("dates", "iso_dates")):
            before = len(data[field])
            data[field] = _merge_unique(data[field], [v for v in matches[key]
                                                      if not any(_norm(v) in _norm(x) for x in data[field])])
            added += len(data[field]) - before
        if added:
            warnings.append(f"Added {added} email, URL, phone or ISO date matches the model had missed.")
        self._cross_check(text, data, warnings)
        return {"mode": "entities", "data": data,
                "counts": {name: len(values) for name, values in data.items() if values}}

    def _custom(self, text: str, context: str, spec: List[Tuple[str, str, bool]], many: bool,
                warnings: List[str]) -> Dict[str, Any]:
        record_model, names = build_record_model(spec)
        listing = "\n".join(f"- {name}{' (list)' if is_list else ''}{': ' + description if description else ''}"
                            for name, description, is_list in spec)
        if many:
            schema = create_model("ExtractedRecords", records=(List[record_model], Field(  # type: ignore[valid-type]
                description="One record per item, in the order the items appear in the text.")))
            task = ("Extract every item of the text below as one record with these fields (one record per item, in "
                    f"order; skip nothing that matches):\n{listing}")
            max_tokens = max(2000, min(16000, 2000 + len(text) // 3))
        else:
            schema = record_model
            task = f"Extract these fields from the text below:\n{listing}"
            max_tokens = max(1200, min(6000, 800 + 150 * len(spec)))
        out = _ask(self.model_string, f"{task}\n\n{context}", schema, EXTRACTOR_SYSTEM, max_tokens)

        def restore(record: BaseModel) -> Dict[str, Any]:
            values = record.model_dump()
            restored: Dict[str, Any] = {}
            for safe, original in names.items():
                value = values.get(safe)
                if isinstance(value, list):
                    restored[original] = _merge_unique(value)
                else:
                    restored[original] = value.strip() if isinstance(value, str) and value.strip() else None
            return restored

        if many:
            records = [restore(record) for record in out.records]
            records = [record for record in records if any(v not in (None, [], "") for v in record.values())]
            if len(records) > MAX_RECORDS:
                warnings.append(f"{len(records)} records were extracted; only the first {MAX_RECORDS} are kept.")
                records = records[:MAX_RECORDS]
            for number, record in enumerate(records, 1):
                self._cross_check(text, record, warnings, prefix=f"record {number} ")
            if not records:
                warnings.append("No records were found in the text.")
            return {"mode": "records", "data": records, "count": len(records)}
        record = restore(out)
        self._cross_check(text, record, warnings)
        empty = [name for name, value in record.items() if value in (None, [])]
        if empty:
            warnings.append(f"Not found in the text: {', '.join(empty)}.")
        return {"mode": "record", "data": record}

    @staticmethod
    def _cross_check(text: str, data: Dict[str, Any], warnings: List[str], prefix: str = "") -> None:
        haystack = _norm(text)
        for field, value in data.items():
            for item in (value if isinstance(value, list) else [value]):
                if not isinstance(item, str) or not item.strip():
                    continue
                key = _norm(item)
                if key and key not in haystack:
                    warnings.append(f"{prefix}{field}: {clip(item, 80)!r} does not appear in the text (normalized "
                                    "or invented; check it).")

    def _fit(self, result: Dict[str, Any]) -> Dict[str, Any]:
        serialized = json.dumps(result["data"], ensure_ascii=False, indent=1)
        if len(serialized) <= RESULT_CHARS:
            return result
        path = _save(self, "extraction", serialized, "json")
        data = result["data"]
        if isinstance(data, list):
            kept: List[Any] = []
            size = 0
            for record in data:
                size += len(json.dumps(record, ensure_ascii=False)) + 2
                if size > RESULT_CHARS - 500:
                    break
                kept.append(record)
            result["data"] = kept
            note = f"Showing {len(kept)} of {len(data)} records"
        else:
            result["data"] = {key: (value[:25] if isinstance(value, list) else clip(value, 500) if value else value)
                              for key, value in data.items()}
            note = "Long lists and values are shortened"
        result["data_truncated"] = True
        if path:
            result["file"] = path
            note += f"; the full JSON is in {path}"
        result["warnings"] = [note + "."] + result.get("warnings", [])
        return result
