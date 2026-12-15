"""Structured-output schemas exchanged between the agents (same as OctoTools)."""

from pydantic import BaseModel


class QueryAnalysis(BaseModel):
    """Planner / Query Analyzer: high-level plan for the query."""

    concise_summary: str
    required_skills: str
    relevant_tools: str
    additional_considerations: str

    def __str__(self) -> str:
        return f"""
Concise Summary: {self.concise_summary}

Required Skills:
{self.required_skills}

Relevant Tools:
{self.relevant_tools}

Additional Considerations:
{self.additional_considerations}
"""


class NextStep(BaseModel):
    """Planner / Action Predictor: low-level plan for one step."""

    justification: str
    context: str
    sub_goal: str
    tool_name: str


class ToolCommand(BaseModel):
    """Executor / Command Generator: arguments for one tool call batch."""

    analysis: str
    explanation: str
    command: str


class MemoryVerification(BaseModel):
    """Planner / Context Verifier: is the trajectory enough to answer?"""

    analysis: str
    stop_signal: bool
