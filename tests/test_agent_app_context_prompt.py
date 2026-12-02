import copy
from types import SimpleNamespace

from agent_app.config import AppConfig
from agent_app.core.context import append_user_text_blocks, build_context
from agent_app.core.prompt import PromptBuilder


def test_prompt_build_and_cache_are_silent(capsys):
    builder = PromptBuilder()
    context = {'workspace': '/tmp/example', 'current_time': 'fixed'}
    first = builder.build(context)
    assert builder.build(context) == first
    assert capsys.readouterr().out == ''
from agent_app.features.mcp import MCPState
from agent_app.features.memory import MemoryStore
from agent_app.features.skills import SkillState
from agent_app.features.teams.teammates import TeamState
from agent_app.features.todos import format_current_todos
from agent_app.runtime import SessionState
from agent_app.tools.registry import ToolRegistry
from tests.agent_app_fakes import tool_schema


def test_context_uses_runtime_snapshots(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_ID", "test-model")
    config = AppConfig.from_env(tmp_path)
    session = SessionState(
        todos=[{"content": "inspect", "status": "in_progress"}]
    )
    tools = ToolRegistry()
    tools.register(tool_schema("echo_tool"), lambda: "ok")
    tool_schemas, _handlers = tools.snapshot()
    runtime_view = SimpleNamespace(
        config=config,
        session=session,
        skills=SkillState((config.skills_dir,)),
        memory=MemoryStore(
            root=config.memory_dir,
            index_path=config.memory_index,
        ),
        team=TeamState(),
        mcp=MCPState(),
    )
    original_schemas = copy.deepcopy(tool_schemas)
    original_todos = copy.deepcopy(session.todos)

    context = build_context(runtime_view, tool_schemas)

    assert context["workspace"] == str(config.workdir)
    assert context["enabled_tools"] == sorted(context["enabled_tools"])
    assert context["todos"] == format_current_todos(session)
    assert tool_schemas == original_schemas
    assert session.todos == original_todos


def test_prompt_cache_is_instance_owned():
    first = PromptBuilder()
    second = PromptBuilder()

    first_prompt = first.build({"enabled_tools": []})

    assert first.last_key is not None
    assert first.last_prompt == first_prompt
    assert second.last_key is None
    assert second.last_prompt is None
    assert first_prompt == second.build({"enabled_tools": []})
    assert first is not second


def test_append_user_text_blocks_extends_the_latest_user_message():
    messages = [{"role": "user", "content": "existing"}]

    append_user_text_blocks(messages, ["first", "second"])

    assert messages == [{
        "role": "user",
        "content": [
            {"type": "text", "text": "existing"},
            {"type": "text", "text": "first"},
            {"type": "text", "text": "second"},
        ],
    }]


def test_system_prompt_keeps_changing_state_after_the_stable_prefix():
    from agent_app.core.prompt import assemble_system_prompt

    first = assemble_system_prompt({"workspace": "/w", "project_rules": "rules", "todos": "a", "current_time": "t1"})
    second = assemble_system_prompt({"workspace": "/w", "project_rules": "rules", "todos": "b", "current_time": "t2"})

    assert first.stable == second.stable and "rules" in first.stable
    assert "Current session todos:\na" in first.dynamic and "t1" in first.dynamic
    assert str(first) == f"{first.stable}\n\n{first.dynamic}"
