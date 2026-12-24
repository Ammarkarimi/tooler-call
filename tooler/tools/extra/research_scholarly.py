"""Scholarly metadata: Crossref (DOI metadata and formatted citations), OpenAlex (works, authors, institutions,
citation graphs and counts) and Semantic Scholar (TLDR summaries, influential citations, recommendations).

All three work without a key:

* Crossref REST API (api.crossref.org): public pool of about 5 requests a second, one at a time. No ``mailto`` is
  sent, so nobody's address is shared. DOIs that Crossref does not hold (DataCite: arXiv 10.48550, Zenodo 10.5281,
  most datasets) are looked up in the DataCite REST API (api.datacite.org) instead.
* OpenAlex (api.openalex.org): keyless use draws from a small daily budget ($0.10 a day) shared by the whole
  network; lookups by id are free, searches cost more. An optional free ``OPENALEX_API_KEY`` raises it 10× and is
  sent as ``api_key``.
* Semantic Scholar Graph API (api.semanticscholar.org): the unauthenticated pool is shared by everyone and often
  answers 429; the tool retries once after a short pause. An optional ``S2_API_KEY`` is sent as ``x-api-key``.

For arXiv preprints use ArXiv_Paper_Searcher_Tool and for biomedical literature Pubmed_Search_Tool.
"""

from __future__ import annotations

import html
import json
import os
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

from bs4 import BeautifulSoup

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, http_get

CROSSREF = "https://api.crossref.org"
DATACITE = "https://api.datacite.org"
OPENALEX = "https://api.openalex.org"
S2_GRAPH = "https://api.semanticscholar.org/graph/v1"
S2_RECS = "https://api.semanticscholar.org/recommendations/v1"
MAX_CHARS = 8000
RETRY_DELAY = 2.0
_sleep = time.sleep  # tests replace this

DOI_RE = re.compile(r"^10\.\d{4,9}/\S{1,300}$")
ARXIV_RE = re.compile(r"^(?:arxiv:\s*)?(?:https?://)?(?:www\.)?(?:arxiv\.org/(?:abs|pdf)/)?"
                      r"(\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]{2})?/\d{7})(?:v\d+)?(?:\.pdf)?$", re.I)


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = default if value in (None, "") else int(float(str(value).strip()))
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "y", "on")


def _text(value: Any) -> str:
    """Plain single-line text from a title-like field (a string or a list of strings, may hold HTML/MathML)."""
    if isinstance(value, list):
        value = next((v for v in value if v), "")
    text = str(value or "")[:20000]
    if "<" in text:
        text = re.sub(r"<[^<>]{0,500}>", "", text)
    return " ".join(html.unescape(text).split())


def _compact(data: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in data.items() if v not in (None, "", [], {})}


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def normalize_doi(text: Any) -> str:
    """``10.x/y`` from a DOI, a doi.org URL or a ``doi:`` form; ``""`` if it is not a DOI."""
    doi = unquote(str(text or "").strip())
    doi = re.sub(r"^(?:https?://)?(?:www\.|dx\.)?doi\.org/", "", doi, flags=re.I)
    doi = re.sub(r"^doi:\s*", "", doi, flags=re.I).strip().rstrip(".,;")
    while doi.endswith((")", "]")) and doi.count(doi[-1]) > doi.count("(" if doi[-1] == ")" else "["):
        doi = doi[:-1]
    return doi if DOI_RE.match(doi) else ""


def split_dois(value: Any) -> List[str]:
    if isinstance(value, (list, tuple)):
        parts = [str(v) for v in value]
    else:
        parts = re.split(r"[\s;]+|,(?=\s*(?:https?://|doi:|10\.))", str(value or ""))
    return [p.strip().rstrip(",") for p in parts if p.strip().rstrip(",")]


def parse_years(value: Any) -> Tuple[Optional[int], Optional[int]]:
    """``(from, to)`` from '2020', '2018-2023', '2015-', '-2010', 'since 2019', 'before 2000' (either may be None)."""
    if value in (None, "", 0):
        return None, None
    text = "-".join(str(v) for v in value) if isinstance(value, (list, tuple)) else str(value)
    text = text.strip().lower()[:40]
    years = [int(y) for y in re.findall(r"(?<!\d)(\d{4})(?!\d)", text) if 1000 <= int(y) <= 2100][:2]
    if not years:
        raise ToolError(f"Could not read a year or range from {value!r}; use e.g. '2020', '2018-2023' or '2015-'.")
    if len(years) == 2:
        return min(years), max(years)
    year = years[0]
    if re.match(r"^(?:<|before)", text):
        return None, year - 1
    if re.match(r"^(?:-|–|<=|until|to |up to)", text):
        return None, year
    if re.match(r"^(?:>|after)", text) and not text.startswith(">="):
        return year + 1, None
    if re.match(r"^(?:>=|since|from)", text) or re.search(r"[-–+]\s*$", text):
        return year, None
    return year, year


def _get(url: str, params: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None,
         cache_ttl: float = 900.0) -> Any:
    """``http_get`` with one short retry when the service answers 429 (shared public rate limits)."""
    try:
        return http_get(url, params=params, headers=headers, cache_ttl=cache_ttl)
    except ToolError as exc:
        if "(429)" not in str(exc) or time_left(60) < RETRY_DELAY + 10:
            raise
    _sleep(RETRY_DELAY)
    return http_get(url, params=params, headers=headers, cache_ttl=cache_ttl)


def _fit(payload: Dict[str, Any], key: str = "results", budget: int = MAX_CHARS) -> Dict[str, Any]:
    """Shorten long text in ``payload[key]`` items, then drop trailing items, until the JSON fits ``budget``."""
    items = payload.get(key)

    def size() -> int:
        return len(json.dumps(payload, ensure_ascii=False, default=str))

    if not isinstance(items, list) or size() <= budget:
        return payload
    for limit in (500, 250, 120):
        for item in items:
            for target in (item, item.get("paper") if isinstance(item, dict) else None):
                if not isinstance(target, dict):
                    continue
                for field in ("abstract", "tldr"):
                    if isinstance(target.get(field), str):
                        target[field] = clip(target[field], limit)
                if isinstance(target.get("contexts"), list):
                    target["contexts"] = [clip(c, limit // 2) for c in target["contexts"][:1]]
                if isinstance(target.get("authors"), list) and len(target["authors"]) > 5:
                    target["authors"] = target["authors"][:5] + ["…"]
        if size() <= budget:
            return payload
    dropped = 0
    while len(items) > 1 and size() > budget:
        items.pop()
        dropped += 1
    if dropped:
        payload["note"] = (str(payload.get("note", "")) + f" {dropped} more result(s) left out to keep the answer "
                           "short; ask for fewer or page with offset.").strip()
    return payload


# --------------------------------------------------------------------------- #
# Bibliographic records (Crossref / DataCite) and citation styles
# --------------------------------------------------------------------------- #
def _people(raw: Any) -> List[Dict[str, str]]:
    people = []
    for person in raw or []:
        if not isinstance(person, dict):
            continue
        family = _text(person.get("family") or person.get("familyName"))
        given = _text(person.get("given") or person.get("givenName"))
        name = _text(person.get("name"))
        if not family and person.get("nameType") == "Personal" and "," in name:
            family, given = (s.strip() for s in name.split(",", 1))
        if family or name:
            people.append({"family": family, "given": given, "name": "" if family else name,
                           "suffix": _text(person.get("suffix"))})
    return people


def jats_to_text(markup: Any, limit: int = 4000) -> str:
    """Crossref's JATS XML abstract as plain text, one paragraph per line."""
    if not markup:
        return ""
    text = " ".join(str(markup)[:60000].split())
    text = re.sub(r"<(?:jats:)?title>\s*(?:abstract|summary)\s*</(?:jats:)?title>", "", text, flags=re.I)
    text = re.sub(r"</(?:jats:)?(?:p|title|sec)>", "\n", text, flags=re.I)
    text = BeautifulSoup(text, "html.parser").get_text("")
    return clip("\n".join(" ".join(line.split()) for line in text.split("\n") if line.strip()), limit)


def _date_parts(message: Dict[str, Any], *keys: str) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    for key in keys:
        parts = ((message.get(key) or {}).get("date-parts") or [[None]])[0] or [None]
        try:
            if parts[0]:
                parts = [int(p) for p in parts if p][:3] + [None, None]
                return parts[0], parts[1], parts[2]
        except (TypeError, ValueError):
            continue
    return None, None, None


def crossref_record(m: Dict[str, Any]) -> Dict[str, Any]:
    year, month, day = _date_parts(m, "published", "published-print", "published-online", "issued", "created")
    licenses = []
    for item in m.get("license") or []:
        url = (item or {}).get("URL")
        if url and url not in licenses:
            licenses.append(url)
    funders = [_compact({"name": _text(f.get("name")), "awards": [str(a) for a in (f.get("award") or [])][:5]})
               for f in (m.get("funder") or [])[:8] if isinstance(f, dict) and f.get("name")]
    return {
        "registration_agency": "Crossref", "type": m.get("type") or "", "title": _text(m.get("title")),
        "subtitle": _text(m.get("subtitle")), "authors": _people(m.get("author")), "editors": _people(m.get("editor")),
        "container": _text(m.get("container-title")), "short_container": _text(m.get("short-container-title")),
        "publisher": _text(m.get("publisher")),
        "institution": _text([i.get("name") for i in m.get("institution") or [] if isinstance(i, dict)]),
        "year": year, "month": month, "day": day, "volume": str(m.get("volume") or ""),
        "issue": str(m.get("issue") or (m.get("journal-issue") or {}).get("issue") or ""),
        "pages": str(m.get("page") or ""), "article_number": str(m.get("article-number") or ""),
        "doi": m.get("DOI") or "", "references_count": m.get("references-count", m.get("reference-count")),
        "cited_by_count": m.get("is-referenced-by-count"), "licenses": licenses, "funders": funders,
        "abstract": jats_to_text(m.get("abstract")),
    }


DATACITE_TYPES = {"preprint": "posted-content", "journalarticle": "journal-article", "book": "book",
                  "conferencepaper": "proceedings-article", "bookchapter": "book-chapter", "report": "report",
                  "dissertation": "dissertation", "dataset": "dataset", "software": "software"}


def datacite_record(a: Dict[str, Any]) -> Dict[str, Any]:
    titles = [t for t in a.get("titles") or [] if isinstance(t, dict)]
    publisher = a.get("publisher")
    container = a.get("container") or {}
    general = re.sub(r"[^a-z]", "", str((a.get("types") or {}).get("resourceTypeGeneral") or "").lower())
    abstract = next((d.get("description") for d in a.get("descriptions") or []
                     if isinstance(d, dict) and d.get("descriptionType") == "Abstract"), "")
    year = a.get("publicationYear")
    return {
        "registration_agency": "DataCite", "type": DATACITE_TYPES.get(general, general or "other"),
        "title": _text(next((t.get("title") for t in titles if not t.get("titleType")), "")),
        "subtitle": _text(next((t.get("title") for t in titles if t.get("titleType") == "Subtitle"), "")),
        "authors": _people(a.get("creators")), "editors": [], "container": _text(container.get("title")),
        "short_container": "", "institution": "",
        "publisher": _text(publisher.get("name") if isinstance(publisher, dict) else publisher),
        "year": int(year) if str(year or "").isdigit() else None, "month": None, "day": None,
        "volume": str(container.get("volume") or ""), "issue": str(container.get("issue") or ""),
        "pages": "-".join(str(p) for p in (container.get("firstPage"), container.get("lastPage")) if p),
        "article_number": "", "doi": a.get("doi") or "", "references_count": None, "cited_by_count": None,
        "licenses": [r["rightsUri"] for r in a.get("rightsList") or [] if isinstance(r, dict) and r.get("rightsUri")],
        "funders": [_compact({"name": _text(f.get("funderName")), "awards": [f["awardNumber"]] if f.get("awardNumber")
                              else []}) for f in (a.get("fundingReferences") or [])[:8] if isinstance(f, dict)],
        "abstract": clip(_text(abstract), 4000),
    }


def full_title(rec: Dict[str, Any]) -> str:
    title, subtitle = rec.get("title") or "", rec.get("subtitle") or ""
    if subtitle and subtitle.lower() not in title.lower():
        title = f"{title} {subtitle}" if title.endswith(("?", "!", ":")) else f"{title}: {subtitle}"
    return title or "[Untitled]"


def _iso(rec: Dict[str, Any]) -> str:
    if not rec.get("year"):
        return ""
    text = f"{rec['year']:04d}"
    if rec.get("month"):
        text += f"-{rec['month']:02d}" + (f"-{rec['day']:02d}" if rec.get("day") else "")
    return text


def work_summary(rec: Dict[str, Any], abstract_limit: int = 1500, max_authors: int = 12) -> Dict[str, Any]:
    names = [_full(p) for p in rec["authors"]]
    doi = rec["doi"]
    return _compact({
        "doi": doi, "doi_url": f"https://doi.org/{doi}" if doi else "", "title": full_title(rec),
        "authors": names[:max_authors], "authors_total": len(names) if len(names) > max_authors else None,
        "container": rec["container"], "publisher": rec["publisher"], "published": _iso(rec), "type": rec["type"],
        "volume": rec["volume"], "issue": rec["issue"], "pages": rec["pages"] or rec["article_number"],
        "references_count": rec["references_count"], "cited_by_count": rec["cited_by_count"],
        "license": rec["licenses"][:3], "funders": rec["funders"], "abstract": clip(rec["abstract"], abstract_limit),
        "registration_agency": rec["registration_agency"] if rec["registration_agency"] != "Crossref" else "",
    })


def _kind(work_type: str) -> str:
    t = (work_type or "").lower()
    if t in ("journal-article", "article", "article-journal", "review", "letter", "editorial"):
        return "journal"
    if t in ("proceedings-article", "paper-conference", "conference-paper"):
        return "conference"
    if t in ("book-chapter", "book-part", "book-section", "reference-entry", "book-track", "chapter"):
        return "chapter"
    if t in ("book", "monograph", "edited-book", "reference-book", "book-set"):
        return "book"
    return {"posted-content": "preprint", "preprint": "preprint", "dissertation": "thesis", "report": "report",
            "standard": "report", "dataset": "dataset", "database": "dataset"}.get(t, "other")


def _initials(given: str) -> str:
    out = []
    for token in given.replace(".", ". ").split():
        pieces = [p[0].upper() + "." for p in (re.sub(r"[^\w]", "", s) for s in re.split(r"[-\u2010\u2011]", token))
                  if p and p[0].isalpha()]
        if pieces:
            out.append("-".join(pieces))
    return " ".join(out)


def _sfx(p: Dict[str, str]) -> str:
    return f", {p['suffix']}" if p.get("suffix") else ""


def _full(p: Dict[str, str]) -> str:
    return p["name"] if not p["family"] else f"{p['given']} {p['family']}".strip() + _sfx(p)


def _inverted(p: Dict[str, str]) -> str:
    return p["name"] if not p["family"] else (f"{p['family']}, {p['given']}" if p["given"] else p["family"]) + _sfx(p)


def _initial_first(p: Dict[str, str]) -> str:
    return p["name"] if not p["family"] else f"{_initials(p['given'])} {p['family']}".strip() + _sfx(p)


def _surname(p: Dict[str, str]) -> str:
    return p["family"] or p["name"]


def _join(names: List[str], conj: str, serial: bool = True) -> str:
    if len(names) <= 1:
        return "".join(names)
    if len(names) == 2:
        return f"{names[0]}{',' if serial and conj == '&' else ''} {conj} {names[1]}"
    return ", ".join(names[:-1]) + f"{',' if serial else ''} {conj} {names[-1]}"


def _end(text: str, mark: str = ".") -> str:
    text = text.rstrip()
    return text if not text or text[-1] in ".?!" else text + mark


def _pages(pages: str, dash: str = "–") -> str:
    return re.sub(r"\s*(?:--|[-\u2010\u2011\u2012\u2013\u2014])\s*", dash, pages.strip())


def _mla_pages(pages: str) -> str:
    match = re.fullmatch(r"(\d+)[-\u2010-\u2014]+(\d+)", pages.strip())
    if not match or len(match.group(1)) != len(match.group(2)) or len(match.group(1)) < 3:
        return _pages(pages)
    first, second = match.groups()
    common = len(os.path.commonprefix([first, second]))
    return f"{first}–{second[min(common, len(second) - 2):]}"


MINOR = {"a", "an", "the", "and", "but", "or", "nor", "for", "so", "yet", "as", "at", "by", "in", "of", "on", "per",
         "to", "via", "vs", "from", "into", "onto", "with", "upon", "than"}


def title_case(title: str) -> str:
    """Headline case for MLA and Chicago; words that already contain capitals (acronyms, names) are kept."""
    words, out = title.split(" "), []
    for i, word in enumerate(words):
        force = i == 0 or i == len(words) - 1 or (out and out[-1].endswith((":", "?", "!", "—")))
        pieces = re.split(r"([-\u2010/])", word)
        for j, piece in enumerate(pieces):
            letters = re.sub(r"[^A-Za-z]", "", piece)
            if letters and letters.islower() and not (letters in MINOR and not (force and j == 0)):
                pieces[j] = re.sub(r"[a-z]", lambda m: m.group().upper(), piece, count=1)
        out.append("".join(pieces))
    return " ".join(out)


MLA_MONTHS = ["Jan.", "Feb.", "Mar.", "Apr.", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec."]
IEEE_MONTHS = ["Jan.", "Feb.", "Mar.", "Apr.", "May", "Jun.", "Jul.", "Aug.", "Sep.", "Oct.", "Nov.", "Dec."]


def _doi_url(rec: Dict[str, Any]) -> str:
    return f"https://doi.org/{rec['doi']}" if rec.get("doi") else ""


def _host(rec: Dict[str, Any]) -> str:
    return rec["container"] or rec["institution"] or rec["publisher"]


def cite_apa(rec: Dict[str, Any]) -> str:
    names = [p["name"] if not p["family"] else p["family"] + (f", {_initials(p['given'])}" if p["given"] else "")
             + _sfx(p) for p in rec["authors"]]
    if len(names) > 20:
        authors = ", ".join(names[:19]) + ", . . . " + names[-1]
    else:
        authors = _join(names, "&")
    date = f"({rec['year']})." if rec["year"] else "(n.d.)."
    kind, title, pages = _kind(rec["type"]), full_title(rec), _pages(rec["pages"])
    label = {"preprint": " [Preprint]", "dataset": " [Data set]"}.get(kind, "")
    if kind == "thesis":
        label = f" [Doctoral dissertation{', ' + rec['institution'] if rec['institution'] else ''}]"
    head = f"{_end(authors)} {date} {_end(title + label)}" if authors else f"{_end(title + label)} {date}"
    if kind == "journal":
        source = rec["container"] + (f", {rec['volume']}" if rec["volume"] else "")
        source += f"({rec['issue']})" if rec["issue"] and rec["volume"] else ""
        source += f", {pages}" if pages else (f", Article {rec['article_number']}" if rec["article_number"] else "")
        tail = [_end(source)] if rec["container"] else []
    elif kind in ("chapter", "conference") and rec["container"]:
        eds = rec["editors"]
        editors = (_join([_initial_first(p) for p in eds], "&", serial=len(eds) > 2)
                   + (" (Ed.), " if len(eds) == 1 else " (Eds.), ")) if eds else ""
        tail = [_end(f"In {editors}{rec['container']}" + (f" (pp. {pages})" if pages else ""))]
        tail += [_end(rec["publisher"])] if rec["publisher"] else []
    elif kind == "thesis":
        tail = [_end(rec["publisher"])] if rec["publisher"] and rec["publisher"] != rec["institution"] else []
    else:
        host = rec["publisher"] if kind in ("book", "report", "dataset") else _host(rec)
        tail = [_end(host)] if host else []
    return " ".join([head] + tail + ([_doi_url(rec)] if rec["doi"] else []))


def _mla_date(rec: Dict[str, Any]) -> str:
    if not rec["year"]:
        return ""
    month = MLA_MONTHS[rec["month"] - 1] + " " if rec["month"] and 1 <= rec["month"] <= 12 else ""
    return (f"{rec['day']} " if rec["day"] and month else "") + month + str(rec["year"])


def cite_mla(rec: Dict[str, Any]) -> str:
    people = rec["authors"]
    if not people:
        authors = ""
    elif len(people) == 1:
        authors = _inverted(people[0])
    elif len(people) == 2:
        authors = f"{_inverted(people[0])}, and {_full(people[1])}"
    else:
        authors = f"{_inverted(people[0])}, et al"
    kind, title = _kind(rec["type"]), title_case(full_title(rec))
    title_part = _end(title) if kind in ("book", "report", "thesis") else f"“{_end(title)}”"
    pages = f"pp. {_mla_pages(rec['pages'])}" if rec["pages"] else ""
    if kind == "journal":
        bits = [rec["container"], f"vol. {rec['volume']}" if rec["volume"] else "",
                f"no. {rec['issue']}" if rec["issue"] else "", _mla_date(rec), pages]
    elif kind in ("chapter", "conference"):
        editors = "edited by " + _join([_full(p) for p in rec["editors"]], "and", False) if rec["editors"] else ""
        bits = [title_case(rec["container"]), editors, rec["publisher"], _mla_date(rec), pages]
    elif kind in ("book", "report", "thesis"):
        bits = [rec["publisher"] or rec["institution"], _mla_date(rec)]
    else:
        bits = [_host(rec), _mla_date(rec)]
    parts = ([_end(authors)] if authors else []) + [title_part]
    source = ", ".join(b for b in bits if b)
    parts += [_end(source)] if source else []
    parts += [_end(_doi_url(rec))] if rec["doi"] else []
    return " ".join(parts)


def cite_chicago(rec: Dict[str, Any]) -> str:
    people = rec["authors"]
    names = ([_inverted(people[0])] + [_full(p) for p in people[1:]]) if people else []
    if len(names) > 10:
        authors = ", ".join(names[:7]) + ", et al."
    else:
        authors = f"{names[0]}, and {names[1]}" if len(names) == 2 else _join(names, "and")
    kind, title, pages = _kind(rec["type"]), title_case(full_title(rec)), _pages(rec["pages"])
    year = str(rec["year"] or "n.d.")
    titled = _end(title) if kind in ("book", "report", "thesis") else f"“{_end(title)}”"
    head = f"{_end(authors)} {year}. {titled}" if authors else f"{titled} {year}."
    if kind == "journal":
        source = rec["container"] + (f" {rec['volume']}" if rec["volume"] else "")
        source += f" ({rec['issue']})" if rec["issue"] else ""
        source += (f": {pages}" if rec["volume"] or rec["issue"] else f", {pages}") if pages else ""
        tail = [_end(source)] if rec["container"] else []
    elif kind in ("chapter", "conference") and rec["container"]:
        editors = ", edited by " + _join([_full(p) for p in rec["editors"]], "and") if rec["editors"] else ""
        tail = [_end(f"In {title_case(rec['container'])}{editors}" + (f", {pages}" if pages else ""))]
        tail += [_end(rec["publisher"])] if rec["publisher"] else []
    elif kind == "thesis":
        tail = [_end("PhD diss." + (f", {rec['institution'] or rec['publisher']}" if _host(rec) else ""))]
    else:
        host = rec["publisher"] if kind in ("book", "report", "dataset") else _host(rec)
        tail = [_end(host)] if host else []
    return " ".join([head] + tail + ([_end(_doi_url(rec))] if rec["doi"] else []))


def cite_ieee(rec: Dict[str, Any]) -> str:
    names = [_initial_first(p) for p in rec["authors"]]
    authors = f"{names[0]} et al." if len(names) > 6 else _join(names, "and", serial=len(names) > 2)
    kind, title, pages = _kind(rec["type"]), full_title(rec), _pages(rec["pages"])
    month = IEEE_MONTHS[rec["month"] - 1] + " " if rec["month"] and 1 <= rec["month"] <= 12 else ""
    year = str(rec["year"] or "")
    pp = (f"pp. {pages}" if re.search(r"[–-]", pages) else f"p. {pages}") if pages else (
        f"Art. no. {rec['article_number']}" if rec["article_number"] else "")
    if kind == "book":
        bits = [f"{title}. {rec['publisher']}".rstrip(". "), year]
    elif kind == "journal":
        bits = [f"“{title},”", rec["short_container"] or rec["container"],
                f"vol. {rec['volume']}" if rec["volume"] else "", f"no. {rec['issue']}" if rec["issue"] else "",
                pp, (month + year).strip()]
    elif kind in ("chapter", "conference"):
        eds = rec["editors"]
        editors = (_join([_initial_first(p) for p in eds], "and") + (", Ed." if len(eds) == 1 else ", Eds.")
                   ) if eds and kind == "chapter" else ""
        bits = [f"“{title},”", f"in {rec['container']}" if rec["container"] else "", editors,
                rec["publisher"] if kind == "chapter" else "", year, pp]
    else:
        bits = [f"“{title},”", _host(rec), (month + year).strip()]
    text = ", ".join(b for b in [authors] + bits if b).replace(",”,", ",”")
    if text.endswith(",”"):
        return text[:-2] + "”" + (f", doi: {rec['doi']}." if rec["doi"] else ".")
    return text + (f", doi: {rec['doi']}." if rec["doi"] else ".")


def _bib_escape(text: str) -> str:
    text = text.replace("\\", r"\textbackslash{}")
    for char in "&%$#_{}":
        text = text.replace(char, "\\" + char)
    return text.replace("~", r"\textasciitilde{}").replace("^", r"\textasciicircum{}")


def _bib_protect(title: str) -> str:
    """Brace words with capitals after the first letter (BERT, iPhone) so BibTeX styles keep their case."""
    return " ".join("{" + w + "}" if re.search(r"(?<=.)[A-Z]", re.sub(r"[^A-Za-z]", "", w)) else w
                    for w in title.split(" "))


BIB_TYPES = {"journal": "article", "conference": "inproceedings", "chapter": "incollection", "book": "book",
             "thesis": "phdthesis", "report": "techreport"}
STOP = {"a", "an", "the", "on", "of", "in", "for", "and", "to", "is", "with", "towards", "toward", "from"}


def bibtex_key(rec: Dict[str, Any]) -> str:
    first = rec["authors"][0] if rec["authors"] else {}
    base = re.sub(r"[^a-z]", "", _ascii(_surname(first) if first else "").lower().split(" ")[-1]) or "anon"
    word = next((w for w in re.findall(r"[a-z0-9]+", _ascii(full_title(rec)).lower()) if w not in STOP), "")
    return f"{base}{rec['year'] or ''}{word}"


def cite_bibtex(rec: Dict[str, Any]) -> str:
    kind = _kind(rec["type"])
    entry = BIB_TYPES.get(kind, "misc")

    def name(p: Dict[str, str]) -> str:
        if not p["family"]:
            return "{" + _bib_escape(p["name"]) + "}"
        return _bib_escape(p["family"] + (f", {p['suffix']}" if p["suffix"] else "")
                           + (f", {p['given']}" if p["given"] else ""))

    fields = [("author", " and ".join(name(p) for p in rec["authors"])),
              ("editor", " and ".join(name(p) for p in rec["editors"]) if kind in ("chapter", "conference") else ""),
              ("title", _bib_protect(_bib_escape(full_title(rec)))),
              ("journal" if kind == "journal" else "booktitle",
               _bib_escape(rec["container"]) if kind in ("journal", "conference", "chapter") else ""),
              ("year", str(rec["year"] or "")), ("volume", rec["volume"]),
              ("number", rec["issue"]), ("pages", _pages(rec["pages"], "--")),
              ("school" if kind == "thesis" else "institution" if kind == "report" else "publisher",
               _bib_escape(rec["institution"] or rec["publisher"] if kind in ("thesis", "report") else rec["publisher"])),
              ("note", "Preprint" if kind == "preprint" else ""),
              ("doi", rec["doi"]), ("url", _doi_url(rec))]
    body = ",\n".join(f"  {k} = {{{v}}}" for k, v in fields if v)
    return f"@{entry}{{{bibtex_key(rec)},\n{body}\n}}"


def in_text(rec: Dict[str, Any], style: str) -> str:
    surnames = [_surname(p) for p in rec["authors"]]
    if not surnames:
        surnames = [f"“{clip(title_case(full_title(rec)), 40)}”"]
    year = str(rec["year"] or "n.d.")
    if style == "apa":
        who = surnames[0] + " et al." if len(surnames) > 2 else " & ".join(surnames)
        return f"({who}, {year})"
    if style == "mla":
        return "(" + (surnames[0] + " et al." if len(surnames) > 2 else " and ".join(surnames)) + ")"
    who = surnames[0] + " et al." if len(surnames) > 3 else _join(surnames, "and")
    return f"({who} {year})"


FORMATTERS = {"apa": cite_apa, "mla": cite_mla, "chicago": cite_chicago, "ieee": cite_ieee, "bibtex": cite_bibtex}
STYLE_ALIASES = {"apa": "apa", "apa7": "apa", "mla": "mla", "mla9": "mla", "chicago": "chicago",
                 "chicagoauthordate": "chicago", "authordate": "chicago", "cmos": "chicago", "ieee": "ieee",
                 "bibtex": "bibtex", "bib": "bibtex", "biblatex": "bibtex", "latex": "bibtex"}


def parse_styles(value: Any) -> List[str]:
    items = value if isinstance(value, (list, tuple)) else re.split(r"[,;|/+]|\band\b", str(value or ""))
    styles: List[str] = []
    for item in items:
        key = re.sub(r"(\d)th$", r"\1", re.sub(r"[^a-z0-9]", "", str(item).lower()))
        if key == "all":
            return list(FORMATTERS)
        if not key:
            continue
        if key not in STYLE_ALIASES:
            raise ToolError(f"Unknown citation style {item!r}. Supported: apa, mla, chicago (author-date), ieee, "
                            "bibtex, or 'all'. Harvard is not built in; APA is the closest.")
        if STYLE_ALIASES[key] not in styles:
            styles.append(STYLE_ALIASES[key])
    return styles or list(FORMATTERS)


# --------------------------------------------------------------------------- #
# Crossref
# --------------------------------------------------------------------------- #
CROSSREF_SELECT = ("DOI,title,subtitle,author,editor,container-title,short-container-title,publisher,published,"
                   "published-print,published-online,issued,type,volume,issue,page,references-count,"
                   "is-referenced-by-count,license,funder,abstract")
CROSSREF_TYPES = {"journal-article", "proceedings-article", "book-chapter", "book", "monograph", "edited-book",
                  "reference-book", "posted-content", "dissertation", "report", "dataset", "standard",
                  "reference-entry", "book-part", "peer-review", "component", "other"}
TYPE_ALIASES = {"article": "journal-article", "journal": "journal-article", "conference": "proceedings-article",
                "proceedings": "proceedings-article", "paper": "journal-article", "chapter": "book-chapter",
                "preprint": "posted-content", "thesis": "dissertation", "data": "dataset"}


def _crossref_error(exc: ToolError, doi: str = "") -> str:
    message = str(exc)
    if "(429)" in message:
        return "Crossref's public pool is rate limiting requests (429). Wait a few seconds and try again."
    if doi and "404" in message:
        return (f"Neither Crossref nor DataCite has a record of DOI {doi}. Check it, or find the work with "
                "OpenAlex_Tool or action='search'.")
    return message


class Crossref_Tool(BaseTool):
    tool_category = "Research"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Crossref_Tool",
            tool_description=(
                "Looks up scholarly works in Crossref, the DOI registry of most journals, publishers and conferences: "
                "full metadata for a DOI (title, authors, journal, publisher, date, type, volume/issue/pages, "
                "reference and cited-by counts, license, funders, abstract when deposited), bibliographic search "
                "with year/type/author filters, and ready-made citations in APA 7, MLA 9, Chicago author-date, IEEE "
                "and BibTeX (action='cite'). DOIs from DataCite (arXiv, Zenodo) are looked up there. For citation "
                "graphs and open-access links use OpenAlex_Tool; for TLDR summaries Semantic_Scholar_Tool."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'work' (metadata for DOIs), 'search' (find works) or 'cite' (formatted citations). "
                          "Default: 'work' when a DOI is given, else 'search'.",
                "doi": "str - A DOI, doi.org URL or 'doi:' form, e.g. '10.1038/nature14539'; up to 10 separated by "
                       "spaces or semicolons for work/cite.",
                "query": "str - Search words or a reference string (title, authors, year); with action='cite' and no "
                         "DOI, the best match is cited.",
                "author": "str - Author name to match (search only), e.g. 'Hinton'.",
                "year": "str - Publication year or range (search): '2020', '2018-2023', '2015-' or '-2010'.",
                "type": "str - Work type filter (search): 'journal-article', 'proceedings-article', 'book-chapter', "
                        "'book', 'posted-content' (preprints), 'dissertation', 'report' or 'dataset'.",
                "sort": "str - Search order: 'relevance' (default), 'newest', 'oldest' or 'cited'.",
                "style": "str - For cite: 'apa', 'mla', 'chicago', 'ieee', 'bibtex', a comma list, or 'all' "
                         "(default; with several DOIs the default is 'apa').",
                "limit": "int - Search results (default 5, at most 20).",
                "offset": "int - Skip this many search results (paging, default 0).",
            },
            output_type=("dict - work: {'doi', 'title', 'authors', 'container', 'publisher', 'published', 'type', "
                         "'cited_by_count', 'references_count', 'license', 'funders', 'abstract', ...}; search: "
                         "{'total_results', 'results': [...]}; cite: {'citations': {style: text}, 'in_text': {...}} "
                         "or {'reference_lists': {style: [...]}} for several DOIs; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(doi="https://doi.org/10.1038/nature14539")',
                 "description": "Full Crossref metadata for a DOI."},
                {"command": 'execution = tool.execute(action="search", query="graph neural networks drug discovery", '
                            'year="2020-2024", type="journal-article", sort="cited", limit=5)',
                 "description": "Most cited journal articles on a topic since 2020."},
                {"command": 'execution = tool.execute(action="cite", doi="10.1038/nature14539", style="apa,bibtex")',
                 "description": "APA 7 and BibTeX citations for a DOI."},
                {"command": 'execution = tool.execute(action="cite", doi="10.1038/nature14539; 10.1126/science.1127647",'
                            ' style="ieee")',
                 "description": "A numbered IEEE reference list for two DOIs."},
            ],
            user_metadata={
                "limitation": ("Only DOI-registered works (plus DataCite DOIs); no full text, and abstracts only when "
                               "the publisher deposited one. Citations are built from the metadata: APA/IEEE titles "
                               "keep the publisher's capitalization (check sentence case and proper nouns), italics "
                               "are not marked, and missing metadata (pages, issue) is left out. Search matches "
                               "metadata loosely; corrections and errata can rank high."),
                "best_practice": ("Cite by DOI whenever known; if only a title is known, search first and pick the DOI. "
                                  "Use sort='cited' for influential works. For arXiv preprints use "
                                  "ArXiv_Paper_Searcher_Tool, for biomedical literature Pubmed_Search_Tool, for "
                                  "citing works and open-access copies OpenAlex_Tool."),
            },
        )

    def execute(self, action: str = "", doi: Any = "", query: str = "", author: str = "", year: Any = "",
                type: str = "", sort: str = "relevance", style: Any = "all", limit: Any = 5,
                offset: Any = 0) -> Dict[str, Any]:
        raw_action = (action or "").strip().lower()
        action = {"lookup": "work", "get": "work", "doi": "work", "metadata": "work", "citation": "cite",
                  "format": "cite", "bibtex": "cite", "find": "search"}.get(raw_action, raw_action)
        if raw_action == "bibtex" and str(style).strip().lower() in ("", "all"):
            style = "bibtex"
        query = clip((query or "").strip(), 500)
        dois = split_dois(doi)
        if not dois and normalize_doi(query):
            dois, query = [query], ""
        action = action or ("work" if dois else "search")
        try:
            if action == "search":
                return self._search(query, author, year, type, sort, _int(limit, 5, 1, 20), _int(offset, 0, 0, 5000))
            if action not in ("work", "cite"):
                return error_result(f"Unknown action {action!r}: use 'work', 'search' or 'cite'.")
            styles = parse_styles(style) if action == "cite" else []
            if not dois:
                if action == "cite" and query:
                    return self._cite_by_query(query, styles)
                return error_result("Give a DOI, e.g. doi='10.1038/nature14539' (or a query to search).")
            if len(dois) > 10:
                return error_result("At most 10 DOIs per call.")
            bad = [d for d in dois if not normalize_doi(d)]
            if bad:
                return error_result(f"Not a DOI: {bad[0]!r}. DOIs look like '10.1038/nature14539'.")
            return self._works([normalize_doi(d) for d in dois], action, styles,
                               style_given=str(style).strip().lower() not in ("", "all"))
        except ToolError as exc:
            return error_result(_crossref_error(exc))

    @staticmethod
    def _record(doi: str) -> Dict[str, Any]:
        try:
            message = _get(f"{CROSSREF}/works/{quote(doi, safe='/:;()')}", cache_ttl=3600).get("message") or {}
            return crossref_record(message)
        except ToolError as exc:
            if "404" not in str(exc):
                raise
        try:
            data = _get(f"{DATACITE}/dois/{quote(doi, safe='/:;()')}", cache_ttl=3600)
        except ToolError as exc:
            raise ToolError(_crossref_error(exc, doi)) from None
        return datacite_record(((data or {}).get("data") or {}).get("attributes") or {})

    def _works(self, dois: List[str], action: str, styles: List[str], style_given: bool) -> Dict[str, Any]:
        records, missing, skipped = [], [], []
        for doi in dois:
            if records and time_left(60) < 12:
                skipped.append(doi)
                continue
            try:
                records.append(self._record(doi))
            except ToolError as exc:
                if len(dois) == 1:
                    raise
                missing.append({"doi": doi, "error": str(exc)})
        if not records:
            return error_result("None of the DOIs was found.", not_found=missing)
        source = "Crossref REST API (api.crossref.org)" + (
            ", DataCite" if any(r["registration_agency"] == "DataCite" for r in records) else "")
        extra = _compact({"not_found": missing, "skipped_for_time": skipped})
        if action == "work":
            if len(dois) == 1:
                return {**work_summary(records[0]), "source": source}
            return _fit({"works": [work_summary(r, 400) for r in records], **extra, "source": source}, "works")
        if len(dois) == 1:
            rec = records[0]
            return _compact({"doi": rec["doi"], "title": full_title(rec), "type": rec["type"],
                             "citations": {s: FORMATTERS[s](rec) for s in styles},
                             "in_text": {s: in_text(rec, s) for s in styles if s in ("apa", "mla", "chicago")},
                             "note": "Italics are not marked; APA and IEEE titles keep the publisher's capitalization.",
                             "source": source})
        if not style_given:
            styles = ["apa"]
        lists: Dict[str, Any] = {}
        for s in styles:
            entries = [FORMATTERS[s](r) for r in records]
            if s == "ieee":
                lists[s] = [f"[{i}] {e}" for i, e in enumerate(entries, 1)]
            elif s == "bibtex":
                lists[s] = "\n\n".join(entries)
            else:
                lists[s] = sorted(entries, key=lambda e: _ascii(e).lower())
            if len(json.dumps(lists, ensure_ascii=False)) > MAX_CHARS - 1000:
                lists.pop(s)
                extra["note"] = f"Styles from {s!r} on were left out to keep the answer short; ask for them separately."
                break
        return {"reference_lists": lists, "works": [{"doi": r["doi"], "title": full_title(r)} for r in records],
                **extra, "source": source}

    def _cite_by_query(self, query: str, styles: List[str]) -> Dict[str, Any]:
        data = _get(f"{CROSSREF}/works", params={"query.bibliographic": query, "rows": 1, "select": CROSSREF_SELECT})
        items = (data.get("message") or {}).get("items") or []
        if not items:
            return error_result(f"Crossref found no work matching {query!r}; give the DOI instead.")
        rec = crossref_record(items[0])
        return _compact({"doi": rec["doi"], "title": full_title(rec), "type": rec["type"],
                         "citations": {s: FORMATTERS[s](rec) for s in styles},
                         "in_text": {s: in_text(rec, s) for s in styles if s in ("apa", "mla", "chicago")},
                         "note": "Matched by search: check that this is the intended work (or cite by DOI).",
                         "source": "Crossref REST API (api.crossref.org)"})

    @staticmethod
    def _search(query: str, author: str, year: Any, work_type: str, sort: str, limit: int,
                offset: int) -> Dict[str, Any]:
        author = clip((author or "").strip(), 200)
        if not query and not author:
            return error_result("Give a query (title words, topic or a reference string) or an author.")
        params: Dict[str, Any] = {"rows": limit, "select": CROSSREF_SELECT}
        if offset:
            params["offset"] = offset
        if query:
            params["query"] = query
        if author:
            params["query.author"] = author
        filters = []
        start, end = parse_years(year)
        if start:
            filters.append(f"from-pub-date:{start}")
        if end:
            filters.append(f"until-pub-date:{end}")
        if work_type:
            wanted = TYPE_ALIASES.get(work_type.strip().lower(), work_type.strip().lower())
            if wanted not in CROSSREF_TYPES:
                return error_result(f"Unknown type {work_type!r}. Use one of: {', '.join(sorted(CROSSREF_TYPES))}.")
            filters.append(f"type:{wanted}")
        if filters:
            params["filter"] = ",".join(filters)
        order = (sort or "relevance").strip().lower()
        if order in ("newest", "published", "recent", "date"):
            params.update(sort="published", order="desc")
        elif order == "oldest":
            params.update(sort="published", order="asc")
        elif order in ("cited", "citations", "most_cited", "is-referenced-by-count"):
            params.update(sort="is-referenced-by-count", order="desc")
        data = _get(f"{CROSSREF}/works", params=params)
        message = data.get("message") or {}
        per_item = max(200, 4000 // limit)
        results = [work_summary(crossref_record(m), per_item, 6) for m in message.get("items") or []]
        return _fit({"query": query or None, "author": author or None, "total_results": message.get("total-results"),
                     "results": results, "source": "Crossref REST API (api.crossref.org/works)"})


# --------------------------------------------------------------------------- #
# OpenAlex
# --------------------------------------------------------------------------- #
OA_WORK_FIELDS = ("id,doi,display_name,publication_year,publication_date,type,primary_location,authorships,"
                  "cited_by_count,open_access,best_oa_location,primary_topic,topics,abstract_inverted_index,"
                  "referenced_works_count,is_retracted,language")
OA_SORTS = {"relevance": "relevance_score:desc", "cited": "cited_by_count:desc", "citations": "cited_by_count:desc",
            "most_cited": "cited_by_count:desc", "newest": "publication_date:desc", "recent": "publication_date:desc",
            "date": "publication_date:desc", "oldest": "publication_date:asc"}


def _short_id(value: Any) -> str:
    return str(value or "").rsplit("/", 1)[-1]


def oa_abstract(index: Any, limit: int) -> str:
    """The abstract from OpenAlex's inverted index ({word: [positions]})."""
    if not isinstance(index, dict):
        return ""
    words = sorted((p, w) for w, places in index.items() if isinstance(places, list)
                   for p in places if isinstance(p, int) and 0 <= p < 5000)
    return clip(" ".join(w for _, w in words), limit)


def oa_work_path(ref: Any) -> str:
    """The /works/{path} for an OpenAlex id or URL, DOI, PMID, PMCID or arXiv id."""
    text = str(ref or "").strip()
    match = re.match(r"^(?:https?://(?:api\.)?openalex\.org/(?:works/)?)?(W\d+)$", text, re.I)
    if match:
        return match.group(1).upper()
    match = re.match(r"^(?:pmid:\s*|https?://pubmed\.ncbi\.nlm\.nih\.gov/)(\d+)/?$", text, re.I)
    if match:
        return f"pmid:{match.group(1)}"
    match = re.match(r"^(?:pmcid:\s*)?(PMC\d+)$", text, re.I)
    if match:
        return f"pmcid:{match.group(1).upper()}"
    doi = normalize_doi(text)
    if doi:
        return f"doi:{doi}"
    match = ARXIV_RE.match(text)
    if match:
        return f"doi:10.48550/arxiv.{match.group(1)}"
    raise ToolError(f"Could not read a work id from {text!r}: give a DOI, an OpenAlex id (W123...), "
                    "'pmid:123' or an arXiv id.")


def _oa_params(params: Dict[str, Any]) -> Dict[str, Any]:
    key = (os.getenv("OPENALEX_API_KEY") or "").strip()
    return {**params, "api_key": key} if key else params


def _oa_error(exc: ToolError) -> str:
    message = str(exc)
    if "(429)" in message:
        return ("OpenAlex's rate limit or daily budget is used up (429). Without a key the budget is small and "
                "shared by this server's network; a free OPENALEX_API_KEY raises it 10×. Try again later.")
    if "(403)" in message and os.getenv("OPENALEX_API_KEY"):
        return "OpenAlex refused the request (403): check that OPENALEX_API_KEY is valid and activated."
    if "404" in message:
        return "OpenAlex has no record with that id or DOI."
    return message


def oa_work(w: Dict[str, Any], abstract_limit: int = 400, max_authors: int = 6) -> Dict[str, Any]:
    authorships = w.get("authorships") or []
    authors = []
    for a in authorships[:max_authors]:
        name = (a.get("author") or {}).get("display_name") or a.get("raw_author_name") or "?"
        insts = [i.get("display_name") for i in a.get("institutions") or [] if i.get("display_name")][:2]
        authors.append(f"{name} ({'; '.join(insts)})" if insts else name)
    loc, oa, best = w.get("primary_location") or {}, w.get("open_access") or {}, w.get("best_oa_location") or {}
    return _compact({
        "id": _short_id(w.get("id")), "doi": normalize_doi(w.get("doi")), "title": _text(w.get("display_name")),
        "year": w.get("publication_year"), "type": w.get("type"),
        "venue": (loc.get("source") or {}).get("display_name") or loc.get("raw_source_name"),
        "authors": authors, "authors_total": len(authorships) if len(authorships) > max_authors else None,
        "cited_by_count": w.get("cited_by_count"),
        "open_access": _compact({"is_oa": oa.get("is_oa"), "status": oa.get("oa_status"),
                                 "url": oa.get("oa_url") or best.get("landing_page_url"),
                                 "pdf_url": best.get("pdf_url")}),
        "topics": [t.get("display_name") for t in (w.get("topics") or [])[:3] if t.get("display_name")],
        "field": ((w.get("primary_topic") or {}).get("field") or {}).get("display_name"),
        "referenced_works_count": w.get("referenced_works_count"),
        "is_retracted": True if w.get("is_retracted") else None,
        "abstract": oa_abstract(w.get("abstract_inverted_index"), abstract_limit),
    })


class OpenAlex_Tool(BaseTool):
    tool_category = "Research"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="OpenAlex_Tool",
            tool_description=(
                "Searches OpenAlex, an open index of 250M+ scholarly works, authors and institutions: works by keyword "
                "with year/open-access/type filters, sorted by relevance, citations or date; one work by DOI, "
                "OpenAlex id, PMID or arXiv id (venue, authors with institutions, citation count, open-access status "
                "and link, topics, abstract); works citing or cited by a work; author and institution profiles "
                "(h-index, works and citation counts); and counts grouped by year, type, country etc. (group_by). "
                "Use it for bibliometrics and open-access copies; for formatted citations use Crossref_Tool, for "
                "TLDR summaries Semantic_Scholar_Tool."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'search' (works, default), 'work' (one work), 'citing' (works citing it), "
                          "'references' (works it cites), 'authors' or 'institutions' (profile search).",
                "query": "str - Search words (search/authors/institutions); for work/citing/references an id may be "
                         "given here instead of work_id.",
                "work_id": "str - For work/citing/references: a DOI, OpenAlex id 'W2963341956', 'pmid:123' or arXiv id.",
                "year": "str - Publication year or range: '2021', '2020-2024', '2018-'.",
                "open_access_only": "bool - Only open-access works (default False).",
                "type": "str - Work type filter, e.g. 'article', 'preprint', 'review', 'book-chapter', 'dataset'.",
                "filter": "str - Extra raw OpenAlex filter, e.g. 'authorships.author.id:A5086198262' or "
                          "'authorships.institutions.country_code:DE'.",
                "sort": "str - 'relevance' (default with a query), 'cited', 'newest' or 'oldest'.",
                "group_by": "str - With search/citing/references: return counts per group instead of works, e.g. "
                            "'publication_year', 'type', 'open_access.oa_status', "
                            "'authorships.institutions.country_code', 'primary_topic.field.id'.",
                "limit": "int - Results (default 5, at most 25).",
                "page": "int - Result page (default 1).",
            },
            output_type=("dict - search/citing/references: {'total', 'results': [{'id', 'doi', 'title', 'year', "
                         "'venue', 'authors', 'cited_by_count', 'open_access', 'topics', 'abstract', ...}]} or "
                         "{'groups': [{'key', 'name', 'count'}]}; work: one such record; authors/institutions: "
                         "{'results': [{'id', 'name', 'works_count', 'cited_by_count', 'h_index', ...}]}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(query="large language models code generation", '
                            'year="2021-2024", open_access_only=True, sort="cited", limit=5)',
                 "description": "Most cited open-access works on a topic."},
                {"command": 'execution = tool.execute(action="work", work_id="10.1038/nature14539")',
                 "description": "One work by DOI with authors, institutions, open-access link and abstract."},
                {"command": 'execution = tool.execute(action="citing", work_id="W2963341956", '
                            'group_by="publication_year")',
                 "description": "How many works cite a paper, per year."},
                {"command": 'execution = tool.execute(action="authors", query="Yoshua Bengio")',
                 "description": "Author profile: h-index, works, citations, institutions."},
            ],
            user_metadata={
                "limitation": ("Keyless use shares a small daily budget per network and can hit 429; abstracts are "
                               "missing for some publishers; author disambiguation and institution matching are "
                               "automatic and can be wrong; counts differ from Google Scholar."),
                "best_practice": ("To list an author's works: action='authors' to get the A-id, then search with "
                                  "filter='authorships.author.id:A...' and sort='cited'. Use group_by for trends "
                                  "instead of paging. For arXiv preprints use ArXiv_Paper_Searcher_Tool, for "
                                  "biomedical literature Pubmed_Search_Tool, for citations in APA/BibTeX "
                                  "Crossref_Tool."),
            },
        )

    def execute(self, action: str = "search", query: str = "", work_id: str = "", year: Any = "",
                open_access_only: Any = False, type: str = "", filter: str = "", sort: str = "",
                group_by: str = "", limit: Any = 5, page: Any = 1) -> Dict[str, Any]:
        action = (action or "search").strip().lower()
        action = {"get": "work", "lookup": "work", "paper": "work", "cited_by": "citing", "citations": "citing",
                  "cites": "citing", "refs": "references", "author": "authors",
                  "institution": "institutions", "count": "search", "group": "search"}.get(action, action)
        query = clip((query or "").strip(), 300)
        work_id = (work_id or "").strip() or (query if action in ("work", "citing", "references") else "")
        limit, page = _int(limit, 5, 1, 25), _int(page, 1, 1, 50)
        try:
            if action == "work":
                if not work_id:
                    return error_result("Give work_id: a DOI, OpenAlex id (W...), 'pmid:...' or arXiv id.")
                data = _get(f"{OPENALEX}/works/{oa_work_path(work_id)}", params=_oa_params({"select": OA_WORK_FIELDS}))
                return {**oa_work(data, 1500, 20), "url": data.get("id"), "source": "OpenAlex (api.openalex.org)"}
            if action in ("authors", "institutions"):
                return self._entities(action, query, limit, page)
            if action not in ("search", "citing", "references"):
                return error_result(f"Unknown action {action!r}: use search, work, citing, references, authors or "
                                    "institutions.")
            return self._works(action, query, work_id, year, open_access_only, type, filter, sort, group_by,
                               limit, page)
        except ToolError as exc:
            return error_result(_oa_error(exc))

    @staticmethod
    def _works(action: str, query: str, work_id: str, year: Any, open_access_only: Any, work_type: str,
               raw_filter: str, sort: str, group_by: str, limit: int, page: int) -> Dict[str, Any]:
        filters, target = [], None
        if action != "search":
            if not work_id:
                return error_result("Give work_id: the DOI or OpenAlex id of the work.")
            data = _get(f"{OPENALEX}/works/{oa_work_path(work_id)}",
                        params=_oa_params({"select": "id,display_name,cited_by_count,referenced_works_count"}))
            target = _compact({"id": _short_id(data.get("id")), "title": _text(data.get("display_name")),
                               "cited_by_count": data.get("cited_by_count"),
                               "referenced_works_count": data.get("referenced_works_count")})
            filters.append(("cites:" if action == "citing" else "cited_by:") + target["id"])
            query = "" if query == work_id else query
        start, end = parse_years(year)
        if start and end:
            filters.append(f"publication_year:{start}" if start == end else f"publication_year:{start}-{end}")
        elif start:
            filters.append(f"from_publication_date:{start}-01-01")
        elif end:
            filters.append(f"to_publication_date:{end}-12-31")
        if _bool(open_access_only):
            filters.append("is_oa:true")
        if work_type:
            if not re.fullmatch(r"[a-z-]{2,40}", work_type.strip().lower()):
                return error_result(f"Invalid type {work_type!r}; use e.g. 'article', 'preprint' or 'review'.")
            filters.append(f"type:{work_type.strip().lower()}")
        if raw_filter:
            if not re.fullmatch(r"[\w.:,<>|!/ -]{1,300}", raw_filter.strip()):
                return error_result("filter may only hold OpenAlex filter syntax, e.g. 'authorships.author.id:A123'.")
            filters.append(raw_filter.strip())
        if not query and not filters:
            return error_result("Give a query (search words) or filters such as year or filter.")
        params: Dict[str, Any] = {}
        if query:
            params["search"] = query
        if filters:
            params["filter"] = ",".join(filters)
        source = "OpenAlex (api.openalex.org/works)"
        if group_by:
            group_by = group_by.strip()
            if not re.fullmatch(r"[a-z_.]{2,60}", group_by):
                return error_result(f"Invalid group_by {group_by!r}; use e.g. 'publication_year' or 'type'.")
            data = _get(f"{OPENALEX}/works", params=_oa_params({**params, "group_by": group_by}))
            groups = [_compact({"key": _short_id(g.get("key")), "count": g.get("count"),
                                "name": g.get("key_display_name") if str(g.get("key_display_name")) != _short_id(
                                    g.get("key")) else None}) for g in data.get("group_by") or []]
            if group_by == "publication_year":
                groups.sort(key=lambda g: str(g.get("key")))
            return _compact({"work": target, "query": query, "filter": params.get("filter"), "group_by": group_by,
                             "total": (data.get("meta") or {}).get("count"), "groups": groups[-60:],
                             "source": source})
        wanted = (sort or ("relevance" if query else "cited")).strip().lower()
        order = OA_SORTS.get(wanted) or (wanted if re.fullmatch(r"[a-z_.]+:(?:asc|desc)", wanted) else None)
        if not order:
            return error_result(f"Unknown sort {sort!r}: use relevance, cited, newest or oldest.")
        if order.startswith("relevance") and not query:
            order = "cited_by_count:desc"
        params.update(sort=order, per_page=limit, page=page, select=OA_WORK_FIELDS)
        data = _get(f"{OPENALEX}/works", params=_oa_params(params))
        per_item = max(200, 4000 // limit)
        return _fit(_compact({"work": target, "query": query, "filter": params.get("filter"), "sort": order,
                              "total": (data.get("meta") or {}).get("count"),
                              "results": [oa_work(w, per_item) for w in data.get("results") or []],
                              "source": source}))

    @staticmethod
    def _entities(action: str, query: str, limit: int, page: int) -> Dict[str, Any]:
        if not query:
            return error_result(f"Give a query: the {'author' if action == 'authors' else 'institution'} name.")
        source = f"OpenAlex (api.openalex.org/{action})"
        if action == "authors":
            select = "id,display_name,orcid,works_count,cited_by_count,summary_stats,last_known_institutions,topics"
            orcid = re.search(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dX])", query)
            if orcid or re.fullmatch(r"A\d+", query, re.I):
                path = f"orcid:{orcid.group(1)}" if orcid else query.upper()
                items = [_get(f"{OPENALEX}/authors/{path}", params=_oa_params({"select": select}))]
                total = 1
            else:
                data = _get(f"{OPENALEX}/authors", params=_oa_params({"search": query, "per_page": limit,
                                                                       "page": page, "select": select}))
                items, total = data.get("results") or [], (data.get("meta") or {}).get("count")
            results = [_compact({
                "id": _short_id(a.get("id")), "name": a.get("display_name"), "orcid": _short_id(a.get("orcid")),
                "works_count": a.get("works_count"), "cited_by_count": a.get("cited_by_count"),
                "h_index": (a.get("summary_stats") or {}).get("h_index"),
                "i10_index": (a.get("summary_stats") or {}).get("i10_index"),
                "institutions": [f"{i.get('display_name')} ({i.get('country_code')})" if i.get("country_code")
                                 else i.get("display_name") for i in (a.get("last_known_institutions") or [])[:3]],
                "top_topics": [t.get("display_name") for t in (a.get("topics") or [])[:3]],
            }) for a in items]
        else:
            select = "id,display_name,ror,country_code,type,homepage_url,works_count,cited_by_count,summary_stats,geo"
            data = _get(f"{OPENALEX}/institutions", params=_oa_params({"search": query, "per_page": limit,
                                                                        "page": page, "select": select}))
            total = (data.get("meta") or {}).get("count")
            results = [_compact({
                "id": _short_id(i.get("id")), "name": i.get("display_name"), "ror": i.get("ror"),
                "type": i.get("type"), "country": i.get("country_code"), "city": (i.get("geo") or {}).get("city"),
                "homepage": i.get("homepage_url"), "works_count": i.get("works_count"),
                "cited_by_count": i.get("cited_by_count"), "h_index": (i.get("summary_stats") or {}).get("h_index"),
            }) for i in data.get("results") or []]
        return _fit({"query": query, "total": total, "results": results, "source": source})


# --------------------------------------------------------------------------- #
# Semantic Scholar
# --------------------------------------------------------------------------- #
S2_LIST_FIELDS = ("paperId,title,year,authors,venue,citationCount,influentialCitationCount,tldr,openAccessPdf,"
                  "externalIds,url,publicationDate")
S2_PAPER_FIELDS = S2_LIST_FIELDS + ",abstract,referenceCount,fieldsOfStudy,publicationTypes,journal"
S2_EDGE_FIELDS = ("paperId,title,year,authors,venue,citationCount,influentialCitationCount,externalIds,url,"
                  "isInfluential,contexts,intents")
S2_REC_FIELDS = "paperId,title,year,authors,venue,citationCount,externalIds,url,openAccessPdf"
S2_AUTHOR_FIELDS = "authorId,name,affiliations,paperCount,citationCount,hIndex,url,homepage"
S2_PREFIXES = {"doi": "DOI", "arxiv": "ARXIV", "mag": "MAG", "acl": "ACL", "pmid": "PMID", "pmcid": "PMCID",
               "corpusid": "CorpusId", "corpus": "CorpusId", "url": "URL"}


def s2_paper_id(text: Any) -> str:
    """A Graph API paper id ('DOI:...', 'ARXIV:...', 'PMID:...', S2 sha, 'URL:...') from sloppy input."""
    value = re.sub(r"^(\w+):\s+", r"\1:", str(text or "").strip())
    if not value:
        raise ToolError("Give paper_id: a DOI, arXiv id, 'PMID:...', Semantic Scholar id or paper URL.")
    if len(value) > 400 or re.search(r"\s", value) or re.search(r"(^|/)\.\.?(/|$)", value):
        raise ToolError(f"{clip(value, 80)!r} is not a paper id.")
    match = re.match(r"^(?:https?://)?(?:www\.)?semanticscholar\.org/paper/(?:[^/]+/)?([0-9a-f]{40})", value, re.I)
    if match or re.fullmatch(r"[0-9a-fA-F]{40}", value):
        return (match.group(1) if match else value).lower()
    match = re.match(r"^([A-Za-z]+):(.+)$", value)
    if match and match.group(1).lower() in S2_PREFIXES:
        prefix, rest = S2_PREFIXES[match.group(1).lower()], match.group(2)
        if prefix == "DOI":
            rest = normalize_doi(rest) or rest
        elif prefix == "ARXIV":
            rest = (ARXIV_RE.match(rest) or re.match(r"(.*)", rest)).group(1)
        return f"{prefix}:{rest}"
    doi = normalize_doi(value)
    if doi:
        return f"DOI:{doi}"
    match = ARXIV_RE.match(value)
    if match:
        return f"ARXIV:{match.group(1)}"
    match = re.match(r"^https?://pubmed\.ncbi\.nlm\.nih\.gov/(\d+)", value)
    if match:
        return f"PMID:{match.group(1)}"
    if value.startswith(("http://", "https://")):
        return f"URL:{value}"
    if value.isdigit():
        raise ToolError(f"A bare number is ambiguous: write 'PMID:{value}' or 'CorpusId:{value}'.")
    raise ToolError(f"Could not read a paper id from {value!r}: give a DOI, arXiv id, 'PMID:...', a Semantic "
                    "Scholar id or a paper URL.")


def s2_paper(p: Dict[str, Any], abstract_limit: int = 0, max_authors: int = 8) -> Dict[str, Any]:
    authors = [a.get("name") for a in p.get("authors") or [] if a.get("name")]
    ids = p.get("externalIds") or {}
    pdf = p.get("openAccessPdf") or {}
    out = {
        "paper_id": p.get("paperId"), "title": _text(p.get("title")), "year": p.get("year"),
        "venue": p.get("venue"), "authors": authors[:max_authors],
        "authors_total": len(authors) if len(authors) > max_authors else None,
        "citation_count": p.get("citationCount"), "influential_citation_count": p.get("influentialCitationCount"),
        "tldr": (p.get("tldr") or {}).get("text"), "open_access_pdf": pdf.get("url") or None,
        "ids": _compact({"doi": ids.get("DOI"), "arxiv": ids.get("ArXiv"), "pmid": ids.get("PubMed")}),
        "url": p.get("url"),
    }
    if abstract_limit:
        journal = p.get("journal") or {}
        out.update(publication_date=p.get("publicationDate"), reference_count=p.get("referenceCount"),
                   fields_of_study=p.get("fieldsOfStudy"), publication_types=p.get("publicationTypes"),
                   journal=_compact({"name": journal.get("name"), "volume": journal.get("volume"),
                                     "pages": (journal.get("pages") or "").strip()}),
                   abstract=clip(_text(p.get("abstract")), abstract_limit))
    return _compact(out)


def _s2_headers() -> Dict[str, str]:
    key = (os.getenv("S2_API_KEY") or "").strip()
    return {"x-api-key": key} if key else {}


def _s2_error(exc: ToolError, pid: str = "") -> str:
    message = str(exc)
    if "(429)" in message:
        return ("Semantic Scholar's shared public rate limit is busy right now (429), even after a retry. Try again "
                "in a minute, or use OpenAlex_Tool for the same paper. A free S2_API_KEY avoids the shared limit.")
    if "(403)" in message and os.getenv("S2_API_KEY"):
        return "Semantic Scholar refused the request (403): check S2_API_KEY."
    if "404" in message:
        return f"Semantic Scholar has no paper or author for {pid!r}." if pid else "Semantic Scholar: not found."
    return message


class Semantic_Scholar_Tool(BaseTool):
    tool_category = "Research"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Semantic_Scholar_Tool",
            tool_description=(
                "Queries the Semantic Scholar Graph API: paper search with one-sentence TLDR summaries, citation and "
                "influential-citation counts and open-access PDF links; details for one paper by DOI, arXiv id, PMID, "
                "Semantic Scholar id or URL (with abstract); its citations (with citing sentences and whether each is "
                "influential) or references; author search (h-index, papers, citations); and recommendations of "
                "related papers. Use it for quick paper summaries, influential citations and 'papers like this'; "
                "for bibliometric counts use OpenAlex_Tool, for DOI metadata and formatted citations Crossref_Tool."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'search' (default), 'paper', 'citations', 'references', 'authors' (author search) "
                          "or 'recommend' (related papers).",
                "query": "str - Search words (search/authors). Plain words only; hyphens are treated as spaces.",
                "paper_id": "str - For paper/citations/references/recommend: 'DOI:10.18653/v1/N19-1423', a bare DOI, "
                            "'arXiv:1706.03762', 'PMID:31452104', a 40-character S2 id or a paper URL.",
                "year": "str - Search filter: '2019', '2016-2020', '2010-' or '-2015'.",
                "fields_of_study": "str - Search filter, comma list, e.g. 'Computer Science,Medicine'.",
                "open_access_only": "bool - Search only papers with a free PDF (default False).",
                "min_citations": "int - Search only papers with at least this many citations (default 0).",
                "influential_only": "bool - citations/references: keep only influential ones (default False).",
                "limit": "int - Results (default 5, at most 20).",
                "offset": "int - Skip this many results (search/citations/references paging, default 0).",
            },
            output_type=("dict - search/recommend: {'results': [{'paper_id', 'title', 'year', 'venue', 'authors', "
                         "'citation_count', 'influential_citation_count', 'tldr', 'open_access_pdf', 'ids', 'url'}]}; "
                         "paper: one such record plus 'abstract', 'reference_count', 'fields_of_study'; citations/"
                         "references: {'results': [{'paper': {...}, 'is_influential', 'intents', 'contexts'}]}; "
                         "authors: {'results': [{'author_id', 'name', 'h_index', 'paper_count', ...}]}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(query="retrieval augmented generation", year="2020-", '
                            'min_citations=50, limit=5)',
                 "description": "Well-cited papers on a topic with TLDR summaries."},
                {"command": 'execution = tool.execute(action="paper", paper_id="arXiv:1706.03762")',
                 "description": "Details, TLDR and abstract of a paper by arXiv id."},
                {"command": 'execution = tool.execute(action="citations", paper_id="DOI:10.18653/v1/N19-1423", '
                            'influential_only=True, limit=5)',
                 "description": "Influential papers citing BERT, with the citing sentences."},
                {"command": 'execution = tool.execute(action="recommend", paper_id="arXiv:2005.11401", limit=5)',
                 "description": "Papers similar to a given one."},
            ],
            user_metadata={
                "limitation": ("The keyless shared rate limit often answers 429 (the tool retries once); TLDRs exist "
                               "mainly for computer science and biomedicine papers; the citations endpoint gives no "
                               "total (use the paper's citation_count); recommendations favour recent papers."),
                "best_practice": ("Prefer paper_id with a prefix (DOI:, ARXIV:, PMID:). Ask for few results. If it "
                                  "is rate limited, use OpenAlex_Tool instead. For arXiv listings use "
                                  "ArXiv_Paper_Searcher_Tool, for biomedical literature Pubmed_Search_Tool, for "
                                  "formatted citations Crossref_Tool."),
            },
        )

    def execute(self, action: str = "search", query: str = "", paper_id: str = "", year: Any = "",
                fields_of_study: Any = "", open_access_only: Any = False, min_citations: Any = 0,
                influential_only: Any = False, limit: Any = 5, offset: Any = 0) -> Dict[str, Any]:
        action = (action or "search").strip().lower()
        action = {"details": "paper", "get": "paper", "lookup": "paper", "citing": "citations",
                  "cited_by": "citations", "refs": "references", "author": "authors", "author_search": "authors",
                  "recommendations": "recommend", "similar": "recommend", "related": "recommend"}.get(action, action)
        query = clip((query or "").strip(), 300)
        paper_id = (paper_id or "").strip()
        if action == "search" and not paper_id and (normalize_doi(query) or ARXIV_RE.match(query)):
            action, paper_id = "paper", query
        if action in ("paper", "citations", "references", "recommend") and not paper_id:
            paper_id = query
        limit, offset = _int(limit, 5, 1, 20), _int(offset, 0, 0, 9000)
        pid = ""
        try:
            if action == "search":
                return self._search(query, year, fields_of_study, open_access_only, min_citations, limit, offset)
            if action == "authors":
                if not query:
                    return error_result("Give query: the author's name.")
                data = _get(f"{S2_GRAPH}/author/search", headers=_s2_headers(),
                            params={"query": query, "fields": S2_AUTHOR_FIELDS, "limit": limit, "offset": offset})
                results = [_compact({"author_id": a.get("authorId"), "name": a.get("name"),
                                     "affiliations": a.get("affiliations"), "paper_count": a.get("paperCount"),
                                     "citation_count": a.get("citationCount"), "h_index": a.get("hIndex"),
                                     "homepage": a.get("homepage"), "url": a.get("url")})
                           for a in data.get("data") or []]
                return _fit({"query": query, "total": data.get("total"), "results": results,
                             "source": "Semantic Scholar Graph API (author/search)"})
            if action not in ("paper", "citations", "references", "recommend"):
                return error_result(f"Unknown action {action!r}: use search, paper, citations, references, authors "
                                    "or recommend.")
            pid = s2_paper_id(paper_id)
            path = quote(pid, safe=":/._-()")
            if action == "paper":
                data = _get(f"{S2_GRAPH}/paper/{path}", headers=_s2_headers(), params={"fields": S2_PAPER_FIELDS})
                return {**s2_paper(data, 1500, 20), "source": "Semantic Scholar Graph API"}
            if action == "recommend":
                data = _get(f"{S2_RECS}/papers/forpaper/{path}", headers=_s2_headers(),
                            params={"fields": S2_REC_FIELDS, "limit": limit})
                return _fit({"paper_id": pid, "results": [s2_paper(p) for p in data.get("recommendedPapers") or []],
                             "source": "Semantic Scholar Recommendations API"})
            return self._edges(action, pid, path, _bool(influential_only), limit, offset)
        except ToolError as exc:
            return error_result(_s2_error(exc, pid or paper_id))

    @staticmethod
    def _search(query: str, year: Any, fields_of_study: Any, open_access_only: Any, min_citations: Any,
                limit: int, offset: int) -> Dict[str, Any]:
        if not query:
            return error_result("Give query: the search words (or paper_id with action='paper').")
        params: Dict[str, Any] = {"query": re.sub(r"[-‐–]+", " ", query), "fields": S2_LIST_FIELDS, "limit": limit}
        if offset:
            params["offset"] = offset
        start, end = parse_years(year)
        if start or end:
            params["year"] = str(start) if start == end else f"{start or ''}-{end or ''}"
        if fields_of_study:
            items = fields_of_study if isinstance(fields_of_study, (list, tuple)) else str(fields_of_study).split(",")
            params["fieldsOfStudy"] = ",".join(clip(str(f).strip().title().replace(" And ", " and "), 40)
                                               for f in items if str(f).strip())
        if _bool(open_access_only):
            params["openAccessPdf"] = ""
        minimum = _int(min_citations, 0, 0, 10_000_000)
        if minimum:
            params["minCitationCount"] = minimum
        data = _get(f"{S2_GRAPH}/paper/search", headers=_s2_headers(), params=params)
        return _fit({"query": query, "total": data.get("total"),
                     "results": [s2_paper(p) for p in data.get("data") or []],
                     "next_offset": data.get("next"), "source": "Semantic Scholar Graph API (paper/search)"})

    @staticmethod
    def _edges(action: str, pid: str, path: str, influential_only: bool, limit: int, offset: int) -> Dict[str, Any]:
        fetch = 100 if influential_only else limit
        data = _get(f"{S2_GRAPH}/paper/{path}/{action}", headers=_s2_headers(),
                    params={"fields": S2_EDGE_FIELDS, "limit": fetch, "offset": offset})
        key = "citingPaper" if action == "citations" else "citedPaper"
        results = []
        for edge in data.get("data") or []:
            paper = edge.get(key) or {}
            if not paper.get("title") or (influential_only and not edge.get("isInfluential")):
                continue
            results.append(_compact({"paper": s2_paper(paper, max_authors=5),
                                     "is_influential": bool(edge.get("isInfluential")),
                                     "intents": edge.get("intents"),
                                     "contexts": [clip(c, 300) for c in (edge.get("contexts") or [])[:2]]}))
        results = results[:limit]
        note = None
        if not results and data.get("data"):
            note = "No influential entries in this page; try a larger offset or influential_only=False."
        elif not data.get("data"):
            note = "Semantic Scholar lists none (the publisher may withhold this paper's reference list)."
        return _fit(_compact({"paper_id": pid, "relation": action, "results": results,
                              "next_offset": data.get("next"), "note": note,
                              "source": f"Semantic Scholar Graph API (paper/{action})"}))
