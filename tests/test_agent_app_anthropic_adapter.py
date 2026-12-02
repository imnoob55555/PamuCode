from types import SimpleNamespace

import pytest

from agent_app.adapters.anthropic import AnthropicAdapter
from agent_app.core.recovery import PartialStreamError


class RecordingProgress:
    def __init__(self, events):
        self.events = events
        self.stopped = False

    def __enter__(self):
        self.events.append("enter")
        return self

    def stop(self):
        if self.stopped:
            return
        self.stopped = True
        self.events.append("stop")

    def __exit__(self, exc_type, exc, traceback):
        self.stop()
        self.events.append("exit")
        return False


def test_adapter_forwards_non_streaming_request_body():
    final_message = object()
    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return final_message

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    adapter = AnthropicAdapter(client)

    result = adapter.create(
        system="system",
        messages=[{"role": "user", "content": "hello"}],
        model="model",
        max_tokens=100,
        tools=[{"name": "echo"}],
    )

    assert result is final_message
    assert captured == {
        "model": "model",
        "system": "system",
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [{"name": "echo"}],
        "max_tokens": 100,
    }


def test_streaming_adapter_wraps_failure_after_visible_text(capsys):
    cause = RuntimeError("lost")

    class FailingStream:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        @property
        def text_stream(self):
            def chunks():
                yield "visible"
                raise cause

            return chunks()

        def get_final_message(self):
            raise AssertionError("failed stream has no final message")

    client = SimpleNamespace(
        messages=SimpleNamespace(
            stream=lambda **_kwargs: FailingStream(),
        )
    )
    adapter = AnthropicAdapter(client)

    with pytest.raises(PartialStreamError) as caught:
        adapter.create_streaming(
            system="system",
            messages=[],
            model="model",
            max_tokens=100,
            tools=[],
        )

    assert caught.value.partial_text == "visible"
    assert caught.value.cause is cause
    assert capsys.readouterr().out == "visible\n"


def test_streaming_adapter_returns_final_message_after_printing_chunks(capsys):
    final_message = object()
    captured = {}

    class SuccessfulStream:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        @property
        def text_stream(self):
            return iter(["visible", " text"])

        def get_final_message(self):
            return final_message

    def stream(**kwargs):
        captured.update(kwargs)
        return SuccessfulStream()

    client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    adapter = AnthropicAdapter(client)

    result = adapter.create_streaming(
        system="system",
        messages=[],
        model="model",
        max_tokens=100,
        tools=[],
    )

    assert result is final_message
    assert captured == {
        "model": "model",
        "system": "system",
        "messages": [],
        "tools": [],
        "max_tokens": 100,
    }
    assert capsys.readouterr().out == "visible text\n"


def test_streaming_stops_progress_before_first_visible_chunk(monkeypatch):
    events = []
    final_message = object()

    class SuccessfulStream:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        @property
        def text_stream(self):
            return iter(["", "visible"])

        def get_final_message(self):
            return final_message

    client = SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **_kwargs: SuccessfulStream())
    )
    adapter = AnthropicAdapter(
        client,
        progress=lambda _label: RecordingProgress(events),
    )
    monkeypatch.setattr(
        "builtins.print",
        lambda value="", **_kwargs: events.append(f"print:{value}"),
    )

    result = adapter.create_streaming(
        system="system",
        messages=[],
        model="model",
        max_tokens=100,
        tools=[],
    )

    assert result is final_message
    assert events[:4] == ["enter", "stop", "print:visible", "exit"]


def test_streaming_exception_exits_progress(monkeypatch):
    events = []
    cause = RuntimeError("lost")

    class FailingStream:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        @property
        def text_stream(self):
            raise cause

    client = SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **_kwargs: FailingStream())
    )
    adapter = AnthropicAdapter(
        client,
        progress=lambda _label: RecordingProgress(events),
    )
    monkeypatch.setattr(
        "builtins.print",
        lambda value="", **_kwargs: events.append(f"print:{value}"),
    )

    with pytest.raises(RuntimeError, match="lost"):
        adapter.create_streaming(
            system="system",
            messages=[],
            model="model",
            max_tokens=100,
            tools=[],
        )

    assert events == ["enter", "stop", "exit"]


def test_tool_only_stream_keeps_progress_until_final_message():
    events = []
    final_message = object()

    class ToolOnlyStream:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        @property
        def text_stream(self):
            return iter(())

        def get_final_message(self):
            events.append("final")
            return final_message

    client = SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **_kwargs: ToolOnlyStream())
    )
    adapter = AnthropicAdapter(
        client,
        progress=lambda _label: RecordingProgress(events),
    )

    result = adapter.create_streaming(
        system="system",
        messages=[],
        model="model",
        max_tokens=100,
        tools=[],
    )

    assert result is final_message
    assert events == ["enter", "final", "stop", "exit"]


def test_adapter_forwards_thinking_payload():
    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return object()

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    adapter = AnthropicAdapter(client)
    payload = {"type": "enabled", "budget_tokens": 1024}

    adapter.create(
        system=None,
        messages=[],
        model="model",
        max_tokens=4096,
        tools=None,
        thinking=payload,
    )

    assert captured["thinking"] == payload


def test_adapter_omits_thinking_by_default():
    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return object()

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    adapter = AnthropicAdapter(client)

    adapter.create(
        system=None,
        messages=[],
        model="model",
        max_tokens=100,
        tools=None,
    )

    assert "thinking" not in captured


def test_streaming_adapter_forwards_thinking_payload():
    captured = {}

    class SuccessfulStream:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        @property
        def text_stream(self):
            return iter(())

        def get_final_message(self):
            return object()

    def stream(**kwargs):
        captured.update(kwargs)
        return SuccessfulStream()

    client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    adapter = AnthropicAdapter(client)
    payload = {"type": "enabled", "budget_tokens": 2048}

    adapter.create_streaming(
        system=None,
        messages=[],
        model="model",
        max_tokens=8192,
        tools=None,
        thinking=payload,
    )

    assert captured["thinking"] == payload


def test_prompt_cache_marks_tools_stable_system_and_moves_dynamic_state_after_last_block():
    from agent_app.core.prompt import SystemPrompt

    captured = {}
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: captured.update(kwargs) or object()))
    adapter = AnthropicAdapter(client, prompt_cache=True)
    history = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "echo", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
    ]

    adapter.create(system=SystemPrompt("stable rules", "todos: x"), messages=history, model="m",
                   max_tokens=10, tools=[{"name": "a"}, {"name": "b"}])

    ephemeral = {"type": "ephemeral"}
    assert captured["system"] == [{"type": "text", "text": "stable rules", "cache_control": ephemeral}]
    assert captured["tools"] == [{"name": "a"}, {"name": "b", "cache_control": ephemeral}]
    assert captured["messages"][0] == {"role": "user", "content": "hello"}
    assert captured["messages"][-1]["content"] == [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok", "cache_control": ephemeral},
        {"type": "text", "text": "<system-reminder>\ntodos: x\n</system-reminder>"},
    ]
    assert history[-1]["content"] == [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]


def test_prompt_cache_keeps_plain_system_cached_and_is_off_by_default():
    captured = {}
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: captured.update(kwargs) or object()))

    AnthropicAdapter(client, prompt_cache=True).create(
        system="plain", messages=[{"role": "user", "content": "hi"}], model="m", max_tokens=10, tools=[])
    assert captured["system"] == [{"type": "text", "text": "plain", "cache_control": {"type": "ephemeral"}}]
    assert captured["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}]}]
    assert captured["tools"] == []

    AnthropicAdapter(client).create(
        system="plain", messages=[{"role": "user", "content": "hi"}], model="m", max_tokens=10, tools=[])
    assert captured["system"] == "plain"


def test_prompt_cache_auto_only_enables_official_anthropic_endpoint():
    from agent_app.adapters.providers import PROVIDERS, build_adapter, prompt_cache_enabled

    anthropic, deepseek = PROVIDERS["anthropic"], PROVIDERS["deepseek"]
    assert prompt_cache_enabled(anthropic)
    assert not prompt_cache_enabled(anthropic, "https://proxy.example/anthropic")
    assert not prompt_cache_enabled(deepseek)
    assert prompt_cache_enabled(deepseek, setting="on")
    assert not prompt_cache_enabled(anthropic, setting="off")
    assert not prompt_cache_enabled(PROVIDERS["openai"], setting="on")
    assert build_adapter(anthropic, object()).prompt_cache is True
    assert build_adapter(deepseek, object()).prompt_cache is False
