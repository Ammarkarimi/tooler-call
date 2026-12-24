"""Tests for tooler/tools/extra/web_communities.py (Hacker News, DEV Community, GitLab). No network."""

import json
import time

import pytest

from tooler.tools.extra import _common
from tooler.tools.extra import web_communities as wc
from tooler.tools.extra._common import CATEGORIES, ToolError, clear_cache
from tooler.tools.extra.web_communities import Dev_To_Tool, GitLab_Tool, Hacker_News_Tool


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    clear_cache()
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    yield
    clear_cache()


class Recorder:
    """A fake ``http_get``: answers by URL substring and records every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, params=None, **kwargs):
        self.calls.append({"url": url, "params": dict(params or {}), **kwargs})
        for key, value in self.routes:
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value(url, params) if callable(value) else value
        raise AssertionError(f"unexpected URL {url}")


def install(monkeypatch, routes):
    fake = Recorder(routes)
    monkeypatch.setattr(wc, "http_get", fake)
    return fake


# --------------------------------------------------------------------------- #
# Cards
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("cls,category", [(Hacker_News_Tool, "Web"), (Dev_To_Tool, "Web"),
                                          (GitLab_Tool, "Software engineering")])
def test_cards(cls, category):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert cls.tool_category == category and category in CATEGORIES
    assert cls.load_with_all is False
    assert cls.require_llm_engine is False
    assert len(tool.demo_commands) >= 2
    assert all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    metadata = tool.get_metadata()
    assert metadata["input_types"] and metadata["output_type"]
    assert {"limitation", "best_practice"} <= set(metadata["user_metadata"])
    json.dumps(metadata)


def test_html_to_text():
    text = wc.html_to_text('First &amp; one<p>Second <a href="https:&#x2F;&#x2F;x.io">https:&#x2F;&#x2F;x.io</a>'
                           "<p><pre><code>  code()</code></pre>", 1000)
    assert text.startswith("First & one\n\nSecond https://x.io")
    assert "code()" in text
    assert wc.html_to_text(None) == ""
    assert len(wc.html_to_text("<p>" + "word " * 2000, 100)) <= 100


# --------------------------------------------------------------------------- #
# Hacker News
# --------------------------------------------------------------------------- #
STORY_HIT = {"_tags": ["story", "author_Sikul", "story_22238335"], "author": "Sikul",
             "created_at": "2020-02-04T17:30:40Z", "created_at_i": 1580837440, "num_comments": 642,
             "objectID": "22238335", "points": 1582, "story_id": 22238335,
             "title": "Why Discord is switching from Go to Rust",
             "url": "https://blog.discordapp.com/why-discord-is-switching-from-go-to-rust-a190bbca2b1f"}
ASK_HIT = {"_tags": ["story", "ask_hn", "author_pg"], "author": "pg", "objectID": "121003", "points": 50,
           "num_comments": 10, "title": "Ask HN: What do you use?", "url": None,
           "story_text": "I&#x27;m curious<p>what you use.", "created_at": "2008-01-01T00:00:00Z"}
COMMENT_HIT = {"_tags": ["comment", "author_eslaught", "story_9998140"], "author": "eslaught",
               "comment_text": "The issue is <i>not</i> type info.<p>Second para &quot;quoted&quot;.",
               "created_at": "2015-08-03T21:27:19Z", "objectID": "9999959", "parent_id": 9999475,
               "story_id": 9998140, "story_title": "LLVM for Grad Students",
               "story_url": "http://adriansampson.net/blog/llvm.html"}


def test_hn_search_stories_with_filters(monkeypatch):
    fake = install(monkeypatch, [("/search", {"hits": [STORY_HIT, ASK_HIT], "nbHits": 2})])
    before = int(time.time())
    result = Hacker_News_Tool().execute(query="  go   rust ", since_days="30", min_points="100", limit="5")
    call = fake.calls[0]
    assert call["url"] == "https://hn.algolia.com/api/v1/search"
    params = call["params"]
    assert params["query"] == "go rust"
    assert params["tags"] == "story"
    assert params["hitsPerPage"] == 5
    created, points = params["numericFilters"].split(",")
    assert created.startswith("created_at_i>")
    assert abs(int(created.split(">")[1]) - (before - 30 * 86400)) < 5
    assert points == "points>=100"
    assert result["total_hits"] == 2
    story, ask = result["results"]
    assert story == {"type": "story", "id": "22238335", "title": "Why Discord is switching from Go to Rust",
                     "url": STORY_HIT["url"], "points": 1582, "num_comments": 642, "author": "Sikul",
                     "created_at": "2020-02-04T17:30:40Z",
                     "hn_url": "https://news.ycombinator.com/item?id=22238335"}
    assert ask["type"] == "ask_hn"
    assert ask["url"] == "https://news.ycombinator.com/item?id=121003"  # self posts link to HN
    assert ask["text"] == "I'm curious\n\nwhat you use."
    assert "hn.algolia.com" in result["source"]


def test_hn_search_by_date_comments_and_author(monkeypatch):
    fake = install(monkeypatch, [("/search_by_date", {"hits": [COMMENT_HIT], "nbHits": 1})])
    result = Hacker_News_Tool().execute(query="llvm gc", tags="comments", author="@eslaught", sort="newest")
    call = fake.calls[0]
    assert call["url"].endswith("/search_by_date")
    assert call["params"]["tags"] == "comment,author_eslaught"
    assert "numericFilters" not in call["params"]
    assert result["sort"] == "date"
    hit = result["results"][0]
    assert hit["type"] == "comment"
    assert hit["text"] == 'The issue is not type info.\n\nSecond para "quoted".'
    assert hit["story_title"] == "LLVM for Grad Students"
    assert hit["hn_url"].endswith("id=9999959")


def test_hn_tags_list_and_front_page(monkeypatch):
    fake = install(monkeypatch, [("/search", {"hits": [STORY_HIT], "nbHits": 30})])
    result = Hacker_News_Tool().execute(action="frontpage", limit=50)
    params = fake.calls[0]["params"]
    assert params["tags"] == "front_page"
    assert params["hitsPerPage"] == 20  # capped
    assert "query" not in params
    assert result["action"] == "front_page" and result["results"][0]["points"] == 1582

    Hacker_News_Tool().execute(query="postgres", tags=["show_hn", "show_hn"])
    assert fake.calls[1]["params"]["tags"] == "show_hn"


def test_hn_search_validation(monkeypatch):
    install(monkeypatch, [])
    tool = Hacker_News_Tool()
    assert "Unknown tag" in tool.execute(query="x", tags="story;drop")["error"]
    assert "author" in tool.execute(query="x", author="bad name!")["error"]
    assert "action" in tool.execute(action="delete")["error"]
    assert "query" in tool.execute()["error"]


def test_hn_search_error_and_empty(monkeypatch):
    install(monkeypatch, [("/search", ToolError("hn.algolia.com did not answer in time."))])
    assert Hacker_News_Tool().execute(query="x") == {"error": "hn.algolia.com did not answer in time."}
    install(monkeypatch, [("/search", {"hits": [], "nbHits": 0})])
    result = Hacker_News_Tool().execute(query="zzqqxx")
    assert result["results"] == [] and "note" in result


def _comment(cid, author, text, children=()):
    return {"id": cid, "author": author, "text": text, "type": "comment", "created_at": "2020-02-04T19:00:00Z",
            "children": list(children)}


ITEM = {"id": 100, "type": "story", "title": "A story", "url": "https://example.com/a", "author": "op",
        "points": 321, "created_at": "2020-02-04T17:30:40.000Z", "text": None, "children": [
            _comment(1, "early", "<p>Early comment", [_comment(11, "r1", "reply one"), _comment(12, "r2", "reply two"),
                                                     _comment(13, "r3", "reply three")]),
            {"id": 2, "author": None, "text": None, "children": []},  # deleted
            _comment(3, "best", "Best comment with <a href=\"https://x.io\">link</a>",
                     [_comment(31, "deep", "nested", [_comment(311, "deeper", "too deep")])]),
        ]}


def test_hn_item_ranked_comments(monkeypatch):
    fake = install(monkeypatch, [("hn.algolia.com/api/v1/items/100", ITEM),
                                 ("firebaseio.com/v0/item/100.json", {"id": 100, "kids": [3, 1, 2]})])
    result = Hacker_News_Tool().execute(action="item", item_id="https://news.ycombinator.com/item?id=100",
                                        comments_limit="10")
    assert [c["url"] for c in fake.calls] == ["https://hn.algolia.com/api/v1/items/100",
                                              "https://hacker-news.firebaseio.com/v0/item/100.json"]
    assert result["item"] == {"id": 100, "type": "story", "title": "A story", "url": "https://example.com/a",
                              "author": "op", "points": 321, "created_at": "2020-02-04T17:30:40.000Z",
                              "hn_url": "https://news.ycombinator.com/item?id=100"}
    assert result["comment_order"] == "HN ranking"
    # Ranked first, depth 1 by default, at most two replies per comment, deleted ones skipped.
    assert [(c["author"], c["depth"]) for c in result["comments"]] == [
        ("best", 0), ("deep", 1), ("early", 0), ("r1", 1), ("r2", 1)]
    assert result["comments"][0]["text"] == "Best comment with link"
    assert result["comments"][2]["text"] == "Early comment"
    assert result["total_comments"] == 7
    assert result["top_level_comments"] == 3
    json.dumps(result)


def test_hn_item_falls_back_to_chronological_and_caps(monkeypatch):
    install(monkeypatch, [("hn.algolia.com/api/v1/items/100", ITEM),
                          ("firebaseio.com", ToolError("hacker-news.firebaseio.com did not answer in time."))])
    result = Hacker_News_Tool().execute(action="item", item_id=100, comments_limit=2, depth=0)
    assert result["comment_order"] == "chronological"
    assert [c["author"] for c in result["comments"]] == ["early", "best"]

    result = Hacker_News_Tool().execute(action="item", item_id="100", comments_limit=99, depth="5")
    assert [c["author"] for c in result["comments"]][-2:] == ["deep", "deeper"]  # depth capped at 3


def test_hn_item_errors(monkeypatch):
    install(monkeypatch, [("items/5", ToolError("Not found (hn.algolia.com answered 404)."))])
    tool = Hacker_News_Tool()
    assert "item_id" in tool.execute(action="item", item_id="not-an-id")["error"]
    assert "404" in tool.execute(action="item", item_id="5")["error"]
    # A bare item id on the search action reads the item.
    install(monkeypatch, [("items/7", {"id": 7, "type": "comment", "author": "a", "text": "hi", "parent_id": 6,
                                       "story_id": 1, "children": []}), ("firebaseio", {})])
    result = tool.execute(item_id="7")
    assert result["action"] == "item" and result["item"]["parent_id"] == 6


def test_hn_item_poll_options(monkeypatch):
    poll = {"id": 9, "type": "poll", "title": "Poll", "author": "p", "points": 3, "children": [],
            "options": [{"text": "Yes", "points": 2}, {"text": "No", "points": 1}]}
    install(monkeypatch, [("items/9", poll)])
    result = Hacker_News_Tool().execute(action="item", item_id=9)
    assert result["item"]["options"] == [{"text": "Yes", "points": 2}, {"text": "No", "points": 1}]
    assert result["comments"] == []


# --------------------------------------------------------------------------- #
# DEV Community
# --------------------------------------------------------------------------- #
DEV_LIST_ITEM = {"type_of": "article", "id": 5322017, "title": "Your AI Gift Agent Trusts the Product Page",
                 "description": "A hidden div,\n a 24-line test.", "url": "https://dev.to/johnny/your-ai-5f0o",
                 "comments_count": 43, "public_reactions_count": 37, "positive_reactions_count": 37,
                 "published_at": "2026-12-22T17:30:00Z", "reading_time_minutes": 4,
                 "tag_list": ["ai", "security"], "tags": "ai, security",
                 "user": {"name": "John", "username": "johnny"}, "organization": {"name": "Acme"}}


def test_dev_list_articles(monkeypatch):
    fake = install(monkeypatch, [("dev.to/api/articles", [DEV_LIST_ITEM])])
    result = Dev_To_Tool().execute(tag="#Rust", top="7", per_page="50", page="2")
    call = fake.calls[0]
    assert call["url"] == "https://dev.to/api/articles"
    assert call["params"] == {"per_page": 20, "page": 2, "tag": "rust", "top": 7}
    assert result["count"] == 1
    assert result["articles"][0] == {
        "id": 5322017, "title": "Your AI Gift Agent Trusts the Product Page", "url": "https://dev.to/johnny/your-ai-5f0o",
        "author": "John", "username": "johnny", "organization": "Acme", "tags": ["ai", "security"], "reactions": 37,
        "comments": 43, "reading_time_minutes": 4, "published_at": "2026-12-22T17:30:00Z",
        "description": "A hidden div, a 24-line test."}
    assert result["source"] == "https://dev.to/api/articles"


def test_dev_list_multiple_tags_username_state(monkeypatch):
    fake = install(monkeypatch, [("dev.to/api/articles", [])])
    result = Dev_To_Tool().execute(tag="python, webdev", username="@ben", state="Rising")
    assert fake.calls[0]["params"] == {"per_page": 10, "page": 1, "tags": "python,webdev", "username": "ben",
                                       "state": "rising"}
    assert result["articles"] == [] and "note" in result


def test_dev_validation(monkeypatch):
    install(monkeypatch, [])
    tool = Dev_To_Tool()
    assert "Tag" in tool.execute(tag="c++")["error"]
    assert "username" in tool.execute(username="a b")["error"]
    assert "state" in tool.execute(state="hot")["error"]
    assert "action" in tool.execute(action="publish")["error"]
    assert "article" in tool.execute(action="article")["error"]
    assert "dev.to" in tool.execute(action="article", article="https://medium.com/a/b")["error"]
    assert "article must be" in tool.execute(action="article", article="just-a-slug")["error"]


@pytest.mark.parametrize("ref,url", [
    ("5322017", "https://dev.to/api/articles/5322017"),
    (5322017, "https://dev.to/api/articles/5322017"),
    ("johnny/your-ai-5f0o", "https://dev.to/api/articles/johnny/your-ai-5f0o"),
    ("https://dev.to/johnny/your-ai-5f0o?x=1#c", "https://dev.to/api/articles/johnny/your-ai-5f0o"),
    ("dev.to/johnny/your-ai-5f0o/", "https://dev.to/api/articles/johnny/your-ai-5f0o"),
])
def test_dev_article_refs(monkeypatch, ref, url):
    single = dict(DEV_LIST_ITEM, tag_list="ai, security", tags=["ai", "security"],
                  body_markdown="---\ndescription: x\n---\n\n# Title\n\n" + "body " * 50,
                  canonical_url="https://blog.example.com/post")
    fake = install(monkeypatch, [("dev.to/api/articles", single)])
    result = Dev_To_Tool().execute(action="read", article=ref, body_chars="100")
    assert fake.calls[0]["url"] == url
    article = result["article"]
    assert article["tags"] == ["ai", "security"]
    assert article["body_markdown"].startswith("# Title")
    assert len(article["body_markdown"]) <= 200  # body_chars has a floor of 200
    assert article["truncated"] is True
    assert article["canonical_url"] == "https://blog.example.com/post"
    assert result["source"] == url


def test_dev_article_inferred_and_errors(monkeypatch):
    install(monkeypatch, [("articles/1", dict(DEV_LIST_ITEM, id=1, body_markdown="short",
                                              canonical_url=DEV_LIST_ITEM["url"]))])
    result = Dev_To_Tool().execute(article="1")
    assert result["action"] == "article"
    assert result["article"]["body_markdown"] == "short" and result["article"]["truncated"] is False
    assert "canonical_url" not in result["article"]
    install(monkeypatch, [("articles/2", ToolError("Not found (dev.to answered 404)."))])
    assert "404" in Dev_To_Tool().execute(action="article", article=2)["error"]
    install(monkeypatch, [("dev.to/api/articles", {"error": "x"})])
    assert "unexpected" in Dev_To_Tool().execute(tag="python")["error"]


# --------------------------------------------------------------------------- #
# GitLab
# --------------------------------------------------------------------------- #
PROJECT = {"id": 250833, "description": "GitLab Runner runs your CI/CD jobs", "name": "gitlab-runner",
           "path_with_namespace": "gitlab-org/gitlab-runner", "created_at": "2015-04-27T21:10:25.322Z",
           "default_branch": "main", "topics": ["golang"], "web_url": "https://gitlab.com/gitlab-org/gitlab-runner",
           "forks_count": 2785, "star_count": 2606, "last_activity_at": "2026-12-24T05:17:15.418Z",
           "visibility": "public", "namespace": {"full_path": "gitlab-org"},
           "license": {"key": "mit", "name": "MIT License"}}
BASE = "https://gitlab.com/api/v4/projects/gitlab-org%2Fgitlab-runner"


@pytest.mark.parametrize("value,expected", [
    ("gitlab-org/gitlab-runner", {"project": "gitlab-org/gitlab-runner", "ref": "", "path": "", "kind": ""}),
    ("250833", {"project": "250833", "ref": "", "path": "", "kind": ""}),
    ("https://gitlab.com/gitlab-org/gitlab-runner.git",
     {"project": "gitlab-org/gitlab-runner", "ref": "", "path": "", "kind": ""}),
    ("gitlab.com/a/b/c/-/blob/v1.2/src/main.go?ref_type=tags",
     {"project": "a/b/c", "ref": "v1.2", "path": "src/main.go", "kind": "blob"}),
    ("https://gitlab.com/a/b/-/tree/dev/docs", {"project": "a/b", "ref": "dev", "path": "docs", "kind": "tree"}),
    ("https://gitlab.com/a/b/-/merge_requests/12", {"project": "a/b", "ref": "", "path": "", "kind": "merge_requests"}),
])
def test_parse_gitlab_project(value, expected):
    assert wc.parse_gitlab_project(value) == expected


@pytest.mark.parametrize("value,message", [
    ("", "group/name"), ("https://github.com/a/b", "GitHub_Tool"), ("https://gitlab.example.com/a/b", "gitlab.com"),
    ("justname", "not a GitLab project path"), ("a/../b", "not a GitLab project path"),
])
def test_parse_gitlab_project_errors(value, message):
    with pytest.raises(ToolError, match=message):
        wc.parse_gitlab_project(value)


def test_gitlab_project_overview(monkeypatch):
    fake = install(monkeypatch, [("/languages", {"Go": 98.2, "Shell": 1.8}),
                                 ("/issues_statistics", {"statistics": {"counts": {"all": 10, "opened": 4}}}),
                                 ("/projects/", PROJECT)])
    result = GitLab_Tool().execute(action="project", project="https://gitlab.com/gitlab-org/gitlab-runner")
    assert fake.calls[0]["url"] == BASE and fake.calls[0]["params"] == {"license": "true"}
    assert fake.calls[0]["headers"] == {}
    project = result["project"]
    assert project["path"] == "gitlab-org/gitlab-runner"
    assert project["stars"] == 2606 and project["forks"] == 2785 and project["open_issues"] == 4
    assert project["languages"] == {"Go": 98.2, "Shell": 1.8}
    assert project["license"] == "MIT License"
    assert project["default_branch"] == "main"
    assert result["source"] == BASE
    assert "notes" not in result


def test_gitlab_project_partial_failure_and_token(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-secret")
    fake = install(monkeypatch, [("/languages", ToolError("gitlab.com refused the request (403).")),
                                 ("/issues_statistics", ToolError("gitlab.com had a server error (500).")),
                                 ("/projects/", PROJECT)])
    result = GitLab_Tool().execute(project="gitlab-org/gitlab-runner")  # action defaults to project
    assert result["action"] == "project"
    assert "languages" not in result["project"] and "open_issues" not in result["project"]
    assert len(result["notes"]) == 2
    assert all(call["headers"] == {"PRIVATE-TOKEN": "glpat-secret"} for call in fake.calls)


def test_gitlab_search(monkeypatch):
    fake = install(monkeypatch, [("/projects", [{"id": 1, "path_with_namespace": "inkscape/inkscape",
                                                 "description": "Inkscape  vector\nimage editor", "star_count": 4038,
                                                 "forks_count": 2053, "web_url": "https://gitlab.com/inkscape/inkscape",
                                                 "topics": []}])])
    result = GitLab_Tool().execute(query="inkscape", limit="3")  # no project: search inferred
    assert fake.calls[0]["url"] == "https://gitlab.com/api/v4/projects"
    assert fake.calls[0]["params"] == {"search": "inkscape", "order_by": "star_count", "sort": "desc",
                                       "per_page": 3, "simple": "true"}
    assert result["projects"] == [{"path": "inkscape/inkscape", "id": 1, "description": "Inkscape vector image editor",
                                   "stars": 4038, "forks": 2053, "web_url": "https://gitlab.com/inkscape/inkscape"}]
    assert "query" in GitLab_Tool().execute(action="search", query="x")["error"]


def test_gitlab_rate_limit_hint(monkeypatch):
    install(monkeypatch, [("/projects", ToolError("gitlab.com is rate limiting requests (429). Try again in a "
                                                  "minute."))])
    error = GitLab_Tool().execute(action="search", query="runner")["error"]
    assert "429" in error and "GITLAB_TOKEN" in error


def test_gitlab_tree_from_url(monkeypatch):
    entries = [{"name": "z.md", "type": "blob", "path": "docs/z.md"}, {"name": "api", "type": "tree", "path": "docs/api"},
               {"name": "vendor", "type": "commit", "path": "docs/vendor"}]
    fake = install(monkeypatch, [("/repository/tree", entries)])
    result = GitLab_Tool().execute(project="https://gitlab.com/gitlab-org/gitlab-runner/-/tree/main/docs")
    assert fake.calls[0]["url"] == BASE + "/repository/tree"
    assert fake.calls[0]["params"] == {"per_page": 100, "path": "docs", "ref": "main"}
    assert result["action"] == "tree"
    assert [(e["name"], e["type"]) for e in result["entries"]] == [("api", "dir"), ("vendor", "submodule"),
                                                                    ("z.md", "file")]


def test_gitlab_file(monkeypatch):
    fake = install(monkeypatch, [("/repository/files/", "line one\nline two\n" + "x" * 500)])
    result = GitLab_Tool().execute(action="file", project="gitlab-org/gitlab-runner", path="/docs/index.md",
                                   ref="v1.0", file_chars="300")
    call = fake.calls[0]
    assert call["url"] == BASE + "/repository/files/docs%2Findex.md/raw"
    assert call["params"] == {"ref": "v1.0"} and call["as_json"] is False
    assert result["content"].startswith("line one\nline two")
    assert len(result["content"]) <= 300 and result["truncated"] is True
    assert result["lines"] == 3
    assert result["web_url"] == "https://gitlab.com/gitlab-org/gitlab-runner/-/blob/v1.0/docs/index.md"


def test_gitlab_file_binary_and_errors(monkeypatch):
    install(monkeypatch, [("/repository/files/", "PNG\x00\x01binary")])
    result = GitLab_Tool().execute(project="https://gitlab.com/a/b/-/blob/main/logo.png")
    assert result["binary"] is True and "content" not in result
    tool = GitLab_Tool()
    assert "path" in tool.execute(action="file", project="a/b")["error"]
    assert "relative path" in tool.execute(action="file", project="a/b", path="../etc/passwd")["error"]
    assert "ref" in tool.execute(action="tree", project="a/b", ref="main; rm")["error"]
    assert "Unknown action" in tool.execute(action="delete", project="a/b")["error"]
    install(monkeypatch, [("/repository/files/", ToolError("Not found (gitlab.com answered 404)."))])
    error = tool.execute(action="file", project="a/b", path="missing.txt")["error"]
    assert "404" in error and "private projects" in error


def test_gitlab_issues(monkeypatch):
    issue = {"iid": 7, "title": "Crash on startup", "state": "opened", "author": {"username": "julien"},
             "labels": ["bug"], "created_at": "2024-12-22T07:52:26Z", "updated_at": "2026-12-24T03:15:16Z",
             "user_notes_count": 4, "upvotes": 2, "web_url": "https://gitlab.com/a/b/-/issues/7",
             "description": "## Summary\n" + "details " * 100, "closed_at": None}
    fake = install(monkeypatch, [("/issues", [issue])])
    result = GitLab_Tool().execute(action="issue", project="a/b", state="open", labels="bug, p1",
                                   search="  crash   startup ", limit=50)
    assert fake.calls[0]["url"] == "https://gitlab.com/api/v4/projects/a%2Fb/issues"
    assert fake.calls[0]["params"] == {"per_page": 20, "order_by": "updated_at", "sort": "desc", "state": "opened",
                                       "labels": "bug,p1", "search": "crash startup"}
    item = result["items"][0]
    assert item["iid"] == 7 and item["author"] == "julien" and item["comments"] == 4
    assert len(item["description"]) <= 200 and "closed_at" not in item
    assert result["labels"] == ["bug", "p1"]
    assert "state" in GitLab_Tool().execute(action="issues", project="a/b", state="merged")["error"]


def test_gitlab_merge_requests(monkeypatch):
    mr = {"iid": 3, "title": "Update images", "state": "merged", "author": {"username": "ash"},
          "source_branch": "feature", "target_branch": "main", "draft": False, "merged_at": "2026-12-20T00:00:00Z",
          "web_url": "https://gitlab.com/a/b/-/merge_requests/3", "user_notes_count": 1}
    fake = install(monkeypatch, [("/merge_requests", [mr])])
    result = GitLab_Tool().execute(project="https://gitlab.com/a/b/-/merge_requests", state="merged")
    assert result["action"] == "merge_requests"
    assert fake.calls[0]["params"]["state"] == "merged"
    assert result["items"][0] == {"iid": 3, "title": "Update images", "state": "merged", "author": "ash",
                                  "comments": 1, "web_url": "https://gitlab.com/a/b/-/merge_requests/3",
                                  "source_branch": "feature", "target_branch": "main",
                                  "merged_at": "2026-12-20T00:00:00Z"}
    GitLab_Tool().execute(action="mrs", project="a/b", state="all")
    assert "state" not in fake.calls[1]["params"]


def test_gitlab_releases(monkeypatch):
    release = {"tag_name": "v19.5.6", "name": "v19.5.6", "released_at": "2026-12-16T11:20:35Z",
               "author": {"username": "bot"}, "description": "See the changelog " * 200, "upcoming_release": False,
               "_links": {"self": "https://gitlab.com/a/b/-/releases/v19.5.6"}}
    install(monkeypatch, [("/releases", [release])])
    result = GitLab_Tool().execute(action="releases", project="a/b", limit=1)
    item = result["items"][0]
    assert item["tag_name"] == "v19.5.6" and "name" not in item
    assert len(item["notes"]) <= 800
    assert item["web_url"].endswith("/releases/v19.5.6")
    install(monkeypatch, [("/releases", [])])
    assert "note" in GitLab_Tool().execute(action="releases", project="a/b")


def test_gitlab_commits_since(monkeypatch):
    commit = {"short_id": "a556bf7c", "title": "Fix bash", "author_name": "Dan",
              "authored_date": "2026-12-24T04:46:03.000+00:00", "web_url": "https://gitlab.com/a/b/-/commit/a556"}
    fake = install(monkeypatch, [("/repository/commits", [commit])])
    result = GitLab_Tool().execute(action="history", project="a/b", since="14", ref="main", path="src")
    params = fake.calls[0]["params"]
    assert params["ref_name"] == "main" and params["path"] == "src" and params["per_page"] == 10
    assert params["since"].endswith("Z") and result["since"] == params["since"]
    assert result["items"] == [{"sha": "a556bf7c", "title": "Fix bash", "author": "Dan",
                                "date": "2026-12-24T04:46:03.000+00:00",
                                "web_url": "https://gitlab.com/a/b/-/commit/a556"}]
    GitLab_Tool().execute(action="commits", project="a/b", since="2024-05-01")
    assert fake.calls[1]["params"]["since"] == "2024-05-01T00:00:00Z"
    assert "since" in GitLab_Tool().execute(action="commits", project="a/b", since="last spring")["error"]


def test_module_uses_shared_helpers():
    # Network goes through _common, so the shared User-Agent, timeouts and cache apply.
    assert wc.ToolError is _common.ToolError
    assert wc.http_get is _common.http_get
