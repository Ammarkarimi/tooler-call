"""The tool router shortlists tools when many are enabled, and the planner then sees only those."""

from tooler import BaseTool, construct_solver
from tooler.formatters import MemoryVerification, NextStep, QueryAnalysis, ToolCommand
from tooler.router import RouterChoice, ToolRouter, first_sentence, keyword_rank, named_in_query


def make_tool(name, description, category="General"):
    def __init__(self):
        BaseTool.__init__(self, tool_name=name, tool_description=description,
                          input_types={"x": "str - input"}, output_type="str - output",
                          demo_commands=[{"command": "execution = tool.execute(x='a')", "description": "demo"}])

    return type(name, (BaseTool,), {"__init__": __init__, "execute": lambda self, x="": f"{name}:{x}",
                                    "tool_category": category})


WEATHER = make_tool("Weather_Forecast_Tool", "Gets the weather forecast for a city. Uses Open-Meteo.", "Geo & weather")
NPM = make_tool("NPM_Registry_Tool", "Looks up npm packages: versions, downloads and licenses.", "Packages")
FILLERS = [make_tool(f"Filler_{i}_Tool", f"Does unrelated thing number {i}.") for i in range(20)]
ALL = [WEATHER, NPM] + FILLERS
NAMES = [cls.__name__ for cls in ALL]


def responder(picked, seen):
    def respond(text, fmt, has_image):
        if fmt is RouterChoice:
            seen["router_prompt"] = text
            return RouterChoice(tools=picked, reason="Weather question.")
        if fmt is QueryAnalysis:
            seen["analyzer_prompt"] = text
            return QueryAnalysis(concise_summary="Weather.", required_skills="none",
                                 relevant_tools="Weather_Forecast_Tool", additional_considerations="none")
        if fmt is NextStep:
            seen["predictor_prompt"] = text
            return NextStep(justification="It fits.", context="city=Pune", sub_goal="Get the forecast",
                            tool_name="Weather_Forecast_Tool")
        if fmt is ToolCommand:
            return ToolCommand(analysis="x", explanation="once", command='[{"x": "Pune"}]')
        if fmt is MemoryVerification:
            return MemoryVerification(analysis="Done.", stop_signal=True)
        return "Sunny."
    return respond


def test_router_shortlists_tools_and_the_planner_sees_only_those(fake_engine):
    seen = {}
    engine = fake_engine(responder(["weather_forecast_tool", "Not_A_Tool", "NPM_Registry_Tool"], seen))
    solver = construct_solver("fake-model", NAMES, extra_tools=ALL, verbose=False)
    result = solver.solve("What's the weather in Pune tomorrow?")

    assert engine.calls[0]["response_format"] is RouterChoice
    assert "- Weather_Forecast_Tool [Geo & weather]: Gets the weather forecast for a city." in seen["router_prompt"]
    # Unknown names are dropped, case is fixed, and too few picks are topped up from the keyword ranking.
    assert result["routed_tools"][:2] == ["Weather_Forecast_Tool", "NPM_Registry_Tool"]
    assert result["routing"]["from"] == 22 and result["routing"]["method"] == "model"
    assert "Filler_3_Tool" not in seen["predictor_prompt"]
    assert "Weather_Forecast_Tool" in seen["predictor_prompt"]
    assert result["memory"]["Action Step 1"]["result"] == ["Weather_Forecast_Tool:Pune"]

    router_message = result["conversation"][1]
    assert router_message["sender"] == "Tool Router" and router_message["recipient"] == "Query Analyzer"
    assert "Shortlisted" in router_message["content"] and "Weather_Forecast_Tool" in router_message["content"]
    assert result["tools"] == NAMES  # the run still records everything that was enabled


def test_router_is_skipped_for_small_toolsets(fake_engine):
    seen = {}
    engine = fake_engine(responder(["Weather_Forecast_Tool"], seen))
    solver = construct_solver("fake-model", NAMES[:5], extra_tools=ALL, verbose=False)
    result = solver.solve("What's the weather in Pune?")
    assert all(call["response_format"] is not RouterChoice for call in engine.calls)
    assert "routed_tools" not in result
    assert [m["sender"] for m in result["conversation"]][1] == "Query Analyzer"


def test_router_can_be_turned_off(fake_engine):
    engine = fake_engine(responder(["Weather_Forecast_Tool"], {}))
    solver = construct_solver("fake-model", NAMES, extra_tools=ALL, verbose=False, route_tools=False)
    result = solver.solve("What's the weather in Pune?")
    assert all(call["response_format"] is not RouterChoice for call in engine.calls)
    assert "routed_tools" not in result


def test_router_falls_back_to_keywords_when_the_model_call_fails(fake_engine):
    def respond(text, fmt, has_image):
        raise RuntimeError("network down")
    fake_engine(respond)
    metadata = {cls.__name__: cls().get_metadata() for cls in ALL}
    categories = {cls.__name__: cls.tool_category for cls in ALL}
    shortlist, reason, method = ToolRouter("fake").route("Which npm packages have the most downloads?", None,
                                                         metadata, categories)
    assert method == "keywords" and "RuntimeError" in reason
    assert shortlist[0] == "NPM_Registry_Tool"


def test_router_keeps_the_generalist_and_tools_named_in_the_query(fake_engine):
    fake_engine(lambda text, fmt, has_image: RouterChoice(tools=["Weather_Forecast_Tool", "Filler_1_Tool",
                                                                 "Filler_2_Tool"], reason="r"))
    generalist = make_tool("Generalist_Solution_Generator_Tool", "Answers general questions.")
    tools = ALL + [generalist]
    metadata = {cls.__name__: cls().get_metadata() for cls in tools}
    shortlist, _, _ = ToolRouter("fake", limit=4).route("Use the NPM registry tool to check react", None,
                                                        metadata, {})
    assert shortlist[0] == "NPM_Registry_Tool"           # named in the query
    assert "Generalist_Solution_Generator_Tool" in shortlist  # always available as a fallback
    assert len(shortlist) == 5


def test_helpers():
    assert first_sentence("Fetches pages. Then more text.") == "Fetches pages."
    assert first_sentence("x" * 300).endswith("…") and len(first_sentence("x" * 300)) == 220
    assert named_in_query("ask stack overflow search about it",
                          ["StackOverflow_Search_Tool", "Stack_Overflow_Search_Tool"]) == ["Stack_Overflow_Search_Tool"]
    assert named_in_query("weather forecasts", ["Weather_Forecast_Tool"]) == []
    metadata = {cls.__name__: cls().get_metadata() for cls in ALL}
    assert keyword_rank("weather forecast in Pune", metadata, {}, 3) == ["Weather_Forecast_Tool"]
