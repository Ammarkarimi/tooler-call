"""Common base for the role agents."""

from __future__ import annotations

from typing import Any, Dict, Optional

from ..conversation import Conversation, Message
from ..engine import create_llm_engine


class Agent:
    """A role in the team. LLM agents get a text engine and a multimodal engine."""

    role: str = "Agent"
    uses_llm: bool = True

    def __init__(self, llm_engine_name: Optional[str] = None, verbose: bool = False) -> None:
        self.llm_engine_name = llm_engine_name
        self.verbose = verbose
        self._llm = None
        self._llm_mm = None

    @property
    def llm(self) -> Any:
        if self._llm is None:
            self._llm = create_llm_engine(model_string=self.llm_engine_name, is_multimodal=False)
        return self._llm

    @property
    def llm_mm(self) -> Any:
        if self._llm_mm is None:
            self._llm_mm = create_llm_engine(model_string=self.llm_engine_name, is_multimodal=True)
        return self._llm_mm

    def say(self, conversation: Optional[Conversation], recipient: str, kind: str, content: str,
            step: int = 0, data: Optional[Dict[str, Any]] = None) -> Optional[Message]:
        if conversation is None:
            return None
        return conversation.post(self.role, recipient, kind, content, step=step, data=data)
