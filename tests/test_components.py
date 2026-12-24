"""Unit tests for parsing, the executor, the toolbox, scoring and the optimizer."""

import json
import os

import pytest

from tooler import BaseTool, Toolbox
from tooler.agents.executor import CommandExecutor, CommandGenerator
from tooler.agents.planner import ActionPredictor, ContextVerifier
from tooler.baselines import tool_function_schema
from tooler.benchmarks import load_examples
from tooler.benchmarks.scoring import check_24_expression, extract_choice_regex, score_gameof24
from tooler.formatters import MemoryVerification, NextStep, ToolCommand
from tooler.optimizer import greedy_toolset_search
from tooler.solver import Solver, call_key, looks_failed
from tooler.tools.python_code_generator import Python_Code_Generator_Tool
from tooler.tools.search import is_public_http_url


class Echo_Tool(BaseTool):
    def __init__(self):
        super().__init__(tool_name="Echo_Tool", tool_description="Echo", input_types={"text": "str - text"})

    def execute(self, text, repeat=1):
        return text * repeat


class Broken_Tool(BaseTool):
    @classmethod
    def check_available(cls):
        return False, "missing BROKEN_API_KEY"

    def execute(self):
        return None


# --------------------------------------------------------------------------- #
def test_toolbox_all_excludes_python_unless_named():
    toolbox = Toolbox(["all"], model_string="m")
    assert "Python_Code_Generator_Tool" not in toolbox.available_tools
    assert "Generalist_Solution_Generator_Tool" in toolbox.available_tools
    toolbox = Toolbox("all,Python_Code_Generator_Tool", model_string="m")
    assert "Python_Code_Generator_Tool" in toolbox.available_tools


def test_toolbox_skips_unknown_and_unavailable_tools():
    toolbox = Toolbox(["Echo_Tool", "Broken_Tool", "Nope_Tool"], extra_tools=[Echo_Tool, Broken_Tool])
    assert toolbox.available_tools == ["Echo_Tool"]
    assert toolbox.unavailable == {"Broken_Tool": "missing BROKEN_API_KEY", "Nope_Tool": "unknown tool name"}
    card = toolbox.toolbox_metadata["Echo_Tool"]
    assert card["tool_name"] == "Echo_Tool" and card["input_types"] == {"text": "str - text"}


def test_every_builtin_tool_card_is_complete():
    from tooler.tools import BUILTIN_TOOLS, CORE_TOOLS, EXTRA_TOOLS
    from tooler.tools.extra import LOAD_ERRORS
    from tooler.tools.extra._common import CATEGORIES

    assert not LOAD_ERRORS
    builtin = [cls.__name__ for cls in BUILTIN_TOOLS]
    assert len(CORE_TOOLS) == 18 and len(builtin) == 18 + len(EXTRA_TOOLS) == len(set(builtin))
    assert all(not cls.load_with_all for cls in EXTRA_TOOLS)  # the extra tools are opt-in
    assert all(cls.tool_category in CATEGORIES for cls in BUILTIN_TOOLS)
    opt_in = [cls.__name__ for cls in BUILTIN_TOOLS if not getattr(cls, "load_with_all", True)]
    toolbox = Toolbox("all," + ",".join(opt_in), model_string="m")
    assert set(builtin) <= set(toolbox.available_tools)
    for name in builtin:
        card = toolbox.toolbox_metadata[name]
        assert card["tool_name"] == name
        assert card["tool_description"] and card["input_types"] and card["output_type"] and card["demo_commands"]


# --------------------------------------------------------------------------- #
def make_executor(tmp_path):
    toolbox = Toolbox(["Echo_Tool"], extra_tools=[Echo_Tool])
    return CommandExecutor(toolbox, root_cache_dir=str(tmp_path))


def test_executor_runs_json_argument_batches(tmp_path):
    executor = make_executor(tmp_path)
    assert executor.execute_tool_command("Echo_Tool", '[{"text": "a"}, {"text": "b", "repeat": 3}]') == ["a", "bbb"]
    assert executor.execute_tool_command("Echo_Tool", '{"text": "x"}') == ["x"]  # single object is allowed
    # A model closing one bracket too many (seen with gpt-4o-mini) still runs.
    assert executor.execute_tool_command("Echo_Tool", '[{"text": "y"}]}') == ["y"]


@pytest.mark.parametrize("command,needle", [
    ('[{"text": "a", "text": "b"}]', "Duplicate JSON key"),
    ("[]", "1 to 16"),
    ("[" + ",".join(['{"text": "a"}'] * 17) + "]", "1 to 16"),
    ('[{"text": NaN}]', "Non-finite"),
    ('["text"]', "argument object"),
    ('[{"wrong": 1}]', "argument"),
    ("tool.execute(text='a')", "Expecting value"),
    ("[" * 20 + "]" * 20, "argument object"),
    ('[{"text": "a"}] and more', "Unexpected text after the JSON"),
    ('[{"text": "a"}] [{"text": "b"}]', "Unexpected text after the JSON"),
])
def test_executor_rejects_bad_commands(tmp_path, command, needle):
    result = make_executor(tmp_path).execute_tool_command("Echo_Tool", command)
    assert isinstance(result, str) and result.startswith("Error in execute_tool_command") and needle in result


def test_executor_refuses_tools_that_are_not_enabled(tmp_path):
    assert "not enabled" in make_executor(tmp_path).execute_tool_command("Image_Captioner_Tool", '[{}]')


def test_command_extraction_from_text_and_schema():
    analysis, explanation, command = CommandGenerator.extract_explanation_and_command(
        "Analysis: need a\nCommand Explanation: one call\nGenerated Command:\n```json\n[{\"text\": \"a\"}]\n```\nDone.")
    assert (analysis, explanation, command) == ("need a", "one call", '[{"text": "a"}]')
    parsed = CommandGenerator.extract_explanation_and_command(
        ToolCommand(analysis="x", explanation="y", command='```json\n[{"text": "a"}]\n```'))
    assert parsed[2] == '[{"text": "a"}]'


def test_command_generator_retries_once_when_the_command_is_not_json():
    prompts = []
    replies = iter([ToolCommand(analysis="a", explanation="e", command='[{"text": "say "hi""}]'),
                    ToolCommand(analysis="a2", explanation="e2", command='[{"text": "say \\"hi\\""}]')])

    def fake_llm(prompt, response_format=None):
        prompts.append(prompt)
        return next(replies)

    generator = CommandGenerator(None)
    generator._llm = fake_llm
    analysis, _, command = generator.run("q", None, "c", "g", "Generalist_Solution_Generator_Tool", {})
    assert len(prompts) == 2 and "could not be read" in prompts[1] and "could not be read" not in prompts[0]
    assert analysis == "a2" and CommandExecutor.parse_arguments(command) == [{"text": 'say "hi"'}]


def test_call_keys_ignore_spacing_and_key_order():
    assert call_key("T", '[{"a": 1, "b": "x"}]') == call_key("T", '[{"b":"x","a":1}]')
    assert call_key("T", '[{"a": 1}]') != call_key("T", '[{"a": 2}]')
    assert looks_failed("Error in execute_tool_command: bad") and looks_failed([{"error": "no"}])
    assert not looks_failed([{"title": "ok", "image": "a.png"}])


class LoopStub:
    """Planner and executor stand-ins: always pick the same tool and the same arguments, never STOP."""

    def __init__(self, result):
        from types import SimpleNamespace as NS
        self.executed = 0

        def execute(*args, **kwargs):
            self.executed += 1
            return result

        self.planner = NS(
            toolbox_metadata={"Fake_Tool": {}},
            query_analyzer=NS(run=lambda *a, **k: "analysis"),
            action_predictor=NS(run=lambda *a, **k: ("ctx", "goal", "Fake_Tool")),
            context_verifier=NS(run=lambda *a, **k: ("more", "CONTINUE")),
            solution_summarizer=NS(final_output=lambda *a, **k: "final", direct_output=lambda *a, **k: "direct"))
        self.executor = NS(
            command_generator=NS(run=lambda *a, **k: ("a", "e", '[{"x": 1}]')),
            command_executor=NS(new_query_cache_dir=lambda: "cache", run=execute))
        self.toolbox = NS(available_tools=["Fake_Tool"])


def test_the_loop_skips_repeated_calls_and_ends_when_it_goes_in_circles():
    stub = LoopStub([{"answer": "fine"}])
    result = Solver(stub.planner, stub.executor, stub.toolbox, max_steps=10, verbose=False).solve("q")
    assert stub.executed == 1 and result["step_count"] == 3
    assert result["memory"]["Action Step 2"]["result"].startswith("Not run again: step 1")


def test_failed_calls_may_be_retried_as_they_were():
    stub = LoopStub("Error in execute_tool_command: temporary")
    result = Solver(stub.planner, stub.executor, stub.toolbox, max_steps=4, verbose=False).solve("q")
    assert stub.executed == 4 and result["step_count"] == 4


# --------------------------------------------------------------------------- #
def test_next_step_parsing_and_tool_name_normalization():
    predictor = ActionPredictor(None, ["Object_Detector_Tool", "Advanced_Object_Detector_Tool"], {})
    step = NextStep(justification="j", context="c", sub_goal="g", tool_name="Advanced_Object_Detector_Tool")
    assert predictor.extract_context_subgoal_and_tool(step) == ("c", "g", "Advanced_Object_Detector_Tool")
    text = "Justification: x\n**Context:** img.png\n**Sub-Goal:** detect\n**Tool Name:** `Object_Detector_Tool`"
    assert predictor.extract_context_subgoal_and_tool(text) == ("img.png", "detect", "Object_Detector_Tool")
    assert predictor.normalize_tool_name("Foo").startswith("No matched tool given")
    assert predictor.extract_context_subgoal_and_tool("garbage") == (None, None, None)


@pytest.mark.parametrize("response,expected", [
    (MemoryVerification(analysis="a", stop_signal=True), "STOP"),
    (MemoryVerification(analysis="a", stop_signal=False), "CONTINUE"),
    ('{"analysis": "a", "stop_signal": true}', "STOP"),
    ("Explanation: more needed. Conclusion: CONTINUE", "CONTINUE"),
    ("Explanation: all set.\n**Conclusion**: **STOP**", "STOP"),
    ("no verdict at all", "CONTINUE"),
])
def test_conclusion_extraction(response, expected):
    assert ContextVerifier.extract_conclusion(response)[1] == expected


# --------------------------------------------------------------------------- #
def test_python_tool_runs_code_in_a_separate_process(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-should-not-leak")
    tool = Python_Code_Generator_Tool()
    result = tool.run_code("import os\nx = 6 * 7\nprint('answer', x)\nkey = os.environ.get('OPENAI_API_KEY')")
    assert result["printed_output"] == "answer 42"
    assert result["variables"]["x"] == 42
    assert result["variables"]["key"] is None
    assert "error" not in result

    error = tool.run_code("1 / 0")
    assert "ZeroDivisionError" in error["error"]

    tool.timeout_seconds = 1
    assert "timed out" in tool.run_code("while True:\n    pass")["error"]


def test_python_tool_extracts_code_block():
    assert Python_Code_Generator_Tool.preprocess_code("hi\n```python\nprint(1)\n```\nbye") == "print(1)"
    with pytest.raises(ValueError):
        Python_Code_Generator_Tool.preprocess_code("no code")


def test_url_guard_blocks_internal_addresses():
    for url in ["http://127.0.0.1/", "http://169.254.169.254/latest", "http://10.0.0.1/", "file:///etc/passwd",
                "ftp://example.com/", "http://[::1]/", "http://localhost/"]:
        assert not is_public_http_url(url), url


# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("response,ok", [
    ("(1+1+1)×8", True),
    ("The answer is 8 × (1 + 1 + 1) = 24.", True),
    ("**Expression: \\(4 \\times (10 - (13 - 9)) = 24\\)**", False),  # numbers below are [1, 1, 1, 8]
    ("(1+1)×8 = 16", False),
    ("1 + 1 + 1 + 8", False),
    ("I could not find a solution.", False),
])
def test_gameof24_scoring(response, ok):
    assert score_gameof24(response, {"question": [1, 1, 1, 8]}) is ok


def test_gameof24_expression_checker():
    assert check_24_expression("4 \\times (10 - (13 - 9))", [4, 9, 10, 13])
    assert check_24_expression("8 / (3 - 8/3)", [3, 3, 8, 8])
    assert not check_24_expression("4 * 6", [4, 9, 10, 13])
    assert not check_24_expression("__import__('os')", [1, 2, 3, 4])


@pytest.mark.parametrize("response,letter", [
    ("Therefore, the answer is C.", "C"),
    ("**Answer: (B)**", "B"),
    ("The correct option is D. Colorectal cancer", "D"),
    ("A", "A"),
    ("It depends on the situation.", None),
])
def test_choice_extraction(response, letter):
    assert extract_choice_regex(response) == letter


def test_benchmark_splits_follow_the_paper():
    assert len(load_examples("gameof24", "validation")) == 100
    test = load_examples("gameof24", "test")
    assert len(test) == 200 and test[0]["pid"] == "100"
    assert load_examples("mmlu-pro", "test", n=3)[0]["query"]


# --------------------------------------------------------------------------- #
def test_greedy_toolset_search_algorithm_1():
    scores = {("base",): 50.0, ("base", "good"): 55.0, ("base", "bad"): 48.0, ("base", "same"): 50.0}
    report = greedy_toolset_search(["base"], ["good", "bad", "same", "base"],
                                   lambda toolset: scores[tuple(toolset)], verbose=False)
    assert report["deltas"] == {"good": 5.0, "bad": -2.0, "same": 0.0}
    assert report["optimized_toolset"] == ["base", "good"]


def test_function_schema_from_tool_card():
    toolbox = Toolbox(["Object_Detector_Tool"], model_string="m")
    schema = tool_function_schema("Object_Detector_Tool", toolbox.toolbox_metadata["Object_Detector_Tool"],
                                  toolbox.tool_classes["Object_Detector_Tool"])
    params = schema["function"]["parameters"]
    assert params["required"] == ["image", "labels"]
    assert params["properties"]["labels"]["type"] == "array"
    assert params["properties"]["threshold"]["type"] == "number"
    json.dumps(schema)


def test_patch_zoomer_saves_crops(tmp_path, fake_engine):
    from PIL import Image

    from tooler.tools.vision import PatchZoomerResponse, Relevant_Patch_Zoomer_Tool

    image = tmp_path / "pic.png"
    Image.new("RGB", (100, 60)).save(image)
    fake_engine(lambda text, fmt, img: PatchZoomerResponse(analysis="car in D", patch=["D", "(E)", "Z"]))
    tool = Relevant_Patch_Zoomer_Tool("m")
    tool.set_custom_output_dir(str(tmp_path / "out"))
    result = tool.execute(str(image), "Where is the car?")
    assert [os.path.basename(p["path"]) for p in result["patches"]] == ["pic_bottom-right_zoomed_2x.png",
                                                                        "pic_center_zoomed_2x.png"]
    with Image.open(result["patches"][0]["path"]) as crop:
        assert crop.size == (2 * (100 - 45), 2 * (60 - 27))


def test_object_detector_crops_and_filters(tmp_path, fake_engine):
    from PIL import Image

    from tooler.tools.vision import Detection, DetectionList, Object_Detector_Tool

    image = tmp_path / "pic.png"
    Image.new("RGB", (200, 100)).save(image)
    fake_engine(lambda text, fmt, img: DetectionList(detections=[
        Detection(label="ball", confidence=0.9, box_2d=[0, 0, 500, 500]),
        Detection(label="ball", confidence=0.1, box_2d=[500, 500, 1000, 1000]),
    ]))
    tool = Object_Detector_Tool("m")
    tool.set_custom_output_dir(str(tmp_path))
    result = tool.execute(str(image), ["ball"], threshold=0.35, padding=5)
    assert len(result) == 1 and result[0]["box"] == [0, 0, 100, 50]
    with Image.open(result[0]["saved_image_path"]) as crop:
        assert crop.size == (110, 60)


# --------------------------------------------------------------------------- #
# Model families
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("model,reasoning", [
    ("gpt-4o", False), ("gpt-4o-mini", False), ("gpt-4.1-mini", False), ("o4-mini", True), ("o3", True),
    ("gpt-5", True), ("gpt-5.4-mini", True), ("gpt-6-luna", True), ("gpt-6.1-sol", True), ("GPT-6-Luna", True),
])
def test_reasoning_model_families(model, reasoning):
    from tooler.engine import is_reasoning_model

    assert is_reasoning_model(model) is reasoning


def test_function_tools_retry_without_reasoning_once_per_model(monkeypatch):
    import httpx
    import openai

    from tooler import engine

    monkeypatch.setattr(engine, "_TOOLS_WITHOUT_REASONING", set())
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    refusal = openai.BadRequestError(
        "Error code: 400 - Function tools with reasoning_effort are not supported for gpt-6-luna in "
        "/v1/chat/completions. To use function tools, use /v1/responses or set reasoning_effort to 'none'.",
        response=httpx.Response(400, request=request), body=None)
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if kwargs["model"] == "gpt-6-luna" and kwargs.get("reasoning_effort") != "none":
                raise refusal
            return "ok"

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    tools = [{"type": "function", "function": {"name": "f", "parameters": {"type": "object", "properties": {}}}}]
    assert engine.create_with_function_tools(client, model="gpt-6-luna", messages=[], tools=tools) == "ok"
    assert [c.get("reasoning_effort") for c in calls] == [None, "none"]
    calls.clear()  # learned: the next request goes straight to reasoning_effort="none"
    assert engine.create_with_function_tools(client, model="gpt-6-luna", messages=[], tools=tools) == "ok"
    assert [c.get("reasoning_effort") for c in calls] == ["none"]
    calls.clear()  # other models are untouched
    assert engine.create_with_function_tools(client, model="gpt-4o", messages=[], tools=tools) == "ok"
    assert [c.get("reasoning_effort") for c in calls] == [None]


def test_other_bad_requests_are_not_retried(monkeypatch):
    import httpx
    import openai

    from tooler import engine

    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    error = openai.BadRequestError("Invalid schema for function 'f'", response=httpx.Response(400, request=request),
                                   body=None)

    class Completions:
        calls = 0

        def create(self, **kwargs):
            Completions.calls += 1
            raise error

    client = type("Client", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    with pytest.raises(openai.BadRequestError):
        engine.create_with_function_tools(client, model="gpt-6-luna", messages=[], tools=[])
    assert Completions.calls == 1
