"""Benchmarks bundled from the official OctoTools release (CC BY 4.0).

Splits follow the paper (§3.1): the first 100 examples form the validation set
used for toolset optimization, the rest form the held-out test set.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .scoring import score_gameof24, score_multiple_choice

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data", "tasks")
VALIDATION_SIZE = 100


@dataclass
class TaskSpec:
    name: str
    file: str
    scorer: Callable[..., bool]
    # The toolset the official repo enables for this task (their optimized set).
    official_tools: List[str] = field(default_factory=list)
    task_description: str = ""


TASKS: Dict[str, TaskSpec] = {
    "gameof24": TaskSpec("gameof24", "gameof24.json", score_gameof24,
                         ["Python_Code_Generator_Tool", "Generalist_Solution_Generator_Tool"]),
    "medqa": TaskSpec("medqa", "medqa.json", score_multiple_choice,
                      ["Generalist_Solution_Generator_Tool", "Pubmed_Search_Tool"]),
    "mmlu-pro": TaskSpec("mmlu-pro", "mmlu-pro.json", score_multiple_choice,
                         ["Wikipedia_Knowledge_Searcher_Tool", "Generalist_Solution_Generator_Tool"]),
}


def get_task(name: str) -> TaskSpec:
    if name not in TASKS:
        raise KeyError(f"Unknown task '{name}'. Available: {sorted(TASKS)}")
    return TASKS[name]


def load_examples(task: str, split: str = "test", n: Optional[int] = None, data_dir: str = DATA_DIR) -> List[Dict[str, Any]]:
    spec = get_task(task)
    with open(os.path.join(data_dir, spec.file), encoding="utf-8") as handle:
        data = json.load(handle)
    for example in data:
        example["pid"] = str(example["pid"])
        query = example.get("query") or example.get("question")
        if spec.task_description:
            query = f"Task description: {spec.task_description}\n{query}"
        example["query"] = query
        image = example.get("image")
        example["image"] = os.path.join(data_dir, image) if image else None
    if split == "validation":
        data = data[:VALIDATION_SIZE]
    elif split == "test":
        data = data[VALIDATION_SIZE:]
    elif split != "all":
        raise ValueError("split must be 'validation', 'test' or 'all'")
    return data[:n] if n else data
