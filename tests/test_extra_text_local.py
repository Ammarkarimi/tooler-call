import os

import pytest

from tooler.tools.extra import text_local as tl
from tooler.tools.extra._common import CATEGORIES

TOOLS = [tl.Text_Statistics_Tool, tl.Keyword_Extractor_Tool, tl.Markdown_HTML_Converter_Tool]

SAMPLE = ("The quick brown fox jumps over the lazy dog. It was seen by many people who were walking quickly "
          "through the park.\n\nReadability formulas are heuristics. They are really useful for comparing texts, "
          "but the results should be interpreted carefully. Dr. Smith wrote the report, which was reviewed by the "
          "committee.")


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    card = cls().get_metadata()
    assert card["tool_name"] == cls.__name__
    assert cls.tool_category == "Text" and cls.tool_category in CATEGORIES
    assert cls.load_with_all is False and not getattr(cls, "require_llm_engine", False)
    assert card["demo_commands"] and all("tool.execute(" in d["command"] for d in card["demo_commands"])
    assert card["input_types"] and card["output_type"]


# ----------------------------------------------------------------------------- Text_Statistics_Tool
def test_statistics_counts_readability_and_hints():
    out = tl.Text_Statistics_Tool().execute(text=SAMPLE, top_n="3")
    counts = out["counts"]
    assert counts["words"] == 51 and counts["sentences"] == 5 and counts["paragraphs"] == 2  # 'Dr.' is no break
    read = out["readability"]
    for key in ("flesch_reading_ease", "flesch_kincaid_grade", "gunning_fog", "smog", "coleman_liau",
                "automated_readability_index"):
        assert isinstance(read[key]["score"], float) and read[key]["interpretation"]
    assert 0 < out["lexical_diversity"]["type_token_ratio"] <= 1
    assert out["longest_sentences"][0]["words"] == 14
    assert out["style_hints"]["passive_voice"]["examples"][:2] == ["was seen", "be interpreted"]
    assert {a["word"] for a in out["style_hints"]["adverbs"]["most_common"]} >= {"quickly", "carefully"}
    assert len(out["top_words"]) == 3 and all(w["word"] not in tl.STOPWORDS for w in out["top_words"])
    assert out["time"]["reading_wpm"] == 238


def test_statistics_syllables_and_errors():
    assert [tl.count_syllables(w) for w in ("cat", "table", "readability")] == [1, 2, 5]
    assert "Give some text" in tl.Text_Statistics_Tool().execute(text="  ...  ")["error"]


# ----------------------------------------------------------------------------- Keyword_Extractor_Tool
def test_keywords_rake_tfidf_and_ngrams():
    tool = tl.Keyword_Extractor_Tool()
    out = tool.execute(text=SAMPLE, top_n=5)
    assert out["rake"][0]["phrase"] == "quick brown fox jumps" and "ngrams" in out
    multi = tool.execute(documents=[SAMPLE, "Foxes and dogs are animals. The fox is quick.", "Parks are nice."],
                         top_n="3")
    assert multi["documents"] == 3 and len(multi["tfidf"]) == 3
    assert multi["tfidf"][1]["keywords"][0]["in_documents"] == 1
    stemmed = tool.execute(text="Running runners run. The runner runs daily.", stem="yes", top_n=3)
    assert stemmed["term_frequency"][0]["count"] >= 3


def test_keywords_compare_and_errors():
    tool = tl.Keyword_Extractor_Tool()
    out = tool.execute(action="compare", text=SAMPLE, other_text="Readability of texts and formulas.", top_n=5)
    assert {s["term"] for s in out["shared"]} == {"readability", "texts", "formulas"}
    assert 0 < out["cosine_similarity"] < 1 and out["only_in_second"] == []
    assert "error" in tool.execute(text="")


# ----------------------------------------------------------------------------- Markdown_HTML_Converter_Tool
MARKDOWN = """# Title

Intro with **bold**, *em*, `code <x>`, ~~gone~~, a [link](https://example.com "T") and https://bare.example/x.
Break here\\
next. <script>alert(1)</script>

## Setup & Install

- [x] done
- [ ] todo
  - nested *item*

3. three
4. four

> quote **here**

```python
print("<hi>")
```

| Name | Qty |
|:-----|----:|
| a | 1 |
| b \\| c | 2 |

![logo](data:image/png;base64,AAA) [bad](javascript:alert(1)) [ref link][r1] <img src=x onerror=alert(1)>

Setext
------

[r1]: https://ref.example "Ref"
"""


def test_md_to_html_blocks_and_inline():
    out = tl.Markdown_HTML_Converter_Tool().execute(text=MARKDOWN)
    page = out["html"]
    assert '<h1 id="title">Title</h1>' in page and '<h2 id="setup--install">Setup &amp; Install</h2>' in page
    assert "<strong>bold</strong>" in page and "<em>em</em>" in page and "<del>gone</del>" in page
    assert "<code>code &lt;x&gt;</code>" in page and '<a href="https://example.com" title="T">link</a>' in page
    assert '<a href="https://bare.example/x">' in page and "Break here<br />" in page
    assert '<input type="checkbox" disabled="" checked="" /> done' in page and "<li>nested <em>item</em></li>" in page
    assert '<ol start="3">' in page and "<blockquote>\n<p>quote <strong>here</strong></p>\n</blockquote>" in page
    assert '<pre><code class="language-python">print("&lt;hi&gt;")' in page
    assert '<th align="left">Name</th><th align="right">Qty</th>' in page and "<td align=\"left\">b | c</td>" in page
    assert '<a href="https://ref.example" title="Ref">ref link</a>' in page and '<h2 id="setext">Setext</h2>' in page
    assert [h["anchor"] for h in out["headings"]] == ["title", "setup--install", "setext"]


def test_md_to_html_is_safe():
    out = tl.Markdown_HTML_Converter_Tool().execute(text=MARKDOWN)
    page = out["html"]
    assert "<script" not in page and "&lt;script&gt;" in page and "<img src=x" not in page
    assert "javascript:" not in page and 'src="data:image/png;base64,AAA"' in page
    assert any("unsafe link URL" in n for n in out["notes"]) and any("Raw HTML" in n for n in out["notes"])
    nasty = tl.Markdown_HTML_Converter_Tool().execute(
        text='[a](JaVa\tScRiPt:alert(1)) ![b](data:text/html,x) [c](<javascript:x>) [d]("onmouseover="x)')
    assert "javascript" not in nasty["html"].lower() and "data:text" not in nasty["html"]
    assert "onmouseover=\"" not in nasty["html"]


def test_md_to_html_full_document_and_file(tmp_path, monkeypatch):
    tool = tl.Markdown_HTML_Converter_Tool()
    monkeypatch.setattr(tool, "ensure_output_dir", lambda: str(tmp_path))
    doc = tool.execute(text="# Report\n\nBody", full_document="true")["html"]
    assert doc.startswith("<!DOCTYPE html>") and "<title>Report</title>" in doc
    big = tool.execute(text="\n\n".join(f"Paragraph number {i} with some words." for i in range(400)))
    assert os.path.exists(big["file"]) and len(big["html"]) <= tl.INLINE_LIMIT
    with open(big["file"], encoding="utf-8") as handle:
        assert handle.read().count("<p>") == 400


def test_html_to_md():
    markup = ('<html><head><style>p{}</style></head><body><h1>Hello <em>World</em></h1>'
              '<p>Some <strong>bold</strong>, <a href="https://e.com/a b" title="t">a link</a>, '
              '<a href="javascript:evil()">bad</a>, <code>x*y</code> and snake_case *stars*.<br>Next</p>'
              '<script>alert(1)</script><ul><li><input type="checkbox" checked> done</li><li>two<ul><li>nested</li>'
              '</ul></li></ul><ol start="3"><li>three</li></ol><pre><code class="language-js">const a = 1;\n'
              '</code></pre><blockquote><p>quoted</p></blockquote><table><tr><th>A</th><th>B</th></tr><tr><td>1'
              '</td><td>x|y</td></tr></table><img src="pic.png" alt="Pic"><hr><p><a href="https://x.org">'
              'https://x.org</a></p></body></html>')
    out = tl.Markdown_HTML_Converter_Tool().execute(text=markup)  # HTML detected
    md = out["markdown"]
    assert out["action"] == "html_to_md" and md.startswith("# Hello *World*\n")
    assert '[a link](https://e.com/a%20b "t")' in md and ", bad," in md and "`x*y`" in md
    assert "snake_case \\*stars\\*.  \nNext" in md
    assert "- [x] done\n- two\n  - nested" in md and "3. three" in md
    assert "```js\nconst a = 1;\n```" in md and "> quoted" in md
    assert "| A | B |\n|---|---|\n| 1 | x\\|y |" in md and "![Pic](pic.png)" in md and "<https://x.org>" in md
    assert "alert" not in md and "evil" not in md and any("script" in n for n in out["notes"])


def test_md_html_round_trip():
    tool = tl.Markdown_HTML_Converter_Tool()
    source = "## Steps\n\n1. Install **it**\n2. Run `tool --help`\n\nSee [docs](https://example.com/docs)."
    back = tool.execute(text=tool.execute(text=source)["html"], action="to_markdown")["markdown"]
    assert back.strip() == source


CHECK_DOC = """# Guide
See [setup](#setup), [Usage](#Usage), [missing](#nope) and [top](#guide).

## Setup
## Usage
### Details
## Setup
#### Deep

![](img.png)

- one
* two
- three

```
# not a heading
[x](#inside-code)
```
"""


def test_toc():
    out = tl.Markdown_HTML_Converter_Tool().execute(text=CHECK_DOC, action="toc", max_level="2")
    assert out["toc"] == "- [Guide](#guide)\n  - [Setup](#setup)\n  - [Usage](#usage)\n  - [Setup](#setup-1)"
    assert "not-a-heading" not in str(out)
    assert "No headings" in tl.Markdown_HTML_Converter_Tool().execute(text="plain", action="toc")["error"]
    assert tl.gh_anchor("What's New in v2.0?") == "whats-new-in-v20"


def test_check():
    out = tl.Markdown_HTML_Converter_Tool().execute(text=CHECK_DOC, action="lint")
    rules = [(f["rule"], f["line"]) for f in out["findings"]]
    assert rules == [("broken-anchor", 2), ("broken-anchor", 2), ("duplicate-heading", 7),
                     ("heading-level-skip", 8), ("image-alt", 10), ("mixed-list-markers", 13)]
    assert "differs only in case" in out["findings"][0]["message"] and out["ok"] is False
    assert out["counts"]["total"] == 6
    clean = tl.Markdown_HTML_Converter_Tool().execute(text="# A\n\n[x](#a)\n\n- b\n- c\n", action="check")
    assert clean["ok"] is True and clean["findings"] == []
    fence = tl.Markdown_HTML_Converter_Tool().execute(text="# a\n\n```\nopen", action="check")
    assert fence["findings"][0]["rule"] == "unclosed-code-fence"


def test_converter_errors():
    tool = tl.Markdown_HTML_Converter_Tool()
    assert "Give text" in tool.execute(text="")["error"]
    assert "action must be" in tool.execute(text="x", action="nope")["error"]
    long_text = tool.execute(text="a " * 150_000, action="toc")
    assert "error" in long_text  # cut to 200,000 characters, then no headings


def test_converter_deep_nesting_and_slow_patterns():
    tool = tl.Markdown_HTML_Converter_Tool()
    quotes = tool.execute(text="> " * 1000 + "x")
    assert "<blockquote>" in quotes["html"] and any("40 levels" in n for n in quotes["notes"])
    assert "markdown" in tool.execute(text="<ul><li>" * 3000 + "deep", action="html_to_md")
    assert tool.execute(text="[" * 190000, action="check")["ok"] is True  # no quadratic regex scan
