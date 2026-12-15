"""Add your own tool and watch the agents use it.

A tool is a class with a tool card (metadata) and an ``execute`` method. The
planner reads the card to decide when to use it, the command generator reads it
to fill in arguments, and nothing else in the framework changes.

Run:  python examples/custom_tool.py
"""

import ast
import operator
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tooler import BaseTool, construct_solver  # noqa: E402

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.Mod: operator.mod, ast.USub: operator.neg, ast.UAdd: operator.pos}


class Calculator_Tool(BaseTool):
    """Evaluates arithmetic exactly, without running any generated code."""

    def __init__(self):
        super().__init__(
            tool_name="Calculator_Tool",
            tool_description="A calculator that evaluates arithmetic expressions with + - * / ** % and parentheses.",
            tool_version="1.0.0",
            input_types={"expression": "str - An arithmetic expression, e.g. '(3 + 5) * 2 ** 3'."},
            output_type="dict - {'expression': str, 'value': float or int} or {'error': str}.",
            demo_commands=[
                {"command": 'execution = tool.execute(expression="(1.07 ** 10) * 2500")',
                 "description": "Compound 2500 at 7% for 10 years."},
            ],
            user_metadata={"limitation": "Only numbers and arithmetic operators; no variables or functions.",
                           "best_practice": "Use for any multi-digit arithmetic instead of computing mentally."},
        )

    def _eval(self, node):
        if isinstance(node, ast.Expression):
            return self._eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](self._eval(node.left), self._eval(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](self._eval(node.operand))
        raise ValueError("unsupported expression")

    def execute(self, expression: str):
        try:
            return {"expression": expression, "value": self._eval(ast.parse(expression, mode="eval"))}
        except Exception as exc:
            return {"error": f"Could not evaluate {expression!r}: {exc}"}


if __name__ == "__main__":
    solver = construct_solver(
        llm_engine_name=os.getenv("TOOLER_MODEL", "gpt-4o-mini"),
        enabled_tools=["Calculator_Tool", "Wikipedia_Knowledge_Searcher_Tool", "Generalist_Solution_Generator_Tool"],
        extra_tools=[Calculator_Tool],
        output_types="direct",
        verbose=True,  # prints each agent's message as the team talks
    )
    result = solver.solve("The Eiffel Tower is how many times taller than the Statue of Liberty "
                          "(ground to torch)? Look up both heights and compute the ratio to 2 decimals.")
    print("\nANSWER:\n", result["direct_output"])
