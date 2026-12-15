"""Answer scoring for the bundled benchmarks."""

from __future__ import annotations

import ast
import re
from collections import Counter
from fractions import Fraction
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

# --------------------------------------------------------------------------- #
# Game of 24: verified exactly instead of by an LLM judge.
# --------------------------------------------------------------------------- #
_ALLOWED_BINOPS = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b,
                   ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b}


def _eval_expr(node: ast.AST, numbers: List[Fraction]) -> Fraction:
    if isinstance(node, ast.Expression):
        return _eval_expr(node.body, numbers)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        value = Fraction(str(node.value))
        numbers.append(value)
        return value
    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BINOPS:
        left = _eval_expr(node.left, numbers)
        right = _eval_expr(node.right, numbers)
        if isinstance(node.op, ast.Div) and right == 0:
            raise ZeroDivisionError
        return _ALLOWED_BINOPS[type(node.op)](left, right)
    raise ValueError("unsupported expression")


def _normalize_math(text: str) -> str:
    text = text.replace("×", "*").replace("÷", "/").replace("−", "-").replace("–", "-").replace("·", "*")
    text = text.replace("\\times", "*").replace("\\div", "/").replace("\\left", "").replace("\\right", "")
    text = re.sub(r"(?<=[\d\)])\s*[xX]\s*(?=[\d\(])", "*", text)
    text = text.replace("[", "(").replace("]", ")").replace("{", "(").replace("}", ")")
    return text


def check_24_expression(expression: str, numbers: List[int], target: int = 24) -> bool:
    """True if the expression uses exactly ``numbers`` once each and equals ``target``."""
    try:
        tree = ast.parse(_normalize_math(expression).strip(), mode="eval")
        used: List[Fraction] = []
        value = _eval_expr(tree, used)
    except Exception:
        return False
    return value == target and Counter(used) == Counter(Fraction(n) for n in numbers)


def score_gameof24(response: str, example: Dict[str, Any], judge_model: Optional[str] = None) -> bool:
    """Exact check; ``judge_model`` is unused (kept so all scorers share a signature)."""
    numbers = example["question"]
    text = _normalize_math(str(response))
    candidates = re.findall(r"[\d\s\+\-\*/\(\)\.]{5,}", text)
    for candidate in reversed(candidates):
        candidate = candidate.strip().rstrip(".").strip()
        if sum(candidate.count(op) for op in "+-*/") < len(numbers) - 1:
            continue
        # Try the whole run and every suffix that starts at a digit or bracket.
        starts = [0] + [m.start() for m in re.finditer(r"(?<=[\s=])[\d\(]", candidate)]
        for start in starts:
            if check_24_expression(candidate[start:], numbers):
                return True
    return False


# --------------------------------------------------------------------------- #
# Multiple choice (MedQA, MMLU-Pro)
# --------------------------------------------------------------------------- #
_STRONG_PATTERNS = [
    r"answer\s*(?:is|:)\s*[:\-]?\s*\**\s*\(?([A-N])\)?(?![A-Za-z])",
    r"correct\s+(?:option|answer|choice)\s*(?:is|:)\s*\**\s*\(?([A-N])\)?(?![A-Za-z])",
    r"option\s+\**\(?([A-N])\)?\**\s+is\s+(?:the\s+)?correct",
]


class ChoiceExtraction(BaseModel):
    letter: str


def extract_choice_regex(response: str) -> Optional[str]:
    text = str(response).replace("**", "")
    for pattern in _STRONG_PATTERNS:
        matches = re.findall(pattern, text, re.IGNORECASE)
        if matches:
            return matches[-1].upper()
    stripped = text.strip()
    if re.fullmatch(r"\(?[A-N]\)?\.?", stripped):
        return stripped.strip("().").upper()
    return None


def extract_choice_llm(response: str, question: str, judge_model: str = "gpt-4o-mini") -> Optional[str]:
    from ..engine import create_llm_engine

    prompt = (
        "Below is a multiple-choice question and a model's response. Which option letter does the response "
        "give as its final answer? Reply with just the letter, or 'none' if it gives no answer.\n\n"
        f"Question:\n{question[-4000:]}\n\nResponse:\n{str(response)[-6000:]}"
    )
    result = create_llm_engine(judge_model, is_multimodal=False)(prompt, response_format=ChoiceExtraction)
    letter = result.letter.strip().strip("().").upper() if isinstance(result, ChoiceExtraction) else ""
    return letter if re.fullmatch(r"[A-N]", letter) else None


def score_multiple_choice(response: str, example: Dict[str, Any], judge_model: Optional[str] = "gpt-4o-mini") -> bool:
    gold = str(example.get("answer_idx") or example["answer"]).strip().upper()
    letter = extract_choice_regex(response)
    if letter is None and judge_model:
        letter = extract_choice_llm(response, example.get("query") or example.get("question", ""), judge_model)
    return letter == gold
