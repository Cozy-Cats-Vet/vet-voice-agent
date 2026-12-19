"""Shared fixtures: the real script, a mock PIMS, and a scripted fake Claude client."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from vetagent.config import Settings
from vetagent.pims.mock import MockPims
from vetagent.script import load_script

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def script():
    s = load_script(ROOT / "config" / "script.yaml")
    # Most tests pin "open" or "closed" by patching is_open; without this, a run between 12 and 1 on a weekday
    # would also be at lunch by the real clock. Lunch tests use the real script via clinic_script.
    s.clinic.lunch_break = None
    return s


@pytest.fixture
def clinic_script():
    """script.yaml exactly as written, lunch break included."""
    return load_script(ROOT / "config" / "script.yaml")


@pytest.fixture
def pims():
    return MockPims(ROOT / "config" / "mock_pims.yaml")


@pytest.fixture
def settings(tmp_path):
    s = Settings(call_log_dir=str(tmp_path / "calls"))
    s.base_dir = ROOT
    return s


# ---- fake Claude ------------------------------------------------------------


def text_block(text):
    return SimpleNamespace(type="text", text=text)


def tool_block(name, input, id="tu_1"):
    return SimpleNamespace(type="tool_use", name=name, input=input, id=id)


def message(*blocks, stop_reason=None):
    if stop_reason is None:
        stop_reason = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=100, cache_creation_input_tokens=0)
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason, usage=usage, model="claude-sonnet-5-5", stop_details=None)


class _FakeStream:
    def __init__(self, msg, chunk=7):
        self.msg = msg
        self.chunk = chunk

    async def __aenter__(self):
        if isinstance(self.msg, BaseException):  # a scripted failure, e.g. the API being down
            raise self.msg
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self._events()

    async def _events(self):
        for b in self.msg.content:
            if b.type == "text":
                for i in range(0, len(b.text), self.chunk):  # stream in small pieces
                    yield SimpleNamespace(type="text", text=b.text[i : i + self.chunk])

    async def get_final_message(self):
        return self.msg


class FakeClaude:
    """Returns the scripted replies in order and records every request."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        self.messages = SimpleNamespace(stream=self._stream)
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def with_options(self, **_):
        return self

    def _stream(self, **kwargs):
        # Snapshot messages: the engine keeps appending to the same list.
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return _FakeStream(self.replies.pop(0))


@pytest.fixture
def fake_claude_factory():
    return FakeClaude
