from dataclasses import replace

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from agent_app import cli, terminal
from agent_app.bootstrap import build_runtime
from agent_app.config import AppConfig
from agent_app.features.rewind import plan_rewind, rewind_points
from tests.agent_app_fakes import FakeAdapter, text_response, tool_response


class UI:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.titles = []
        self.choices = []
        self.notices = []
        self.draft = ""

    def choose(self, title, choices):
        self.titles.append(title)
        self.choices.append(choices)
        return self.answers.pop(0)

    def notify(self, message):
        self.notices.append(message)


def write(tool_id, path, content):
    return tool_response(tool_id, "write_file", {"path": path, "content": content})


@pytest.fixture
def runtime(tmp_path):
    config = replace(AppConfig.from_env(tmp_path, environ={"MODEL_ID": "m"}), headless=True)
    adapter = FakeAdapter([
        write("w1", "a.txt", "one"), text_response("done 1"),
        tool_response("t2", "todo_write", {"todos": [{"content": "step", "status": "in_progress"}]}),
        write("w2", "a.txt", "two"), write("w3", "b.txt", "new"), text_response("done 2"),
        text_response("done 3"),
    ])
    runtime = build_runtime(config, None, adapter=adapter)
    for prompt in ("first", "second", "third"):
        cli.run_agent_turn(runtime, prompt)
    yield runtime
    runtime.sessions.close()


def saved_history(runtime):
    return runtime.sessions.store.load(runtime.sessions.session_id)["history"]


def test_points_are_real_user_messages_newest_first(runtime):
    runtime.session.history.append({"role": "user", "_pamu_source": "system", "content": "[用户执行了 /undo] x"})
    runtime.session.history.append({"role": "user", "content": "<reminder> Update your todos.</reminder>"})
    points = rewind_points(runtime.session.history)
    assert [point.text for point in points] == ["third", "second", "first"]
    assert all(point.id for point in points) and not points[0].untracked
    assert points[2].index == 0


def test_points_never_leave_a_tool_call_without_its_result():
    history = [
        {"role": "user", "content": "go", "_pamu_id": "a"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "x", "name": "bash", "input": {}}]},
        {"role": "user", "content": "typed while the call was open", "_pamu_id": "b"},
        {"role": "user", "content": "legacy"},
    ]
    points = rewind_points(history)
    assert [point.text for point in points] == ["legacy", "go"]
    assert points[1].later_ids == ("b", "a") and points[1].untracked


def test_rewinding_conversation_and_files_restores_the_earlier_state(runtime, capsys):
    ui = UI("1", "both")
    cli.handle_slash_command(runtime, "/rewind", ui=ui)
    assert [label for _, label in ui.choices[0]] == ["third", "second（改了 2 个文件）", "first（改了 1 个文件）"]
    assert "a.txt、b.txt" in ui.titles[1]
    assert [key for key, _ in ui.choices[1]] == ["both", "conversation", "files", "cancel"]
    assert (runtime.config.workdir / "a.txt").read_text() == "one"
    assert not (runtime.config.workdir / "b.txt").exists()
    assert prompts(runtime) == ["first"]
    assert runtime.session.history[-1]["role"] == "assistant" and len(runtime.session.history) == 4
    assert runtime.session.todos == []
    assert runtime.session.context_state["current_request"]["text"] == "first"
    assert "turn_todos" not in runtime.session.context_state
    assert saved_history(runtime) == cli_encoded(runtime)
    assert [turn.name for turn in runtime.checkpoints.turns()] == [runtime.session.history[0]["_pamu_id"]]
    assert ui.draft == "second"
    out = capsys.readouterr().out
    assert "已回滚到「second」之前" in out and "已恢复：a.txt、b.txt" in out


def prompts(runtime):
    return [point.text for point in reversed(rewind_points(runtime.session.history))]


def cli_encoded(runtime):
    from agent_app.features.session_codec import encode_history
    return encode_history(runtime.session.history)


def test_rewinding_only_the_conversation_keeps_files_and_tells_the_model(runtime):
    ui = UI("0", "conversation")
    cli.handle_slash_command(runtime, "/rewind", ui=ui)
    assert (runtime.config.workdir / "a.txt").read_text() == "two"
    assert prompts(runtime) == ["first", "second"]
    assert runtime.session.history[-1]["role"] == "assistant"
    assert ui.draft == "third"
    assert len(runtime.checkpoints.turns()) == 2


def test_conversation_only_rewind_past_file_changes_adds_a_note(runtime):
    cli.handle_slash_command(runtime, "/rewind", ui=UI("1", "conversation"))
    note = runtime.session.history[-1]
    assert note["_pamu_source"] == "system"
    assert "write_file" in note["content"] and "没有撤销" in note["content"]
    assert (runtime.config.workdir / "b.txt").read_text() == "new"
    assert runtime.session.todos == []


def test_rewinding_only_files_keeps_the_conversation(runtime, capsys):
    before = len(runtime.session.history)
    ui = UI("1", "files")
    cli.handle_slash_command(runtime, "/rewind", ui=ui)
    assert (runtime.config.workdir / "a.txt").read_text() == "one"
    assert len(runtime.session.history) == before + 1
    assert runtime.session.history[-1]["content"].startswith("[用户执行了 /rewind] 以下文件已恢复到消息「second」之前的状态")
    assert runtime.session.todos == [{"content": "step", "status": "in_progress"}]
    assert ui.draft == ""
    assert "已恢复文件。" in capsys.readouterr().out


def test_todos_return_to_what_the_turn_started_with(runtime):
    cli.handle_slash_command(runtime, "/rewind", ui=UI("0", "conversation"))
    assert runtime.session.todos == [{"content": "step", "status": "in_progress"}]


def test_rewind_warns_before_overwriting_later_edits(runtime):
    (runtime.config.workdir / "a.txt").write_text("by hand")
    ui = UI("1", "cancel")
    cli.handle_slash_command(runtime, "/rewind", ui=ui)
    assert "a.txt 在那之后又被修改过" in ui.titles[1]
    assert ui.notices == ["已取消回滚。"]
    assert (runtime.config.workdir / "a.txt").read_text() == "by hand"
    assert prompts(runtime) == ["first", "second", "third"]


def test_rewind_without_file_changes_offers_only_the_conversation(runtime):
    ui = UI("0", None)
    cli.handle_slash_command(runtime, "/rewind", ui=ui)
    assert [key for key, _ in ui.choices[1]] == ["conversation", "cancel"]
    assert ui.notices == ["已取消回滚。"]


def test_rewind_flags_side_effects_it_cannot_undo(runtime):
    history = runtime.session.history
    history[-1:-1] = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "sh", "name": "bash", "input": {"command": "rm x"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "sh", "content": "ok"}]},
    ]
    plan = plan_rewind(runtime, rewind_points(history)[0])
    assert plan.side_effects == ("bash",) and plan.files == ()
    ui = UI("0", "conversation")
    cli.handle_slash_command(runtime, "/rewind", ui=ui)
    assert "bash，它们造成的改动不会被撤销" in ui.titles[1]
    assert "bash 造成的改动没有撤销" in runtime.session.history[-1]["content"]


def test_rewind_needs_an_interactive_terminal_and_a_message(runtime, capsys, tmp_path):
    cli.handle_slash_command(runtime, "/rewind")
    assert "请在交互终端使用 /rewind" in capsys.readouterr().out
    runtime.session.history.clear()
    ui = UI()
    cli.handle_slash_command(runtime, "/rewind", ui=ui)
    assert ui.notices == ["没有可以回滚的消息。"]


def test_confined_rewind_only_touches_the_conversation(tmp_path):
    config = replace(AppConfig.from_env(tmp_path, environ={"MODEL_ID": "m"}), headless=True, sandbox_mode="confined")
    runtime = build_runtime(config, None, adapter=FakeAdapter([text_response("a"), text_response("b")]))
    try:
        cli.run_agent_turn(runtime, "first")
        cli.run_agent_turn(runtime, "second")
        ui = UI("0", "conversation")
        cli.handle_slash_command(runtime, "/rewind", ui=ui)
        assert [key for key, _ in ui.choices[1]] == ["conversation", "cancel"]
        assert prompts(runtime) == ["first"] and len(runtime.session.history) == 2
    finally:
        runtime.sessions.close()


def test_double_escape_on_an_empty_prompt_opens_rewind():
    with create_pipe_input() as pipe:
        ui = terminal.TerminalUI(input=pipe, output=DummyOutput())
        pipe.send_text("\x1b")
        pipe.send_text("\x1b")
        assert ui.prompt() == "/rewind"
        assert ui.history.get_strings() == []


def test_draft_is_prefilled_once():
    with create_pipe_input() as pipe:
        ui = terminal.TerminalUI(input=pipe, output=DummyOutput())
        ui.draft = "second"
        pipe.send_text(" edited\r")
        assert ui.prompt() == "second edited"
        pipe.send_text("next\r")
        assert ui.prompt() == "next"


def test_a_failed_file_restore_leaves_the_conversation_alone(runtime, monkeypatch):
    before = list(runtime.session.history)
    def fail(*_):
        raise PermissionError("read-only")
    monkeypatch.setattr(runtime.checkpoints, "restore", fail)
    ui = UI("1", "both")
    cli.handle_slash_command(runtime, "/rewind", ui=ui)
    assert ui.notices == ["恢复文件失败，对话保持不变：read-only"]
    assert runtime.session.history == before and ui.draft == ""


def test_turn_ids_and_todo_snapshots_survive_resuming(runtime):
    from agent_app.features.session_codec import decode_history
    saved = runtime.sessions.store.load(runtime.sessions.session_id)
    points = rewind_points(decode_history(saved["history"]))
    assert [point.id for point in points] == [point.id for point in rewind_points(runtime.session.history)]
    assert list(saved["context_state"]["turn_todos"]) == [points[0].id]
