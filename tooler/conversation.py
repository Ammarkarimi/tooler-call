"""The channel the agents use to talk to each other.

Every agent posts what it did as a message addressed to the next agent, the way
people on a team hand work over: the Query Analyzer briefs the Action
Predictor, the Action Predictor asks the Command Generator to run a tool, the
Command Executor reports the result back, the Context Verifier tells the team
to continue or stop, and the Solution Summarizer answers the user.

The structured trajectory the prompts read lives in :class:`tooler.memory.Memory`
(as in the paper); this log is the human-readable side of the same run.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional

ROLE_ICONS = {
    "User": "🧑",
    "Tool Router": "🧭",
    "Query Analyzer": "🔍",
    "Action Predictor": "🎯",
    "Command Generator": "📝",
    "Command Executor": "🛠️",
    "Context Verifier": "🤖",
    "Solution Summarizer": "🐙",
}

# Which of the paper's two agents each role belongs to.
ROLE_TEAM = {
    "User": "User",
    "Tool Router": "Planner",
    "Query Analyzer": "Planner",
    "Action Predictor": "Planner",
    "Context Verifier": "Planner",
    "Solution Summarizer": "Planner",
    "Command Generator": "Executor",
    "Command Executor": "Executor",
}


@dataclass
class Message:
    step: int
    sender: str
    recipient: str
    kind: str
    content: str
    data: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def header(self) -> str:
        icon = ROLE_ICONS.get(self.sender, "💬")
        team = ROLE_TEAM.get(self.sender)
        who = f"{self.sender} ({team})" if team and team != self.sender else self.sender
        return f"{icon} {who} → {self.recipient}"


class Conversation:
    """Append-only, thread-safe message log with optional live listeners."""

    def __init__(self, listeners: Optional[List[Callable[[Message], None]]] = None) -> None:
        self.messages: List[Message] = []
        self._listeners = list(listeners or [])
        self._lock = threading.Lock()

    def subscribe(self, listener: Callable[[Message], None]) -> None:
        self._listeners.append(listener)

    def post(self, sender: str, recipient: str, kind: str, content: str, step: int = 0,
             data: Optional[Dict[str, Any]] = None) -> Message:
        message = Message(step=step, sender=sender, recipient=recipient, kind=kind,
                          content=content.strip() if isinstance(content, str) else str(content),
                          data=data or {})
        with self._lock:
            self.messages.append(message)
        for listener in self._listeners:
            listener(message)
        return message

    def last(self, sender: Optional[str] = None, kind: Optional[str] = None) -> Optional[Message]:
        for message in reversed(self.messages):
            if (sender is None or message.sender == sender) and (kind is None or message.kind == kind):
                return message
        return None

    def to_list(self) -> List[Dict[str, Any]]:
        return [asdict(m) for m in self.messages]

    def to_markdown(self, title: str = "Agent conversation") -> str:
        lines = [f"# {title}", ""]
        current_step = None
        for m in self.messages:
            if m.step != current_step:
                current_step = m.step
                lines += [f"## Step {m.step}" if m.step else "## Setup", ""]
            lines.append(f"**{m.header()}** _({m.kind})_")
            lines.append("")
            body = m.content
            if m.kind in ("command", "result"):
                body = f"```\n{body}\n```"
            lines.append(body)
            lines.append("")
        return "\n".join(lines)


def console_printer(max_chars: int = 1500) -> Callable[[Message], None]:
    """Listener that prints each message as the agents talk."""

    def _print(message: Message) -> None:
        body = message.content
        if len(body) > max_chars:
            body = body[: max_chars - 3] + "..."
        print(f"\n[{message.step}] {message.header()}  ({message.kind})\n{body}", flush=True)

    return _print


def dumps_result(result: Any) -> str:
    try:
        return json.dumps(result, indent=2, ensure_ascii=False)
    except TypeError:
        return str(result)
