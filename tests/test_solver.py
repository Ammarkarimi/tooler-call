"""End-to-end solver loop with a fake LLM and a custom tool."""

from tooler import BaseTool, construct_solver
from tooler.formatters import MemoryVerification, NextStep, QueryAnalysis, ToolCommand


class Adder_Tool(BaseTool):
    def __init__(self):
        super().__init__(tool_name="Adder_Tool", tool_description="Adds two integers.",
                         input_types={"a": "int - first number", "b": "int - second number"},
                         output_type="int - the sum",
                         demo_commands=[{"command": "execution = tool.execute(a=1, b=2)", "description": "1 + 2"}])

    def execute(self, a, b):
        return a + b


def scripted(stop_after=1, tool="Adder_Tool"):
    state = {"verifications": 0}

    def respond(text, fmt, has_image):
        if fmt is QueryAnalysis:
            return QueryAnalysis(concise_summary="Add 2 and 3.", required_skills="arithmetic",
                                 relevant_tools="Adder_Tool", additional_considerations="none")
        if fmt is NextStep:
            return NextStep(justification="Adder adds.", context="a=2, b=3", sub_goal="Add 2 and 3", tool_name=tool)
        if fmt is ToolCommand:
            return ToolCommand(analysis="ints", explanation="call once", command='[{"a": 2, "b": 3}]')
        if fmt is MemoryVerification:
            state["verifications"] += 1
            return MemoryVerification(analysis="Sum is known.", stop_signal=state["verifications"] >= stop_after)
        return "The answer is 5."

    return respond


def test_solver_runs_the_paper_loop(fake_engine):
    engine = fake_engine(scripted())
    solver = construct_solver("fake-model", ["Adder_Tool"], extra_tools=[Adder_Tool], verbose=False)
    result = solver.solve("What is 2 + 3?")

    assert result["step_count"] == 1
    action = result["memory"]["Action Step 1"]
    assert action["tool_name"] == "Adder_Tool"
    assert action["result"] == [5]
    assert result["direct_output"] == "The answer is 5."
    assert result["final_output"] == "The answer is 5."

    # The agents talked in the order of Figure 2.
    senders = [m["sender"] for m in result["conversation"]]
    assert senders == ["User", "Query Analyzer", "Action Predictor", "Command Generator", "Command Executor",
                       "Context Verifier", "Solution Summarizer", "Solution Summarizer"]
    verification = result["conversation"][5]
    assert verification["recipient"] == "Solution Summarizer" and verification["data"]["conclusion"] == "STOP"
    assert "## Step 1" in result["transcript_markdown"]

    # Every structured call used the right schema.
    formats = [c["response_format"] for c in engine.calls]
    assert formats[:4] == [QueryAnalysis, NextStep, ToolCommand, MemoryVerification]


def test_solver_respects_step_budget(fake_engine):
    fake_engine(scripted(stop_after=99))
    solver = construct_solver("fake-model", ["Adder_Tool"], extra_tools=[Adder_Tool], max_steps=3, verbose=False)
    result = solver.solve("What is 2 + 3?")
    assert result["step_count"] == 3
    assert len(result["memory"]) == 3


def test_unknown_tool_is_recorded_not_executed(fake_engine):
    fake_engine(scripted(tool="Nonexistent_Tool"))
    solver = construct_solver("fake-model", ["Adder_Tool"], extra_tools=[Adder_Tool], verbose=False)
    result = solver.solve("What is 2 + 3?")
    action = result["memory"]["Action Step 1"]
    assert action["tool_name"].startswith("No matched tool given")
    assert "not found" in action["result"]


def test_verifier_feedback_is_shared_only_when_enabled(fake_engine):
    engine = fake_engine(scripted(stop_after=2))
    solver = construct_solver("fake-model", ["Adder_Tool"], extra_tools=[Adder_Tool], verbose=False,
                              share_verifier_feedback=True)
    solver.solve("What is 2 + 3?")
    next_step_prompts = [c["text"] for c in engine.calls if c["response_format"] is NextStep]
    assert "Feedback from the Context Verifier" not in next_step_prompts[0]
    assert "Feedback from the Context Verifier" in next_step_prompts[1]

    engine = fake_engine(scripted(stop_after=2))
    solver = construct_solver("fake-model", ["Adder_Tool"], extra_tools=[Adder_Tool], verbose=False)
    solver.solve("What is 2 + 3?")
    assert all("Feedback from the Context Verifier" not in c["text"] for c in engine.calls)


def test_image_is_sent_to_multimodal_roles(fake_engine, tmp_path):
    from PIL import Image

    image = tmp_path / "img.png"
    Image.new("RGB", (8, 8)).save(image)
    engine = fake_engine(scripted())
    solver = construct_solver("fake-model", ["Adder_Tool"], extra_tools=[Adder_Tool], verbose=False)
    result = solver.solve("What is 2 + 3?", image_path=str(image))
    by_format = {c["response_format"]: c["has_image"] for c in engine.calls}
    assert by_format[QueryAnalysis] and by_format[MemoryVerification]
    assert not by_format[NextStep] and not by_format[ToolCommand]
    assert result["image"] == str(image)


def test_cancel_event_stops_before_the_next_agent_turn(fake_engine):
    import threading

    import pytest

    from tooler import SolveCancelled

    cancel = threading.Event()
    respond = scripted(stop_after=5)

    def respond_and_cancel(text, fmt, has_image):
        if fmt is ToolCommand:
            cancel.set()  # the user presses "cancel" while the command is being written
        return respond(text, fmt, has_image)

    fake_engine(respond_and_cancel)
    solver = construct_solver("fake-model", ["Adder_Tool"], extra_tools=[Adder_Tool], verbose=False)
    with pytest.raises(SolveCancelled) as info:
        solver.solve("What is 2 + 3?", cancel_event=cancel)
    partial = info.value.partial
    kinds = [m["kind"] for m in partial["conversation"]]
    assert kinds[-1] == "cancelled"
    assert "result" not in kinds  # the tool never ran


def test_usage_is_tracked_per_run_even_when_runs_overlap():
    import threading

    from tooler.engine import USAGE

    barrier = threading.Barrier(2)
    totals = {}

    def run(name, calls):
        with USAGE.track() as scope:
            barrier.wait()
            for _ in range(calls):
                USAGE.add("m", 10, 1)
            totals[name] = scope.snapshot()

    threads = [threading.Thread(target=run, args=("a", 3)), threading.Thread(target=run, args=("b", 5))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert totals["a"]["m"]["calls"] == 3 and totals["b"]["m"]["prompt_tokens"] == 50
