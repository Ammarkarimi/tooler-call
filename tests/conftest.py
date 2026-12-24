import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tooler.engine import set_engine_factory  # noqa: E402
from tooler.tools.extra import PENDING  # noqa: E402

# Tests of extra tool modules that are still being written (see tooler/tools/extra/__init__.py PENDING).
collect_ignore = [f"test_extra_{name}.py" for name in sorted(PENDING)]


class FakeEngine:
    """Scripted stand-in for the OpenAI engine.

    ``responder(prompt_text, response_format, has_image)`` returns the value the
    real engine would. Every call is recorded in ``calls``.
    """

    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def __call__(self, content, response_format=None, max_tokens=4000, system_prompt=None):
        if isinstance(content, str):
            text, has_image = content, False
        else:
            text = "\n".join(p for p in content if isinstance(p, str))
            has_image = any(isinstance(p, (bytes, bytearray)) for p in content)
        self.calls.append({"text": text, "response_format": response_format, "has_image": has_image})
        return self.responder(text, response_format, has_image)


@pytest.fixture
def fake_engine():
    """Install a FakeEngine for every engine the framework creates."""
    holder = {}

    def install(responder):
        engine = FakeEngine(responder)
        holder["engine"] = engine
        set_engine_factory(lambda **kwargs: engine)
        return engine

    yield install
    set_engine_factory(None)


@pytest.fixture(autouse=True)
def restore_python_runner():
    """The server picks the sandbox runner for the Python tool; do not let that leak into other tests."""
    from tooler.tools import python_code_generator as module

    saved = (module._default_runner, module._forced)
    yield
    module._default_runner, module._forced = saved
