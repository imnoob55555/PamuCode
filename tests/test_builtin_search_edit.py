import types

from agent_app.security import ExecutionPolicy
from agent_app.tools import builtin
from agent_app.tools.executor import is_error_output
from agent_app.tools.hooks import make_diff_preview_hook


def test_read_numbers_lines_from_offset(tmp_path):
    (tmp_path / "a.txt").write_text("\n".join(f"line{i}" for i in range(1, 13)))

    assert builtin.run_read(tmp_path, "a.txt", offset=9, limit=2) == (
        "10\tline10\n11\tline11\n... (1 more lines);continue with offset=11"
    )


def test_edit_rejects_ambiguous_text_unless_replace_all(tmp_path):
    path = tmp_path / "a.py"
    path.write_text("x = 1\nx = 1\n")

    assert builtin.run_edit(tmp_path, "a.py", "x = 1", "x = 2") == (
        "Error: old_text matches 2 places; include more surrounding context or set replace_all in a.py"
    )
    assert path.read_text() == "x = 1\nx = 1\n"
    assert builtin.run_edit(tmp_path, "a.py", "x = 1", "x = 2", replace_all=True) == "Edited a.py (2 replacements)"
    assert path.read_text() == "x = 2\nx = 2\n"
    assert builtin.run_edit(tmp_path, "a.py", "missing", "y") == "Error: text not found in a.py"
    assert builtin.run_edit(tmp_path, "a.py", "", "y").startswith("Error: old_text must not be empty")


def test_confined_edit_rejects_ambiguous_text(tmp_path):
    policy = ExecutionPolicy(tmp_path, tmp_path / "install", mode="confined")
    builtin.run_write(tmp_path, "a.txt", "same same", policy=policy)

    assert "matches 2 places" in builtin.run_edit(tmp_path, "a.txt", "same", "new", policy=policy)
    assert builtin.run_edit(tmp_path, "a.txt", "same", "new", policy=policy, replace_all=True).startswith("Edited")
    assert (tmp_path / "a.txt").read_text() == "new new"


def test_diff_preview_skips_ambiguous_edit_without_prompting(tmp_path):
    (tmp_path / "a.py").write_text("x\nx\n")
    asked = []
    hook = make_diff_preview_hook(tmp_path, lambda prompt: asked.append(prompt) or "y")
    block = types.SimpleNamespace(name="edit_file", input={"path": "a.py", "old_text": "x", "new_text": "y"})

    assert hook(block) is None and asked == []


def test_grep_finds_lines_with_context_and_skips_generated_dirs(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("one\ndef target():\n    pass\n")
    (tmp_path / "src" / "b.txt").write_text("target in text\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.py").write_text("def target(): ...\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("target\n")
    (tmp_path / "blob.bin").write_bytes(b"target\0binary")

    assert builtin.run_grep(tmp_path, r"def target") == "src/a.py:2:def target():"
    assert builtin.run_grep(tmp_path, "TARGET", case_insensitive=True, files_only=True) == "src/a.py\nsrc/b.txt"
    assert builtin.run_grep(tmp_path, "target", glob="**/*.py", context=1) == (
        "src/a.py-1-one\nsrc/a.py:2:def target():\nsrc/a.py-3-    pass"
    )
    assert builtin.run_grep(tmp_path, "target", path="src/b.txt") == "src/b.txt:1:target in text"
    assert builtin.run_grep(tmp_path, "absent") == "(no matches)"
    assert builtin.run_grep(tmp_path, "(").startswith("Error: invalid regular expression")
    assert builtin.run_grep(tmp_path, "x", path="../").startswith("Error:")


def test_grep_stops_at_max_results(tmp_path):
    (tmp_path / "a.txt").write_text("hit\n" * 5)

    output = builtin.run_grep(tmp_path, "hit", max_results=2)

    assert output.splitlines() == [
        "a.txt:1:hit", "a.txt:2:hit", "... (stopped after 2 matches; narrow the pattern, path or glob)",
    ]


def test_grep_skips_protected_paths(tmp_path):
    policy = ExecutionPolicy(tmp_path, tmp_path / "install")
    (tmp_path / ".env").write_text("SECRET=target\n")
    (tmp_path / "a.txt").write_text("target\n")

    assert builtin.run_grep(tmp_path, "target", policy=policy) == "a.txt:1:target"


def test_bash_reports_exit_code_and_keeps_output_tail():
    class Executor:
        def __init__(self, stdout, code):
            self.result = types.SimpleNamespace(stdout=stdout, stderr="", exit_code=code)

        def run(self, command, *, cwd, timeout):
            return self.result

    from pathlib import Path
    root = Path.cwd()
    assert builtin.run_bash(root, "false", executor=Executor("", 1)) == "(no output)\n[exit code 1]"
    long = "a" * 60000 + "TAIL"
    output = builtin.run_bash(root, "x", executor=Executor(long, 0))
    assert output.endswith("TAIL") and "characters omitted" in output
    assert len(output) < 51000


def test_bash_timeout_is_clamped():
    assert builtin.bash_timeout(None) == builtin.DEFAULT_BASH_TIMEOUT
    assert builtin.bash_timeout(True) == builtin.DEFAULT_BASH_TIMEOUT
    assert builtin.bash_timeout(5) == 5
    assert builtin.bash_timeout(10_000) == builtin.MAX_BASH_TIMEOUT


def test_error_output_detection():
    assert is_error_output("Error: boom")
    assert is_error_output("Permission denied by user")
    assert is_error_output("out\n[exit code 2]")
    assert not is_error_output("fine")
    assert not is_error_output("mentions [exit code 2] mid-text\nmore")
