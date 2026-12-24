"""Tool router: shortlist the tools that fit a query when many are enabled.

The paper's planner reads every enabled tool card in each of its prompts. That works for a dozen tools; with
more than a hundred the prompts grow to tens of thousands of tokens per step, which makes runs slow and costly
and makes the planner's choice harder. The router runs once per query, before the Query Analyzer: it shows the
model one line per tool (name, category, first sentence of the description) and asks for the few tools the query
needs. The planner then works with the shortlisted cards only. If the model call fails, a keyword ranking picks
the shortlist instead, so a run never fails because of the router.

The router only runs when more than ``threshold`` tools are enabled, so small, hand-picked toolsets (benchmarks,
the paper's experiments) behave exactly as before.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from pydantic import BaseModel, Field

from .engine import create_llm_engine

ROUTER_THRESHOLD = 16   # route when more tools than this are enabled
SHORTLIST_SIZE = 12     # at most this many tools reach the planner
ALWAYS_KEEP = ("Generalist_Solution_Generator_Tool",)
STOPWORDS = set("""a an the and or of to in on for with by from at as is are was were be been it its this that these
those what which who whom how why when where can could should would will do does did i me my we our you your they
them their please tell give find show get make use using about into than then there here any all some more most also
just like need want""".split())


class RouterChoice(BaseModel):
    tools: List[str] = Field(description="Exact names of the tools the query needs, most important first.")
    reason: str = Field(description="One or two sentences on why these tools fit the query.")


def first_sentence(text: str, limit: int = 220) -> str:
    text = " ".join((text or "").split())
    match = re.match(r"(.+?[.!?])(\s|$)", text)
    sentence = match.group(1) if match else text
    return sentence if len(sentence) <= limit else sentence[: limit - 1].rstrip() + "…"


def catalog_lines(metadata: Dict[str, dict], categories: Dict[str, str]) -> List[str]:
    lines = []
    for name, card in metadata.items():
        category = categories.get(name, "General")
        lines.append(f"- {name} [{category}]: {first_sentence(card.get('tool_description', ''))}")
    return lines


def _words(text: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in STOPWORDS and len(w) > 1]


def keyword_rank(question: str, metadata: Dict[str, dict], categories: Dict[str, str], limit: int) -> List[str]:
    """Fallback shortlist: tools whose names, categories and descriptions share the most words with the query."""
    query = set(_words(question))
    scored: List[Tuple[float, int, str]] = []
    for position, (name, card) in enumerate(metadata.items()):
        name_words = set(_words(name.replace("_", " ")))
        text_words = set(_words(card.get("tool_description", "")))
        category_words = set(_words(categories.get(name, "")))
        score = 3.0 * len(query & name_words) + 1.0 * len(query & text_words) + 0.5 * len(query & category_words)
        if score:
            scored.append((-score, position, name))
    return [name for _, _, name in sorted(scored)[:limit]]


def named_in_query(question: str, names: Iterable[str]) -> List[str]:
    """Tools the user named, e.g. 'GitHub_Tool' or 'Package Intelligence'."""
    text = (question or "").lower()
    found = []
    for name in names:
        plain = (name[:-5] if name.endswith("_Tool") else name).replace("_", " ").lower()
        if name.lower() in text or re.search(rf"(?<![\w-]){re.escape(plain)}(?![\w-])", text):
            found.append(name)
    return found


class ToolRouter:
    """Picks a shortlist of tools for one query (see the module docstring)."""

    def __init__(self, llm_engine_name: Optional[str], threshold: int = ROUTER_THRESHOLD,
                 limit: int = SHORTLIST_SIZE) -> None:
        self.llm_engine_name = llm_engine_name
        self.threshold = threshold
        self.limit = limit

    def needed(self, tools: List[str]) -> bool:
        return len(tools) > self.threshold

    def prompt(self, question: str, has_image: bool, metadata: Dict[str, dict], categories: Dict[str, str]) -> str:
        catalog = "\n".join(catalog_lines(metadata, categories))
        image_note = ("An image is attached to the query; pick a vision tool if the query is about the image.\n"
                      if has_image else "")
        return f"""Task: Choose the tools a team of agents will need to answer the query below.

The team can only use the tools you choose. Choose up to {self.limit} tools from the catalog:
- every tool the query asks for or clearly needs, one for each part of a multi-part query;
- the specialized tool for a task rather than a general one (for example a registry or database tool over web
  search when the query names that registry or database);
- a tool the query names, even indirectly (e.g. "Stack Overflow" -> StackOverflow_Search_Tool);
- one or two backups that could answer a part if the first choice fails.
Do not choose tools for things the query does not ask about. Copy tool names exactly.

{image_note}Query: {question}

Tool catalog (name [category]: what it does):
{catalog}
"""

    def route(self, question: str, image_path: Optional[str], metadata: Dict[str, dict],
              categories: Dict[str, str]) -> Tuple[List[str], str, str]:
        """Returns (shortlist, reason, method) where method is 'model' or 'keywords'."""
        names = list(metadata)
        by_lower = {name.lower(): name for name in names}
        chosen: List[str] = []
        reason, method = "", "model"
        try:
            engine = create_llm_engine(self.llm_engine_name, is_multimodal=False)
            answer: Any = engine(self.prompt(question, bool(image_path), metadata, categories),
                                 response_format=RouterChoice, max_tokens=800)
            if isinstance(answer, RouterChoice):
                for picked in answer.tools:
                    name = by_lower.get(str(picked).strip().lower())
                    if name and name not in chosen:
                        chosen.append(name)
                reason = answer.reason.strip()
        except Exception as exc:  # the router must never break a run
            reason = f"The router's model call failed ({type(exc).__name__}); tools were matched by keywords."
            method = "keywords"
        for name in named_in_query(question, names):
            if name not in chosen:
                chosen.insert(0, name)
        if len(chosen) < 3:
            if method == "model" and not reason:
                reason = "The router's answer named too few tools; keyword matches were added."
                method = "keywords"
            for name in keyword_rank(question, metadata, categories, self.limit):
                if name not in chosen:
                    chosen.append(name)
        chosen = chosen[: self.limit]
        for keep in ALWAYS_KEEP:
            if keep in metadata and keep not in chosen:
                chosen.append(keep)
        return chosen, reason, method
