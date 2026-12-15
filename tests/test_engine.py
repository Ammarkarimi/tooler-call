"""OpenAIEngine request building, caching and error handling, against a fake client."""

import io
from types import SimpleNamespace

import openai
import pytest
from PIL import Image

from tooler.engine import USAGE, OpenAIEngine, image_bytes_to_data_url
from tooler.formatters import NextStep


def completion(content=None, parsed=None):
    message = SimpleNamespace(content=content, parsed=parsed, refusal=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)],
                           usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))


class FakeCompletions:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.requests = result, error, []

    def create(self, **kwargs):
        self.requests.append(("create", kwargs))
        return self.result

    def parse(self, **kwargs):
        self.requests.append(("parse", kwargs))
        if self.error is not None:
            raise self.error
        return self.result


def make_engine(model="gpt-4o", result=None, error=None, **kwargs):
    completions = FakeCompletions(result, error)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return OpenAIEngine(model, client=client, **kwargs), completions


def png_bytes(fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (255, 0, 0)).save(buf, format=fmt)
    return buf.getvalue()


def test_text_request_and_usage():
    USAGE.reset()
    engine, calls = make_engine(result=completion("hello"))
    assert engine("hi") == "hello"
    kind, request = calls.requests[0]
    assert kind == "create" and request["temperature"] == 0.0 and request["max_completion_tokens"] == 4000
    assert request["messages"][0]["role"] == "system" and request["messages"][1]["content"] == "hi"
    assert USAGE.snapshot()["gpt-4o"] == {"calls": 1, "prompt_tokens": 10, "completion_tokens": 5}


def test_multimodal_request_embeds_the_image():
    engine, calls = make_engine(result=completion("red"))
    engine(["What color?", png_bytes()])
    parts = calls.requests[0][1]["messages"][1]["content"]
    assert parts[0] == {"type": "text", "text": "What color?"}
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_text_only_engine_rejects_images():
    engine, _ = make_engine(result=completion("x"), is_multimodal=False)
    with pytest.raises(ValueError):
        engine(["prompt", png_bytes()])


def test_unsupported_image_formats_are_converted_to_png():
    assert image_bytes_to_data_url(png_bytes("BMP")).startswith("data:image/png;base64,")
    assert image_bytes_to_data_url(png_bytes("JPEG")).startswith("data:image/jpeg;base64,")


def test_reasoning_models_get_no_temperature():
    engine, calls = make_engine("gpt-5.4-mini", result=completion("ok"))
    engine("hi", max_tokens=100)
    request = calls.requests[0][1]
    assert "temperature" not in request and request["max_completion_tokens"] >= 16000
    assert request["messages"][0]["role"] == "developer"


def test_structured_output_and_cache(tmp_path):
    step = NextStep(justification="j", context="c", sub_goal="s", tool_name="T")
    engine, calls = make_engine(result=completion(parsed=step), use_cache=True, cache_dir=str(tmp_path))
    assert engine("plan", response_format=NextStep) == step
    assert engine("plan", response_format=NextStep) == step  # second call is served from disk
    assert len(calls.requests) == 1 and calls.requests[0][0] == "parse"


def test_truncated_structured_output_falls_back_to_text():
    cut = completion(content='{"justification": "partial')
    engine, _ = make_engine(error=openai.LengthFinishReasonError(completion=cut))
    assert engine("plan", response_format=NextStep) == '{"justification": "partial'
