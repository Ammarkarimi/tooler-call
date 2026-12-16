"""tooler: a reproduction of OctoTools (Lu et al., 2025) using only an OpenAI key.

Quick start::

    from tooler import construct_solver
    solver = construct_solver(llm_engine_name="gpt-4o", enabled_tools=["all"])
    result = solver.solve("How many baseballs are there?", image_path="data/images/baseball.png")
    print(result["direct_output"])
"""

from .conversation import Conversation, Message
from .engine import USAGE, OpenAIEngine, create_llm_engine, set_engine_factory
from .memory import Memory
from .solver import SolveCancelled, Solver, construct_solver, save_result
from .toolbox import Toolbox, register_tool
from .tools.base import BaseTool

__version__ = "0.1.0"

__all__ = ["construct_solver", "Solver", "SolveCancelled", "save_result", "Toolbox", "register_tool", "BaseTool", "Memory",
           "Conversation", "Message", "OpenAIEngine", "create_llm_engine", "set_engine_factory", "USAGE"]
