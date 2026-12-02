import types
from dataclasses import replace

import pytest

from agent_app.config import AppConfig
from agent_app.core.loop import run_agent_loop
from agent_app.core.prompt import PromptBuilder
from agent_app.core.recovery import PartialStreamError
from agent_app.features.background import BackgroundState
from agent_app.features.mcp import MCPState
from agent_app.features.memory import MemoryStore
from agent_app.features.scheduler import CronJob, SchedulerState
from agent_app.features.skills import SkillState
from agent_app.features.tasks import TaskStore
from agent_app.features.teams.bus import MessageBus
from agent_app.features.teams.protocol import ProtocolStore
from agent_app.features.teams.teammates import TeamState
from agent_app.features.worktrees import WorktreeState
from agent_app.runtime import RuntimeContext, SessionState
from agent_app.tools.hooks import HookRegistry
from agent_app.tools.registry import ToolRegistry


def text_block(text):
    return types.SimpleNamespace(type="text", text=text)


def text_response(text="done"):
    return types.SimpleNamespace(
        stop_reason="end_turn",
        content=[text_block(text)],
    )


def tool_response(tool_id, name, tool_input):
    return types.SimpleNamespace(
        stop_reason="tool_use",
        content=[
            types.SimpleNamespace(
                type="tool_use",
                id=tool_id,
                name=name,
                input=tool_input,
            )
        ],
    )


def tool_schema(name):
    return {
        "name": name,
        "description": f"Run {name}",
        "input_schema": {"type": "object", "properties": {}},
    }


class FakeAdapter:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def create_streaming(self, **kwargs):
        self.requests.append(kwargs)
        response = next(self.responses)
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            return response()
        return response

    def create(self, **kwargs):
        return types.SimpleNamespace(content=[text_block("[]")])


class FakeAPIError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


@pytest.fixture
def runtime_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_ID", "test-model")
    monkeypatch.delenv("FALLBACK_MODEL_ID", raising=False)
    config = AppConfig.from_env(tmp_path)
    config.task_dir.mkdir(parents=True)
    config.mailbox_dir.mkdir(parents=True)
    config.worktrees_dir.mkdir(parents=True)

    def make_runtime(responses) -> RuntimeContext:
        return RuntimeContext(
            config=config,
            llm=FakeAdapter(responses),
            session=SessionState(),
            prompt_builder=PromptBuilder(),
            tools=ToolRegistry(),
            hooks=HookRegistry(),
            scheduler=SchedulerState(),
            background=BackgroundState(),
            tasks=TaskStore(root=config.task_dir),
            worktrees=WorktreeState(
                workdir=config.workdir,
                root=config.worktrees_dir,
                run_git=lambda _args: (True, "ok"),
            ),
            skills=SkillState((config.skills_dir,)),
            memory=MemoryStore(
                root=config.memory_dir,
                index_path=config.memory_index,
            ),
            bus=MessageBus(root=config.mailbox_dir),
            protocols=ProtocolStore(),
            team=TeamState(),
            mcp=MCPState(),
        )

    return make_runtime


def tool_results(runtime):
    return [
        block
        for message in runtime.session.history
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ]


def assistant_texts(runtime):
    return [
        block.get("text", "")
        if isinstance(block, dict)
        else getattr(block, "text", "")
        for message in runtime.session.history
        if message.get("role") == "assistant"
        for block in (
            message.get("content", [])
            if isinstance(message.get("content"), list)
            else []
        )
        if (
            block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
        ) == "text"
    ]


def test_runtime_context_is_a_slotted_data_holder(runtime_factory):
    runtime = runtime_factory([text_response()])

    assert not hasattr(runtime, "__dict__")
    assert runtime.session.history == []
    assert runtime.session.context == {}
    assert runtime.session.todos == []
    assert runtime.session.rounds_since_todo == 0


def test_loop_executes_registered_tool_and_returns(runtime_factory):
    runtime = runtime_factory([
        tool_response("tool-1", "echo_tool", {"value": "hello"}),
        text_response("done"),
    ])
    runtime.tools.register(
        tool_schema("echo_tool"),
        lambda value: f"echo:{value}",
    )
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    assert tool_results(runtime)[-1]["content"] == "echo:hello"
    assert runtime.session.context["enabled_tools"] == ["echo_tool", "history_read", "history_search"]


def test_invalid_history_reference_is_a_tool_error_and_turn_continues(runtime_factory):
    from agent_app.cli import run_agent_turn
    from agent_app.features.sessions import SessionPersistence

    runtime = runtime_factory([
        tool_response("bad-ref", "history_read", {"ref": "call_00_not_an_archive_ref"}),
        text_response("The archive lookup failed; I can continue."),
    ])
    runtime.sessions = SessionPersistence(runtime.config.workdir)
    try:
        run_agent_turn(runtime, "Check the archived result")
        assert "归档引用无效" in tool_results(runtime)[0]["content"]
        assert "history_search" in tool_results(runtime)[0]["content"]
        assert len(runtime.llm.requests) == 2
        assert assistant_texts(runtime)[-1] == "The archive lookup failed; I can continue."
        assert runtime.sessions.store.load(runtime.sessions.session_id)['status'] == 'idle'
    finally:
        runtime.sessions.close()


def test_shell_reads_test_named_workspace_and_returns_full_output_inline(runtime_factory):
    command = 'ls -la /tmp/pamucode_test'
    output = 'directory contents\n' * 20
    runtime = runtime_factory([tool_response("ls", "bash", {"command": command}), text_response()])
    runtime.tools.register(tool_schema("bash"), lambda command: output)
    runtime.session.history.append({"role": "user", "content": "Inspect the workspace"})

    run_agent_loop(runtime)

    assert runtime.background.tasks == {}
    assert tool_results(runtime)[0]['content'] == output
    result_message = runtime.llm.requests[1]['messages'][-1]
    assert result_message['content'][0]['content'] == output


def test_identical_tool_limit_counts_across_batches_and_resets_next_turn(runtime_factory):
    from agent_app.cli import run_agent_turn
    from agent_app.tools.executor import TOOL_REPEAT_ERROR

    first = {"value": "same", "options": {"a": 1, "b": 2}}
    reordered = {"options": {"b": 2, "a": 1}, "value": "same"}
    mixed = tool_response("blocked", "echo", reordered)
    mixed.content.extend(tool_response("different", "echo", {"value": "different"}).content)
    runtime = runtime_factory([
        tool_response("one", "echo", first),
        tool_response("two", "echo", reordered),
        tool_response("three", "echo", first),
        mixed,
        text_response("completed using both results"),
        tool_response("new-turn", "echo", first),
        text_response("completed new turn"),
    ])
    invoked, approved = [], []
    runtime.tools.register(tool_schema("echo"), lambda value, **_: invoked.append(value) or value)
    runtime.hooks.register("PreToolUse", lambda block: approved.append(block.id))

    run_agent_turn(runtime, "Inspect")
    assert invoked == ["same", "same", "same", "different"]
    assert approved == ["one", "two", "three", "different"]
    blocked = next(result for result in tool_results(runtime) if result["tool_use_id"] == "blocked")
    assert blocked["is_error"] and blocked["content"] == TOOL_REPEAT_ERROR
    assert assistant_texts(runtime)[-1] == "completed using both results"

    run_agent_turn(runtime, "Inspect again")
    assert invoked[-1] == "same" and len(invoked) == 5


def test_repeated_only_batches_stop_turn_without_more_tool_executions(runtime_factory, capsys):
    from agent_app.tools.executor import TOOL_REPEAT_ERROR, TOOL_REPEAT_STOP

    runtime = runtime_factory([tool_response(str(i), "echo", {}) for i in range(5)])
    calls = []
    runtime.tools.register(tool_schema("echo"), lambda: calls.append(True) or "ok")
    runtime.session.history.append({"role": "user", "content": "Inspect"})

    assert run_agent_loop(runtime) == "repeated_tool_calls"
    assert calls == [True] * 3
    assert len(runtime.llm.requests) == 5
    assert all(result["is_error"] and result["content"] == TOOL_REPEAT_ERROR
               for result in tool_results(runtime)[-2:])
    assert TOOL_REPEAT_STOP in capsys.readouterr().out


def test_repeat_limit_applies_before_background_dispatch(runtime_factory, monkeypatch):
    from agent_app.tools.executor import TOOL_REPEAT_ERROR

    args = {"command": "sleep 1", "run_in_background": True}
    batch = tool_response("1", "bash", args)
    for i in range(2, 5):
        batch.content.extend(tool_response(str(i), "bash", args).content)
    runtime = runtime_factory([batch, text_response()])
    runtime.session.history.append({"role": "user", "content": "Run checks"})
    runtime.tools.register(tool_schema("bash"), lambda **_: "ok")
    dispatched = []

    def dispatch(state, block, handlers, **_):
        dispatched.append(block.id)
        return f"bg_{block.id}"

    monkeypatch.setattr("agent_app.core.loop.start_background_task", dispatch)
    run_agent_loop(runtime)

    assert dispatched == ["1", "2", "3"]
    assert tool_results(runtime)[-1]["content"] == TOOL_REPEAT_ERROR


@pytest.mark.parametrize("with_skill", [False, True])
def test_model_can_list_workspace_skills_without_a_shell_scan(tmp_path, with_skill):
    from agent_app.bootstrap import build_runtime

    config = AppConfig.from_env(tmp_path, environ={"MODEL_ID": "test-model", "PAMU_TRUST_PROJECT_SKILLS": "1"})
    if with_skill:
        manifest = config.skills_dir / "verify" / "SKILL.md"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("---\nname: verify\ndescription: Verify changes\n---\nInstructions")
    adapter = FakeAdapter([tool_response("list", "list_skills", {}), text_response()])
    runtime = build_runtime(config, None, adapter=adapter)
    runtime.session.history.append({"role": "user", "content": "当前有哪些 skills？"})
    try:
        run_agent_loop(runtime)
        assert "list_skills" in {tool["name"] for tool in adapter.requests[0]["tools"]}
        assert "Use list_skills for questions about available skills" in adapter.requests[0]["system"]
        content = tool_results(runtime)[0]["content"]
        if with_skill:
            assert content == "- verify: Verify changes [.pamu/skills]"
        else:
            assert content.startswith("(no skills found)") and "- .agents/skills" in content
    finally:
        runtime.sessions.close()


def test_compact_is_control_flow_and_skips_later_tools(runtime_factory, monkeypatch):
    compact = types.SimpleNamespace(
        type="tool_use", id="compact-1", name="compact", input={"focus": "next"}
    )
    later = types.SimpleNamespace(
        type="tool_use", id="later-1", name="later", input={}
    )
    runtime = runtime_factory([
        types.SimpleNamespace(stop_reason="tool_use", content=[compact, later]),
        text_response(),
    ])
    runtime.tools.register(tool_schema("compact"), None)
    calls = []
    runtime.tools.register(tool_schema("later"), lambda: calls.append("later"))
    runtime.session.history.append({"role": "user", "content": "compact"})
    def fake_control_compact(rt, **kwargs):
        assert kwargs['focus'] == 'next'
        rt.session.history[:] = [{'role': 'user', 'content': '[Compacted]\n\nsummary'}]
        return True
    monkeypatch.setattr('agent_app.core.loop.compact', fake_control_compact)

    run_agent_loop(runtime)

    assert calls == []
    assert runtime.llm.requests[1]["messages"][:2] == [
        {"role": "user", "content": "[Compacted]\n\nsummary"},
        {
            "role": "user",
            "content": "[Compacted. Continue with summarized context.]",
        },
    ]


def test_notifications_are_drained_before_the_request(runtime_factory):
    runtime = runtime_factory([text_response()])
    runtime.scheduler.queue.append(
        CronJob("cron-1", "* * * * *", "scheduled", False, False)
    )
    runtime.background.tasks["bg_0001"] = {
        "id": "bg_0001",
        "tool_use_id": "tool-bg",
        "tool_name": "bash",
        "command": "pytest",
        "status": "completed",
        "error": None,
    }
    runtime.background.results["bg_0001"] = "passed"
    runtime.bus.send("worker", "lead", "team result", "result")
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    request_text = str(runtime.llm.requests[0]["messages"])
    assert "[Scheduled: cron-1] scheduled" in request_text
    assert "<task_notification>" in request_text
    assert "team result" in request_text
    assert runtime.scheduler.queue == []
    assert runtime.bus.read_inbox("lead") == []


def test_permission_denial_does_not_dispatch_handler(runtime_factory):
    runtime = runtime_factory([
        tool_response("deny-1", "danger", {}),
        text_response(),
    ])
    calls = []
    runtime.tools.register(tool_schema("danger"), lambda: calls.append("executed"))
    runtime.hooks.register("PreToolUse", lambda _block: "Permission denied")
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    assert calls == []
    assert tool_results(runtime)[-1]["content"] == "Permission denied"


def test_tool_display_events_wrap_main_loop_tools_in_order(runtime_factory):
    runtime = runtime_factory([
        tool_response("ok-1", "echo_tool", {"value": "hi"}),
        tool_response("deny-1", "echo_tool", {"value": "no"}),
        text_response(),
    ])
    events = []
    runtime.tools.register(tool_schema("echo_tool"), lambda value: events.append(("run", value)) or value)
    runtime.hooks.register("ToolStart", lambda block: events.append(("start", block.id)))
    runtime.hooks.register("PreToolUse", lambda block: "Permission denied" if block.id == "deny-1" else None)
    runtime.hooks.register("ToolResult", lambda block, result: events.append(("result", block.id, result["content"])))
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    assert events == [
        ("start", "ok-1"), ("run", "hi"), ("result", "ok-1", "hi"),
        ("start", "deny-1"), ("result", "deny-1", "Permission denied"),
    ]


def test_max_tokens_pairs_tool_use_then_continues(runtime_factory):
    truncated = tool_response("truncated-1", "echo", {})
    truncated.stop_reason = "max_tokens"
    runtime = runtime_factory([truncated, text_response()])
    runtime.tools.register(tool_schema("echo"), lambda: "must not run")
    runtime.config = replace(runtime.config, context_window=256000)
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    result = tool_results(runtime)[0]
    assert result["tool_use_id"] == "truncated-1"
    assert result["is_error"] is True
    assert len(runtime.llm.requests) == 2
    assert runtime.llm.requests[1]["max_tokens"] == 64_000


def test_max_tokens_at_limit_still_pairs_truncated_tool_use(runtime_factory):
    truncated = tool_response("truncated-limit", "echo", {})
    truncated.stop_reason = "max_tokens"
    runtime = runtime_factory([truncated])
    runtime.config = replace(runtime.config, max_continuations=0)
    runtime.tools.register(tool_schema("echo"), lambda: "must not run")
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    assert len(runtime.llm.requests) == 1
    assert tool_results(runtime) == [
        {
            "type": "tool_result",
            "tool_use_id": "truncated-limit",
            "content": (
                "Tool call was not executed because the response hit the "
                "output token limit."
            ),
            "is_error": True,
        }
    ]


def test_partial_stream_is_saved_then_continued(runtime_factory):
    runtime = runtime_factory([
        PartialStreamError("partial text", RuntimeError("network")),
        text_response(),
    ])
    runtime.config = replace(runtime.config, context_window=256000)
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    assert runtime.session.history[1] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "partial text"}],
    }
    assert runtime.llm.requests[1]["max_tokens"] == 64_000


def test_prompt_too_long_compacts_once_then_rebuilds_request(
    runtime_factory, monkeypatch
):
    runtime = runtime_factory([
        FakeAPIError(400, "prompt_is_too_long"),
        text_response(),
    ])
    runtime.session.history.append({"role": "user", "content": "run"})
    compacted = []

    def fake_compact(rt, **kwargs):
        assert kwargs['emergency'] is True
        compacted.append(list(rt.session.history))
        rt.session.history[:] = [{"role": "user", "content": "[Reactive compact]"}]
        return True

    monkeypatch.setattr(
        "agent_app.core.loop.compact", fake_compact
    )

    run_agent_loop(runtime)

    assert len(compacted) == 1
    assert len(runtime.llm.requests) == 2
    assert runtime.llm.requests[1]["messages"][0]["content"] == "[Reactive compact]"


def test_partial_stream_limit_preserves_visible_marker(runtime_factory, capsys):
    runtime = runtime_factory([
        PartialStreamError("visible-part", RuntimeError("connection lost"))
    ])
    runtime.config = replace(runtime.config, max_continuations=0)
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    marker = "[Stream interrupted: RuntimeError: connection lost]"
    assert assistant_texts(runtime) == [f"visible-part\n{marker}"]
    assert capsys.readouterr().out.count(marker) == 1


def test_continuation_budget_is_shared_by_max_tokens_and_partial_streams(
    runtime_factory
):
    first = text_response("max-part-0")
    first.stop_reason = "max_tokens"
    third = text_response("max-part-2")
    third.stop_reason = "max_tokens"
    runtime = runtime_factory([
        first,
        PartialStreamError("stream-part-1", RuntimeError("lost 1")),
        third,
        PartialStreamError("stream-part-3", RuntimeError("lost 3")),
    ])
    runtime.config = replace(runtime.config, context_window=256000)
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    assert [request["max_tokens"] for request in runtime.llm.requests] == [
        8_000,
        64_000,
        64_000,
        64_000,
    ]
    assert assistant_texts(runtime) == [
        "max-part-0",
        "stream-part-1",
        "max-part-2",
        "stream-part-3\n[Stream interrupted: RuntimeError: lost 3]",
    ]


def test_streamed_tool_use_keeps_adjacent_tool_result(runtime_factory):
    response = types.SimpleNamespace(
        stop_reason="tool_use",
        content=[
            text_block("Checking."),
            types.SimpleNamespace(
                type="tool_use",
                id="tool-stream-1",
                name="echo",
                input={},
            ),
        ],
    )
    runtime = runtime_factory([response, text_response("Done.")])
    runtime.tools.register(tool_schema("echo"), lambda: "/workspace")
    runtime.session.history.append({"role": "user", "content": "where?"})

    run_agent_loop(runtime)

    assert runtime.session.history[1]["role"] == "assistant"
    assert runtime.session.history[2] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "tool-stream-1",
                "content": "/workspace",
            }
        ],
    }


def test_background_dispatch_uses_handler_snapshot_without_real_thread(
    runtime_factory, monkeypatch
):
    runtime = runtime_factory([
        tool_response(
            "bg-tool", "bash", {"command": "pytest -q", "run_in_background": True}
        ),
        text_response(),
    ])
    runtime.tools.register(tool_schema("bash"), lambda **_kwargs: "ok")
    runtime.session.history.append({"role": "user", "content": "run"})
    captured = []

    def fake_start(state, block, handlers, **kwargs):
        captured.append((state, block, dict(handlers), kwargs))
        return "bg_test"

    monkeypatch.setattr(
        "agent_app.core.loop.start_background_task", fake_start
    )

    run_agent_loop(runtime)

    assert captured[0][0] is runtime.background
    assert "bash" in captured[0][2]
    assert "[Background task bg_test started]" in tool_results(runtime)[-1]["content"]


def test_background_completion_after_dispatch_is_appended_as_text(
    runtime_factory, monkeypatch
):
    runtime = runtime_factory([
        tool_response(
            "bg-tool", "bash", {"command": "pytest -q", "run_in_background": True}
        ),
        text_response(),
    ])
    runtime.tools.register(tool_schema("bash"), lambda **_kwargs: "ok")
    runtime.session.history.append({"role": "user", "content": "run"})

    def complete_immediately(state, block, _handlers, **_kwargs):
        state.tasks["bg_done"] = {
            "id": "bg_done",
            "tool_use_id": block.id,
            "tool_name": block.name,
            "command": block.input["command"],
            "status": "completed",
            "error": None,
        }
        state.results["bg_done"] = "passed"
        return "bg_done"

    monkeypatch.setattr(
        "agent_app.core.loop.start_background_task",
        complete_immediately,
    )

    run_agent_loop(runtime)

    result_message = runtime.session.history[2]
    assert [block["type"] for block in result_message["content"]] == [
        "tool_result",
        "text",
    ]
    assert "<task_notification>" in result_message["content"][1]["text"]
    assert "passed" in result_message["content"][1]["text"]


def test_final_teammate_message_forces_one_more_round(runtime_factory):
    runtime = runtime_factory([])

    def first_response():
        runtime.bus.send("worker", "lead", "late result", "result")
        return text_response("first")

    runtime.llm.responses = iter([first_response, text_response("second")])
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    assert len(runtime.llm.requests) == 2
    assert "late result" in str(runtime.llm.requests[1]["messages"])


def test_finalization_runs_stop_then_team_wait(
    runtime_factory, monkeypatch
):
    runtime = runtime_factory([text_response()])
    runtime.session.history.append({"role": "user", "content": "run"})
    events = []
    runtime.hooks.register("Stop", lambda _messages: events.append("stop"))
    monkeypatch.setattr(
        "agent_app.core.loop._wait_for_team_activity",
        lambda _runtime: events.append("team") or False,
    )

    run_agent_loop(runtime)

    assert events == ["stop", "team"]


def test_tool_registry_is_snapshotted_again_each_round(runtime_factory):
    runtime = runtime_factory([])

    def first_response():
        runtime.tools.register(tool_schema("late_tool"), lambda: "late")
        return tool_response("echo-1", "echo", {})

    runtime.llm.responses = iter([first_response, text_response()])
    runtime.tools.register(tool_schema("echo"), lambda: "ok")
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    assert [tool["name"] for tool in runtime.llm.requests[0]["tools"]] == ["echo", "history_search", "history_read"]
    assert [tool["name"] for tool in runtime.llm.requests[1]["tools"]] == [
        "echo",
        "history_search",
        "history_read",
        "late_tool",
    ]


def test_todo_reminder_round_counter_is_session_owned(runtime_factory):
    first = runtime_factory([text_response()])
    second = runtime_factory([text_response()])
    first.session.rounds_since_todo = 3
    first.session.history.append({"role": "user", "content": "first"})
    second.session.history.append({"role": "user", "content": "second"})

    run_agent_loop(first)
    run_agent_loop(second)

    assert "<reminder> Update your todos.</reminder>" in str(
        first.llm.requests[0]["messages"]
    )
    assert "<reminder>" not in str(second.llm.requests[0]["messages"])
    assert first.session.rounds_since_todo == 0
    assert second.session.rounds_since_todo == 0


def _endless_tools(count=100):
    return [tool_response(f"call-{index}", "echo_tool", {"value": str(index)}) for index in range(count)]


@pytest.mark.parametrize("answers,expected_calls", [([], 3), ([True], 6), ([True, False], 6)])
def test_turn_limit_pauses_a_looping_model_until_the_user_continues(runtime_factory, capsys, answers, expected_calls):
    runtime = runtime_factory(_endless_tools())
    runtime.config = replace(runtime.config, max_turn_model_calls=3)
    runtime.tools.register(tool_schema("echo_tool"), lambda value: value)
    pending = list(answers)
    asked = []
    runtime.hooks.register("TurnLimit", lambda summary: asked.append(summary) or (pending.pop(0) if pending else None))
    runtime.session.history.append({"role": "user", "content": "loop"})

    assert run_agent_loop(runtime) == "turn_limit"

    assert len(runtime.llm.requests) == expected_calls
    assert asked[0].startswith("本轮已调用模型 3 次、工具 3 次")
    assert "已达到单轮上限并停止" in capsys.readouterr().out
    assert runtime.session.history[-1]["content"][-1]["type"] == "tool_result"


def test_turn_limit_counts_tool_calls_and_reported_tokens(runtime_factory):
    runtime = runtime_factory(_endless_tools())
    runtime.config = replace(runtime.config, max_turn_tool_calls=2)
    runtime.tools.register(tool_schema("echo_tool"), lambda value: value)
    runtime.session.history.append({"role": "user", "content": "loop"})
    assert run_agent_loop(runtime) == "turn_limit"
    assert len(runtime.llm.requests) == 2

    from agent_app.core.turn_budget import TurnBudget
    budget = TurnBudget(10, 10, 1000)
    budget.record_model_call(types.SimpleNamespace(input_tokens=600, output_tokens=500), 10)
    assert budget.exceeded() and budget.tokens == 1100
    budget.reset()
    budget.record_model_call(None, 400)
    assert budget.tokens == 400 and not budget.exceeded()


def test_headless_turns_are_not_paused_by_interactive_limits(runtime_factory):
    runtime = runtime_factory(_endless_tools(5) + [text_response("done")])
    runtime.config = replace(runtime.config, max_turn_model_calls=1, headless=True)
    runtime.tools.register(tool_schema("echo_tool"), lambda value: value)
    runtime.session.history.append({"role": "user", "content": "loop"})
    assert run_agent_loop(runtime) is None
    assert len(runtime.llm.requests) == 6


def test_background_dispatch_respects_the_running_task_limit(runtime_factory):
    runtime = runtime_factory([
        tool_response("bg", "bash", {"command": "sleep 5", "run_in_background": True}),
        text_response(),
    ])
    runtime.config = replace(runtime.config, max_background_tasks=1)
    runtime.background.tasks["bg_0001"] = {"status": "running"}
    runtime.tools.register(tool_schema("bash"), lambda **_kwargs: pytest.fail("dispatched past the limit"))
    runtime.session.history.append({"role": "user", "content": "run"})
    run_agent_loop(runtime)
    result = tool_results(runtime)[-1]
    assert result["is_error"] and "PAMU_MAX_BACKGROUND_TASKS" in result["content"]


def test_turns_make_no_hidden_memory_model_calls(runtime_factory):
    runtime = runtime_factory([text_response()])
    runtime.memory.root.mkdir(parents=True, exist_ok=True)
    (runtime.memory.root / "tabs.md").write_text("Use tabs.\n")
    hidden = []
    runtime.llm.create = lambda **kwargs: hidden.append(kwargs)
    runtime.session.history.append({"role": "user", "content": "please always use tabs"})
    run_agent_loop(runtime)
    assert len(runtime.llm.requests) == 1 and hidden == []
    assert runtime.llm.requests[0]["messages"][-1]["content"] == "please always use tabs"
    assert sorted(path.name for path in runtime.memory.root.iterdir()) == ["tabs.md"]



def test_failed_tool_output_is_marked_as_error(runtime_factory):
    runtime = runtime_factory([
        tool_response("fail-1", "fail_tool", {}),
        text_response("done"),
    ])
    runtime.tools.register(tool_schema("fail_tool"), lambda: "Error: something broke")
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    assert tool_results(runtime)[-1]["is_error"] is True


def multi_tool_response(*calls):
    return types.SimpleNamespace(
        stop_reason="tool_use",
        content=[types.SimpleNamespace(type="tool_use", id=tool_id, name=name, input=tool_input)
                 for tool_id, name, tool_input in calls],
    )


def test_consecutive_read_only_tools_run_concurrently_and_keep_result_order(runtime_factory):
    import threading

    runtime = runtime_factory([
        multi_tool_response(("r1", "read_file", {"path": "a"}), ("r2", "grep", {"pattern": "b"}),
                            ("w1", "write_file", {"path": "c"}), ("r3", "glob", {"pattern": "d"})),
        text_response("done"),
    ])
    barrier = threading.Barrier(2, timeout=5)
    threads = {}

    def reader(name):
        def handler(**kwargs):
            threads[name] = threading.current_thread().name
            if name in ("read_file", "grep"):
                barrier.wait()  # Deadlocks (and times out) unless both run at once.
            return f"{name}:{next(iter(kwargs.values()))}"
        return handler

    for name in ("read_file", "grep", "glob", "write_file"):
        runtime.tools.register(tool_schema(name), reader(name))
    blocked = []
    runtime.hooks.register("PreToolUse", lambda block: blocked.append(block.id) or (
        "Permission denied by user" if block.id == "r3" else None))
    runtime.session.history.append({"role": "user", "content": "run"})

    run_agent_loop(runtime)

    results = tool_results(runtime)
    assert [r["tool_use_id"] for r in results] == ["r1", "r2", "w1", "r3"]
    assert [r["content"] for r in results[:3]] == ["read_file:a", "grep:b", "write_file:c"]
    assert results[3]["is_error"] and results[3]["content"] == "Permission denied by user"
    assert blocked == ["r1", "r2", "w1", "r3"]
    assert threads["read_file"].startswith("pamu-tool") and threads["write_file"] == threading.main_thread().name
