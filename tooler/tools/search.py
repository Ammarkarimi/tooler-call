"""Search and knowledge tools that need no paid key beyond OpenAI.

* Web_Search_Tool - stands in for the official Google_Search_Tool (which needs
  a Google API key and custom search engine). It uses OpenAI's built-in
  ``web_search`` tool through the Responses API, so the OpenAI key is enough.
* Wikipedia_Knowledge_Searcher_Tool, ArXiv_Paper_Searcher_Tool,
  Pubmed_Search_Tool, Nature_News_Fetcher_Tool and URL_Text_Extractor_Tool
  match the official tools and call free public endpoints.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import requests

from .base import BaseTool

USER_AGENT = "tooler-call/0.1 (OctoTools reproduction; research prototype)"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0 Safari/537.36")


# Minimum seconds between requests to the same host (the APIs' published etiquette).
MIN_INTERVAL = {"en.wikipedia.org": 1.0, "export.arxiv.org": 3.0, "eutils.ncbi.nlm.nih.gov": 0.4,
                "www.nature.com": 1.0}
_host_lock = threading.Lock()
_next_slot: Dict[str, float] = {}


def _throttle(host: str) -> None:
    interval = MIN_INTERVAL.get(host, 0.0)
    if not interval:
        return
    with _host_lock:
        now = time.monotonic()
        slot = max(now, _next_slot.get(host, 0.0))
        _next_slot[host] = slot + interval
    if slot > now:
        time.sleep(slot - now)


def _get(url: str, params: Optional[dict] = None, headers: Optional[dict] = None, timeout: int = 30,
         retries: int = 3, max_wait: float = 30.0) -> requests.Response:
    """GET with per-host spacing and retries on 429/5xx (honours Retry-After up to ``max_wait``)."""
    headers = {"User-Agent": USER_AGENT, **(headers or {})}
    host = urlsplit(url).hostname or ""
    last: Optional[requests.Response] = None
    for attempt in range(retries):
        _throttle(host)
        last = requests.get(url, params=params, headers=headers, timeout=timeout)
        if last.status_code not in (429, 500, 502, 503, 504) or attempt == retries - 1:
            return last
        retry_after = last.headers.get("Retry-After", "")
        delay = float(retry_after) if retry_after.isdigit() else 2.0 * (attempt + 1)
        if delay > max_wait:
            return last
        time.sleep(delay)
    assert last is not None
    return last


def _http_error(service: str, response: requests.Response) -> Optional[str]:
    if response.status_code == 200:
        return None
    if response.status_code == 429:
        return (f"Error searching {service}: rate limited (HTTP 429). Try again later or use another "
                "search tool such as Web_Search_Tool.")
    return f"Error searching {service}: HTTP {response.status_code}"


# --------------------------------------------------------------------------- #
class Web_Search_Tool(BaseTool):
    tool_category = "Web"
    require_llm_engine = True
    SEARCH_MODEL_FALLBACK = "gpt-4.1-mini"

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Web_Search_Tool",
            tool_description="A tool that searches the web (OpenAI web search) for a query and returns a sourced answer with the list of web pages it used.",
            tool_version="1.0.0",
            input_types={
                "query": "str - The search query or question to look up on the web.",
                "num_results": "int - The maximum number of sources to return (default: 10).",
            },
            output_type="dict - {'answer': str summary of what the search found, 'sources': list of {'title', 'url'}}.",
            demo_commands=[
                {"command": 'execution = tool.execute(query="Python programming")',
                 "description": "Search the web for 'Python programming' and return a summary with sources."},
                {"command": 'execution = tool.execute(query="Who won the 2024 Nobel Prize in Chemistry?", num_results=5)',
                 "description": "Look up a recent fact and return up to 5 sources."},
            ],
            user_metadata={
                "limitation": "The answer is a model-written summary of search results and can be wrong or incomplete; check the sources (for example with URL_Text_Extractor_Tool) for important facts.",
                "best_practice": "Use specific queries that include names, dates and places. Use it for recent or niche facts not covered by Wikipedia.",
            },
            model_string=model_string,
        )

    def _search(self, client: Any, model: str, query: str) -> Any:
        return client.responses.create(
            model=model,
            tools=[{"type": "web_search"}],
            input=("Search the web and answer the following. Report the facts you find, with dates and numbers, "
                   f"and say if the sources disagree or nothing relevant was found.\n\nQuery: {query}"),
        )

    def execute(self, query: str, num_results: int = 10) -> Dict[str, Any]:
        from openai import OpenAI

        from ..engine import USAGE

        client = OpenAI(max_retries=4, timeout=120)
        model = self.model_string or self.SEARCH_MODEL_FALLBACK
        try:
            response = self._search(client, model, query)
        except Exception:
            if model == self.SEARCH_MODEL_FALLBACK:
                raise
            model = self.SEARCH_MODEL_FALLBACK  # the chosen model may not support web search
            response = self._search(client, model, query)
        usage = getattr(response, "usage", None)
        if usage is not None:
            USAGE.add(model, getattr(usage, "input_tokens", 0), getattr(usage, "output_tokens", 0))
        sources: List[Dict[str, str]] = []
        seen: set = set()
        for item in response.output:
            if getattr(item, "type", "") != "message":
                continue
            for part in item.content:
                for annotation in getattr(part, "annotations", None) or []:
                    url = getattr(annotation, "url", None)
                    if url and url not in seen:
                        seen.add(url)
                        sources.append({"title": getattr(annotation, "title", "") or "", "url": url})
        return {"answer": response.output_text, "sources": sources[: max(1, int(num_results))]}


# --------------------------------------------------------------------------- #
class Wikipedia_Knowledge_Searcher_Tool(BaseTool):
    tool_category = "Knowledge"
    API = "https://en.wikipedia.org/w/api.php"

    def __init__(self) -> None:
        super().__init__(
            tool_name="Wikipedia_Knowledge_Searcher_Tool",
            tool_description="A tool that searches Wikipedia and returns web text based on a given query.",
            tool_version="1.0.0",
            input_types={"query": "str - The search query for Wikipedia."},
            output_type="dict - A dictionary containing the search results, extracted text, and any error messages.",
            demo_commands=[
                {"command": 'execution = tool.execute(query="Python programming language")',
                 "description": "Search Wikipedia for information about Python programming language."},
                {"command": 'execution = tool.execute(query="Artificial Intelligence")',
                 "description": "Search Wikipedia for information about Artificial Intelligence"},
                {"command": 'execution = tool.execute(query="Theory of Relativity")',
                 "description": "Search Wikipedia for the full article about the Theory of Relativity."},
            ],
        )

    REST_SEARCH = "https://en.wikipedia.org/w/rest.php/v1/search/page"
    REST_HTML = "https://en.wikipedia.org/api/rest_v1/page/html/"

    def _plain_text(self, title: str) -> str:
        """Plain-text article: the action API extract, or the REST HTML when that is rate limited."""
        response = _get(self.API, params={"action": "query", "prop": "extracts", "explaintext": 1,
                                          "redirects": 1, "titles": title, "format": "json"}, retries=1)
        if response.status_code == 200:
            pages = response.json().get("query", {}).get("pages", {})
            text = next(iter(pages.values()), {}).get("extract", "") if pages else ""
            if text:
                return text
        from urllib.parse import quote

        from bs4 import BeautifulSoup

        response = _get(self.REST_HTML + quote(title.replace(" ", "_"), safe=""))
        if _http_error("Wikipedia", response):
            raise RuntimeError(_http_error("Wikipedia", response))
        soup = BeautifulSoup(response.text, "html.parser")
        for tag in soup(["style", "script", "sup", "table", "figure"]):
            tag.decompose()
        blocks = []
        for element in soup.find_all(["h2", "h3", "p", "li"]):
            text = element.get_text(" ", strip=True)
            if text:
                blocks.append(f"== {text} ==" if element.name in ("h2", "h3") else text)
        return "\n".join(blocks)

    def search_wikipedia(self, query: str, max_length: int = 2000) -> tuple:
        try:
            response = _get(self.REST_SEARCH, params={"q": query, "limit": 10})
            if _http_error("Wikipedia", response):
                return [], _http_error("Wikipedia", response)
            titles = [page["title"] for page in response.json().get("pages", [])]
            if not titles:
                return [], "No results found for the given query."
            text = self._plain_text(titles[0])
            if not text:
                return titles, f"PageError: No Wikipedia page text found for '{titles[0]}'."
            if max_length != -1:
                text = text[:max_length]
            return titles, text
        except Exception as exc:
            return [], f"Error searching Wikipedia: {exc}"

    def execute(self, query: str, max_length: int = 2000) -> Dict[str, str]:
        titles, text = self.search_wikipedia(query, max_length)
        formatted = f"Search results for '{query}':\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(titles, 1))
        formatted += f"\n\nExtracted text:\n{text}"
        return {"output": formatted}


# --------------------------------------------------------------------------- #
class ArXiv_Paper_Searcher_Tool(BaseTool):
    tool_category = "Research"
    API = "https://export.arxiv.org/api/query"
    STOPWORDS = {"a", "an", "and", "the", "of", "for", "in", "on", "with", "to", "by", "about", "from", "using"}

    def __init__(self) -> None:
        super().__init__(
            tool_name="ArXiv_Paper_Searcher_Tool",
            tool_description="A tool that searches arXiv for papers based on a given query.",
            tool_version="1.0.0",
            input_types={
                "query": "str - The search query for arXiv papers.",
                "max_results": "int - The maximum number of papers to return (default: 10). Should be less than or equal to 100.",
            },
            output_type="list - A list of dictionaries containing paper information (title, authors, abstract, link, published).",
            demo_commands=[
                {"command": 'execution = tool.execute(query="tool agents with large language models")',
                 "description": "Search for papers about tool agents with large language models."},
                {"command": 'execution = tool.execute(query="quantum computing", max_results=50)',
                 "description": "Search for quantum computing papers, returning a maximum of 50 papers."},
            ],
        )

    def _search_query(self, query: str) -> str:
        words = [w for w in re.findall(r"[\w\-]+", query) if w.lower() not in self.STOPWORDS]
        return " AND ".join(f"all:{w}" for w in words) if words else f"all:{query}"

    def execute(self, query: str, max_results: int = 10, size: Optional[int] = None) -> Any:
        max_results = max(1, min(int(max_results), 100))
        params = {"search_query": self._search_query(query), "start": 0, "max_results": max_results,
                  "sortBy": "relevance", "sortOrder": "descending"}
        try:
            response = _get(self.API, params=params, timeout=60)
        except Exception as exc:
            return [{"error": f"Error searching arXiv: {exc}"}]
        if _http_error("arXiv", response):
            return [{"error": _http_error("arXiv", response)}]
        ns = {"a": "http://www.w3.org/2005/Atom"}
        root = ET.fromstring(response.content)
        results = []
        for entry in root.findall("a:entry", ns):
            def text(tag: str) -> str:
                node = entry.find(tag, ns)
                return re.sub(r"\s+", " ", node.text or "").strip() if node is not None else ""
            results.append({
                "title": text("a:title"),
                "authors": ", ".join(re.sub(r"\s+", " ", a.findtext("a:name", "", ns)).strip()
                                     for a in entry.findall("a:author", ns)),
                "abstract": text("a:summary"),
                "link": text("a:id"),
                "published": text("a:published")[:10],
            })
        return results or [{"error": "No papers found. Try a shorter or more general query."}]


# --------------------------------------------------------------------------- #
class Pubmed_Search_Tool(BaseTool):
    tool_category = "Research"
    BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"

    def __init__(self) -> None:
        super().__init__(
            tool_name="Pubmed_Search_Tool",
            tool_description="A tool that searches PubMed Central to retrieve relevant article abstracts based on a given list of text queries. Use this ONLY if you cannot use the other more specific ontology tools.",
            tool_version="1.0.0",
            input_types={"queries": "list[str] - list of queries terms for searching PubMed."},
            output_type="list - List of items matching the search query. Each item consists of the title, abstract, keywords, and URL of the article. If no results found, a string message is returned.",
            demo_commands=[
                {"command": 'execution = tool.execute(queries=["scoliosis", "injury"])',
                 "description": "Search for PubMed articles mentioning 'scoliosis' OR 'injury'."},
                {"command": 'execution = tool.execute(queries=["COVID", "vaccine", "occupational health"])',
                 "description": "Search for PubMed articles mentioning 'COVID' OR 'vaccine' OR 'occupational health'."},
            ],
            user_metadata={"limitations": "Try to use shorter and more general search queries."},
        )

    def _params(self, **extra: Any) -> dict:
        params = {"tool": "tooler-call", **extra}
        if os.getenv("NCBI_API_KEY"):  # optional free key, raises the rate limit
            params["api_key"] = os.getenv("NCBI_API_KEY")
        return params

    def execute(self, queries: List[str], max_results: int = 10) -> Any:
        if isinstance(queries, str):
            queries = [queries]
        max_results = max(1, min(int(max_results), 50))
        term = "(" + " OR ".join(f"{q}[Title/Abstract]" for q in queries) + ") AND hasabstract[All Fields] AND fha[Filter]"
        try:
            response = _get(f"{self.BASE}/esearch.fcgi", params=self._params(db="pubmed", term=term,
                                                                            retmax=max_results, retmode="json"))
            if _http_error("PubMed", response):
                return _http_error("PubMed", response)
            ids = response.json()
            pmids = ids.get("esearchresult", {}).get("idlist", [])
            if not pmids:
                return "No results found for search query. Try another query or tool."
            xml = _get(f"{self.BASE}/efetch.fcgi", params=self._params(db="pubmed", id=",".join(pmids),
                                                                      retmode="xml"), timeout=60)
            if _http_error("PubMed", xml):
                return _http_error("PubMed", xml)
            root = ET.fromstring(xml.content)
        except Exception as exc:
            return f"Error searching PubMed: {exc}"
        items = []
        for article in root.findall(".//PubmedArticle"):
            pmid = article.findtext(".//PMID", "")
            title = "".join(article.find(".//ArticleTitle").itertext()) if article.find(".//ArticleTitle") is not None else ""
            abstract = " ".join("".join(node.itertext()) for node in article.findall(".//AbstractText"))
            keywords = ["".join(k.itertext()) for k in article.findall(".//Keyword")]
            items.append({"title": title.strip(), "abstract": abstract.strip(), "keywords": keywords,
                          "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"})
        return items or "No results found for search query. Try another query or tool."


# --------------------------------------------------------------------------- #
class Nature_News_Fetcher_Tool(BaseTool):
    tool_category = "Research"
    BASE = "https://www.nature.com/nature/articles"

    def __init__(self) -> None:
        super().__init__(
            tool_name="Nature_News_Fetcher_Tool",
            tool_description="A tool that fetches the latest news articles from Nature.",
            tool_version="1.0.0",
            input_types={
                "num_articles": "int - The number of articles to fetch (default: 100).",
                "max_pages": "int - The maximum number of pages to fetch (default: 5).",
            },
            output_type="list - A list of dictionaries containing information about the latest Nature news articles.",
            demo_commands=[
                {"command": "execution = tool.execute()", "description": "Fetch the latest 100 news articles from Nature."},
                {"command": "execution = tool.execute(num_articles=50, max_pages=3)",
                 "description": "Fetch the latest 50 news articles from Nature, searching up to 3 pages."},
            ],
        )

    @staticmethod
    def parse_articles(html: str) -> List[Dict[str, Any]]:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        section = soup.find("section", id="new-article-list") or soup
        articles = []
        for card in section.find_all("article", class_="c-card"):
            title_elem = card.find("h3", class_="c-card__title")
            link = title_elem.find("a") if title_elem else None
            desc = card.find("div", {"data-test": "article-description"})
            authors = card.find("ul", {"data-test": "author-list"})
            date = card.find("time")
            articles.append({
                "title": title_elem.get_text(strip=True) if title_elem else "No title found",
                "url": "https://www.nature.com" + link["href"] if link and link.get("href", "").startswith("/") else (link.get("href") if link else "No URL found"),
                "description": desc.get_text(strip=True) if desc else "No description available",
                "authors": [li.get_text(strip=True) for li in authors.find_all("li")] if authors else ["No authors found"],
                "date": date.get("datetime", "No date found") if date else "No date found",
            })
        return articles

    def execute(self, num_articles: int = 100, max_pages: int = 5) -> List[Dict[str, Any]]:
        articles: List[Dict[str, Any]] = []
        try:
            for page in range(1, int(max_pages) + 1):
                if len(articles) >= num_articles:
                    break
                response = _get(self.BASE, params={"searchType": "journalSearch", "sort": "PubDate", "type": "news",
                                                   "page": str(page)}, headers={"User-Agent": BROWSER_UA})
                response.raise_for_status()
                page_articles = self.parse_articles(response.text)
                if not page_articles:
                    break
                articles.extend(page_articles)
                time.sleep(1)  # be polite to the server
            return articles[: int(num_articles)]
        except Exception as exc:
            return [{"error": str(exc)}]


# --------------------------------------------------------------------------- #
def is_public_http_url(url: str) -> bool:
    """Only http(s) URLs whose host resolves to public addresses (blocks SSRF to internal hosts)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror:
        # Behind an HTTP proxy the name may only resolve at the proxy; allow names, never raw private IPs.
        try:
            return ipaddress.ip_address(parts.hostname).is_global
        except ValueError:
            return parts.hostname not in ("localhost",) and not parts.hostname.endswith((".local", ".internal"))
    return all(ipaddress.ip_address(info[4][0]).is_global for info in infos)


class URL_Text_Extractor_Tool(BaseTool):
    tool_category = "Web"
    def __init__(self) -> None:
        super().__init__(
            tool_name="URL_Text_Extractor_Tool",
            tool_description="A tool that extracts all text from a given URL.",
            tool_version="1.0.0",
            input_types={"url": "str - The URL from which to extract text."},
            output_type="dict - A dictionary containing the extracted text and any error messages.",
            demo_commands=[
                {"command": 'execution = tool.execute(url="https://example.com")',
                 "description": "Extract all text from the example.com website."},
                {"command": 'execution = tool.execute(url="https://en.wikipedia.org/wiki/Python_(programming_language)")',
                 "description": "Extract all text from the Wikipedia page about Python programming language."},
            ],
        )

    def extract_text_from_url(self, url: str, max_chars: int = 10000) -> str:
        from bs4 import BeautifulSoup

        from urllib.parse import urljoin

        url = url.replace("arxiv.org/pdf", "arxiv.org/abs")
        try:
            for _ in range(6):  # follow redirects by hand so every hop is checked
                if not is_public_http_url(url):
                    return "Error fetching URL: only public http(s) URLs are allowed."
                response = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=30, allow_redirects=False)
                if response.is_redirect and response.headers.get("Location"):
                    url = urljoin(url, response.headers["Location"])
                    continue
                break
            else:
                return "Error fetching URL: too many redirects."
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "")
            if "pdf" in content_type:
                return "Error extracting text: the URL points to a PDF; try the paper's abstract page instead."
            soup = BeautifulSoup(response.content, "html.parser")
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()
            return soup.get_text(separator="\n", strip=True)[:max_chars]
        except requests.RequestException as exc:
            return f"Error fetching URL: {exc}"
        except Exception as exc:
            return f"Error extracting text: {exc}"

    def execute(self, url: str) -> Dict[str, str]:
        return {"url": url, "extracted_text": self.extract_text_from_url(url)}
