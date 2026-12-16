"""Token usage totals, cost estimates and the admin usage report."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any, Dict, Iterable, List, Optional

from .settings import cost_usd
from .storage import parse_iso, utc_now

Usage = Dict[str, Dict[str, int]]  # {model: {calls, prompt_tokens, completion_tokens}}
Pricing = Dict[str, Dict[str, float]]


def empty_totals() -> Dict[str, Any]:
    return {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0}


def model_totals(model: str, usage: Dict[str, int], pricing: Pricing) -> Dict[str, Any]:
    prompt, completion = int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
    return {"calls": int(usage.get("calls", 0)), "prompt_tokens": prompt, "completion_tokens": completion,
            "cost_usd": round(cost_usd(model, prompt, completion, pricing), 6)}


def totals(usage: Optional[Usage], pricing: Pricing) -> Dict[str, Any]:
    """UsageTotals summed over every model."""
    result = empty_totals()
    for model, entry in (usage or {}).items():
        add_totals(result, model_totals(model, entry, pricing))
    result["cost_usd"] = round(result["cost_usd"], 6)
    return result


def per_model(usage: Optional[Usage], pricing: Pricing) -> Dict[str, Dict[str, Any]]:
    return {model: model_totals(model, entry, pricing) for model, entry in (usage or {}).items()}


def add_totals(target: Dict[str, Any], other: Dict[str, Any]) -> None:
    for key in ("calls", "prompt_tokens", "completion_tokens", "cost_usd"):
        target[key] = target.get(key, 0) + other.get(key, 0)


def usage_report(runs: Iterable[Dict[str, Any]], jobs: Iterable[Dict[str, Any]], days: int,
                 pricing: Pricing) -> Dict[str, Any]:
    """Aggregate runs and jobs created in the last ``days`` days (today included)."""
    today = utc_now().date()
    first_day = today - timedelta(days=days - 1)
    by_day = {(first_day + timedelta(days=i)).isoformat(): {"date": (first_day + timedelta(days=i)).isoformat(),
                                                            "runs": 0, **empty_totals()}
              for i in range(days)}
    overall = empty_totals()
    models: Dict[str, Dict[str, Any]] = {}
    statuses = Counter()
    steps: List[int] = []
    durations: List[float] = []
    tool_counts: Counter = Counter()

    def in_range(record: Dict[str, Any]) -> Optional[str]:
        created = parse_iso(record.get("created_at"))
        if created is None or created.date() < first_day or created.date() > today:
            return None
        return created.date().isoformat()

    def account(day: str, usage: Usage) -> None:
        for model, entry in (usage or {}).items():
            line = model_totals(model, entry, pricing)
            add_totals(overall, line)
            add_totals(by_day[day], line)
            add_totals(models.setdefault(model, {"model": model, **empty_totals()}), line)

    for run in runs:
        day = in_range(run)
        if day is None:
            continue
        by_day[day]["runs"] += 1
        statuses[run.get("status")] += 1
        account(day, run.get("usage_by_model") or {})
        if run.get("status") == "completed":
            steps.append(int(run.get("step_count") or 0))
            duration = run.get("execution_time")
            if duration is None:
                start, end = parse_iso(run.get("started_at")), parse_iso(run.get("finished_at"))
                duration = (end - start).total_seconds() if start and end else None
            if duration is not None:
                durations.append(float(duration))
        enabled = set(run.get("tools") or [])
        for action in (run.get("memory") or {}).values():
            tool = action.get("tool_name") if isinstance(action, dict) else None
            if isinstance(tool, str) and tool in enabled:
                tool_counts[tool] += 1

    for job in jobs:
        day = in_range(job)
        if day is not None:
            account(day, job.get("usage_by_model") or {})

    def rounded(entry: Dict[str, Any]) -> Dict[str, Any]:
        entry["cost_usd"] = round(entry["cost_usd"], 6)
        return entry

    return {
        "totals": rounded(overall),
        "by_model": sorted((rounded(m) for m in models.values()),
                           key=lambda m: (-m["cost_usd"], -m["calls"], m["model"])),
        "by_day": [rounded(d) for d in by_day.values()],
        "runs": {"total": sum(statuses.values()), **{s: statuses.get(s, 0) for s in
                                                     ("completed", "failed", "cancelled", "running", "queued")}},
        "avg_steps": round(sum(steps) / len(steps), 2) if steps else 0,
        "avg_duration_s": round(sum(durations) / len(durations), 2) if durations else 0,
        "tool_usage": [{"tool": tool, "count": count}
                       for tool, count in sorted(tool_counts.items(), key=lambda kv: (-kv[1], kv[0]))],
    }
