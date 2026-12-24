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
from bisect import bisect_right
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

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
        complex_words = sum(1 for w, s in zip(words, syllables) if s >= 3 and "-" not in w and not (
            re.search(r"(?:es|ed|ing)$", w.lower()) and count_syllables(re.sub(r"(?:es|ed|ing)$", "", w)) < 3))
        difficult = sum(1 for w, s in zip(lower, syllables) if s >= 3 and w not in STOPWORDS)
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
