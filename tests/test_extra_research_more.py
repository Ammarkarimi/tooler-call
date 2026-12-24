import json

import pytest

from tooler.tools.extra import research_more as rm
from tooler.tools.extra._common import CATEGORIES, ToolError, clear_cache


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_cache()
    yield
    clear_cache()


def install(monkeypatch, responder):
    calls = []

    def fake(url, params=None, **kwargs):
        calls.append({"url": url, "params": dict(params or {}), **kwargs})
        return responder(url, params or {}, kwargs)

    monkeypatch.setattr(rm, "http_get", fake)
    return calls


@pytest.mark.parametrize("cls", [rm.DBLP_Tool, rm.Europe_PMC_Tool, rm.Zenodo_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert cls.tool_category == "Research" and cls.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(")
                                      for d in tool.demo_commands)
    assert tool.user_metadata.get("limitation") and tool.user_metadata.get("best_practice")


# --------------------------------------------------------------------------- #
# dblp
# --------------------------------------------------------------------------- #
def dblp_publ(hits, total=None):
    return {"result": {"status": {"@code": "200", "text": "OK"},
                       "hits": {"@total": str(len(hits) if total is None else total), "hit": hits}}}


HIT_VASWANI = {"info": {
    "authors": {"author": [{"@pid": "v/AshishVaswani", "text": "Ashish Vaswani"},
                           {"@pid": "s/NoamShazeer", "text": "Noam Shazeer"}]},
    "title": "Attention is All you Need.", "venue": "NIPS", "pages": "5998-6008", "year": "2017",
    "type": "Conference and Workshop Papers", "access": "open", "key": "conf/nips/VaswaniSPUJGKP17",
    "ee": "https://proceedings.neurips.cc/paper/2017/hash/3f5ee243547dee91fbd053c1c4a845aa-Abstract.html",
    "url": "https://dblp.org/rec/conf/nips/VaswaniSPUJGKP17"}}
HIT_CORR = {"info": {
    "authors": {"author": {"@pid": "x/Solo", "text": "Solo Author"}},
    "title": "A Survey of Transformers.", "venue": "CoRR", "year": "2021",
    "type": "Informal and Other Publications", "key": "journals/corr/abs-2106-04554",
    "ee": ["https://doi.org/10.48550/arXiv.2106.04554", "https://arxiv.org/abs/2106.04554"],
    "url": "https://dblp.org/rec/journals/corr/abs-2106-04554"}}

PERSON_XML = """<?xml version="1.0" encoding="US-ASCII"?>
<dblpperson name="Ada Example" pid="12/345" n="4">
<person key="homepages/12/345" mdate="2024-01-01"><author pid="12/345">Ada Example</author>
<note type="affiliation">University of Somewhere, Germany</note></person>
<r><article key="journals/corr/abs-2401-00001" mdate="2024-02-01" publtype="informal">
<author pid="12/345">Ada Example</author><author pid="9/9">Bob M&uuml;ller</author>
<title>A <i>Fast</i> Preprint.</title><year>2024</year><journal>CoRR</journal>
<ee type="oa">https://doi.org/10.48550/arXiv.2401.00001</ee></article></r>
<r><inproceedings key="conf/icml/Example23" mdate="2023-08-01">
<author pid="12/345">Ada Example</author><title>Conference Work.</title><year>2023</year>
<booktitle>ICML</booktitle><ee>https://proceedings.mlr.press/v202/example23a.html</ee></inproceedings></r>
<r><article key="journals/jmlr/Example23" mdate="2023-09-01">
<author pid="12/345">Ada Example</author><title>Journal Work.</title><year>2023</year>
<journal>J. Mach. Learn. Res.</journal><ee>https://doi.org/10.5555/jmlr.1</ee></article></r>
<r><inproceedings key="conf/nips/Example19" mdate="2019-12-01">
<author pid="12/345">Ada Example</author><title>Old Work.</title><year>2019</year>
<booktitle>NeurIPS</booktitle></inproceedings></r>
</dblpperson>"""


def test_dblp_publications_with_venue_and_year(monkeypatch):
    calls = install(monkeypatch, lambda url, params, kw: dblp_publ([HIT_VASWANI], total=1))
    out = rm.DBLP_Tool().execute(query="attention is all you need", venue="NIPS", year_from="2017",
                                 year_to=2017, limit="5")
    assert calls[0]["url"] == "https://dblp.org/search/publ/api"
    assert calls[0]["params"]["q"] == "attention is all you need venue:NIPS: year:2017:"
    assert calls[0]["params"]["h"] == 5 and calls[0]["params"]["format"] == "json"
    first = out["results"][0]
    assert first["title"] == "Attention is All you Need"
    assert first["authors"] == ["Ashish Vaswani", "Noam Shazeer"]
    assert first["type"] == "conference" and first["year"] == 2017 and first["venue"] == "NIPS"
    assert first["dblp_url"].startswith("https://dblp.org/rec/")


def test_dblp_year_range_and_type_filter_client_side(monkeypatch):
    calls = install(monkeypatch, lambda url, params, kw: dblp_publ([HIT_VASWANI, HIT_CORR], total=2))
    out = rm.DBLP_Tool().execute(query="transformer", year_from=2020, year_to=2024, pub_type="arxiv")
    assert "type:Informal_and_Other_Publications:" in calls[0]["params"]["q"]
    assert calls[0]["params"]["h"] >= 50
    assert [r["title"] for r in out["results"]] == ["A Survey of Transformers"]
    corr = out["results"][0]
    assert corr["doi"] == "10.48550/arXiv.2106.04554" and corr["authors"] == ["Solo Author"]
    assert "note" in out


def test_dblp_facet_fallback_to_plain_search(monkeypatch):
    def responder(url, params, kw):
        return dblp_publ([], total=0) if "venue:" in params["q"] else dblp_publ([HIT_VASWANI, HIT_CORR])

    calls = install(monkeypatch, responder)
    out = rm.DBLP_Tool().execute(query="attention", venue="nips")
    assert len(calls) == 2 and calls[1]["params"]["q"] == "attention"
    assert [r["venue"] for r in out["results"]] == ["NIPS"]


def test_dblp_authors_and_venues(monkeypatch):
    authors = dblp_publ([{"info": {"author": "Ada Example", "url": "https://dblp.org/pid/12/345",
                                   "notes": {"note": {"@type": "affiliation", "text": "Uni X"}},
                                   "aliases": {"alias": "A. Example"}}}])
    venues = dblp_publ([{"info": {"venue": "International Conference on Machine Learning (ICML)",
                                  "acronym": "ICML", "type": "Conference or Workshop",
                                  "url": "https://dblp.org/db/conf/icml/"}}])
    install(monkeypatch, lambda url, params, kw: authors if "author" in url else venues)
    out = rm.DBLP_Tool().execute(mode="authors", query="Ada Example")
    assert out["results"][0] == {"name": "Ada Example", "pid": "12/345", "url": "https://dblp.org/pid/12/345",
                                 "affiliations": ["Uni X"], "aliases": ["A. Example"]}
    out = rm.DBLP_Tool().execute(mode="venue", query="ICML")
    assert out["results"][0]["acronym"] == "ICML"


def test_dblp_author_publications_by_name(monkeypatch):
    authors = dblp_publ([{"info": {"author": "Ada Example", "url": "https://dblp.org/pid/12/345"}},
                         {"info": {"author": "Ada Example 0002", "url": "https://dblp.org/pid/77/1-2"}}])

    def responder(url, params, kw):
        if url.endswith(".xml"):
            assert kw.get("as_json") is False
            return PERSON_XML
        return authors

    calls = install(monkeypatch, responder)
    out = rm.DBLP_Tool().execute(author="Ada Example", year_from=2023)
    assert calls[-1]["url"] == "https://dblp.org/pid/12/345.xml"
    assert out["name"] == "Ada Example" and out["total_publications"] == 4
    assert out["counts_per_year"] == {"2024": 1, "2023": 2, "2019": 1}
    assert out["counts_per_type"]["conference"] == 2 and out["counts_per_type"]["preprint"] == 1
    assert out["affiliations"] == ["University of Somewhere, Germany"]
    assert out["matched"] == 3 and out["publications"][0]["title"] == "A Fast Preprint"
    assert out["publications"][0]["authors"][1] == "Bob Müller"
    assert out["other_matches"] == [{"name": "Ada Example 0002", "pid": "77/1-2"}]


def test_dblp_author_publications_by_pid_url_with_venue(monkeypatch):
    calls = install(monkeypatch, lambda url, params, kw: PERSON_XML)
    out = rm.DBLP_Tool().execute(mode="author_publications", pid="https://dblp.org/pid/12/345.html",
                                 venue="jmlr")
    assert len(calls) == 1
    assert [p["title"] for p in out["publications"]] == ["Journal Work"]
    assert out["publications"][0]["type"] == "journal" and out["publications"][0]["doi"] == "10.5555/jmlr.1"


def test_dblp_errors(monkeypatch):
    tool = rm.DBLP_Tool()
    assert "error" in tool.execute(query="")
    assert "error" in tool.execute(query="x", pub_type="poem")
    assert "error" in tool.execute(mode="nonsense", query="x")
    assert "error" in tool.execute(mode="author_publications", pid="../../etc")
    install(monkeypatch, lambda url, params, kw: "<!DOCTYPE x [<!ENTITY a 'b'>]><dblpperson/>")
    assert "entity" in tool.execute(pid="12/345")["error"]

    def bot(url, params, kw):
        raise ToolError("dblp.org answered 202: <!doctype html><title>Making sure you're not a bot!</title>")

    install(monkeypatch, bot)
    assert "bot check" in tool.execute(query="graph neural networks")["error"]


# --------------------------------------------------------------------------- #
# Europe PMC
# --------------------------------------------------------------------------- #
EPMC_CORE = {
    "id": "33277608", "source": "MED", "pmid": "33277608", "pmcid": "PMC7717100",
    "doi": "10.1038/s41573-020-0090-8", "title": "Engineering precision nanoparticles for drug delivery.",
    "authorString": "Mitchell MJ, Billingsley MM, Haley RM, Wechsler ME, Peppas NA, Langer R.",
    "journalInfo": {"issue": "2", "volume": "20", "journal": {"title": "Nature reviews. Drug discovery"}},
    "pubYear": "2021", "pubTypeList": {"pubType": ["review-article", "Journal Article"]},
    "abstractText": "<h4>Background</h4>In recent years, the development of nanoparticles " + "x " * 2000,
    "isOpenAccess": "Y", "inEPMC": "Y", "citedByCount": 4994, "firstPublicationDate": "2020-12-04",
    "keywordList": {"keyword": ["nanoparticles", "drug delivery"]},
    "meshHeadingList": {"meshHeading": [{"descriptorName": "Humans"}]},
    "grantsList": {"grant": [{"agency": "NCI NIH HHS", "grantId": "R01 CA241661"}]},
    "fullTextUrlList": {"fullTextUrl": [
        {"availability": "Subscription required", "availabilityCode": "S", "documentStyle": "doi",
         "site": "DOI", "url": "https://doi.org/10.1038/s41573-020-0090-8"},
        {"availability": "Open access", "availabilityCode": "OA", "documentStyle": "html", "site": "Europe_PMC",
         "url": "https://europepmc.org/articles/PMC7717100"}]},
}
EPMC_PPR = {"id": "PPR843718", "source": "PPR", "doi": "10.1101/2024.04.25.24306387",
            "title": "Cohort profile: the Johns Hopkins COVID Long Study", "authorString": "Wentz E, Ni Z.",
            "pubYear": "2024", "pubType": "preprint", "bookOrReportDetails": {"publisher": "medRxiv"},
            "isOpenAccess": "N", "citedByCount": 0}


def epmc_search(results, hit_count=None, cursor="AoJ"):
    return {"hitCount": len(results) if hit_count is None else hit_count, "nextCursorMark": cursor,
            "resultList": {"result": results}}


def test_epmc_search_filters_sort_and_fields(monkeypatch):
    calls = install(monkeypatch, lambda url, params, kw: epmc_search([EPMC_CORE, EPMC_PPR], hit_count=50))
    out = rm.Europe_PMC_Tool().execute(query="nanoparticle delivery", open_access_only="true",
                                       year_from=2020, year_to="2024", sort="cited", limit="2")
    params = calls[0]["params"]
    assert calls[0]["url"].endswith("/europepmc/webservices/rest/search")
    assert params["query"] == "(nanoparticle delivery) AND OPEN_ACCESS:y AND PUB_YEAR:[2020 TO 2024]"
    assert params["sort"] == "CITED desc" and params["pageSize"] == 2 and params["resultType"] == "core"
    first, second = out["results"]
    assert first["pmcid"] == "PMC7717100" and first["cited_by_count"] == 4994 and first["open_access"] is True
    assert first["journal"] == "Nature reviews. Drug discovery" and first["year"] == 2021
    assert first["authors"][0] == "Mitchell MJ" and first["authors"][-1] == "Langer R"
    assert first["full_text_links"][0]["availability"] == "Open access"
    assert any(link["format"] == "xml" for link in first["full_text_links"])
    assert first["abstract"].startswith("Background In recent years") and len(first["abstract"]) <= 700
    assert second["preprint"] is True and second["journal"] == "medRxiv"
    assert out["next_cursor"] == "AoJ" and out["total"] == 50
    assert len(json.dumps(out, ensure_ascii=False)) <= 8000


def test_epmc_preprints_lite_and_cursor(monkeypatch):
    calls = install(monkeypatch, lambda url, params, kw: epmc_search([EPMC_PPR]))
    rm.Europe_PMC_Tool().execute(query="long covid", preprints_only=True, include_abstract="no",
                                 sort="date", cursor="AoX")
    params = calls[0]["params"]
    assert params["query"] == "(long covid) AND SRC:PPR"
    assert params["resultType"] == "lite" and params["sort"] == "P_PDATE_D desc" and params["cursorMark"] == "AoX"


def test_epmc_article_lookup(monkeypatch):
    calls = install(monkeypatch, lambda url, params, kw: epmc_search([EPMC_CORE]))
    out = rm.Europe_PMC_Tool().execute(article_id="https://europepmc.org/articles/PMC7717100")
    assert calls[0]["params"]["query"] == "PMCID:PMC7717100"
    article = out["article"]
    assert article["keywords"] == ["nanoparticles", "drug delivery"] and article["mesh_terms"] == ["Humans"]
    assert article["grants"][0]["agency"] == "NCI NIH HHS" and article["volume"] == "20"
    install(monkeypatch, lambda url, params, kw: epmc_search([EPMC_CORE]))
    rm.Europe_PMC_Tool().execute(mode="article", article_id="doi:10.1038/s41573-020-0090-8")


@pytest.mark.parametrize("raw,expected", [
    ("33277608", ("MED", "33277608")), ("PMID: 33277608", ("MED", "33277608")),
    ("pmc7717100", ("PMCID", "PMC7717100")), ("PPR843718", ("PPR", "PPR843718")),
    ("https://doi.org/10.1038/s41573-020-0090-8.", ("DOI", "10.1038/s41573-020-0090-8")),
    ("https://pubmed.ncbi.nlm.nih.gov/33277608/", ("MED", "33277608")),
    ("https://europepmc.org/article/MED/33277608", ("MED", "33277608")),
    ("not an id", None),
])
def test_epmc_id_classification(raw, expected):
    assert rm._classify_epmc_id(raw) == expected


def test_epmc_citations_and_references(monkeypatch):
    citations = {"hitCount": 5344, "citationList": {"citation": [
        {"source": "MED", "id": "43216691", "title": "Vesicle-based delivery.", "authorString": "Wu C, Ye L.",
         "journalAbbreviation": "J Control Release", "pubYear": 2026, "citedByCount": 0}]}}
    calls = install(monkeypatch, lambda url, params, kw: citations)
    out = rm.Europe_PMC_Tool().execute(mode="cited_by", article_id="33277608", limit=1)
    assert calls[0]["url"].endswith("/rest/MED/33277608/citations") and calls[0]["params"]["page"] == 1
    assert out["total"] == 5344 and out["next_page"] == 2
    assert out["results"][0]["journal"] == "J Control Release" and out["results"][0]["year"] == 2026

    references = {"hitCount": 1, "referenceList": {"reference": [
        {"source": "MED", "id": "29395251", "title": "Nanoparticle vaccines.", "pubYear": 2018}]}}

    def responder(url, params, kw):
        return epmc_search([EPMC_CORE]) if url.endswith("/search") else references

    calls = install(monkeypatch, responder)
    out = rm.Europe_PMC_Tool().execute(mode="references", article_id="PMC7717100")
    assert calls[1]["url"].endswith("/rest/MED/33277608/references")
    assert out["results"][0]["id"] == "29395251" and "next_page" not in out


def test_epmc_errors(monkeypatch):
    tool = rm.Europe_PMC_Tool()
    assert "error" in tool.execute(query="")
    assert "error" in tool.execute(query="x", sort="sideways")
    assert "error" in tool.execute(mode="citations", article_id="???")
    install(monkeypatch, lambda url, params, kw: epmc_search([]))
    assert "no article" in tool.execute(article_id="12345")["error"]

    def down(url, params, kw):
        raise ToolError("www.ebi.ac.uk had a server error (503). Try again later.")

    install(monkeypatch, down)
    assert "503" in tool.execute(query="malaria")["error"]


# --------------------------------------------------------------------------- #
# Zenodo
# --------------------------------------------------------------------------- #
def zenodo_hit(record_id=7775543, files=1):
    return {
        "id": record_id, "conceptrecid": "7775542", "doi": f"10.5281/zenodo.{record_id}",
        "conceptdoi": "10.5281/zenodo.7775542", "doi_url": f"https://doi.org/10.5281/zenodo.{record_id}",
        "metadata": {
            "title": "scikit-learn-contrib/scikit-learn-extra: Version 0.3.0", "publication_date": "2023-03-27",
            "description": "<p>See release <a href='x'>notes</a></p>", "access_right": "open",
            "creators": [{"name": "Roman Yurchak", "affiliation": None},
                         {"name": "Guillaume Lemaitre", "affiliation": "Inria"}],
            "related_identifiers": [{"identifier": "https://github.com/scikit-learn-contrib/scikit-learn-extra",
                                     "relation": "isSupplementTo", "scheme": "url"}],
            "version": "v0.3.0", "resource_type": {"title": "Software", "type": "software"},
            "license": {"id": "bsd-3-clause"}, "keywords": ["machine learning"],
            "relations": {"version": [{"index": 0, "is_last": True}]},
        },
        "links": {"self_html": f"https://zenodo.org/records/{record_id}"},
        "files": [{"key": f"file{i}.zip", "size": 745837, "checksum": "md5:abc",
                   "links": {"self": f"https://zenodo.org/api/records/{record_id}/files/file{i}.zip/content"}}
                  for i in range(files)],
        "stats": {"downloads": 25, "unique_downloads": 25, "views": 74, "unique_views": 73, "version_views": 74},
    }


def test_zenodo_search(monkeypatch):
    calls = install(monkeypatch, lambda url, params, kw: {"hits": {"hits": [zenodo_hit(files=5)], "total": 1384}})
    out = rm.Zenodo_Tool().execute(query="scikit-learn", resource_type="code", sort="most_viewed", limit="1")
    assert calls[0]["url"] == "https://zenodo.org/api/records"
    assert calls[0]["params"] == {"size": 1, "page": 1, "sort": "mostviewed", "q": "scikit-learn",
                                  "type": "software"}
    first = out["results"][0]
    assert first["doi"] == "10.5281/zenodo.7775543" and first["concept_doi"] == "10.5281/zenodo.7775542"
    assert first["authors"] == ["Roman Yurchak", "Guillaume Lemaitre"] and first["license"] == "bsd-3-clause"
    assert first["resource_type"] == "Software" and first["description"] == "See release notes"
    assert first["file_count"] == 5 and len(first["files"]) == 3 and first["files"][0]["size"] == "745.8 kB"
    assert first["stats"] == {"downloads": 25, "unique_downloads": 25, "views": 74, "unique_views": 73}
    assert out["next_page"] == 2


@pytest.mark.parametrize("raw", ["7775543", "10.5281/zenodo.7775543", "https://doi.org/10.5281/zenodo.7775543",
                                 "https://zenodo.org/records/7775543", "zenodo.org/record/7775543?x=1"])
def test_zenodo_record_lookup_forms(monkeypatch, raw):
    calls = install(monkeypatch, lambda url, params, kw: zenodo_hit(files=30))
    out = rm.Zenodo_Tool().execute(record=raw)
    assert calls[0]["url"] == "https://zenodo.org/api/records/7775543"
    record = out["record"]
    assert len(record["files"]) == 20 and record["file_count"] == 30 and record["files"][0]["checksum"]
    assert record["related_identifiers"][0]["relation"] == "isSupplementTo"
    assert record["is_latest_version"] is True and "note" not in out


def test_zenodo_concept_id_and_external_doi(monkeypatch):
    install(monkeypatch, lambda url, params, kw: zenodo_hit())
    out = rm.Zenodo_Tool().execute(query="zenodo.7775542")
    assert "concept id" in out["note"]
    calls = install(monkeypatch, lambda url, params, kw: {"hits": {"hits": [zenodo_hit()], "total": 1}})
    out = rm.Zenodo_Tool().execute(record="10.1234/abc.def")
    assert calls[0]["params"]["q"] == 'doi:"10.1234/abc.def"' and out["record"]["id"] == 7775543


def test_zenodo_errors(monkeypatch):
    tool = rm.Zenodo_Tool()
    assert "error" in tool.execute()
    assert "error" in tool.execute(query="x", resource_type="spaceship")
    assert "error" in tool.execute(query="x", sort="random")
    assert "error" in tool.execute(record="not a record")

    def missing(url, params, kw):
        raise ToolError("Not found (zenodo.org answered 404).")

    install(monkeypatch, missing)
    assert "no public record" in tool.execute(record="123")["error"]
    install(monkeypatch, lambda url, params, kw: {"hits": {"hits": [], "total": 0}})
    assert "no record with DOI" in tool.execute(record="10.1234/none")["error"]
    out = tool.execute(resource_type="dataset")
    assert out["sort"] == "mostrecent" and out["results"] == [] and "note" in out


def test_zenodo_output_is_bounded(monkeypatch):
    hits = [zenodo_hit(record_id=i, files=10) for i in range(1, 26)]
    for hit in hits:
        hit["metadata"]["description"] = "<p>" + "long text " * 500 + "</p>"
    install(monkeypatch, lambda url, params, kw: {"hits": {"hits": hits, "total": 25}})
    out = rm.Zenodo_Tool().execute(query="data", limit=25)
    assert len(json.dumps(out, ensure_ascii=False)) <= 8000 and out["results"]
    assert out["returned"] == len(out["results"]) < 25
