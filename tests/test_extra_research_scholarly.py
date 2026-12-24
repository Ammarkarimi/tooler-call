import json

import pytest

from tooler.tools.extra import _common, research_scholarly as rs
from tooler.tools.extra._common import CATEGORIES, ToolError

NATURE = {
    "DOI": "10.1038/nature14539", "type": "journal-article", "title": ["Deep learning"],
    "author": [{"given": "Yann", "family": "LeCun"}, {"given": "Yoshua", "family": "Bengio"},
               {"given": "Geoffrey", "family": "Hinton"}],
    "container-title": ["Nature"], "short-container-title": ["Nature"],
    "publisher": "Springer Science and Business Media LLC", "published": {"date-parts": [[2015, 5, 27]]},
    "volume": "521", "issue": "7553", "page": "436-444", "references-count": 103, "is-referenced-by-count": 80736,
    "license": [{"URL": "https://www.springer.com/tdm"}, {"URL": "https://www.springer.com/tdm"}],
    "funder": [{"name": "DFG", "award": ["SFB 123"]}],
    "abstract": "<jats:title>Abstract</jats:title><jats:p>Deep learning allows\n <jats:italic>computational</jats:italic>"
                " models.</jats:p><jats:p>Second paragraph.</jats:p>",
}
CHAPTER = {
    "DOI": "10.1007/978-3-030-00001-1_2", "type": "book-chapter", "title": ["a study of state-of-the-art methods"],
    "author": [{"given": "Jean-Paul", "family": "Sartre"}], "editor": [{"given": "Ada", "family": "Lovelace"},
                                                                      {"given": "Alan M.", "family": "Turing"}],
    "container-title": ["Handbook of Things"], "publisher": "Springer", "issued": {"date-parts": [[2019]]},
    "page": "10-25",
}
DATACITE = {"data": {"attributes": {
    "doi": "10.48550/arxiv.1706.03762", "titles": [{"title": "Attention Is All You Need"}],
    "creators": [{"name": "Vaswani, Ashish", "nameType": "Personal", "givenName": "Ashish", "familyName": "Vaswani"},
                 {"name": "Shazeer, Noam", "nameType": "Personal"}],
    "publisher": "arXiv", "publicationYear": 2017, "types": {"resourceTypeGeneral": "Preprint"},
    "descriptions": [{"description": "The dominant models...", "descriptionType": "Abstract"}],
}}}
OA_WORK = {
    "id": "https://openalex.org/W2963341956", "doi": "https://doi.org/10.18653/v1/n19-1423",
    "display_name": "BERT", "publication_year": 2019, "type": "article",
    "primary_location": {"source": {"display_name": "NAACL"}},
    "authorships": [{"author": {"display_name": "Jacob Devlin"}, "institutions": [{"display_name": "Google"}]},
                    {"author": {"display_name": "Kenton Lee"}, "institutions": []}],
    "cited_by_count": 162175, "open_access": {"is_oa": True, "oa_status": "diamond", "oa_url": "https://x.org/b"},
    "best_oa_location": {"pdf_url": "https://x.org/b.pdf"},
    "topics": [{"display_name": "Topic Modeling"}], "primary_topic": {"field": {"display_name": "Computer Science"}},
    "referenced_works_count": 50, "abstract_inverted_index": {"We": [0], "introduce": [1], "BERT": [2, 4], "and": [3]},
}
S2_PAPER = {
    "paperId": "df2b" + "0" * 36, "title": "BERT", "year": 2019, "venue": "NAACL",
    "authors": [{"name": "J. Devlin"}, {"name": "Ming-Wei Chang"}], "citationCount": 129049,
    "influentialCitationCount": 23838, "tldr": {"text": "A new language model."},
    "openAccessPdf": {"url": "https://arxiv.org/pdf/1810.04805"}, "externalIds": {"DOI": "10.18653/v1/N19-1423",
                                                                                  "ArXiv": "1810.04805"},
    "abstract": "We introduce BERT.", "referenceCount": 63, "fieldsOfStudy": ["Computer Science"],
}


class Fake:
    """Routes http_get calls by URL substring; records (url, params, headers)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, params=None, headers=None, **kw):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        for key, value in self.routes.items():
            if key in url:
                if isinstance(value, list):
                    value = value.pop(0) if len(value) > 1 else value[0]
                if isinstance(value, Exception):
                    raise value
                return value(url, params) if callable(value) else value
        raise ToolError("Not found (test answered 404).")


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    _common.clear_cache()
    monkeypatch.setattr(rs, "_sleep", lambda s: None)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.delenv("S2_API_KEY", raising=False)


def install(monkeypatch, routes):
    fake = Fake(routes)
    monkeypatch.setattr(rs, "http_get", fake)
    return fake


@pytest.mark.parametrize("cls", [rs.Crossref_Tool, rs.OpenAlex_Tool, rs.Semantic_Scholar_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert cls.tool_category == "Research" and cls.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    meta = json.dumps(tool.get_metadata())
    assert "ArXiv_Paper_Searcher_Tool" in meta and "Pubmed_Search_Tool" in meta


def test_helpers():
    assert rs.normalize_doi("https://doi.org/10.1038/NATURE14539.") == "10.1038/NATURE14539"
    assert rs.normalize_doi("doi: 10.1016/S0140-6736(20)30183-5") == "10.1016/S0140-6736(20)30183-5"
    assert rs.normalize_doi("(see 10.1/x)") == "" and rs.normalize_doi("10.1234/abc)") == "10.1234/abc"
    assert rs.parse_years("2018-2023") == (2018, 2023) and rs.parse_years(2020) == (2020, 2020)
    assert rs.parse_years("2015-") == (2015, None) and rs.parse_years("-2010") == (None, 2010)
    assert rs.parse_years("before 2000") == (None, 1999) and rs.parse_years("") == (None, None)
    with pytest.raises(ToolError):
        rs.parse_years("recent")
    assert rs.jats_to_text(NATURE["abstract"]) == "Deep learning allows computational models.\nSecond paragraph."
    assert rs.title_case("a study of state-of-the-art BERT models: the end") == \
        "A Study of State-of-the-Art BERT Models: The End"
    assert rs.oa_abstract(OA_WORK["abstract_inverted_index"], 100) == "We introduce BERT and BERT"
    assert rs.split_dois("10.1/a; 10.2/b, 10.3/c") == ["10.1/a", "10.2/b", "10.3/c"]


def test_crossref_work(monkeypatch):
    fake = install(monkeypatch, {"api.crossref.org/works/": {"message": NATURE}})
    out = rs.Crossref_Tool().execute(doi="https://doi.org/10.1038/nature14539")
    assert out["title"] == "Deep learning" and out["authors"][0] == "Yann LeCun"
    assert out["published"] == "2015-05-27" and out["cited_by_count"] == 80736 and out["references_count"] == 103
    assert out["license"] == ["https://www.springer.com/tdm"] and out["funders"][0]["awards"] == ["SFB 123"]
    assert out["abstract"].startswith("Deep learning allows")
    assert fake.calls[0][0].endswith("/works/10.1038/nature14539")
    assert not any("mailto" in json.dumps(c) for c in fake.calls)


def test_crossref_cite_all_styles(monkeypatch):
    install(monkeypatch, {"api.crossref.org/works/": {"message": NATURE}})
    out = rs.Crossref_Tool().execute(action="cite", doi="doi:10.1038/nature14539")
    c = out["citations"]
    assert c["apa"] == ("LeCun, Y., Bengio, Y., & Hinton, G. (2015). Deep learning. Nature, 521(7553), 436–444. "
                        "https://doi.org/10.1038/nature14539")
    assert c["mla"] == ("LeCun, Yann, et al. “Deep Learning.” Nature, vol. 521, no. 7553, 27 May 2015, pp. 436–44. "
                        "https://doi.org/10.1038/nature14539.")
    assert c["chicago"] == ("LeCun, Yann, Yoshua Bengio, and Geoffrey Hinton. 2015. “Deep Learning.” Nature 521 "
                            "(7553): 436–444. https://doi.org/10.1038/nature14539.")
    assert c["ieee"] == ("Y. LeCun, Y. Bengio, and G. Hinton, “Deep learning,” Nature, vol. 521, no. 7553, "
                         "pp. 436–444, May 2015, doi: 10.1038/nature14539.")
    assert c["bibtex"].startswith("@article{lecun2015deep,\n  author = {LeCun, Yann and Bengio, Yoshua and Hinton, "
                                  "Geoffrey},") and "pages = {436--444}" in c["bibtex"]
    assert out["in_text"] == {"apa": "(LeCun et al., 2015)", "mla": "(LeCun et al.)",
                              "chicago": "(LeCun, Bengio, and Hinton 2015)"}


def test_crossref_cite_chapter_and_style_parsing(monkeypatch):
    install(monkeypatch, {"api.crossref.org/works/": {"message": CHAPTER}})
    out = rs.Crossref_Tool().execute(action="cite", doi="10.1007/978-3-030-00001-1_2", style="APA 7, BibTeX")
    assert set(out["citations"]) == {"apa", "bibtex"}
    assert out["citations"]["apa"] == ("Sartre, J.-P. (2019). a study of state-of-the-art methods. In A. Lovelace & "
                                       "A. M. Turing (Eds.), Handbook of Things (pp. 10–25). Springer. "
                                       "https://doi.org/10.1007/978-3-030-00001-1_2")
    assert out["citations"]["bibtex"].startswith("@incollection{sartre2019study,")
    assert "editor = {Lovelace, Ada and Turing, Alan M.}" in out["citations"]["bibtex"]
    assert "Harvard" in rs.Crossref_Tool().execute(action="cite", doi="10.1/x", style="harvard")["error"]


def test_crossref_datacite_fallback_and_missing(monkeypatch):
    install(monkeypatch, {"api.datacite.org/dois/10.48550": DATACITE})
    out = rs.Crossref_Tool().execute(action="cite", doi="10.48550/arXiv.1706.03762", style="ieee,apa")
    assert out["citations"]["ieee"] == ("A. Vaswani and N. Shazeer, “Attention Is All You Need,” arXiv, 2017, "
                                        "doi: 10.48550/arxiv.1706.03762.")
    assert "[Preprint]. arXiv." in out["citations"]["apa"] and "DataCite" in out["source"]
    err = rs.Crossref_Tool().execute(doi="10.9999/nothing")
    assert "Neither Crossref nor DataCite" in err["error"]


def test_crossref_multi_doi_reference_list(monkeypatch):
    other = dict(NATURE, DOI="10.1000/aaa", author=[{"given": "Ann", "family": "Adams"}], title=["Alpha"])
    install(monkeypatch, {"/works/10.1000/aaa": {"message": other}, "/works/10.1038": {"message": NATURE}})
    out = rs.Crossref_Tool().execute(action="cite", doi="10.1038/nature14539 10.1000/aaa")
    assert [e[:5] for e in out["reference_lists"]["apa"]] == ["Adams", "LeCun"]
    out = rs.Crossref_Tool().execute(action="cite", doi=["10.1038/nature14539", "10.1000/aaa"], style="ieee")
    assert out["reference_lists"]["ieee"][1].startswith("[2] A. Adams")


def test_crossref_search_params_and_retry(monkeypatch):
    items = [dict(NATURE, abstract="<jats:p>" + "word " * 2000 + "</jats:p>") for _ in range(20)]
    fake = install(monkeypatch, {"api.crossref.org/works": [
        ToolError("api.crossref.org is rate limiting requests (429). Try again in a minute."),
        {"message": {"total-results": 99, "items": items}}]})
    out = rs.Crossref_Tool().execute(query="deep learning", author="Hinton", year="2015-2020",
                                     type="article", sort="cited", limit="50")
    assert len(fake.calls) == 2
    params = fake.calls[-1][1]
    assert params["rows"] == 20 and params["query.author"] == "Hinton"
    assert params["filter"] == "from-pub-date:2015,until-pub-date:2020,type:journal-article"
    assert params["sort"] == "is-referenced-by-count" and params["order"] == "desc"
    assert out["total_results"] == 99 and len(json.dumps(out, ensure_ascii=False)) <= rs.MAX_CHARS


def test_crossref_errors(monkeypatch):
    install(monkeypatch, {"api.crossref.org": ToolError("api.crossref.org is rate limiting requests (429).")})
    tool = rs.Crossref_Tool()
    assert "query" in tool.execute(action="search")["error"]
    assert "Not a DOI" in tool.execute(action="work", doi="hello")["error"]
    assert "Unknown type" in tool.execute(query="x", type="poem")["error"]
    assert "rate limiting" in tool.execute(doi="10.1038/nature14539")["error"]


def test_openalex_search(monkeypatch):
    fake = install(monkeypatch, {"api.openalex.org/works": {"meta": {"count": 7}, "results": [OA_WORK]}})
    out = rs.OpenAlex_Tool().execute(query="bert", year="2020-2024", open_access_only="true", sort="cited",
                                     limit=3)
    params = fake.calls[0][1]
    assert params["filter"] == "publication_year:2020-2024,is_oa:true" and params["sort"] == "cited_by_count:desc"
    assert params["per_page"] == 3 and params["search"] == "bert" and "api_key" not in params
    work = out["results"][0]
    assert work["id"] == "W2963341956" and work["doi"] == "10.18653/v1/n19-1423"
    assert work["authors"] == ["Jacob Devlin (Google)", "Kenton Lee"] and work["open_access"]["status"] == "diamond"
    assert work["abstract"] == "We introduce BERT and BERT" and work["field"] == "Computer Science"


def test_openalex_work_ids_and_key(monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", "k123")
    fake = install(monkeypatch, {"api.openalex.org/works/": OA_WORK})
    tool = rs.OpenAlex_Tool()
    assert tool.execute(action="work", work_id="https://openalex.org/W2963341956")["title"] == "BERT"
    tool.execute(action="work", work_id="arXiv:1706.03762v5")
    tool.execute(action="work", query="PMID: 31452104")
    paths = [c[0].rsplit("/works/", 1)[1] for c in fake.calls]
    assert paths == ["W2963341956", "doi:10.48550/arxiv.1706.03762", "pmid:31452104"]
    assert fake.calls[0][1]["api_key"] == "k123"
    assert "Could not read" in tool.execute(action="work", work_id="nonsense")["error"]


def test_openalex_citing_group_by(monkeypatch):
    groups = {"meta": {"count": 30}, "group_by": [{"key": "2021", "key_display_name": "2021", "count": 20},
                                                  {"key": "2019", "key_display_name": "2019", "count": 10}]}
    fake = install(monkeypatch, {"/works/doi:": {"id": "https://openalex.org/W1", "display_name": "BERT"},
                                 "api.openalex.org/works": groups})
    out = rs.OpenAlex_Tool().execute(action="citing", work_id="10.18653/v1/n19-1423", group_by="publication_year")
    assert fake.calls[1][1]["filter"] == "cites:W1" and fake.calls[1][1]["group_by"] == "publication_year"
    assert [g["key"] for g in out["groups"]] == ["2019", "2021"] and out["work"]["title"] == "BERT"
    assert "Invalid group_by" in rs.OpenAlex_Tool().execute(query="x", group_by="year; drop")["error"]


def test_openalex_entities_and_errors(monkeypatch):
    author = {"id": "https://openalex.org/A1", "display_name": "Yoshua Bengio", "works_count": 1397,
              "summary_stats": {"h_index": 242}, "last_known_institutions": [{"display_name": "Mila",
                                                                              "country_code": "CA"}]}
    install(monkeypatch, {"api.openalex.org/authors": {"meta": {"count": 1}, "results": [author]},
                          "api.openalex.org/institutions": {"meta": {"count": 1}, "results": [
                              {"id": "https://openalex.org/I1", "display_name": "MIT", "geo": {"city": "Cambridge"}}]},
                          "api.openalex.org/works": ToolError("api.openalex.org is rate limiting requests (429).")})
    tool = rs.OpenAlex_Tool()
    out = tool.execute(action="author", query="Yoshua Bengio")
    assert out["results"][0] == {"id": "A1", "name": "Yoshua Bengio", "works_count": 1397, "h_index": 242,
                                 "institutions": ["Mila (CA)"]}
    assert tool.execute(action="institutions", query="MIT")["results"][0]["city"] == "Cambridge"
    assert "OPENALEX_API_KEY" in tool.execute(query="bert")["error"]
    assert "Give a query" in tool.execute()["error"]
    assert "filter may only" in tool.execute(filter="x&y=1")["error"]


def test_s2_paper_ids():
    assert rs.s2_paper_id("10.18653/v1/N19-1423") == "DOI:10.18653/v1/N19-1423"
    assert rs.s2_paper_id("arXiv: 1706.03762v5") == "ARXIV:1706.03762"
    assert rs.s2_paper_id("https://arxiv.org/abs/1706.03762") == "ARXIV:1706.03762"
    assert rs.s2_paper_id("pmid:123") == "PMID:123"
    assert rs.s2_paper_id("https://www.semanticscholar.org/paper/BERT-x/" + "A" * 40) == "a" * 40
    assert rs.s2_paper_id("https://aclanthology.org/N19-1423/") == "URL:https://aclanthology.org/N19-1423/"
    for bad in ("12345", "two words", "../author/1"):
        with pytest.raises(ToolError):
            rs.s2_paper_id(bad)


def test_s2_search_and_rate_limit(monkeypatch):
    monkeypatch.setenv("S2_API_KEY", "s2key")
    limited = ToolError("api.semanticscholar.org is rate limiting requests (429). Try again in a minute.")
    fake = install(monkeypatch, {"/paper/search": [limited, {"total": 1, "data": [S2_PAPER]}]})
    out = rs.Semantic_Scholar_Tool().execute(query="retrieval-augmented generation", year="2020-",
                                             fields_of_study="computer science", open_access_only=True,
                                             min_citations="50", limit=3)
    url, params, headers = fake.calls[-1]
    assert len(fake.calls) == 2 and headers == {"x-api-key": "s2key"}
    assert params["query"] == "retrieval augmented generation" and params["year"] == "2020-"
    assert params["fieldsOfStudy"] == "Computer Science" and params["openAccessPdf"] == ""
    assert params["minCitationCount"] == 50 and "tldr" in params["fields"]
    paper = out["results"][0]
    assert paper["tldr"] == "A new language model." and paper["influential_citation_count"] == 23838
    assert paper["ids"] == {"doi": "10.18653/v1/N19-1423", "arxiv": "1810.04805"}
    install(monkeypatch, {"/paper/search": limited})
    assert "busy" in rs.Semantic_Scholar_Tool().execute(query="x")["error"]


def test_s2_paper_citations_recommend(monkeypatch):
    edges = {"next": 100, "data": [
        {"isInfluential": False, "contexts": [], "citingPaper": dict(S2_PAPER, title="Minor")},
        {"isInfluential": True, "intents": ["methodology"], "contexts": ["x" * 500, "b", "c"],
         "citingPaper": dict(S2_PAPER, title="Major")}]}
    fake = install(monkeypatch, {"/citations": edges, "/forpaper/": {"recommendedPapers": [S2_PAPER]},
                                 "/paper/DOI:": S2_PAPER})
    tool = rs.Semantic_Scholar_Tool()
    out = tool.execute(action="citations", paper_id="10.18653/v1/N19-1423", influential_only="yes", limit=2)
    assert [r["paper"]["title"] for r in out["results"]] == ["Major"]
    assert len(out["results"][0]["contexts"]) == 2 and len(out["results"][0]["contexts"][0]) <= 300
    assert fake.calls[0][1]["limit"] == 100 and "headers" not in fake.calls[0][2]
    detail = tool.execute(query="doi:10.18653/v1/N19-1423")
    assert detail["abstract"] == "We introduce BERT." and detail["reference_count"] == 63
    assert tool.execute(action="similar", paper_id="ARXIV:1810.04805")["results"][0]["title"] == "BERT"
    assert "/recommendations/v1/papers/forpaper/ARXIV:1810.04805" in fake.calls[-1][0]
    assert "no paper" in tool.execute(action="references", paper_id="PMID:1")["error"]
    assert "ambiguous" in tool.execute(action="paper", paper_id="123")["error"]
    assert "Unknown action" in tool.execute(action="dance", query="x")["error"]
