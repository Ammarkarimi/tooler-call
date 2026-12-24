"""Local text analysis tools: statistics and readability, keyword extraction, and Markdown/HTML conversion.

Everything runs in-process with the standard library and BeautifulSoup (``html.parser``); no network and no key.
Input is capped at 500,000 characters (longer input is cut, with a note). Readability formulas, syllable counts and
the passive-voice/adverb hints are English heuristics: good for comparing texts, not exact linguistics.
"""

from __future__ import annotations

import hashlib
import html
import math
import os
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from ..base import BaseTool
from ._common import clip, error_result

MAX_INPUT = 500_000
INLINE_LIMIT = 7000  # longer converted output is also saved to a file

STOPWORDS = frozenset("""
a about above after again against all almost also although am among an and any are aren't as at be because been
before being below between both but by can can't cannot could couldn't did didn't do does doesn't doing don't down
during each either else enough etc even ever every few for from further get gets got had hadn't has hasn't have
haven't having he he'd he'll he's her here here's hers herself him himself his how how's however i i'd i'll i'm i've
if in into is isn't it it's its itself just let's like may me might more most much must mustn't my myself neither
never no nor not now of off often on once one only or other others otherwise ought our ours ourselves out over own
per perhaps quite rather really same says shall she she'd she'll she's should shouldn't since so some still such than
that that's the their theirs them themselves then there there's therefore these they they'd they'll they're they've
this those though through thus to too under until up upon us very via was wasn't we we'd we'll we're we've were
weren't what what's whatever when where where's whether which while who who's whom whose why will with within without
won't would wouldn't yet you you'd you'll you're you've your yours yourself yourselves
""".split())

_WORD_RE = re.compile(r"[^\W_]+(?:['\u2019\-][^\W_]+)*")
_ABBREV_RE = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|Mt|vs|etc|Inc|Ltd|Co|Corp|No|Fig|Vol|approx|dept|"
                        r"e\.g|i\.e|U\.S|a\.m|p\.m)\.", re.I)
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?\u2026][\"'\u201d\u2019)\]])\s+|(?<=[.!?\u2026])\s+|\n\s*\n")


def _cap(text: Any) -> Tuple[str, Optional[str]]:
    text = "" if text is None else str(text)
    if len(text) > MAX_INPUT:
        return text[:MAX_INPUT], f"Input was cut to the first {MAX_INPUT:,} characters."
    return text, None


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def _words(text: str) -> List[str]:
    return [w.replace("\u2019", "'") for w in _WORD_RE.findall(text)]


def _sentences(text: str) -> List[str]:
    protected = _ABBREV_RE.sub(lambda m: m.group(0).replace(".", "\x01"), text)
    parts = (p.strip().replace("\x01", ".") for p in _SENT_SPLIT_RE.split(protected))
    return [re.sub(r"\s+", " ", p) for p in parts if p and _WORD_RE.search(p)]


def count_syllables(word: str) -> int:
    """English syllables by vowel groups with fixes for silent endings and common vowel splits."""
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return 0
    if len(w) <= 3:
        return 1
    w = re.sub(r"([^aeiouy])ely$", r"\1ly", w)
    w = re.sub(r"(?:(?<=[^aeiouytd])ed|(?<=[^aeiouylsxzcgh])es|(?<=[^aeiouyl])e)$", "", w)
    w = re.sub(r"^y", "", w)
    count = len(re.findall(r"[aeiouy]+", w))
    count += len(re.findall(r"[^cgtsxq]i(?:a|ou)|[^cgtsx]io|[^gq]ua|[^aeiou]ism$", w))
    return max(1, count)


def _grade_label(grade: float) -> str:
    if grade < 6:
        return "elementary school"
    if grade < 9:
        return "middle school"
    if grade < 13:
        return "high school"
    if grade < 17:
        return "college"
    return "graduate level"


def _flesch_label(score: float) -> str:
    for limit, label in ((90, "very easy (5th grade)"), (80, "easy (6th grade)"), (70, "fairly easy (7th grade)"),
                         (60, "plain English (8th-9th grade)"), (50, "fairly difficult (10th-12th grade)"),
                         (30, "difficult (college)")):
        if score >= limit:
            return label
    return "very difficult (college graduate)"


def _dale_chall_label(score: float) -> str:
    for limit, label in ((5, "grade 4 and below"), (6, "grades 5-6"), (7, "grades 7-8"), (8, "grades 9-10"),
                         (9, "grades 11-12"), (10, "college")):
        if score < limit:
            return label
    return "college graduate"


def _mtld(tokens: List[str], threshold: float = 0.72) -> float:
    def one_pass(seq: List[str]) -> float:
        factors, types, count = 0.0, set(), 0
        for token in seq:
            count += 1
            types.add(token)
            if len(types) / count <= threshold:
                factors, types, count = factors + 1, set(), 0
        if count:
            factors += (1 - len(types) / count) / (1 - threshold)
        return len(seq) / factors if factors else float(len(seq))
    return (one_pass(tokens) + one_pass(tokens[::-1])) / 2


def _duration(minutes: float) -> str:
    seconds = int(round(minutes * 60))
    return f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"


_IRREGULAR = ("made done seen given taken built found held told sent written shown paid kept left brought bought "
              "caught taught thought put set cut hit read known grown thrown drawn won lost chosen spoken broken "
              "stolen driven eaten forgotten hidden beaten born worn torn sold led")
_PASSIVE_RE = re.compile(r"\b(?:am|is|are|was|were|be|been|being|get|gets|got|gotten)\s+(?:(?:not|never|also|"
                         r"often|always|being|\w+ly)\s+)?(\w+(?:ed|en)|" + "|".join(_IRREGULAR.split()) + r")\b",
                         re.I)
_NOT_PARTICIPLE = frozenset("often open even seven eleven happen listen then when ten men women children garden "
                            "kitchen token golden wooden sudden heaven oxygen citizen between need indeed speed seed "
                            "feed bleed proceed exceed succeed red bed shed hundred sacred naked wicked interested "
                            "tired excited pleased concerned able kitten".split())
_NOT_ADVERB = frozenset("only family reply early likely unlikely daily weekly monthly yearly holy ugly supply apply rely "
                        "italy july belly bully jelly silly friendly lovely lonely lively costly elderly orderly ally "
                        "rally tally assembly anomaly butterfly melancholy multiply imply comply jolly folly holly "
                        "curly oily hilly chilly deadly worldly manly fly sly ply".split())


class Text_Statistics_Tool(BaseTool):
    tool_category = "Text"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Text_Statistics_Tool",
            tool_description="Measures an English text locally: character/word/sentence/paragraph/syllable counts, "
                             "reading and speaking time, readability scores (Flesch Reading Ease, Flesch-Kincaid, "
                             "Gunning Fog, SMOG, Coleman-Liau, ARI, approximate Dale-Chall) with interpretation, "
                             "lexical diversity, longest sentences, passive-voice/adverb hints and the most frequent "
                             "content words. For keyphrases and comparing texts use Keyword_Extractor_Tool.",
            tool_version="1.0.0",
            input_types={
                "text": "str - The text to analyse (plain text or light Markdown; up to 500,000 characters).",
                "top_n": "int - How many frequent words and longest sentences to list (default 10, at most 50).",
                "reading_wpm": "int - Reading speed in words per minute (default 238, average adult silent reading).",
                "speaking_wpm": "int - Speaking speed in words per minute (default 150).",
            },
            output_type="dict - {'counts': {...}, 'averages': {...}, 'time': {...}, 'readability': {...}, "
                        "'lexical_diversity': {...}, 'longest_sentences': [...], 'style_hints': {...}, "
                        "'top_words': [...]}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(text="The quick brown fox jumps over the lazy dog. '
                            'It was seen by the farmer.")',
                 "description": "Readability, counts and style hints for a short text."},
                {"command": 'execution = tool.execute(text=essay_text, top_n=5, reading_wpm=200)',
                 "description": "Analyse an essay with a slower reading speed and the top 5 words."},
            ],
            user_metadata={
                "limitation": "English heuristics: syllables, sentence splits, passive voice and adverbs are "
                              "approximate; Dale-Chall uses 3+ syllable content words instead of the official word "
                              "list; SMOG needs about 30 sentences to be meaningful. Code and tables skew results.",
                "best_practice": "Pass prose without code blocks. Compare scores between drafts rather than reading "
                                 "one score as exact; use the consensus grade as the headline figure.",
            },
        )

    def execute(self, text: str = "", top_n: int = 10, reading_wpm: int = 238, speaking_wpm: int = 150
                ) -> Dict[str, Any]:
        text, note = _cap(text)
        words = _words(text)
        if not words:
            return error_result("Give some text with words to analyse, e.g. text='The cat sat on the mat.'")
        top_n = _int(top_n, 10, 1, 50)
        reading_wpm = _int(reading_wpm, 238, 50, 1000)
        speaking_wpm = _int(speaking_wpm, 150, 50, 400)
        sentences = _sentences(text) or [text.strip()]
        paragraphs = [p for p in re.split(r"\n\s*\n", text) if _WORD_RE.search(p)]
        lower = [w.lower() for w in words]
        syllables = [count_syllables(w) for w in words]
        n_words, n_sent = len(words), max(1, len(sentences))
        n_syl = sum(syllables)
        letters = sum(1 for ch in text if ch.isalpha())
        poly = sum(1 for s in syllables if s >= 3)
        complex_words = sum(1 for w, s in zip(words, syllables, strict=True) if s >= 3 and "-" not in w and not (
            re.search(r"(?:es|ed|ing)$", w.lower()) and count_syllables(re.sub(r"(?:es|ed|ing)$", "", w)) < 3))
        difficult = sum(1 for w, s in zip(lower, syllables, strict=True) if s >= 3 and w not in STOPWORDS)
        wps, spw = n_words / n_sent, n_syl / n_words
        chars_word = sum(len(w) for w in words) / n_words
        fre = 206.835 - 1.015 * wps - 84.6 * spw
        fk = 0.39 * wps + 11.8 * spw - 15.59
        fog = 0.4 * (wps + 100 * complex_words / n_words)
        smog = 1.043 * math.sqrt(poly * 30 / n_sent) + 3.1291
        cli = 0.0588 * (letters / n_words * 100) - 0.296 * (n_sent / n_words * 100) - 15.8
        ari = 4.71 * (letters / n_words) + 0.5 * wps - 21.43
        pdw = 100 * difficult / n_words
        dale = 0.1579 * pdw + 0.0496 * wps + (3.6365 if pdw > 5 else 0)
        grades = sorted([fk, fog, smog, cli, ari])
        consensus = grades[2]

        def grade(value: float) -> Dict[str, Any]:
            return {"score": round(value, 1), "interpretation": f"US grade {max(value, 0):.1f} "
                                                                f"({_grade_label(value)})"}

        readability = {
            "flesch_reading_ease": {"score": round(fre, 1), "interpretation": _flesch_label(fre)},
            "flesch_kincaid_grade": grade(fk),
            "gunning_fog": grade(fog),
            "smog": dict(grade(smog), **({"note": "SMOG is calibrated for 30+ sentences."} if n_sent < 30 else {})),
            "coleman_liau": grade(cli),
            "automated_readability_index": grade(ari),
            "dale_chall_approx": {"score": round(dale, 1), "interpretation": _dale_chall_label(dale),
                                  "difficult_words": difficult,
                                  "note": "Difficult words approximated as content words of 3+ syllables."},
            "consensus_grade": round(consensus, 1),
            "summary": f"Reads at about US grade {max(consensus, 0):.0f} ({_grade_label(consensus)}); Flesch "
                       f"{fre:.0f} = {_flesch_label(fre)}.",
        }
        counts = Counter(lower)
        passive = [m.group(0) for m in _PASSIVE_RE.finditer(text) if m.group(1).lower() not in _NOT_PARTICIPLE]
        adverbs = Counter(w for w in lower if len(w) > 4 and w.endswith("ly") and w not in _NOT_ADVERB)
        content = Counter(w for w in lower if w not in STOPWORDS and len(w) > 1 and not w.isdigit())
        longest = sorted(sentences, key=lambda s: len(_WORD_RE.findall(s)), reverse=True)[:min(top_n, 5)]
        result: Dict[str, Any] = {
            "counts": {"characters": len(text), "characters_no_spaces": len(re.sub(r"\s", "", text)),
                       "letters": letters, "words": n_words, "unique_words": len(counts), "sentences": n_sent,
                       "paragraphs": max(1, len(paragraphs)), "syllables": n_syl, "polysyllabic_words": poly},
            "averages": {"words_per_sentence": round(wps, 1), "characters_per_word": round(chars_word, 2),
                         "syllables_per_word": round(spw, 2),
                         "sentences_per_paragraph": round(n_sent / max(1, len(paragraphs)), 1)},
            "time": {"reading": _duration(n_words / reading_wpm), "reading_minutes": round(n_words / reading_wpm, 2),
                     "speaking": _duration(n_words / speaking_wpm),
                     "speaking_minutes": round(n_words / speaking_wpm, 2),
                     "reading_wpm": reading_wpm, "speaking_wpm": speaking_wpm},
            "readability": readability,
            "lexical_diversity": {"type_token_ratio": round(len(counts) / n_words, 3), "mtld": round(_mtld(lower), 1),
                                  "hapax_legomena": sum(1 for c in counts.values() if c == 1),
                                  "note": "TTR falls as texts get longer; MTLD is length-robust but needs ~100+ "
                                          "words."},
            "longest_sentences": [{"words": len(_WORD_RE.findall(s)), "text": clip(s, 300)} for s in longest],
            "style_hints": {
                "passive_voice": {"count": len(passive), "examples": [clip(p, 80) for p in passive[:5]]},
                "adverbs": {"count": sum(adverbs.values()),
                            "most_common": [{"word": w, "count": c} for w, c in adverbs.most_common(5)]},
                "note": "Approximate pattern matches (be/get + participle; words ending in -ly); review by hand.",
            },
            "top_words": [{"word": w, "count": c} for w, c in content.most_common(top_n)],
        }
        if note:
            result["note"] = note
        return result


# --------------------------------------------------------------------------- #
# Keywords
# --------------------------------------------------------------------------- #
def _cv(word: str) -> str:
    out: List[str] = []
    for i, ch in enumerate(word):
        out.append("v" if ch in "aeiou" or (ch == "y" and i > 0 and out[-1] == "c") else "c")
    return "".join(out)


def _measure(word: str) -> int:
    return len(re.findall(r"v+c+", _cv(word)))


_STEP2 = (("ational", "ate"), ("tional", "tion"), ("ization", "ize"), ("ation", "ate"), ("ator", "ate"),
          ("izer", "ize"), ("iveness", "ive"), ("fulness", "ful"), ("ousness", "ous"), ("biliti", "ble"),
          ("aliti", "al"), ("iviti", "ive"), ("enci", "ence"), ("anci", "ance"), ("alli", "al"), ("entli", "ent"),
          ("ousli", "ous"), ("eli", "e"), ("icate", "ic"), ("ative", ""), ("alize", "al"), ("iciti", "ic"),
          ("ical", "ic"), ("ful", ""), ("ness", ""))
_STEP4 = ("ement", "ment", "ance", "ence", "able", "ible", "ant", "ent", "ism", "ate", "iti", "ous", "ive", "ize",
          "ion", "al", "er", "ic")


def stem(word: str) -> str:
    """A compact Porter stemmer (steps 1-5, common suffixes) for grouping word forms."""
    w = word.lower()
    if len(w) <= 3 or not w.isalpha():
        return w
    for suffix, repl in (("sses", "ss"), ("ies", "i"), ("ss", "ss"), ("s", "")):
        if w.endswith(suffix):
            w = w[: len(w) - len(suffix)] + repl
            break
    if w.endswith("eed"):
        if _measure(w[:-3]) > 0:
            w = w[:-1]
    else:
        for suffix in ("ed", "ing"):
            base = w[: -len(suffix)]
            if w.endswith(suffix) and "v" in _cv(base):
                w = base
                if w.endswith(("at", "bl", "iz")):
                    w += "e"
                elif len(w) > 1 and w[-1] == w[-2] and w[-1] not in "lsz":
                    w = w[:-1]
                elif _measure(w) == 1 and _cv(w).endswith("cvc") and w[-1] not in "wxy":
                    w += "e"
                break
    if w.endswith("y") and "v" in _cv(w[:-1]):
        w = w[:-1] + "i"
    for suffix, repl in _STEP2:
        if w.endswith(suffix):
            if _measure(w[: -len(suffix)]) > 0:
                w = w[: -len(suffix)] + repl
            break
    for suffix in _STEP4:
        if w.endswith(suffix):
            base = w[: -len(suffix)]
            if _measure(base) > 1 and (suffix != "ion" or base.endswith(("s", "t"))):
                w = base
            break
    if w.endswith("e") and (_measure(w[:-1]) > 1 or (_measure(w[:-1]) == 1 and not (
            _cv(w[:-1]).endswith("cvc") and w[-2] not in "wxy"))):
        w = w[:-1]
    if w.endswith("ll") and _measure(w) > 1:
        w = w[:-1]
    return w


_FRAGMENT_RE = re.compile(r"[.,;:!?()\[\]{}\"\u201c\u201d\n\t|/\\]+|\s[-\u2013\u2014]+\s")


def _content(token: str) -> bool:
    return len(token) > 1 and token not in STOPWORDS and not token.replace("-", "").replace("'", "").isdigit()


def _fragments(text: str) -> List[List[str]]:
    return [[w.lower() for w in _words(f)] for f in _FRAGMENT_RE.split(text)]


def _group(tokens: List[str], use_stem: bool) -> Tuple[Counter, Dict[str, Counter]]:
    """Counts of content terms (by stem when ``use_stem``) and the surface forms seen for each key."""
    counts: Counter = Counter()
    forms: Dict[str, Counter] = {}
    for token in tokens:
        if not _content(token):
            continue
        key = stem(token) if use_stem else token
        counts[key] += 1
        forms.setdefault(key, Counter())[token] += 1
    return counts, forms


def _label(key: str, forms: Dict[str, Counter]) -> str:
    return forms[key].most_common(1)[0][0] if key in forms else key


def rake(text: str, top_n: int = 10, max_words: int = 5) -> List[Dict[str, Any]]:
    phrases: List[Tuple[str, ...]] = []
    for fragment in _fragments(text):
        run: List[str] = []
        for token in fragment + [""]:
            if token and _content(token):
                run.append(token)
                continue
            if run and len(run) <= max_words:
                phrases.append(tuple(run))
            run = []
    freq: Counter = Counter()
    degree: Counter = Counter()
    for phrase in phrases:
        for token in phrase:
            freq[token] += 1
            degree[token] += len(phrase) - 1
    word_score = {t: (degree[t] + freq[t]) / freq[t] for t in freq}
    occurrences = Counter(phrases)
    ranked = sorted(occurrences, key=lambda p: (-sum(word_score[t] for t in p), -occurrences[p]))
    return [{"phrase": " ".join(p), "score": round(sum(word_score[t] for t in p), 2), "count": occurrences[p]}
            for p in ranked[:top_n]]


def _ngrams(text: str, n_max: int, top_n: int) -> Dict[str, List[Dict[str, Any]]]:
    counters = {n: Counter() for n in range(1, n_max + 1)}
    for fragment in _fragments(text):
        for n in counters:
            for i in range(len(fragment) - n + 1):
                gram = fragment[i:i + n]
                if _content(gram[0]) and _content(gram[-1]):
                    counters[n][" ".join(gram)] += 1
    return {str(n): [{"ngram": g, "count": c} for g, c in counts.most_common(top_n) if n == 1 or c > 1]
            for n, counts in counters.items()}


def _as_list(value: Any) -> List[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = [value]
    return [str(v) for v in value if v is not None and str(v).strip()] if isinstance(value, (list, tuple)) else []


class Keyword_Extractor_Tool(BaseTool):
    tool_category = "Text"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Keyword_Extractor_Tool",
            tool_description="Extracts ranked keywords and keyphrases from text locally: RAKE phrases, TF-IDF "
                             "across several documents (term frequency without stopwords for one), top 1-3 word "
                             "n-grams, optional Porter stemming to group word forms; action='compare' measures "
                             "keyword overlap between two texts (Jaccard, cosine, shared and unique terms). For "
                             "readability and counts use Text_Statistics_Tool.",
            tool_version="1.0.0",
            input_types={
                "text": "str - The text to analyse (first text for action='compare'; up to 500,000 characters).",
                "documents": "list[str] - Optional further documents: with 2+ texts TF-IDF ranks what is "
                             "distinctive in each document.",
                "action": "str - 'extract' (default) or 'compare' (text vs other_text, or the first two documents).",
                "other_text": "str - The second text for action='compare'.",
                "methods": "str - For 'extract': comma list of 'rake', 'tfidf', 'ngrams' or 'all' (default).",
                "top_n": "int - Results per list (default 10, at most 50).",
                "ngram_max": "int - Longest n-gram to count, 1-3 (default 3).",
                "stem": "bool - Group word forms by stem, e.g. 'run', 'running', 'runs' (default False).",
            },
            output_type="dict - extract: {'rake': [{'phrase','score','count'}], 'tfidf' or 'term_frequency': [...], "
                        "'ngrams': {'1': [...], '2': [...], '3': [...]}}; compare: {'jaccard_vocabulary', "
                        "'jaccard_top_keywords', 'cosine_similarity', 'shared', 'only_in_first', 'only_in_second'}; "
                        "{'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(text=article_text, top_n=8)',
                 "description": "RAKE keyphrases, frequent terms and n-grams of one article."},
                {"command": 'execution = tool.execute(documents=[doc_a, doc_b, doc_c], methods="tfidf", stem=True)',
                 "description": "Distinctive terms of each document by TF-IDF, grouping word forms."},
                {"command": 'execution = tool.execute(action="compare", text=resume_text, other_text=job_ad_text)',
                 "description": "Keyword overlap between a resume and a job ad."},
            ],
            user_metadata={
                "limitation": "Statistical and English-only (stopword list, stemmer); no semantics, so synonyms "
                              "do not match. TF-IDF needs several documents to be meaningful.",
                "best_practice": "Use RAKE for keyphrases of one text, TF-IDF with 3+ documents, and stem=True when "
                                 "comparing texts that use different word forms.",
            },
        )

    def execute(self, text: str = "", documents: Optional[List[str]] = None, action: str = "extract",
                other_text: str = "", methods: str = "all", top_n: int = 10, ngram_max: int = 3,
                stem: bool = False) -> Dict[str, Any]:
        top_n = _int(top_n, 10, 1, 50)
        ngram_max = _int(ngram_max, 3, 1, 3)
        use_stem = _bool(stem)
        docs = ([text] if str(text or "").strip() else []) + _as_list(documents)[:50]
        notes: List[str] = []
        budget = MAX_INPUT
        capped: List[str] = []
        for doc in docs:
            if budget <= 0:
                notes.append("Documents beyond 500,000 characters in total were skipped.")
                break
            capped.append(doc[:budget])
            budget -= len(capped[-1])
        docs = capped
        action = (action or "extract").strip().lower()
        if action == "compare":
            if str(other_text or "").strip():
                docs = docs[:1] + [str(other_text)[:MAX_INPUT]]
            if len(docs) < 2:
                return error_result("For action='compare' give text and other_text (or two documents).")
            result = self._compare(docs[0], docs[1], use_stem, top_n)
        elif action == "extract":
            if not docs or not any(_WORD_RE.search(d) for d in docs):
                return error_result("Give text (or documents) with words to extract keywords from.")
            wanted = {m.strip().lower() for m in str(methods or "all").split(",") if m.strip()}
            if not wanted or "all" in wanted:
                wanted = {"rake", "tfidf", "ngrams"}
            unknown = wanted - {"rake", "tfidf", "ngrams", "tf"}
            if unknown:
                return error_result(f"Unknown methods {sorted(unknown)}; use rake, tfidf, ngrams or all.")
            joined = "\n\n".join(docs)
            result = {"documents": len(docs)}
            if "rake" in wanted:
                result["rake"] = rake(joined, top_n)
            if wanted & {"tfidf", "tf"}:
                result.update(self._weights(docs, use_stem, top_n))
            if "ngrams" in wanted:
                result["ngrams"] = _ngrams(joined, ngram_max, top_n)
        else:
            return error_result("action must be 'extract' or 'compare'.")
        if notes:
            result["note"] = " ".join(notes)
        return result

    @staticmethod
    def _weights(docs: List[str], use_stem: bool, top_n: int) -> Dict[str, Any]:
        grouped = [_group([w.lower() for w in _words(d)], use_stem) for d in docs]
        if len(docs) == 1:
            counts, forms = grouped[0]
            total = sum(counts.values()) or 1
            return {"term_frequency": [dict({"term": _label(k, forms), "count": c, "frequency": round(c / total, 4)},
                                            **({"variants": sorted(forms[k])} if use_stem and len(forms[k]) > 1
                                               else {}))
                                       for k, c in counts.most_common(top_n)]}
        df: Counter = Counter()
        for counts, _ in grouped:
            df.update(counts.keys())
        n = len(docs)
        per_doc = []
        for index, (counts, forms) in enumerate(grouped[:20]):
            total = sum(counts.values()) or 1
            scores = {k: (c / total) * (math.log((1 + n) / (1 + df[k])) + 1) for k, c in counts.items()}
            ranked = sorted(scores, key=lambda k: -scores[k])[:top_n]
            per_doc.append({"document": index, "keywords": [
                {"term": _label(k, forms), "score": round(scores[k], 4), "count": counts[k], "in_documents": df[k]}
                for k in ranked]})
        return {"tfidf": per_doc, "tfidf_note": "Scores favour terms frequent in a document and rare in the others."}

    @staticmethod
    def _compare(first: str, second: str, use_stem: bool, top_n: int) -> Dict[str, Any]:
        (a, forms_a), (b, forms_b) = (_group([w.lower() for w in _words(t)], use_stem) for t in (first, second))
        if not a or not b:
            return error_result("Both texts need content words (not only stopwords) to compare.")
        forms = {k: forms_a.get(k, Counter()) + forms_b.get(k, Counter()) for k in set(a) | set(b)}
        shared = set(a) & set(b)
        top_a = {k for k, _ in a.most_common(25)}
        top_b = {k for k, _ in b.most_common(25)}
        dot = sum(a[k] * b[k] for k in shared)
        cosine = dot / (math.sqrt(sum(v * v for v in a.values())) * math.sqrt(sum(v * v for v in b.values())))
        jaccard = len(shared) / len(set(a) | set(b))
        level = "high" if cosine >= 0.6 else "moderate" if cosine >= 0.3 else "low"
        return {
            "jaccard_vocabulary": round(jaccard, 3),
            "jaccard_top_keywords": round(len(top_a & top_b) / len(top_a | top_b), 3),
            "cosine_similarity": round(cosine, 3),
            "interpretation": f"{level} keyword overlap ({len(shared)} shared of {len(set(a) | set(b))} terms)",
            "shared": [{"term": _label(k, forms), "count_first": a[k], "count_second": b[k]}
                       for k in sorted(shared, key=lambda k: -(a[k] + b[k]))[:top_n * 2]],
            "only_in_first": [{"term": _label(k, forms), "count": c} for k, c in a.most_common()
                              if k not in shared][:top_n],
            "only_in_second": [{"term": _label(k, forms), "count": c} for k, c in b.most_common()
                               if k not in shared][:top_n],
            "stemmed": use_stem,
        }


# =========================================================================== #
# Markdown <-> HTML
# =========================================================================== #
MAX_MARKUP = 200_000
_SPAN = 1000  # longest emphasis or code span the inline patterns look across
_FENCE_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})\s*([^`\s]*)[^`]*$")
_ATX_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_HR_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_QUOTE_RE = re.compile(r"^ {0,3}> ?")
_ITEM_RE = re.compile(r"^( *)([-*+]|\d{1,9}[.)])(?:([ \t]+)(.*)|$)")
_DELIM_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_REF_DEF_RE = re.compile(r"^ {0,3}\[([^\]]+)\]:\s*<?(\S+?)>?(?:\s+[\"'(](.*)[\"')])?\s*$")
_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(.{1,%d}?)(?<!`)\1(?!`)" % _SPAN, re.S)
_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")
_AUTOLINK_RE = re.compile(r"<((?:https?|ftp)://[^\s<>]+|mailto:[^\s<>]+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+)>")
_DEST = r"(<[^>\n]*>|[^\s()<>]*(?:\([^\s()]*\)[^\s()<>]*)*)"
_TITLE = r"(?:\s+(\"[^\"\n]*\"|'[^'\n]*'|\([^)\n]*\)))?"
_LINK_TEXT = r"((?:[^\[\]\\]|\\.|\[[^\[\]]*\])*)"
_IMAGE_RE = re.compile(r"!\[" + _LINK_TEXT + r"\]\(\s*" + _DEST + _TITLE + r"\s*\)")
_LINK_RE = re.compile(r"\[" + _LINK_TEXT + r"\]\(\s*" + _DEST + _TITLE + r"\s*\)")
_REF_LINK_RE = re.compile(r"(!?)\[([^\[\]]+)\](?:\[([^\[\]]*)\])?")
_BARE_URL_RE = re.compile(r"(?<![\w/\"'=(<\x00])(?:https?://|www\.)[^\s<>\x00]*[^\s<>\x00.,:;\"')\]!?*_~]")
_PLACEHOLDER_RE = re.compile(r"\x00(\d+)\x00")
_SAFE_SCHEMES = {"http", "https", "mailto", "tel", "ftp"}
_DROP_TAGS = {"script", "style", "iframe", "noscript", "template", "head", "object", "embed", "svg", "canvas",
              "frame", "frameset", "applet", "base", "link", "meta", "title"}
_BLOCK_TAGS = {"p", "div", "section", "article", "main", "header", "footer", "nav", "aside", "h1", "h2", "h3", "h4",
               "h5", "h6", "ul", "ol", "li", "pre", "blockquote", "table", "hr", "figure", "figcaption", "dl", "dt",
               "dd", "address", "details", "summary", "body", "html", "form", "fieldset", "center"}


def gh_anchor(text: str) -> str:
    """GitHub's heading anchor: lowercase, punctuation removed, each space a hyphen."""
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


def _safe_url(url: str, image: bool = False) -> Optional[str]:
    """The URL if its scheme is safe (http(s), mailto, tel, ftp, relative; data:image for images), else None."""
    url = re.sub(r"[\x00-\x1f\x7f]", "", url or "").strip()
    scheme = re.match(r"^([a-zA-Z][a-zA-Z0-9+.\-]*):", re.sub(r"\s", "", url))  # 'java script:' is still a scheme
    if not scheme:
        return url
    name = scheme.group(1).lower()
    if name in _SAFE_SCHEMES or (image and re.match(r"(?i)^data:image/(?:png|gif|jpe?g|webp);", url)):
        return url
    return None


def _unique(slug: str, seen: Counter) -> str:
    count = seen[slug]
    seen[slug] += 1
    return slug if count == 0 else f"{slug}-{count}"


def _plain(fragment_html: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", fragment_html))


class _Markdown:
    """A CommonMark/GFM subset renderer. Raw HTML in the source is escaped, so every tag in the output is one it
    wrote itself, and link and image URLs are checked against a scheme allow-list."""

    def __init__(self) -> None:
        self.refs: Dict[str, Tuple[str, str]] = {}
        self.seen: Counter = Counter()
        self.headings: List[Dict[str, Any]] = []
        self.notes: List[str] = []
        self.depth = 0

    # ------------------------------------------------------------------ blocks
    def render(self, text: str) -> str:
        lines = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").expandtabs(4).split("\n")
        kept, fence = [], None
        for line in lines:  # reference definitions, outside fenced code
            m = _FENCE_RE.match(line)
            if m and (fence is None or (m.group(2)[0] == fence[0] and len(m.group(2)) >= len(fence))):
                fence = None if fence else m.group(2)
            ref = None if fence else _REF_DEF_RE.match(line)
            if ref:
                self.refs.setdefault(" ".join(ref.group(1).lower().split()), (ref.group(2), ref.group(3) or ""))
            else:
                kept.append(line)
        return "\n".join(self._blocks(kept))

    def _starts_block(self, line: str) -> bool:
        item = _ITEM_RE.match(line)
        return bool(_ATX_RE.match(line) or _FENCE_RE.match(line) or _QUOTE_RE.match(line) or _HR_RE.match(line)
                    or (item and item.group(4) and (item.group(2)[0] in "-*+" or item.group(2)[:-1] == "1")))

    def _is_table(self, lines: List[str], i: int) -> bool:
        return i + 1 < len(lines) and "|" in lines[i] and bool(_DELIM_RE.match(lines[i + 1])) and \
            "|" in lines[i + 1] + lines[i] and len(self._cells(lines[i])) == len(self._cells(lines[i + 1]))

    def _blocks(self, lines: List[str]) -> List[str]:
        if self.depth >= 40:  # deeper quotes and lists are kept as text
            if "Nesting deeper than 40 levels is shown as text." not in self.notes:
                self.notes.append("Nesting deeper than 40 levels is shown as text.")
            text = "\n".join(line.strip() for line in lines if line.strip())
            return ["<p>" + self._inline(text) + "</p>"] if text else []
        self.depth += 1
        try:
            return self._blocks_at_depth(lines)
        finally:
            self.depth -= 1

    def _blocks_at_depth(self, lines: List[str]) -> List[str]:  # noqa: C901 - one branch per block type
        out: List[str] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            if not line.strip():
                i += 1
                continue
            fence = _FENCE_RE.match(line)
            if fence:
                indent, marker, lang = len(fence.group(1)), fence.group(2), fence.group(3)
                body = []
                i += 1
                while i < len(lines):
                    close = re.match(r"^ {0,3}(`{3,}|~{3,})\s*$", lines[i])
                    if close and close.group(1)[0] == marker[0] and len(close.group(1)) >= len(marker):
                        i += 1
                        break
                    body.append(re.sub(r"^ {0,%d}" % indent, "", lines[i]))
                    i += 1
                else:
                    self.notes.append("A fenced code block is not closed; it runs to the end of the text.")
                lang = re.sub(r"[^\w+#.\-]", "", lang)
                attr = f' class="language-{lang}"' if lang else ""
                out.append(f"<pre><code{attr}>{html.escape(chr(10).join(body), quote=False)}"
                           f"{chr(10) if body else ''}</code></pre>")
                continue
            atx = _ATX_RE.match(line)
            if atx:
                out.append(self._heading(len(atx.group(1)), atx.group(2) or ""))
                i += 1
                continue
            if _HR_RE.match(line):
                out.append("<hr />")
                i += 1
                continue
            if _QUOTE_RE.match(line):
                inner = []
                while i < len(lines) and lines[i].strip():
                    if _QUOTE_RE.match(lines[i]):
                        inner.append(_QUOTE_RE.sub("", lines[i], count=1))
                    elif inner and inner[-1].strip() and not self._starts_block(lines[i]):
                        inner.append(lines[i])  # lazy continuation
                    else:
                        break
                    i += 1
                out.append("<blockquote>\n" + "\n".join(self._blocks(inner)) + "\n</blockquote>")
                continue
            if _ITEM_RE.match(line):
                html_list, i = self._list(lines, i)
                out.append(html_list)
                continue
            if re.match(r"^ {4,}\S", line):
                body = []
                while i < len(lines) and (lines[i].startswith("    ") or not lines[i].strip()):
                    body.append(lines[i][4:])
                    i += 1
                while body and not body[-1].strip():
                    body.pop()
                out.append(f"<pre><code>{html.escape(chr(10).join(body), quote=False)}\n</code></pre>")
                continue
            if self._is_table(lines, i):
                html_table, i = self._table(lines, i)
                out.append(html_table)
                continue
            para = [line.lstrip()]
            i += 1
            while i < len(lines) and lines[i].strip():
                setext = _SETEXT_RE.match(lines[i])
                if setext:
                    out.append(self._heading(1 if setext.group(1)[0] == "=" else 2, " ".join(p.strip() for p in para)))
                    para = []
                    i += 1
                    break
                if self._starts_block(lines[i]) or self._is_table(lines, i):
                    break
                para.append(lines[i].lstrip())
                i += 1
            if para:
                out.append("<p>" + self._inline("\n".join(para).rstrip()) + "</p>")
        return out

    def _heading(self, level: int, text: str) -> str:
        inner = self._inline(text.strip())
        plain = _plain(inner)
        anchor = _unique(gh_anchor(plain), self.seen)
        self.headings.append({"level": level, "text": plain, "anchor": anchor})
        return f'<h{level} id="{html.escape(anchor)}">{inner}</h{level}>'

    def _list(self, lines: List[str], i: int) -> Tuple[str, int]:
        first = _ITEM_RE.match(lines[i])
        indent, marker = len(first.group(1)), first.group(2)
        ordered = marker[-1] in ".)"
        kind = marker[-1] if ordered else marker
        items: List[List[str]] = []
        loose = False
        while i < len(lines):
            m = _ITEM_RE.match(lines[i])
            if not m or not indent <= len(m.group(1)) <= indent + 3 or \
                    (m.group(2)[-1] if ordered else m.group(2)) != kind or (m.group(2)[-1] in ".)") != ordered:
                break
            pad = len(m.group(3) or " ")
            offset = len(m.group(1)) + len(m.group(2)) + (pad if m.group(4) and pad <= 4 else 1)
            body = [m.group(4) or ""]
            i += 1
            blank = False
            while i < len(lines):
                line = lines[i]
                if not line.strip():
                    body.append("")
                    blank = True
                    i += 1
                    continue
                lead = len(line) - len(line.lstrip(" "))
                if lead >= offset:
                    loose = loose or blank
                    body.append(line[offset:])
                    blank = False
                    i += 1
                    continue
                if blank or _ITEM_RE.match(line) or self._starts_block(line):
                    break
                body.append(line.strip())  # lazy continuation of the item's paragraph
                i += 1
            while body and not body[-1].strip():
                body.pop()
            items.append(body)
            if blank and i < len(lines) and _ITEM_RE.match(lines[i]):
                nxt = _ITEM_RE.match(lines[i])
                if indent <= len(nxt.group(1)) <= indent + 3 and (nxt.group(2)[-1] if ordered else nxt.group(2)) == kind:
                    loose = True
        parts = []
        for body in items:
            task = re.match(r"^\[([ xX])\][ \t]+", body[0]) if body else None
            if task:
                body = [body[0][task.end():]] + body[1:]
            blocks = self._blocks(body)
            if not loose:
                blocks = [b[3:-4] if b.startswith("<p>") and b.endswith("</p>") else b for b in blocks]
            if task:
                box = '<input type="checkbox" disabled=""' + (' checked=""' if task.group(1) != " " else "") + " /> "
                if not blocks:
                    blocks = [box.rstrip()]
                elif blocks[0].startswith("<p>"):
                    blocks[0] = "<p>" + box + blocks[0][3:]
                else:
                    blocks[0] = box + blocks[0]
            inner = "\n".join(blocks)
            parts.append(f"<li>{inner}</li>" if "\n" not in inner else f"<li>\n{inner}\n</li>")
        tag = "ol" if ordered else "ul"
        start = int(marker[:-1]) if ordered else 1
        attr = f' start="{start}"' if ordered and start != 1 else ""
        return f"<{tag}{attr}>\n" + "\n".join(parts) + f"\n</{tag}>", i

    @staticmethod
    def _cells(row: str) -> List[str]:
        row = row.strip()
        row = row[1:] if row.startswith("|") else row
        row = row[:-1] if row.endswith("|") and not row.endswith("\\|") else row
        return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", row)]

    def _table(self, lines: List[str], i: int) -> Tuple[str, int]:
        header = self._cells(lines[i])
        aligns = []
        for cell in self._cells(lines[i + 1]):
            left, right = cell.startswith(":"), cell.endswith(":")
            aligns.append("center" if left and right else "right" if right else "left" if left else "")
        i += 2

        def row_html(cells: List[str], tag: str) -> str:
            cells = (cells + [""] * len(header))[:len(header)]
            return "<tr>" + "".join(f"<{tag}{f' align={chr(34)}{a}{chr(34)}' if a else ''}>{self._inline(c)}</{tag}>"
                                    for c, a in zip(cells, aligns, strict=True)) + "</tr>"

        rows = []
        while i < len(lines) and lines[i].strip() and not self._starts_block(lines[i]):
            rows.append(row_html(self._cells(lines[i]), "td"))
            i += 1
        body = "\n<tbody>\n" + "\n".join(rows) + "\n</tbody>" if rows else ""
        return f"<table>\n<thead>\n{row_html(header, 'th')}\n</thead>{body}\n</table>", i

    # ------------------------------------------------------------------ inline
    def _inline(self, text: str) -> str:  # noqa: C901 - each step is one inline construct
        store: List[str] = []

        def keep(fragment: str) -> str:
            store.append(fragment)
            return f"\x00{len(store) - 1}\x00"

        def finish(fragment: str) -> str:
            fragment = html.escape(fragment, quote=False)
            if len(fragment) <= 20_000:
                fragment = self._emphasis(fragment)
            return fragment

        def code(m: "re.Match[str]") -> str:
            body = m.group(2).replace("\n", " ")
            if len(body) > 2 and body[0] == body[-1] == " " and body.strip():
                body = body[1:-1]
            return keep(f"<code>{html.escape(body, quote=False)}</code>")

        def url_of(dest: str, image: bool) -> Optional[str]:
            dest = dest[1:-1] if dest.startswith("<") and dest.endswith(">") else dest
            dest = _ESCAPE_RE.sub(r"\1", dest)
            safe = _safe_url(dest, image)
            if safe is None:
                self.notes.append(f"Removed an unsafe {'image' if image else 'link'} URL ({clip(dest, 40)}).")
            return safe

        def title_attr(title: Optional[str]) -> str:
            return f' title="{html.escape(title[1:-1])}"' if title else ""

        def image(m: "re.Match[str]") -> str:
            src = url_of(m.group(2), True)
            alt = html.escape(_plain(self._inline(m.group(1))))
            if src is None:
                return keep(alt)
            return keep(f'<img src="{html.escape(src)}" alt="{alt}"{title_attr(m.group(3))} />')

        def link(m: "re.Match[str]") -> str:
            href = url_of(m.group(2), False)
            label = finish(m.group(1))
            if href is None:
                return keep(label)
            return keep(f'<a href="{html.escape(href)}"{title_attr(m.group(3))}>{label}</a>')

        def ref_link(m: "re.Match[str]") -> str:
            label = m.group(3) if m.group(3) else m.group(2)
            ref = self.refs.get(" ".join(label.lower().split()))
            if not ref:
                return m.group(0)
            url = _safe_url(ref[0], bool(m.group(1)))
            title = f' title="{html.escape(ref[1])}"' if ref[1] else ""
            if url is None:
                self.notes.append(f"Removed an unsafe URL ({clip(ref[0], 40)}).")
                return keep(html.escape(m.group(2)))
            if m.group(1):
                return keep(f'<img src="{html.escape(url)}" alt="{html.escape(m.group(2))}"{title} />')
            return keep(f'<a href="{html.escape(url)}"{title}>{finish(m.group(2))}</a>')

        def autolink(m: "re.Match[str]") -> str:
            target = m.group(1)
            href = target if ":" in target.split("@")[0] or "://" in target else "mailto:" + target
            return keep(f'<a href="{html.escape(href)}">{html.escape(target)}</a>')

        def bare(m: "re.Match[str]") -> str:
            target = m.group(0)
            href = target if "://" in target else "http://" + target
            return keep(f'<a href="{html.escape(href)}">{html.escape(target)}</a>')

        text = _CODE_SPAN_RE.sub(code, text)
        text = _ESCAPE_RE.sub(lambda m: keep(html.escape(m.group(1))), text)
        text = _AUTOLINK_RE.sub(autolink, text)
        text = _IMAGE_RE.sub(image, text)
        text = _LINK_RE.sub(link, text)
        text = _REF_LINK_RE.sub(ref_link, text)
        text = _BARE_URL_RE.sub(bare, text)
        text = finish(text)
        text = re.sub(r"(?: {2,}|\\)\n", "<br />\n", text)
        for _ in range(10):
            if "\x00" not in text:
                break
            text = _PLACEHOLDER_RE.sub(lambda m: store[int(m.group(1))], text)
        return text

    @staticmethod
    def _emphasis(text: str) -> str:
        n = _SPAN
        text = re.sub(r"\*\*\*(?=\S)(.{1,%d}?)(?<=\S)\*\*\*" % n, r"<em><strong>\1</strong></em>", text, flags=re.S)
        text = re.sub(r"\*\*(?=\S)(.{1,%d}?)(?<=\S)\*\*" % n, r"<strong>\1</strong>", text, flags=re.S)
        text = re.sub(r"(?<![\w_])__(?=\S)(.{1,%d}?)(?<=\S)__(?![\w_])" % n, r"<strong>\1</strong>", text, flags=re.S)
        text = re.sub(r"(?<!\*)\*(?=[^\s*])(.{1,%d}?)(?<=[^\s*])\*(?!\*)" % n, r"<em>\1</em>", text, flags=re.S)
        text = re.sub(r"(?<![\w_])_(?=[^\s_])(.{1,%d}?)(?<=[^\s_])_(?![\w_])" % n, r"<em>\1</em>", text, flags=re.S)
        return re.sub(r"~~(?=\S)(.{1,%d}?)(?<=\S)~~" % n, r"<del>\1</del>", text, flags=re.S)


class _HtmlToMarkdown:
    """HTML to GitHub-flavored Markdown with BeautifulSoup's html.parser; scripts, styles and frames are dropped."""

    def __init__(self) -> None:
        self.dropped: Counter = Counter()
        self.depth = 0

    def convert(self, markup: str) -> str:
        soup = BeautifulSoup(markup, "html.parser")
        text = self._children(soup, "\n\n")
        return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"

    @staticmethod
    def _text(value: str) -> str:
        value = re.sub(r"\s+", " ", value)
        value = re.sub(r"([\\`*\[\]])", r"\\\1", value)
        return re.sub(r"(?<!\w)_|_(?!\w)", r"\\_", value)

    def _children(self, node: Any, sep: str) -> str:
        if self.depth >= 60:  # very deep markup is flattened to its text
            return self._text(node.get_text(" "))
        self.depth += 1
        try:
            return self._children_at_depth(node, sep)
        finally:
            self.depth -= 1

    def _children_at_depth(self, node: Any, sep: str) -> str:
        blocks: List[str] = []
        run: List[str] = []

        def flush() -> None:
            text = re.sub(r"[ \t]{2,}", " ", "".join(run))
            text = re.sub(r" *\x01 *", "\x01", text).strip(" ").replace("\x01", "  \n").strip()
            if text:
                blocks.append(text)
            run.clear()

        for child in node.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                run.append(self._text(str(child)))
                continue
            if not isinstance(child, Tag):
                continue
            name = (child.name or "").lower()
            if name in _DROP_TAGS:
                self.dropped[name] += 1
                continue
            if name in _BLOCK_TAGS:
                flush()
                block = self._block(child)
                if block.strip():
                    blocks.append(block)
            else:
                run.append(self._inline(child))
        flush()
        return sep.join(blocks)

    def _inline_children(self, node: Any) -> str:
        if self.depth >= 60:
            return self._text(node.get_text(" "))
        self.depth += 1
        try:
            return self._inline_at_depth(node)
        finally:
            self.depth -= 1

    def _inline_at_depth(self, node: Any) -> str:
        parts = []
        for child in node.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                parts.append(self._text(str(child)))
            elif isinstance(child, Tag):
                if (child.name or "").lower() in _DROP_TAGS:
                    self.dropped[child.name.lower()] += 1
                    continue
                parts.append(self._inline(child))
        return "".join(parts)

    def _inline(self, tag: Any) -> str:
        name = (tag.name or "").lower()
        if name == "br":
            return "\x01"
        if name == "img":
            src = _safe_url(str(tag.get("src") or ""), image=True)
            alt = re.sub(r"\s+", " ", str(tag.get("alt") or "")).replace("]", "\\]")
            return f"![{alt}]({src})" if src else alt
        if name == "input" and str(tag.get("type", "")).lower() == "checkbox":
            return "[x] " if tag.has_attr("checked") else "[ ] "
        if name in ("code", "kbd", "samp", "tt"):
            code = tag.get_text()
            ticks = "`" * (max((len(r) for r in re.findall(r"`+", code)), default=0) + 1)
            pad = " " if code.startswith("`") or code.endswith("`") else ""
            return f"{ticks}{pad}{code}{pad}{ticks}" if code else ""
        inner = self._inline_children(tag)
        if name == "a":
            href = _safe_url(str(tag.get("href") or "").strip())
            text = inner.strip() or href or ""
            if not href:
                return inner
            if text == self._text(href) and re.match(r"https?://", href):
                return f"<{href}>"
            title = str(tag.get("title") or "").replace('"', "'")
            return f"[{text}]({href.replace(' ', '%20').replace(')', '%29')}" + (f' "{title}"' if title else "") + ")"
        wrap = {"strong": "**", "b": "**", "em": "*", "i": "*", "cite": "*", "del": "~~", "s": "~~",
                "strike": "~~"}.get(name)
        if wrap and inner.strip():
            lead, core, trail = re.match(r"^(\s*)(.*?)(\s*)$", inner, re.S).groups()
            return f"{lead}{wrap}{core}{wrap}{trail}"
        return inner

    def _block(self, tag: Any) -> str:  # noqa: C901 - one branch per element type
        name = tag.name.lower()
        if re.fullmatch(r"h[1-6]", name):
            return "#" * int(name[1]) + " " + self._inline_children(tag).replace("\x01", " ").strip()
        if name in ("p", "figcaption", "summary", "dt", "address"):
            return re.sub(r" *\x01 *", "  \n", re.sub(r"\s{2,}", " ", self._inline_children(tag))).strip()
        if name == "hr":
            return "---"
        if name == "pre":
            code = tag.get_text()
            target = tag.find("code")
            classes = " ".join((target or tag).get("class") or [])
            lang = re.search(r"(?:language|lang)-([\w+#.\-]+)", classes)
            fence = "`" * max(3, max((len(r) for r in re.findall(r"`{3,}", code)), default=0) + 1)
            return f"{fence}{lang.group(1) if lang else ''}\n{code.strip(chr(10))}\n{fence}"
        if name == "blockquote":
            inner = self._children(tag, "\n\n")
            return "\n".join("> " + line if line else ">" for line in inner.split("\n"))
        if name in ("ul", "ol"):
            lines = []
            try:
                number = int(tag.get("start", 1))
            except (TypeError, ValueError):
                number = 1
            for li in tag.find_all("li", recursive=False):
                marker = f"{number}." if name == "ol" else "-"
                number += 1
                body = self._children(li, "\n").strip() or ""
                pad = " " * (len(marker) + 1)
                first, *rest = body.split("\n") if body else [""]
                lines.append(f"{marker} {first}".rstrip())
                lines += [pad + line if line else "" for line in rest]
            return "\n".join(lines)
        if name == "table":
            rows = []
            for tr in tag.find_all("tr"):
                if tr.find_parent("table") is not tag:
                    continue
                cells = [self._inline_children(td).replace("\x01", " ").replace("|", "\\|").strip()
                         for td in tr.find_all(["th", "td"], recursive=False)]
                if cells:
                    rows.append(cells)
            if not rows:
                return ""
            width = max(len(r) for r in rows)
            rows = [r + [""] * (width - len(r)) for r in rows]
            out = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
            out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
            return "\n".join(out)
        return self._children(tag, "\n\n")


def _scan_headings(text: str) -> Tuple[List[Dict[str, Any]], List[Tuple[int, str]], bool]:
    """Headings with lines and GitHub anchors, the non-code lines, and whether a code fence is left open."""
    renderer = _Markdown()
    seen: Counter = Counter()
    headings: List[Dict[str, Any]] = []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    prose: List[Tuple[int, str]] = []
    fence = None
    for number, line in enumerate(lines, 1):
        m = _FENCE_RE.match(line) if fence is None else re.match(r"^ {0,3}(`{3,}|~{3,})\s*$", line)
        if m:
            marker = m.group(2) if fence is None else m.group(1)
            if fence is None:
                fence = marker
                continue
            if marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
                continue
        if fence is not None or line.startswith("    ") and not (prose and prose[-1][1].strip()):
            continue
        prose.append((number, line))
    for idx, (number, line) in enumerate(prose):
        atx = _ATX_RE.match(line)
        level, raw = (len(atx.group(1)), atx.group(2) or "") if atx else (0, "")
        if not atx and idx + 1 < len(prose) and prose[idx + 1][0] == number + 1 and line.strip():
            setext = _SETEXT_RE.match(prose[idx + 1][1])
            if setext and not (_ITEM_RE.match(line) or _QUOTE_RE.match(line) or _HR_RE.match(line)
                               or (idx > 0 and prose[idx - 1][0] == number - 1 and prose[idx - 1][1].strip())):
                level, raw = (1 if setext.group(1)[0] == "=" else 2), line.strip()
        if level:
            plain = _plain(renderer._inline(raw.strip()))
            headings.append({"line": number, "level": level, "text": plain,
                             "anchor": _unique(gh_anchor(plain), seen)})
    return headings, prose, fence is not None


class Markdown_HTML_Converter_Tool(BaseTool):
    tool_category = "Text"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Markdown_HTML_Converter_Tool",
            tool_description="Converts Markdown to safe HTML (CommonMark/GitHub-flavored subset: headings with "
                             "GitHub anchors, lists and task lists, code blocks, tables, links, images, emphasis, "
                             "strikethrough) and HTML back to Markdown; builds a table of contents; and checks "
                             "Markdown for duplicate headings, broken #anchor links, images without alt text and "
                             "mixed list markers. Raw HTML in Markdown is escaped, never passed through.",
            tool_version="1.0.0",
            input_types={
                "text": "str - The Markdown (or HTML for html_to_md), at most 200,000 characters.",
                "action": "str - 'md_to_html' (default for Markdown), 'html_to_md' (default when the text looks "
                          "like HTML), 'toc' or 'check'.",
                "max_level": "int - For toc: the deepest heading level to include (1-6, default 3).",
                "full_document": "bool - For md_to_html: wrap the result in a complete HTML page (default False).",
            },
            output_type="dict - md_to_html: {'html', 'headings', 'notes'}; html_to_md: {'markdown', 'notes'}; toc: "
                        "{'toc', 'headings': [{'level', 'text', 'anchor'}]}; check: {'findings': [{'rule', 'line', "
                        "'message'}], 'counts'}. Long output is also saved to a file ('file'); {'error': ...} on "
                        "failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(text="# Title\\n\\nSome **bold** text and a [link]'
                            '(https://example.com).\\n\\n- [x] done\\n- [ ] todo")',
                 "description": "Markdown to HTML."},
                {"command": 'execution = tool.execute(text="<h2>Install</h2><p>Run <code>pip install x</code>'
                            '</p>", action="html_to_md")', "description": "HTML to Markdown."},
                {"command": 'execution = tool.execute(text=readme_markdown, action="toc", max_level=2)',
                 "description": "Table of contents with GitHub-style anchors."},
                {"command": 'execution = tool.execute(text=readme_markdown, action="check")',
                 "description": "Find broken #anchor links and other problems."},
            ],
            user_metadata={
                "limitation": "A practical subset of CommonMark/GFM: no footnotes, definition lists, math, HTML "
                              "blocks (they are escaped) or nested emphasis edge cases; emphasis and code spans "
                              "longer than 1,000 characters are left as text. html_to_md drops scripts, styles, "
                              "frames and forms' widgets, and simplifies complex layouts and nested tables.",
                "best_practice": "Use check before publishing a README to catch broken in-page links, and toc to "
                                 "generate its contents section. To fetch a web page as text first use "
                                 "URL_Text_Extractor_Tool.",
            },
        )

    def execute(self, text: str = "", action: str = "", max_level: Any = 3,
                full_document: Any = False) -> Dict[str, Any]:
        text = "" if text is None else str(text)
        if not text.strip():
            return error_result("Give text to convert, e.g. text='# Title\\n\\nHello *world*'.")
        notes = []
        if len(text) > MAX_MARKUP:
            text = text[:MAX_MARKUP]
            notes.append(f"Input was cut to the first {MAX_MARKUP:,} characters.")
        act = re.sub(r"[\s\-]+", "_", str(action or "").strip().lower())
        act = {"to_html": "md_to_html", "markdown_to_html": "md_to_html", "md2html": "md_to_html", "html": "md_to_html",
               "render": "md_to_html", "to_md": "html_to_md", "to_markdown": "html_to_md", "html2md": "html_to_md",
               "html_to_markdown": "html_to_md", "markdown": "html_to_md", "contents": "toc",
               "table_of_contents": "toc", "lint": "check", "validate": "check"}.get(act, act)
        if not act:
            looks_html = re.search(r"<(?:p|div|h[1-6]|ul|ol|li|table|a|br|span|html|body|article|section)\b[^>]*>",
                                   text, re.I)
            act = "html_to_md" if looks_html and not re.search(r"(?m)^\s{0,3}(?:#{1,6}\s|[-*+]\s|```)", text) \
                else "md_to_html"
        try:
            return self._run(act, text, max_level, full_document, notes)
        except RecursionError:
            return error_result("The markup is nested too deeply to convert.")

    def _run(self, act: str, text: str, max_level: Any, full_document: Any, notes: List[str]) -> Dict[str, Any]:
        if act == "md_to_html":
            return self._md_to_html(text, _bool(full_document), notes)
        if act == "html_to_md":
            converter = _HtmlToMarkdown()
            markdown = converter.convert(text)
            if converter.dropped:
                notes.append("Dropped " + ", ".join(f"{n} <{t}>" for t, n in converter.dropped.most_common()) + ".")
            return self._deliver({"action": "html_to_md"}, "markdown", markdown, "md", notes)
        if act == "toc":
            return self._toc(text, _int(max_level, 3, 1, 6), notes)
        if act == "check":
            return self._check(text, notes)
        return error_result("action must be 'md_to_html', 'html_to_md', 'toc' or 'check'.")

    def _deliver(self, out: Dict[str, Any], key: str, value: str, ext: str, notes: List[str]) -> Dict[str, Any]:
        if len(value) > INLINE_LIMIT:
            name = f"converted_{hashlib.sha1(value.encode('utf-8')).hexdigest()[:12]}.{ext}"
            path = os.path.join(self.ensure_output_dir(), name)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(value)
            out["file"] = path
            notes.append(f"The full result ({len(value):,} characters) is saved to the file; '{key}' shows the start.")
            value = clip(value, INLINE_LIMIT)
        out[key] = value
        if notes:
            out["notes"] = list(dict.fromkeys(notes))[:10]
        return out

    def _md_to_html(self, text: str, full: bool, notes: List[str]) -> Dict[str, Any]:
        renderer = _Markdown()
        body = renderer.render(text)
        notes += renderer.notes
        if re.search(r"<[A-Za-z!/][^>]*>", text):
            notes.append("Raw HTML in the Markdown is shown as text (escaped), not rendered.")
        if full:
            title = html.escape(renderer.headings[0]["text"]) if renderer.headings else "Document"
            body = (f'<!DOCTYPE html>\n<html>\n<head>\n<meta charset="utf-8" />\n<title>{title}</title>\n</head>\n'
                    f"<body>\n{body}\n</body>\n</html>\n")
        out: Dict[str, Any] = {"action": "md_to_html",
                               "headings": [{"level": h["level"], "text": clip(h["text"], 100), "anchor": h["anchor"]}
                                            for h in renderer.headings[:50]]}
        return self._deliver(out, "html", body, "html", notes)

    @staticmethod
    def _toc(text: str, max_level: int, notes: List[str]) -> Dict[str, Any]:
        headings, _, _ = _scan_headings(text)
        chosen = [h for h in headings if h["level"] <= max_level]
        if not chosen:
            return error_result("No headings found (use '# Title' or underlined headings).")
        top = min(h["level"] for h in chosen)
        lines = ["  " * (h["level"] - top) + f"- [{h['text'].replace('[', '(').replace(']', ')')}](#{h['anchor']})"
                 for h in chosen]
        out: Dict[str, Any] = {"toc": clip("\n".join(lines), 6000),
                               "headings": [{k: h[k] for k in ("level", "text", "anchor")} for h in chosen[:200]]}
        if notes:
            out["notes"] = notes
        return out

    @staticmethod
    def _check(text: str, notes: List[str]) -> Dict[str, Any]:  # noqa: C901 - one block per rule
        headings, prose, open_fence = _scan_headings(text)
        findings: List[Dict[str, Any]] = []

        def add(rule: str, line: Optional[int], message: str) -> None:
            if len(findings) < 200:
                findings.append({"rule": rule, "line": line, "message": message})

        anchors = {h["anchor"] for h in headings}
        by_text: Dict[str, List[int]] = {}
        for h in headings:
            by_text.setdefault(gh_anchor(h["text"]), []).append(h["line"])
        for slug, lines in by_text.items():
            if len(lines) > 1:
                add("duplicate-heading", lines[1], f"Heading anchor '#{slug}' is used {len(lines)} times (lines "
                    f"{', '.join(map(str, lines[:5]))}); links reach the first, later ones become #{slug}-1, ...")
        previous = 0
        for h in headings:
            if previous and h["level"] > previous + 1:
                add("heading-level-skip", h["line"], f"Heading jumps from h{previous} to h{h['level']}.")
            previous = h["level"]
        if sum(1 for h in headings if h["level"] == 1) > 1:
            add("multiple-h1", next(h["line"] for h in headings if h["level"] == 1), "More than one level-1 heading.")
        markers: Dict[str, List[int]] = {}
        for number, line in prose:
            stripped = re.sub(r"`[^`\n]*`", "", line)
            for m in re.finditer(r"\]\(\s*<?#([^)\s>]*)>?(?:\s+[^)]*)?\)|href=[\"']#([^\"']*)[\"']|"
                                 r"^ {0,3}\[[^\]]+\]:\s*<?#(\S*?)>?\s*$", stripped):
                frag = unquote(next(g for g in m.groups() if g is not None))
                if not frag:
                    continue
                if frag not in anchors:
                    hint = " (it differs only in case: anchors are lowercase)" if frag.lower() in anchors else ""
                    close = [a for a in anchors if a.startswith(frag[:4].lower())][:3] if not hint else []
                    add("broken-anchor", number, f"Link to '#{clip(frag, 60)}' matches no heading{hint}."
                        + (f" Similar: {', '.join('#' + c for c in close)}." if close else ""))
            for _ in re.finditer(r"!\[\s*\]\(|<img\b(?![^>]*\balt=)[^>]*>", stripped, re.I):
                add("image-alt", number, "Image without alt text; describe it for screen readers.")
            if re.search(r"(?<!!)\[[^\[\]]{1,500}\]\(\s*\)", stripped):
                add("empty-link", number, "Link with an empty target.")
            item = re.match(r"^\s*([-*+]|\d+[.)])\s+\S", line)
            if item and not _HR_RE.match(line):
                key = item.group(1) if item.group(1) in "-*+" else "1" + item.group(1)[-1]
                markers.setdefault(key, []).append(number)
        bullets = {k: v for k, v in markers.items() if k in "-*+"}
        ordered = {k: v for k, v in markers.items() if k not in "-*+"}
        for group, kind in ((bullets, "bullet"), (ordered, "ordered-list delimiter")):
            if len(group) > 1:
                main = max(group, key=lambda k: len(group[k]))
                for key, lines in group.items():
                    if key != main:
                        shown = key if kind == "bullet" else key[1]
                        add("mixed-list-markers", lines[0], f"{len(lines)} list item(s) use '{shown}' while most use "
                            f"'{main if kind == 'bullet' else main[1]}' (lines {', '.join(map(str, lines[:5]))}).")
        if open_fence:
            add("unclosed-code-fence", None, "A fenced code block is never closed.")
        findings.sort(key=lambda f: (f["line"] or 10 ** 9))
        counts = Counter(f["rule"] for f in findings)
        out: Dict[str, Any] = {"findings": findings, "counts": {"total": len(findings), **dict(counts)},
                               "headings": len(headings), "ok": not findings}
        if notes:
            out["notes"] = notes
        return out
