"""Research bibliographies and repositories: dblp (computer science), Europe PMC (life sciences) and Zenodo
(research datasets and software). No API keys are needed.

* ``DBLP_Tool``: the dblp search API (publications, authors, venues) and an author's full record list from
  ``https://dblp.org/pid/{pid}.xml``. dblp asks for moderate request rates: one call makes at most two requests and
  results are cached. dblp sometimes puts a bot check (Anubis) in front of its API for some networks; the tool then
  reports that instead of data.
* ``Europe_PMC_Tool``: the Europe PMC REST API (search with Europe PMC query syntax, single articles by
  PMID/PMCID/DOI/preprint id, citations and references). Abstracts are clipped.
* ``Zenodo_Tool``: the Zenodo records API (search and single records by id, DOI or URL). File lists are capped at 20.
"""

from __future__ import annotations

import html
import json
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from bs4 import BeautifulSoup

from ..base import BaseTool
from ._common import ToolError, clip, error_result, http_get

MAX_OUTPUT_CHARS = 8000


# --------------------------------------------------------------------------- #
# Input coercion and output sizing
# --------------------------------------------------------------------------- #
def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(low, min(number, high))


def _year(value: Any) -> Optional[int]:
    if value in (None, ""):
        return None
    match = re.search(r"\d{4}", str(value))
    return int(match.group(0)) if match else None


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _size(data: Any) -> int:
    return len(json.dumps(data, ensure_ascii=False, default=str))


def _fit(out: Dict[str, Any], key: str, max_chars: int = MAX_OUTPUT_CHARS) -> Dict[str, Any]:
    """Drop items from the end of ``out[key]`` until the result fits in ``max_chars``."""
    items = out.get(key)
    if not isinstance(items, list):
        return out
    dropped = 0
    while len(items) > 1 and _size(out) > max_chars - 160:  # room for the note
        items.pop()
        dropped += 1
    if dropped:
        if "returned" in out:
            out["returned"] = len(items)
        out["note"] = (out.get("note", "") + " " if out.get("note") else "") + \
            f"{dropped} more item(s) left out to keep the answer short; ask for fewer or page on."
    return out


def _names(names: List[str], keep: int) -> Dict[str, Any]:
    names = [n for n in names if n]
    result: Dict[str, Any] = {"authors": names[:keep]}
    if len(names) > keep:
        result["authors_total"] = len(names)
    return result


def _html_text(markup: Any, limit: int) -> str:
    text = BeautifulSoup(str(markup or "")[:30000], "html.parser").get_text(" ", strip=True)
    return clip(re.sub(r"\s+", " ", text), limit)


# --------------------------------------------------------------------------- #
# dblp
# --------------------------------------------------------------------------- #
DBLP = "https://dblp.org"
DBLP_TYPES = {
    "journal articles": "journal",
    "conference and workshop papers": "conference",
    "informal and other publications": "preprint",
    "informal publications": "preprint",
    "books and theses": "book",
    "parts in books or collections": "chapter",
    "editorship": "editorship",
    "reference works": "reference",
    "data and artifacts": "data",
    "withdrawn items": "withdrawn",
}
DBLP_FACETS = {
    "journal": "Journal_Articles",
    "conference": "Conference_and_Workshop_Papers",
    "preprint": "Informal_and_Other_Publications",
    "book": "Books_and_Theses",
    "chapter": "Parts_in_Books_or_Collections",
    "editorship": "Editorship",
    "reference": "Reference_Works",
    "data": "Data_and_Artifacts",
}
DBLP_TYPE_ALIASES = {
    "journal": "journal", "journals": "journal", "article": "journal", "articles": "journal",
    "conference": "conference", "conferences": "conference", "conf": "conference", "inproceedings": "conference",
    "workshop": "conference", "proceedings paper": "conference", "paper": "conference",
    "preprint": "preprint", "preprints": "preprint", "informal": "preprint", "arxiv": "preprint", "corr": "preprint",
    "book": "book", "books": "book", "thesis": "book", "theses": "book",
    "chapter": "chapter", "incollection": "chapter", "editorship": "editorship", "proceedings": "editorship",
    "reference": "reference", "data": "data", "dataset": "data", "software": "data",
}
PID = re.compile(r"^[0-9a-z]{1,10}/[0-9A-Za-z_\-]{1,60}$")
DOI_IN_URL = re.compile(r"doi\.org/(10\.\d{4,9}/[^\s?#]+)", re.I)


def _dblp_get(path: str, params: Optional[Dict[str, Any]] = None, as_json: bool = True) -> Any:
    try:
        return http_get(DBLP + path, params=params, as_json=as_json, cache_ttl=3600,
                        headers={"Accept": "application/json" if as_json else "application/xml"})
    except ToolError as exc:
        message = str(exc)
        if "answered 202" in message or "not a bot" in message.lower() or "anubis" in message.lower():
            raise ToolError("dblp answered with a browser bot check (Anubis) instead of data, which this server "
                            "cannot pass. Try again later, or search papers with ArXiv_Paper_Searcher_Tool or "
                            "Web_Search_Tool.") from None
        raise


def _dblp_type(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    return DBLP_TYPES.get(text, text or "unknown")


def _dblp_type_filter(raw: Any) -> Tuple[Optional[str], Optional[str]]:
    """(normalized type, error message)."""
    text = str(raw or "").strip().lower()
    if not text:
        return None, None
    if text in DBLP_TYPE_ALIASES:
        return DBLP_TYPE_ALIASES[text], None
    if text in DBLP_TYPES:
        return DBLP_TYPES[text], None
    return None, (f"Unknown pub_type {raw!r}. Use one of: journal, conference, preprint, book, chapter, "
                  "editorship, reference, data.")


def _doi_from(urls: List[str]) -> Optional[str]:
    for url in urls:
        match = DOI_IN_URL.search(str(url))
        if match:
            return match.group(1)
    return None


def _strip_title(title: Any) -> str:
    text = re.sub(r"\s+", " ", str(title or "")).strip()
    return text[:-1] if text.endswith(".") else text


def _dblp_hit(info: Dict[str, Any], author_keep: int = 8) -> Dict[str, Any]:
    authors = []
    for author in _as_list((info.get("authors") or {}).get("author")):
        authors.append(author.get("text", "") if isinstance(author, dict) else str(author))
    ee = [str(u) for u in _as_list(info.get("ee"))]
    venue = info.get("venue")
    if isinstance(venue, list):
        venue = ", ".join(str(v) for v in venue)
    year = _year(info.get("year"))
    item: Dict[str, Any] = {"title": _strip_title(info.get("title")), **_names(authors, author_keep),
                            "venue": venue or None, "year": year, "type": _dblp_type(info.get("type"))}
    doi = info.get("doi") or _doi_from(ee)
    if doi:
        item["doi"] = doi
    if ee:
        item["links"] = ee[:3]
    if info.get("url"):
        item["dblp_url"] = info["url"]
    if info.get("key"):
        item["key"] = info["key"]
    if info.get("access"):
        item["access"] = info["access"]
    return item


def _venue_matches(venue_filter: str, venue: Any, key: Any) -> bool:
    wanted = venue_filter.lower().strip()
    if not wanted:
        return True
    stream = str(key or "").split("/")
    return wanted in str(venue or "").lower() or (len(stream) > 1 and wanted.replace(" ", "") == stream[1].lower())


def _in_years(year: Optional[int], year_from: Optional[int], year_to: Optional[int]) -> bool:
    if year_from is None and year_to is None:
        return True
    if year is None:
        return False
    return (year_from is None or year >= year_from) and (year_to is None or year <= year_to)


def _normalize_pid(raw: str) -> Optional[str]:
    text = (raw or "").strip()
    match = re.search(r"(?:pid/|homepages/)([0-9a-z]{1,10}/[0-9A-Za-z_\-]{1,60})", text)
    candidate = match.group(1) if match else text
    candidate = re.sub(r"\.(xml|html|bib|rss)$", "", candidate.strip("/"))
    return candidate if PID.match(candidate) else None


def _xml_text(node: Optional[ET.Element]) -> str:
    return re.sub(r"\s+", " ", "".join(node.itertext())).strip() if node is not None else ""


XML_NAMED_ENTITY = re.compile(r"&([A-Za-z][A-Za-z0-9]{1,31});")
XML_BUILTIN = {"amp", "lt", "gt", "quot", "apos"}


def _parse_person_xml(text: str) -> ET.Element:
    if len(text) > 25_000_000:
        raise ToolError("The dblp record list is too large to read.")
    if "<!ENTITY" in text:
        raise ToolError("dblp returned XML with entity declarations, which is refused.")

    def named(match: "re.Match[str]") -> str:
        name = match.group(1)
        if name in XML_BUILTIN:
            return match.group(0)
        char = html.unescape(match.group(0))
        return f"&#{ord(char)};" if len(char) == 1 else ""

    text = XML_NAMED_ENTITY.sub(named, text)
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise ToolError(f"dblp returned XML that could not be parsed ({exc}).") from None


RECORD_TYPES = {"article": "journal", "inproceedings": "conference", "proceedings": "editorship", "book": "book",
                "incollection": "chapter", "phdthesis": "thesis", "mastersthesis": "thesis", "data": "data"}


def _person_record(element: ET.Element, author_keep: int = 6) -> Dict[str, Any]:
    publtype = (element.get("publtype") or "").lower()
    kind = RECORD_TYPES.get(element.tag, element.tag)
    venue = _xml_text(element.find("journal")) or _xml_text(element.find("booktitle")) or \
        _xml_text(element.find("publisher")) or _xml_text(element.find("school")) or None
    if publtype == "informal" or (element.tag == "article" and venue == "CoRR"):
        kind = "preprint"
    elif publtype in ("withdrawn", "data", "software"):
        kind = "withdrawn" if publtype == "withdrawn" else "data"
    ee = [_xml_text(e) for e in element.findall("ee")]
    authors = [_xml_text(a) for a in element.findall("author")] or [_xml_text(a) for a in element.findall("editor")]
    key = element.get("key") or ""
    item: Dict[str, Any] = {"title": _strip_title(_xml_text(element.find("title"))), **_names(authors, author_keep),
                            "venue": venue, "year": _year(_xml_text(element.find("year"))), "type": kind}
    doi = _doi_from(ee)
    if doi:
        item["doi"] = doi
    if ee:
        item["links"] = ee[:2]
    if key:
        item["key"] = key
        item["dblp_url"] = f"{DBLP}/rec/{key}"
    return item


class DBLP_Tool(BaseTool):
    tool_category = "Research"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="DBLP_Tool",
            tool_description=(
                "Searches dblp, the computer science bibliography: publications (title, authors, venue, year, type "
                "journal/conference/preprint, DOI, links) with venue, year-range and type filters; authors (dblp "
                "pid, affiliation); venues (conferences and journals); and an author's full publication list with "
                "counts per year and per type. Use it for computer science papers, an author's publication record "
                "or a venue's papers; for life-science literature use Europe_PMC_Tool, for arXiv full abstracts "
                "ArXiv_Paper_Searcher_Tool."),
            tool_version="1.0.0",
            input_types={
                "query": "str - Words to search: a title, topic, author name or venue name, e.g. 'graph neural "
                         "networks'. dblp matches word prefixes; '|' means OR, '$' an exact word.",
                "mode": "str - 'publications' (default), 'authors', 'venues' or 'author_publications' (an author's "
                        "own list with counts per year; give author or pid).",
                "author": "str - For mode='author_publications': the author's name, e.g. 'Yoshua Bengio' (the top "
                          "dblp match is used; other matches are listed).",
                "pid": "str - For mode='author_publications': a dblp person id such as '56/953' or a dblp.org/pid "
                       "URL (more precise than a name).",
                "venue": "str - Venue filter as dblp abbreviates it, e.g. 'NeurIPS', 'ICML', 'CoRR', "
                         "'IEEE Trans. Pattern Anal. Mach. Intell.'.",
                "year_from": "int - Earliest year to include, e.g. 2020.",
                "year_to": "int - Latest year to include, e.g. 2024.",
                "pub_type": "str - Type filter: journal, conference, preprint, book, chapter, editorship, data.",
                "limit": "int - Maximum items to return (default 10, at most 30).",
                "offset": "int - For mode='publications': index of the first hit, to page (default 0).",
            },
            output_type=("dict - publications: {'query', 'total', 'results': [{'title', 'authors', 'venue', "
                         "'year', 'type', 'doi', 'links', 'dblp_url'}]}; authors: {'results': [{'name', 'pid', "
                         "'affiliations', 'url'}]}; venues: {'results': [{'venue', 'acronym', 'type', 'url'}]}; "
                         "author_publications: {'name', 'pid', 'total_publications', 'counts_per_year', "
                         "'counts_per_type', 'publications': [...]}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(query="retrieval augmented generation", year_from=2021, '
                            'pub_type="conference")',
                 "description": "Conference papers on retrieval-augmented generation since 2021."},
                {"command": 'execution = tool.execute(query="diffusion models", venue="NeurIPS", year_from=2022, '
                            'year_to=2023, limit=5)',
                 "description": "NeurIPS 2022-2023 papers about diffusion models."},
                {"command": 'execution = tool.execute(mode="author_publications", author="Yoshua Bengio", '
                            'year_from=2023)',
                 "description": "Yoshua Bengio's publications per year and his papers since 2023."},
                {"command": 'execution = tool.execute(mode="authors", query="Fei-Fei Li")',
                 "description": "Find dblp author profiles (pids) for a name."},
                {"command": 'execution = tool.execute(mode="venues", query="database systems")',
                 "description": "Find conferences and journals by name."},
            ],
            user_metadata={
                "limitation": ("Bibliographic metadata only: no abstracts, citation counts or full text. Coverage is "
                               "computer science. Year ranges (other than one exact year) are filtered on the hits "
                               "dblp returns, so a broad query may miss older or newer papers. Author names can be "
                               "ambiguous; check 'other_matches' or pass a pid. dblp may answer with a bot check "
                               "from some networks."),
                "best_practice": ("Use short title or topic words. For one author's record, call mode='authors' "
                                  "first if the name is common, then mode='author_publications' with the pid. Pair "
                                  "with ArXiv_Paper_Searcher_Tool for abstracts of the preprints found here."),
            },
        )

    def execute(self, query: str = "", mode: str = "", author: str = "", pid: str = "", venue: str = "",
                year_from: Any = None, year_to: Any = None, pub_type: str = "", limit: int = 10,
                offset: int = 0) -> Dict[str, Any]:
        query = clip(" ".join(str(query or "").split()), 300)
        author = clip(" ".join(str(author or "").split()), 120)
        venue = clip(" ".join(str(venue or "").split()), 120)
        mode = str(mode or "").strip().lower().replace("-", "_").replace(" ", "_")
        if not mode:
            mode = "author_publications" if (pid or author) and not query else "publications"
        aliases = {"publication": "publications", "papers": "publications", "search": "publications",
                   "author": "authors", "people": "authors", "venue": "venues",
                   "author_pubs": "author_publications", "author_papers": "author_publications",
                   "person": "author_publications", "profile": "author_publications"}
        mode = aliases.get(mode, mode)
        limit = _int(limit, 10, 1, 30)
        offset = _int(offset, 0, 0, 9000)
        start, end = _year(year_from), _year(year_to)
        if start and end and start > end:
            start, end = end, start
        kind, problem = _dblp_type_filter(pub_type)
        if problem:
            return error_result(problem)
        try:
            if mode == "publications":
                return self._publications(query, venue, start, end, kind, limit, offset)
            if mode == "authors":
                return self._authors(query or author, limit)
            if mode == "venues":
                return self._venues(query or venue, limit)
            if mode == "author_publications":
                return self._author_publications(author or query, pid, venue, start, end, kind, limit)
        except ToolError as exc:
            return error_result(str(exc))
        return error_result(f"Unknown mode {mode!r}. Use 'publications', 'authors', 'venues' or "
                            "'author_publications'.")

    # ------------------------------------------------------------------ #
    @staticmethod
    def _search(path: str, q: str, hits: int, first: int = 0) -> Tuple[int, List[Dict[str, Any]]]:
        data = _dblp_get(path, {"q": q, "format": "json", "h": hits, "f": first, "c": 0})
        result = (data or {}).get("result") if isinstance(data, dict) else None
        if not isinstance(result, dict):
            raise ToolError("dblp returned an unexpected answer.")
        status = (result.get("status") or {}).get("@code")
        if status and str(status) != "200":
            raise ToolError(f"dblp search failed: {(result.get('status') or {}).get('text') or status}.")
        found = result.get("hits") or {}
        total = _int(found.get("@total"), 0, 0, 10**9)
        infos = [hit.get("info") or {} for hit in _as_list(found.get("hit")) if isinstance(hit, dict)]
        return total, infos

    def _publications(self, query: str, venue: str, start: Optional[int], end: Optional[int], kind: Optional[str],
                      limit: int, offset: int) -> Dict[str, Any]:
        if not query and not venue:
            return error_result("Give query words (e.g. query='graph neural networks') or a venue.")
        terms = [query] if query else []
        if venue:
            terms.append(f"venue:{venue.replace(' ', '_')}:")
        if start and start == end:
            terms.append(f"year:{start}:")
        if kind in DBLP_FACETS:
            terms.append(f"type:{DBLP_FACETS[kind]}:")
        ranged = (start or end) and start != end
        fetch = min(100, max(limit * 5, 50)) if ranged else limit
        q = " ".join(terms)
        total, infos = self._search("/search/publ/api", q, fetch, offset)
        note = ""
        items = [_dblp_hit(info) for info in infos]
        if total == 0 and len(terms) > 1 and query:
            # The facet syntax found nothing: filter a plain word search instead.
            q = query
            total, infos = self._search("/search/publ/api", q, 100, offset)
            items = [_dblp_hit(info) for info in infos]
            items = [i for i in items if not venue or _venue_matches(venue, i.get("venue"), i.get("key"))]
            note = "Filters were applied to the first 100 hits of a plain search."
            ranged = True
        items = [i for i in items if _in_years(i.get("year"), start, end) and (not kind or i.get("type") == kind)]
        out: Dict[str, Any] = {"query": q, "total": total, "returned": min(len(items), limit),
                               "results": items[:limit], "source": "https://dblp.org"}
        if ranged:
            out["note"] = note or f"Year range filtered on the top {fetch} hits of {total}."
        elif note:
            out["note"] = note
        if not items:
            out["note"] = (out.get("note", "") + " No publications matched; try fewer or shorter words.").strip()
        elif not ranged and total > offset + len(infos):
            out["next_offset"] = offset + len(infos)
        return _fit(out, "results")

    def _authors(self, name: str, limit: int) -> Dict[str, Any]:
        if not name:
            return error_result("Give an author name, e.g. query='Geoffrey Hinton'.")
        total, infos = self._search("/search/author/api", name, limit)
        results = []
        for info in infos:
            url = str(info.get("url") or "")
            notes = _as_list((info.get("notes") or {}).get("note"))
            affiliations = [n.get("text") for n in notes if isinstance(n, dict) and n.get("@type") == "affiliation"]
            awards = [n.get("text") for n in notes if isinstance(n, dict) and n.get("@type") == "award"]
            aliases = [a.get("text", "") if isinstance(a, dict) else str(a)
                       for a in _as_list((info.get("aliases") or {}).get("alias"))]
            entry: Dict[str, Any] = {"name": info.get("author"), "pid": _normalize_pid(url), "url": url or None}
            if affiliations:
                entry["affiliations"] = affiliations[:3]
            if awards:
                entry["awards"] = awards[:3]
            if aliases:
                entry["aliases"] = aliases[:5]
            results.append(entry)
        out = {"query": name, "total": total, "results": results, "source": "https://dblp.org"}
        if not results:
            out["note"] = "No dblp author matched; check the spelling or try the family name only."
        return _fit(out, "results")

    def _venues(self, name: str, limit: int) -> Dict[str, Any]:
        if not name:
            return error_result("Give a venue name, e.g. query='machine learning' or query='SIGMOD'.")
        total, infos = self._search("/search/venue/api", name, limit)
        results = [{"venue": info.get("venue"), "acronym": info.get("acronym"), "type": info.get("type"),
                    "url": info.get("url")} for info in infos]
        out = {"query": name, "total": total, "results": results, "source": "https://dblp.org"}
        if not results:
            out["note"] = "No dblp venue matched; try the acronym (e.g. 'VLDB') or a word of the full name."
        return _fit(out, "results")

    def _author_publications(self, name: str, pid: str, venue: str, start: Optional[int], end: Optional[int],
                             kind: Optional[str], limit: int) -> Dict[str, Any]:
        other_matches: List[Dict[str, Any]] = []
        if pid:
            normalized = _normalize_pid(pid)
            if not normalized:
                return error_result(f"{pid!r} is not a dblp pid; it looks like '56/953' or "
                                    "'https://dblp.org/pid/56/953'.")
            pid = normalized
        elif name:
            _, infos = self._search("/search/author/api", name, 5)
            candidates = [(info.get("author"), _normalize_pid(str(info.get("url") or ""))) for info in infos]
            candidates = [(n, p) for n, p in candidates if p]
            if not candidates:
                return error_result(f"No dblp author matched {name!r}; check the spelling or use mode='authors'.")
            pid = candidates[0][1]
            other_matches = [{"name": n, "pid": p} for n, p in candidates[1:5]]
        else:
            return error_result("Give an author name (author='Yoshua Bengio') or a dblp pid (pid='56/953').")

        root = _parse_person_xml(_dblp_get(f"/pid/{pid}.xml", as_json=False))
        if root.tag != "dblpperson":
            raise ToolError("dblp did not return a person record for that pid.")
        person = root.find("person")
        affiliations = [_xml_text(n) for n in (person.findall("note") if person is not None else [])
                        if n.get("type") == "affiliation"]
        records = [_person_record(child) for r in root.findall("r") for child in list(r)[:1]]
        per_year: Dict[str, int] = {}
        per_type: Dict[str, int] = {}
        for record in records:
            year_key = str(record.get("year") or "unknown")
            per_year[year_key] = per_year.get(year_key, 0) + 1
            per_type[record["type"]] = per_type.get(record["type"], 0) + 1
        matched = [r for r in records if _in_years(r.get("year"), start, end) and (not kind or r["type"] == kind)
                   and (not venue or _venue_matches(venue, r.get("venue"), r.get("key")))]
        matched.sort(key=lambda r: r.get("year") or 0, reverse=True)
        years = [int(y) for y in per_year if y.isdigit()]
        out: Dict[str, Any] = {
            "name": root.get("name"), "pid": root.get("pid") or pid, "url": f"{DBLP}/pid/{pid}",
            "affiliations": affiliations[:3], "total_publications": len(records),
            "first_year": min(years) if years else None, "last_year": max(years) if years else None,
            "counts_per_year": dict(sorted(per_year.items(), key=lambda kv: kv[0], reverse=True)),
            "counts_per_type": dict(sorted(per_type.items(), key=lambda kv: -kv[1])),
            "matched": len(matched), "publications": matched[:limit], "source": f"{DBLP}/pid/{pid}.xml",
        }
        if other_matches:
            out["other_matches"] = other_matches
            out["note"] = "Several dblp authors match the name; the first is shown. Pass pid to pick another."
        return _fit(out, "publications")


# --------------------------------------------------------------------------- #
# Europe PMC
# --------------------------------------------------------------------------- #
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
EPMC_SOURCES = {"MED", "PMC", "PPR", "AGR", "CBA", "CTX", "ETH", "HIR", "PAT", "NBK", "CIT"}
EPMC_SORTS = {"relevance": "", "cited": "CITED desc", "citations": "CITED desc", "most_cited": "CITED desc",
              "date": "P_PDATE_D desc", "recent": "P_PDATE_D desc", "newest": "P_PDATE_D desc",
              "oldest": "P_PDATE_D asc"}
DOI = re.compile(r"10\.\d{4,9}/[^\s\"<>]+")


def _classify_epmc_id(raw: str) -> Optional[Tuple[str, str]]:
    """('MED'|'PMCID'|'PPR'|'DOI'|<source>, id) for a PMID, PMCID, preprint id, DOI, SOURCE/ID or a URL of one."""
    text = (raw or "").strip()
    text = re.sub(r"^(?:https?://)?(?:www\.)?europepmc\.org/(?:articles?|abstract)/", "", text, flags=re.I)
    text = re.sub(r"^(?:https?://)?(?:www\.)?(?:pubmed\.ncbi\.nlm\.nih\.gov|ncbi\.nlm\.nih\.gov/pubmed)/", "", text,
                  flags=re.I)
    text = re.sub(r"^(?:https?://)?(?:www\.)?ncbi\.nlm\.nih\.gov/pmc/articles/", "", text, flags=re.I)
    text = text.strip().strip("/")
    doi = DOI.search(text)
    if doi:
        return "DOI", doi.group(0).rstrip(".,;)]")
    match = re.fullmatch(r"([A-Za-z]{3})[/:](\S+)", text)
    if match and match.group(1).upper() in EPMC_SOURCES and re.fullmatch(r"[A-Za-z0-9_.\-]{1,40}", match.group(2)):
        source, ident = match.group(1).upper(), match.group(2)
        if source == "PMC":
            return ("PMCID", ident.upper() if ident.upper().startswith("PMC") else "PMC" + ident)
        return source, ident
    match = re.fullmatch(r"(?:pmid[:\s]*)?(\d{1,9})", text, flags=re.I)
    if match:
        return "MED", match.group(1)
    if re.fullmatch(r"PMC\d{1,10}", text, flags=re.I):
        return "PMCID", text.upper()
    if re.fullmatch(r"PPR\d{1,10}", text, flags=re.I):
        return "PPR", text.upper()
    return None


def _epmc_lookup_query(kind: str, ident: str) -> str:
    if kind == "DOI":
        return f'DOI:"{ident}"'
    if kind == "PMCID":
        return f"PMCID:{ident}"
    return f"EXT_ID:{ident} AND SRC:{kind}"


def _epmc_article(r: Dict[str, Any], abstract_chars: int, link_cap: int, detail: bool = False) -> Dict[str, Any]:
    journal_info = r.get("journalInfo") or {}
    journal = (journal_info.get("journal") or {}).get("title") or r.get("journalTitle") or \
        (r.get("bookOrReportDetails") or {}).get("publisher")
    pub_types = (r.get("pubTypeList") or {}).get("pubType") or r.get("pubType") or []
    if isinstance(pub_types, str):
        pub_types = [p.strip() for p in pub_types.split(";") if p.strip()]
    names = [n.strip().rstrip(".") for n in str(r.get("authorString") or "").split(", ")]
    source, ident = r.get("source"), r.get("id")
    item: Dict[str, Any] = {
        "title": clip(re.sub(r"\s+", " ", str(r.get("title") or "")).strip(), 400), **_names(names, 8),
        "journal": journal, "year": _year(r.get("pubYear")), "date": r.get("firstPublicationDate"),
        "source": source, "id": ident, "pmid": r.get("pmid"), "pmcid": r.get("pmcid"), "doi": r.get("doi"),
        "cited_by_count": r.get("citedByCount"), "open_access": r.get("isOpenAccess") == "Y",
        "preprint": source == "PPR" or any("preprint" in str(p).lower() for p in pub_types),
        "pub_types": [str(p) for p in _as_list(pub_types)][:4],
        "url": f"https://europepmc.org/article/{source}/{ident}" if source and ident else None,
    }
    item = {k: v for k, v in item.items() if v not in (None, "", [])}
    abstract = r.get("abstractText")
    if abstract and abstract_chars > 0:
        item["abstract"] = _html_text(abstract, abstract_chars)
    links = []
    for entry in sorted(_as_list((r.get("fullTextUrlList") or {}).get("fullTextUrl")),
                        key=lambda e: 0 if (e or {}).get("availabilityCode") in ("OA", "F") else 1):
        if isinstance(entry, dict) and entry.get("url"):
            links.append({"url": entry["url"], "site": entry.get("site"), "format": entry.get("documentStyle"),
                          "availability": entry.get("availability")})
    if r.get("pmcid") and r.get("isOpenAccess") == "Y" and r.get("inEPMC") == "Y":
        links.append({"url": f"{EPMC}/{r['pmcid']}/fullTextXML", "site": "Europe_PMC", "format": "xml",
                      "availability": "Open access"})
    if links:
        item["full_text_links"] = links[:link_cap]
    if detail:
        keywords = (r.get("keywordList") or {}).get("keyword")
        if keywords:
            item["keywords"] = [str(k) for k in _as_list(keywords)][:12]
        mesh = [m.get("descriptorName") for m in _as_list((r.get("meshHeadingList") or {}).get("meshHeading"))
                if isinstance(m, dict)]
        if mesh:
            item["mesh_terms"] = mesh[:15]
        grants = [{"agency": g.get("agency"), "id": g.get("grantId")}
                  for g in _as_list((r.get("grantsList") or {}).get("grant")) if isinstance(g, dict)]
        if grants:
            item["grants"] = grants[:6]
        for key in ("affiliation", "language", "pageInfo"):
            if r.get(key):
                item[key] = clip(r[key], 300)
        volume = journal_info.get("volume")
        if volume:
            item["volume"] = volume
        if journal_info.get("issue"):
            item["issue"] = journal_info["issue"]
    return item


def _epmc_link(entry: Dict[str, Any]) -> Dict[str, Any]:
    source, ident = entry.get("source"), entry.get("id")
    item = {
        "title": clip(re.sub(r"\s+", " ", str(entry.get("title") or "")).strip(), 300),
        "authors": clip(entry.get("authorString") or "", 160) or None,
        "journal": entry.get("journalAbbreviation"), "year": _year(entry.get("pubYear")),
        "source": source, "id": ident, "doi": entry.get("doi"), "cited_by_count": entry.get("citedByCount"),
        "url": f"https://europepmc.org/article/{source}/{ident}" if source and ident else None,
    }
    return {k: v for k, v in item.items() if v not in (None, "")}


class Europe_PMC_Tool(BaseTool):
    tool_category = "Research"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Europe_PMC_Tool",
            tool_description=(
                "Searches Europe PMC (PubMed, PubMed Central, bioRxiv/medRxiv preprints, patents and more) and "
                "returns life-science articles with title, authors, journal, year, PMID/PMCID/DOI, citation count, "
                "open-access flag, full-text links and a clipped abstract; also fetches one article by "
                "PMID/PMCID/DOI and lists an article's citing papers or references. Complements Pubmed_Search_Tool "
                "with open-access full text, preprints, citation counts and sorting by citations; for computer "
                "science papers use DBLP_Tool."),
            tool_version="1.0.0",
            input_types={
                "query": "str - Europe PMC query, plain words or its syntax, e.g. 'CRISPR AND OPEN_ACCESS:y', "
                         "'TITLE:\"long covid\"', 'AUTH:\"Doudna J\"', 'PUB_YEAR:[2020 TO 2024]', 'SRC:PPR' "
                         "(preprints).",
                "mode": "str - 'search' (default), 'article' (one record by article_id), 'citations' (papers citing "
                        "it) or 'references' (papers it cites).",
                "article_id": "str - For article/citations/references: a PMID ('33277608'), PMCID ('PMC7717100'), "
                              "DOI, preprint id ('PPR843718') or a Europe PMC/PubMed URL.",
                "sort": "str - 'relevance' (default), 'cited' (most cited first) or 'date' (newest first).",
                "limit": "int - Results per call (default 10, at most 25).",
                "open_access_only": "bool - Only open-access articles (adds OPEN_ACCESS:y).",
                "preprints_only": "bool - Only preprints (adds SRC:PPR).",
                "year_from": "int - Earliest publication year (adds PUB_YEAR:[from TO to]).",
                "year_to": "int - Latest publication year.",
                "include_abstract": "bool - Include clipped abstracts in search results (default true).",
                "cursor": "str - For search: 'next_cursor' from the previous answer, to get the next page.",
                "page": "int - For citations/references: page number (default 1).",
            },
            output_type=("dict - search: {'query', 'total', 'results': [{'title', 'authors', 'journal', 'year', "
                         "'pmid', 'pmcid', 'doi', 'cited_by_count', 'open_access', 'preprint', 'abstract', "
                         "'full_text_links', 'url'}], 'next_cursor'}; article: {'article': {... plus keywords, "
                         "mesh_terms, grants}}; citations/references: {'total', 'results': [...]}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(query="CRISPR base editing", open_access_only=True, '
                            'sort="cited", limit=5)',
                 "description": "The most cited open-access articles on CRISPR base editing."},
                {"command": 'execution = tool.execute(query="long covid fatigue", preprints_only=True, '
                            'year_from=2023, sort="date")',
                 "description": "Recent preprints about long COVID fatigue."},
                {"command": 'execution = tool.execute(mode="article", article_id="PMC7717100")',
                 "description": "Full metadata, abstract and full-text links of one article."},
                {"command": 'execution = tool.execute(mode="citations", article_id="33277608", limit=10)',
                 "description": "Papers that cite PubMed article 33277608."},
            ],
            user_metadata={
                "limitation": ("Metadata and abstracts only; full text is linked, not returned. Citation counts "
                               "are Europe PMC's own and lower than Google Scholar's. Citations/references are "
                               "only known for indexed articles. Plain words are matched broadly (also in full "
                               "text), so use TITLE:/ABSTRACT: fields or quoted phrases for precision."),
                "best_practice": ("Use Europe PMC fields for precise searches (TITLE:, AUTH:, JOURNAL:, "
                                  "OPEN_ACCESS:y, SRC:PPR, PUB_YEAR:[2020 TO 2024]); sort='cited' to find key "
                                  "papers. Follow up an interesting hit with mode='article' or mode='citations'."),
            },
        )

    def execute(self, query: str = "", mode: str = "", article_id: str = "", sort: str = "relevance",
                limit: int = 10, open_access_only: Any = False, preprints_only: Any = False, year_from: Any = None,
                year_to: Any = None, include_abstract: Any = True, cursor: str = "", page: int = 1,
                source: str = "") -> Dict[str, Any]:
        query = clip(" ".join(str(query or "").split()), 1000)
        article_id = clip(str(article_id or "").strip(), 300)
        if source and article_id and "/" not in article_id and ":" not in article_id:
            article_id = f"{str(source).strip().upper()}/{article_id}"
        mode = str(mode or "").strip().lower()
        mode = {"lookup": "article", "record": "article", "get": "article", "cited_by": "citations",
                "citing": "citations", "refs": "references", "reference": "references", "citation": "citations",
                "find": "search"}.get(mode, mode)
        if not mode:
            mode = "article" if article_id and not query else "search"
        limit = _int(limit, 10, 1, 25)
        try:
            if mode == "search":
                if not query and article_id:
                    return self._article(article_id)
                return self._search(query, sort, limit, _bool(open_access_only), _bool(preprints_only),
                                    _year(year_from), _year(year_to), _bool(include_abstract), str(cursor or ""))
            if mode == "article":
                return self._article(article_id or query)
            if mode in ("citations", "references"):
                return self._links(mode, article_id or query, limit, _int(page, 1, 1, 1000))
        except ToolError as exc:
            return error_result(str(exc))
        return error_result(f"Unknown mode {mode!r}. Use 'search', 'article', 'citations' or 'references'.")

    # ------------------------------------------------------------------ #
    @staticmethod
    def _query(params: Dict[str, Any]) -> Dict[str, Any]:
        data = http_get(f"{EPMC}/search", params={"format": "json", **params}, cache_ttl=900)
        if not isinstance(data, dict):
            raise ToolError("Europe PMC returned an unexpected answer.")
        if data.get("errMsg"):
            raise ToolError(f"Europe PMC rejected the query: {clip(data['errMsg'], 200)}")
        return data

    def _search(self, query: str, sort: str, limit: int, open_access: bool, preprints: bool,
                start: Optional[int], end: Optional[int], include_abstract: bool, cursor: str) -> Dict[str, Any]:
        if not query:
            return error_result("Give a query, e.g. query='malaria vaccine' or query='TITLE:\"gut microbiome\"'.")
        filters = []
        if open_access:
            filters.append("OPEN_ACCESS:y")
        if preprints:
            filters.append("SRC:PPR")
        if start or end:
            low, high = start or 1800, end or 2100
            if low > high:
                low, high = high, low
            filters.append(f"PUB_YEAR:[{low} TO {high}]")
        full_query = f"({query}) AND " + " AND ".join(filters) if filters else query
        sort_key = str(sort or "relevance").strip()
        if sort_key.lower() in EPMC_SORTS:
            sort_value = EPMC_SORTS[sort_key.lower()]
        elif re.fullmatch(r"[A-Z_]{2,20} (asc|desc)", sort_key):
            sort_value = sort_key
        else:
            return error_result(f"Unknown sort {sort!r}. Use 'relevance', 'cited' or 'date'.")
        params: Dict[str, Any] = {"query": full_query, "resultType": "core" if include_abstract else "lite",
                                  "pageSize": limit}
        if sort_value:
            params["sort"] = sort_value
        if cursor:
            params["cursorMark"] = clip(cursor, 300)
        data = self._query(params)
        found = ((data.get("resultList") or {}).get("result")) or []
        abstract_chars = max(150, min(700, 5000 // max(1, len(found)))) if include_abstract else 0
        raws = [r for r in found if isinstance(r, dict)]
        results = [_epmc_article(r, abstract_chars, 3) for r in raws]
        out: Dict[str, Any] = {"query": full_query, "total": data.get("hitCount", len(results)),
                               "returned": len(results), "results": results,
                               "source": "https://europepmc.org (Europe PMC REST API)"}
        next_cursor = data.get("nextCursorMark")
        if next_cursor and len(results) == limit and next_cursor != (cursor or "*"):
            out["next_cursor"] = next_cursor
        if not results:
            out["note"] = "No articles matched; use fewer words, drop filters or check the field syntax."
        while _size(out) > MAX_OUTPUT_CHARS and abstract_chars > 120:
            abstract_chars //= 2
            for index, item in enumerate(results):
                if "abstract" in item:
                    item["abstract"] = _html_text(raws[index].get("abstractText"), abstract_chars)
        return _fit(out, "results")

    def _resolve(self, article_id: str) -> Tuple[Dict[str, Any], str]:
        parsed = _classify_epmc_id(article_id)
        if not parsed:
            raise ToolError(f"{article_id!r} is not a PMID, PMCID (PMC…), DOI or preprint id (PPR…).")
        lookup = _epmc_lookup_query(*parsed)
        data = self._query({"query": lookup, "resultType": "core", "pageSize": 1})
        found = ((data.get("resultList") or {}).get("result")) or []
        if not found:
            raise ToolError(f"Europe PMC has no article for {article_id!r}.")
        return found[0], lookup

    def _article(self, article_id: str) -> Dict[str, Any]:
        if not article_id:
            return error_result("Give article_id: a PMID, PMCID, DOI or preprint id, e.g. article_id='PMC7717100'.")
        record, lookup = self._resolve(article_id)
        article = _epmc_article(record, 2500, 6, detail=True)
        out = {"query": lookup, "article": article, "source": article.get("url") or "https://europepmc.org"}
        if _size(out) > MAX_OUTPUT_CHARS:
            article["abstract"] = _html_text(record.get("abstractText"), 1000)
        return out

    def _links(self, mode: str, article_id: str, limit: int, page: int) -> Dict[str, Any]:
        if not article_id:
            return error_result(f"Give article_id for mode='{mode}', e.g. article_id='33277608'.")
        parsed = _classify_epmc_id(article_id)
        if not parsed:
            return error_result(f"{article_id!r} is not a PMID, PMCID (PMC…), DOI or preprint id (PPR…).")
        kind, ident = parsed
        title = None
        if kind in ("DOI", "PMCID"):
            record, _ = self._resolve(article_id)
            kind, ident, title = str(record.get("source") or ""), str(record.get("id") or ""), record.get("title")
        if kind not in EPMC_SOURCES or not re.fullmatch(r"[A-Za-z0-9_.\-]{1,40}", ident):
            return error_result(f"Could not find a Europe PMC source and id for {article_id!r}.")
        data = http_get(f"{EPMC}/{kind}/{quote(ident)}/{mode}",
                        params={"format": "json", "pageSize": limit, "page": page}, cache_ttl=900)
        if not isinstance(data, dict):
            raise ToolError("Europe PMC returned an unexpected answer.")
        container = data.get("citationList" if mode == "citations" else "referenceList") or {}
        entries = _as_list(container.get("citation" if mode == "citations" else "reference"))
        results = [_epmc_link(e) for e in entries if isinstance(e, dict)]
        total = data.get("hitCount", len(results))
        out: Dict[str, Any] = {"article": {"source": kind, "id": ident, **({"title": title} if title else {})},
                               "mode": mode, "total": total, "page": page, "returned": len(results),
                               "results": results, "source": f"https://europepmc.org/article/{kind}/{ident}"}
        if total and page * limit < total:
            out["next_page"] = page + 1
        if not results:
            out["note"] = (f"Europe PMC lists no {mode} for this article on this page"
                           + (" (it may not be indexed for them)." if page == 1 else "."))
        return _fit(out, "results")


# --------------------------------------------------------------------------- #
# Zenodo
# --------------------------------------------------------------------------- #
ZENODO = "https://zenodo.org/api/records"
ZENODO_TYPES = {"dataset", "software", "publication", "poster", "presentation", "image", "video", "lesson",
                "physicalobject", "workflow", "model", "other"}
ZENODO_TYPE_ALIASES = {"data": "dataset", "datasets": "dataset", "code": "software", "paper": "publication",
                       "papers": "publication", "article": "publication", "publications": "publication",
                       "slides": "presentation", "figure": "image", "images": "image", "videos": "video",
                       "models": "model"}
ZENODO_SORTS = {"bestmatch": "bestmatch", "best": "bestmatch", "relevance": "bestmatch",
                "mostrecent": "mostrecent", "recent": "mostrecent", "newest": "mostrecent", "date": "mostrecent",
                "mostviewed": "mostviewed", "views": "mostviewed", "popular": "mostviewed",
                "mostdownloaded": "mostdownloaded", "downloads": "mostdownloaded"}


def _human_size(size: Any) -> Optional[str]:
    try:
        value = float(size)
    except (TypeError, ValueError):
        return None
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return None


def _zenodo_target(raw: str) -> Optional[Tuple[str, str]]:
    """('id', '123') or ('doi', '10.x/y') for a record id, Zenodo DOI, zenodo.org URL or other DOI."""
    text = (raw or "").strip()
    match = re.search(r"10\.5281/zenodo\.(\d{1,12})", text, flags=re.I)
    if match:
        return "id", match.group(1)
    match = re.search(r"zenodo\.org/(?:api/)?(?:records?|deposit|uploads)/(\d{1,12})", text, flags=re.I)
    if match:
        return "id", match.group(1)
    match = re.fullmatch(r"(?:zenodo[.:/\s]*|recid[:\s]*)?(\d{1,12})", text, flags=re.I)
    if match:
        return "id", match.group(1)
    match = DOI.search(text)
    if match:
        return "doi", match.group(0).rstrip(".,;)]")
    return None


def _zenodo_record(hit: Dict[str, Any], description_chars: int, file_cap: int, detail: bool = False
                   ) -> Dict[str, Any]:
    meta = hit.get("metadata") or {}
    links = hit.get("links") or {}
    creators = [c.get("name") for c in _as_list(meta.get("creators")) if isinstance(c, dict)]
    resource = meta.get("resource_type") or {}
    license_info = meta.get("license")
    license_id = license_info.get("id") if isinstance(license_info, dict) else license_info
    item: Dict[str, Any] = {
        "id": hit.get("id"), "title": clip(meta.get("title") or hit.get("title") or "", 300),
        "doi": hit.get("doi") or meta.get("doi"), "concept_doi": hit.get("conceptdoi"),
        "concept_id": hit.get("conceptrecid"), **_names(creators, 8),
        "resource_type": resource.get("title") or resource.get("type"),
        "publication_date": meta.get("publication_date"), "version": meta.get("version"),
        "license": license_id, "access_right": meta.get("access_right"),
        "keywords": [str(k) for k in _as_list(meta.get("keywords"))][:10],
        "url": links.get("self_html") or (f"https://zenodo.org/records/{hit['id']}" if hit.get("id") else None),
        "doi_url": hit.get("doi_url") or links.get("doi"),
    }
    if meta.get("embargo_date") and meta.get("access_right") == "embargoed":
        item["embargo_date"] = meta["embargo_date"]
    if description_chars > 0 and meta.get("description"):
        item["description"] = _html_text(meta["description"], description_chars)
    files = [f for f in _as_list(hit.get("files")) if isinstance(f, dict)]
    if files:
        total_size = sum(int(f.get("size") or 0) for f in files if str(f.get("size") or "0").isdigit())
        item["file_count"] = len(files)
        item["total_size"] = _human_size(total_size)
        if file_cap > 0:
            item["files"] = [{"name": f.get("key") or f.get("filename"), "size": _human_size(f.get("size")),
                              "bytes": f.get("size"), "download": (f.get("links") or {}).get("self"),
                              **({"checksum": f["checksum"]} if detail and f.get("checksum") else {})}
                             for f in files[:file_cap]]
    stats = hit.get("stats") or {}
    if stats:
        item["stats"] = {k: stats[k] for k in ("downloads", "unique_downloads", "views", "unique_views")
                         if k in stats}
    if detail:
        related = [{"relation": r.get("relation"), "identifier": r.get("identifier"), "scheme": r.get("scheme")}
                   for r in _as_list(meta.get("related_identifiers")) if isinstance(r, dict)]
        if related:
            item["related_identifiers"] = related[:10]
        versions = _as_list((meta.get("relations") or {}).get("version"))
        if versions and isinstance(versions[0], dict):
            item["is_latest_version"] = versions[0].get("is_last")
            item["version_index"] = versions[0].get("index")
        communities = [c.get("id") for c in _as_list(meta.get("communities")) if isinstance(c, dict)]
        if communities:
            item["communities"] = communities[:8]
        if links.get("latest_html"):
            item["latest_version_url"] = links["latest_html"]
        affiliations = {c.get("name"): c.get("affiliation") for c in _as_list(meta.get("creators"))
                        if isinstance(c, dict) and c.get("affiliation")}
        if affiliations:
            item["creator_affiliations"] = dict(list(affiliations.items())[:8])
        if meta.get("publisher"):
            item["publisher"] = meta["publisher"]
    return {k: v for k, v in item.items() if v not in (None, "", [])}


class Zenodo_Tool(BaseTool):
    tool_category = "Research"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Zenodo_Tool",
            tool_description=(
                "Searches Zenodo, CERN's open research repository, for datasets, software releases (e.g. GitHub "
                "release archives) and publications, or fetches one record by id, DOI (10.5281/zenodo.N) or "
                "zenodo.org URL. Returns title, DOI and concept DOI (cites all versions), creators, resource type, "
                "date, license, version, keywords, files with sizes and download links, access right and view/"
                "download stats. Use it to find citable DOIs for research software and data; for papers use "
                "Europe_PMC_Tool or DBLP_Tool."),
            tool_version="1.0.0",
            input_types={
                "query": "str - Search words or Zenodo (Elasticsearch) syntax, e.g. 'single cell atlas', "
                         "'title:\"pytorch\"', 'creators.name:\"Smith\"', 'keywords:climate'.",
                "record": "str - One record: a Zenodo id ('7775543'), a DOI ('10.5281/zenodo.7775543'; a concept "
                          "DOI resolves to the latest version) or a zenodo.org URL. Overrides query.",
                "resource_type": "str - Filter: dataset, software, publication, poster, presentation, image, "
                                 "video, lesson, workflow, model, other.",
                "sort": "str - 'bestmatch' (default with a query), 'mostrecent', 'mostviewed' or "
                        "'mostdownloaded'.",
                "limit": "int - Records per call (default 10, at most 25).",
                "page": "int - Result page, starting at 1.",
                "all_versions": "bool - Include every version of each record, not only the latest (default "
                                "false).",
                "include_files": "bool - List files in search results (default true: up to 3 per record; a "
                                 "single record lists up to 20).",
            },
            output_type=("dict - search: {'query', 'total', 'results': [{'id', 'title', 'doi', 'concept_doi', "
                         "'authors', 'resource_type', 'publication_date', 'version', 'license', 'access_right', "
                         "'keywords', 'description', 'files': [{'name', 'size', 'download'}], 'stats', 'url'}]}; "
                         "record: {'record': {... plus related_identifiers, communities}}; {'error': ...} on "
                         "failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(query="protein structure prediction", '
                            'resource_type="software", limit=5)',
                 "description": "Software on Zenodo for protein structure prediction."},
                {"command": 'execution = tool.execute(query="global land temperature", resource_type="dataset", '
                            'sort="mostviewed")',
                 "description": "The most viewed temperature datasets."},
                {"command": 'execution = tool.execute(record="10.5281/zenodo.7775543")',
                 "description": "Metadata and files of one record, by DOI."},
                {"command": 'execution = tool.execute(record="https://zenodo.org/records/7775543")',
                 "description": "The same record by URL."},
            ],
            user_metadata={
                "limitation": ("Only Zenodo-hosted records; files are listed, not downloaded or read. Restricted "
                               "or embargoed records show metadata only. Search ranks by Zenodo's relevance, so "
                               "many results can be minor versions or unrelated uploads; titles of software "
                               "releases often follow 'owner/repo: vX'."),
                "best_practice": ("Search with resource_type to narrow results; cite the concept_doi to refer to "
                                  "all versions or the doi for one version. Use quotes or field syntax "
                                  "(title:\"...\") for precise matches, then fetch the chosen record for its full "
                                  "file list and related identifiers (e.g. the GitHub repository)."),
            },
        )

    def execute(self, query: str = "", record: str = "", resource_type: str = "", sort: str = "", limit: int = 10,
                page: int = 1, all_versions: Any = False, include_files: Any = True) -> Dict[str, Any]:
        query = clip(" ".join(str(query or "").split()), 500)
        record = clip(str(record or "").strip(), 300)
        if not record and query:
            target = _zenodo_target(query)
            if target and (target[0] == "doi" or "zenodo" in query.lower() or query.isdigit()):
                record = query
        try:
            if record:
                return self._record(record)
            return self._search(query, resource_type, sort, _int(limit, 10, 1, 25), _int(page, 1, 1, 100),
                                _bool(all_versions), _bool(include_files))
        except ToolError as exc:
            return error_result(str(exc))

    def _record(self, record: str) -> Dict[str, Any]:
        target = _zenodo_target(record)
        if not target:
            return error_result(f"{record!r} is not a Zenodo id, DOI or zenodo.org record URL.")
        kind, value = target
        if kind == "doi":
            data = http_get(ZENODO, params={"q": f'doi:"{value}"', "size": 1}, cache_ttl=900)
            hits = ((data or {}).get("hits") or {}).get("hits") or [] if isinstance(data, dict) else []
            if not hits:
                return error_result(f"Zenodo has no record with DOI {value}; only Zenodo-registered DOIs "
                                    "(10.5281/zenodo.N) and DOIs of records uploaded there are found.")
            hit = hits[0]
        else:
            try:
                hit = http_get(f"{ZENODO}/{value}", cache_ttl=900)
            except ToolError as exc:
                if "404" in str(exc):
                    return error_result(f"Zenodo has no public record {value} (it may be deleted or restricted).")
                raise
        if not isinstance(hit, dict) or "metadata" not in hit:
            return error_result("Zenodo returned an unexpected answer.")
        item = _zenodo_record(hit, 1500, 20, detail=True)
        out: Dict[str, Any] = {"record": item, "source": item.get("url") or "https://zenodo.org"}
        if kind == "id" and str(hit.get("id")) != value:
            out["note"] = f"{value} is a concept id (all versions); this is its latest version {hit.get('id')}."
        if _size(out) > MAX_OUTPUT_CHARS:
            item["description"] = _html_text((hit.get("metadata") or {}).get("description"), 500)
            item.pop("creator_affiliations", None)
            while _size(out) > MAX_OUTPUT_CHARS and len(item.get("files", [])) > 5:
                item["files"].pop()
        return out

    def _search(self, query: str, resource_type: str, sort: str, limit: int, page: int, all_versions: bool,
                include_files: bool) -> Dict[str, Any]:
        kind = str(resource_type or "").strip().lower()
        kind = ZENODO_TYPE_ALIASES.get(kind, kind)
        if kind and kind not in ZENODO_TYPES:
            return error_result(f"Unknown resource_type {resource_type!r}. Use one of: "
                                + ", ".join(sorted(ZENODO_TYPES)) + ".")
        if not query and not kind:
            return error_result("Give a query (e.g. query='single cell RNA-seq atlas') or a resource_type.")
        sort_key = str(sort or "").strip().lower().replace("-", "").replace("_", "").replace(" ", "")
        if sort_key and sort_key not in ZENODO_SORTS:
            return error_result(f"Unknown sort {sort!r}. Use 'bestmatch', 'mostrecent', 'mostviewed' or "
                                "'mostdownloaded'.")
        sort_value = ZENODO_SORTS.get(sort_key) or ("bestmatch" if query else "mostrecent")
        if sort_value == "bestmatch" and not query:
            sort_value = "mostrecent"
        params: Dict[str, Any] = {"size": limit, "page": page, "sort": sort_value}
        if query:
            params["q"] = query
        if kind:
            params["type"] = kind
        if all_versions:
            params["all_versions"] = "true"
        data = http_get(ZENODO, params=params, cache_ttl=600)
        if not isinstance(data, dict):
            raise ToolError("Zenodo returned an unexpected answer.")
        hits_block = data.get("hits") or {}
        hits = [h for h in _as_list(hits_block.get("hits")) if isinstance(h, dict)]
        total = hits_block.get("total")
        if isinstance(total, dict):
            total = total.get("value")
        description_chars = max(120, min(400, 3000 // max(1, len(hits))))
        results = [_zenodo_record(h, description_chars, 3 if include_files else 0) for h in hits]
        out: Dict[str, Any] = {"query": query or None, "resource_type": kind or None, "sort": sort_value,
                               "total": total, "page": page, "returned": len(results), "results": results,
                               "source": "https://zenodo.org"}
        out = {k: v for k, v in out.items() if v is not None}
        if isinstance(total, int) and page * limit < total:
            out["next_page"] = page + 1
        if not results:
            out["note"] = "No Zenodo records matched; try fewer words or drop the resource_type filter."
        if _size(out) > MAX_OUTPUT_CHARS:
            for item in results:
                item.pop("files", None)
                item.pop("keywords", None)
                if "description" in item:
                    item["description"] = clip(item["description"], 120)
        return _fit(out, "results")
