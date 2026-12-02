"""Path-safe builtin tool implementations.

Every operation receives its allowed workspace root explicitly so importing this
module has no dependency on application configuration or process state.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import re
import subprocess
from pathlib import Path

DEFAULT_BASH_TIMEOUT = 120
MAX_BASH_TIMEOUT = 600
BASH_OUTPUT_HEAD = 20000
BASH_OUTPUT_TAIL = 30000
MAX_GREP_RESULTS = 500
DEFAULT_GREP_RESULTS = 200
GREP_LINE_CHARS = 300
GREP_MAX_FILE_BYTES = 2 * 1024 * 1024
GREP_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".pamu", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".ruff_cache", ".mypy_cache", ".tox", "dist", "build",
})

BUILTIN_TOOL_SCHEMAS = [
    {"name": "bash",
     "description": "Run a shell command. If you need the output in the current step, set run_in_background to false. "
                    "For a background command, wait for its result notification before considering another run. "
                    "A non-zero exit status is reported after the output. Prefer grep, glob and read_file for searching and reading files.",
     "input_schema": {"type": "object",
                      "properties": {"command": {"type": "string"}, "run_in_background": {"type": "boolean", "description": "True runs asynchronously; false waits for the result. If omitted, known slow commands may run in the background."},
                                     "timeout": {"type": "integer", "minimum": 1, "maximum": MAX_BASH_TIMEOUT, "description": f"Foreground timeout in seconds (default {DEFAULT_BASH_TIMEOUT}, max {MAX_BASH_TIMEOUT})."}},
                      "required": ["command"]}},
    {"name": "read_file",
     "description": "Read file contents. Each line is prefixed with its 1-based line number and a tab; "
                    "the prefix is not part of the file, so never copy it into edit_file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer", "minimum": 0, "description": "Number of lines to skip."}, "limit": {"type": "integer", "minimum": 1, "maximum": 1000}}, "required": ["path"]}},
    {"name": "write_file", "description": "Write content to a file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    {"name": "edit_file",
     "description": "Replace exact text in a file. old_text must match exactly one place unless replace_all is true; "
                    "include enough surrounding lines to make it unique.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"},
                                                        "replace_all": {"type": "boolean", "description": "Replace every occurrence of old_text."}},
                      "required": ["path", "old_text", "new_text"]}},
    {"name": "glob", "description": "Find files matching a glob pattern.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}},
    {"name": "grep",
     "description": "Search file contents with a Python regular expression. Skips binary files, .git, .pamu and "
                    "dependency or cache directories. Returns path:line:text matches, or matching paths only.",
     "input_schema": {"type": "object",
                      "properties": {"pattern": {"type": "string"},
                                     "path": {"type": "string", "description": "File or directory to search (default: workspace)."},
                                     "glob": {"type": "string", "description": "Only search files whose relative path matches this glob, e.g. **/*.py."},
                                     "case_insensitive": {"type": "boolean"},
                                     "files_only": {"type": "boolean", "description": "Return matching file paths instead of lines."},
                                     "context": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Lines of context around each match."},
                                     "max_results": {"type": "integer", "minimum": 1, "maximum": MAX_GREP_RESULTS}},
                      "required": ["pattern"]}},
    {"name": "load_skill", "description": "Load the content of a skill by name.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "compact",
     "description": "Summarize earlier conversation and continue with compacted context.",
     "input_schema": {"type": "object",
                      "properties": {"focus": {"type": "string"}},
                      "required": []}},
]


def register_builtin_tools(registry, builtin_dependencies) -> None:
    """Register builtins with callbacks supplied by the composition root."""
    for schema in BUILTIN_TOOL_SCHEMAS:
        name = schema["name"]
        handler = None if name == "compact" else builtin_dependencies[name]
        registry.register(schema, handler)


def resolve_tool_cwd(workdir: Path, cwd: str | Path | None = None) -> Path:
    workspace_root = workdir.resolve()
    base = Path(cwd).resolve() if cwd else workspace_root

    if not base.is_relative_to(workspace_root):
        raise ValueError(f"Tool cwd escapes workspace: {cwd}")
    if not base.is_dir():
        raise ValueError(f"Tool cwd does not exist: {base}")
    return base


def safe_path(
    workdir: Path, path: str, cwd: str | Path | None = None, *, policy=None, write=False
) -> Path:
    base = resolve_tool_cwd(workdir, cwd)
    resolved = (base / path).resolve()

    if not resolved.is_relative_to(base):
        raise ValueError(f"Path escapes working directory: {path}")
    if policy is not None:
        policy.check_path(resolved, write=write)
    return resolved


def _clip_output(output: str) -> str:
    if len(output) <= BASH_OUTPUT_HEAD + BASH_OUTPUT_TAIL:
        return output
    omitted = len(output) - BASH_OUTPUT_HEAD - BASH_OUTPUT_TAIL
    return f"{output[:BASH_OUTPUT_HEAD]}\n... ({omitted} characters omitted) ...\n{output[-BASH_OUTPUT_TAIL:]}"


def run_bash(
    workdir: Path,
    command: str,
    run_in_background: bool = False,
    cwd: str | Path | None = None,
    *, executor=None, timeout=DEFAULT_BASH_TIMEOUT, json_output=False,
) -> str:
    try:
        base = resolve_tool_cwd(workdir, cwd)
        from ..security import ExecutionPolicy, ShellExecutor
        if executor is None:
            executor = ShellExecutor(ExecutionPolicy(workdir, Path(__file__).resolve().parents[2]))
        result = executor.run(command, cwd=base, timeout=timeout)
        if json_output:
            import json
            from dataclasses import asdict
            return json.dumps(asdict(result))
        output = _clip_output((result.stdout + result.stderr).strip()) or "(no output)"
        if result.exit_code:
            output += f"\n[exit code {result.exit_code}]"
        return output
    except subprocess.TimeoutExpired:
        if json_output:
            raise
        return f"Error: Timeout ({timeout:g}s)"
    except Exception as exc:
        from ..security import SecurityDenied
        if json_output and isinstance(exc, SecurityDenied):
            raise
        return f"Error: {exc}"


def bash_timeout(requested) -> float:
    """The model-requested foreground timeout, clamped to the allowed range."""
    if isinstance(requested, bool) or not isinstance(requested, (int, float)) or requested <= 0:
        return DEFAULT_BASH_TIMEOUT
    return min(float(requested), MAX_BASH_TIMEOUT)


def run_read(
    workdir: Path,
    path: str,
    offset: int = 0,
    limit: int | None = None,
    cwd: str | Path | None = None,
    *, policy=None,
) -> str:
    try:
        checked = safe_path(workdir, path, cwd=cwd, policy=policy)
        if policy is not None and policy.mode == 'confined':
            from ..security.files import open_regular, read_bounded
            with open_regular(policy, checked) as stream:
                text = read_bounded(stream)
        else:
            text = checked.read_text()
        lines = text.splitlines()
        offset = max(0, offset)
        limit = 1000 if limit is None else max(1, min(limit, 1000))
        end = min(offset + limit, len(lines))
        width = len(str(end)) if end else 1
        result = [f"{number:>{width}}\t{line}" for number, line in enumerate(lines[offset:end], start=offset + 1)]
        if end < len(lines):
            result.append(
                f"... ({len(lines) - end} more lines);continue with offset={end}"
            )
        return "\n".join(result)
    except Exception as exc:
        return f"Error: {exc}"


def run_write(
    workdir: Path, path: str, content: str, cwd: str | Path | None = None, *, policy=None
) -> str:
    try:
        file_path = safe_path(workdir, path, cwd=cwd, policy=policy, write=True)
        if policy is not None and policy.mode == 'confined':
            from ..security.files import open_regular, replace_text
            with open_regular(policy, file_path, write=True, create=True) as stream:
                replace_text(stream, content)
        else:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(content)
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as exc:
        return f"Error: {exc}"


def replace_once_or_all(text: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    """Apply edit_file semantics, raising ValueError for missing or ambiguous text."""
    if not old_text:
        raise ValueError("old_text must not be empty")
    count = text.count(old_text)
    if count == 0:
        raise ValueError("text not found")
    if count > 1 and not replace_all:
        raise ValueError(f"old_text matches {count} places; include more surrounding context or set replace_all")
    return text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1)


def _edit_message(path: str, old_text: str, text: str, replace_all: bool) -> str:
    count = text.count(old_text)
    return f"Edited {path} ({count} replacements)" if replace_all and count > 1 else f"Edited {path}"


def run_edit(
    workdir: Path,
    path: str,
    old_text: str,
    new_text: str,
    cwd: str | Path | None = None,
    *, policy=None, replace_all: bool = False,
) -> str:
    try:
        file_path = safe_path(workdir, path, cwd=cwd, policy=policy, write=True)
        if policy is not None and policy.mode == 'confined':
            from ..security.files import open_regular, read_bounded, replace_text
            with open_regular(policy, file_path, write=True) as stream:
                text = read_bounded(stream)
                try:
                    updated = replace_once_or_all(text, old_text, new_text, replace_all)
                except ValueError as exc:
                    return f"Error: {exc} in {path}"
                replace_text(stream, updated)
            return _edit_message(path, old_text, text, replace_all)
        text = file_path.read_text()
        try:
            updated = replace_once_or_all(text, old_text, new_text, replace_all)
        except ValueError as exc:
            return f"Error: {exc} in {path}"
        file_path.write_text(updated)
        return _edit_message(path, old_text, text, replace_all)
    except Exception as exc:
        return f"Error: {exc}"


def run_glob(workdir: Path, pattern: str, cwd: str | Path | None = None, *, policy=None) -> str:
    try:
        base = resolve_tool_cwd(workdir, cwd)
        results = []
        for match in glob.glob(pattern, root_dir=base):
            path = (base / match).resolve()
            if path.is_relative_to(base):
                if policy is not None:
                    try:
                        policy.check_path(path)
                    except PermissionError:
                        continue
                results.append(match)
        return "\n".join(results) if results else "(no matches)"
    except Exception as exc:
        return f"Error: {exc}"


def _grep_files(target: Path, base: Path, file_glob: str | None):
    if target.is_file():
        yield target
        return
    for root, dirs, files in os.walk(target):
        dirs[:] = sorted(d for d in dirs if d not in GREP_SKIP_DIRS and not d.endswith(".egg-info"))
        for name in sorted(files):
            path = Path(root) / name
            if file_glob:
                relative = path.relative_to(base).as_posix()
                if not (fnmatch.fnmatch(relative, file_glob) or fnmatch.fnmatch(name, file_glob)
                        or file_glob.startswith("**/") and fnmatch.fnmatch(relative, file_glob[3:])):
                    continue
            yield path


def _grep_text(path: Path, policy) -> str | None:
    if policy is not None and policy.mode == 'confined':
        from ..security.files import open_regular, read_bounded
        with open_regular(policy, path) as stream:
            text = read_bounded(stream)
        return None if "\0" in text[:4096] else text
    if path.is_symlink() or path.stat().st_size > GREP_MAX_FILE_BYTES:
        return None
    data = path.read_bytes()
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8", errors="replace")


def run_grep(
    workdir: Path,
    pattern: str,
    path: str = ".",
    glob: str | None = None,
    case_insensitive: bool = False,
    files_only: bool = False,
    context: int = 0,
    max_results: int = DEFAULT_GREP_RESULTS,
    cwd: str | Path | None = None,
    *, policy=None,
) -> str:
    try:
        base = resolve_tool_cwd(workdir, cwd)
        target = safe_path(workdir, path or ".", cwd=cwd, policy=policy)
        if not target.exists():
            return f"Error: path does not exist: {path}"
        try:
            regex = re.compile(pattern, re.IGNORECASE if case_insensitive else 0)
        except re.error as exc:
            return f"Error: invalid regular expression: {exc}"
        limit = max(1, min(int(max_results), MAX_GREP_RESULTS))
        context = max(0, min(int(context), 10))
        output: list[str] = []
        matches = 0
        truncated = False
        for file_path in _grep_files(target, base, glob):
            if matches >= limit:
                truncated = True
                break
            resolved = file_path.resolve()
            if not resolved.is_relative_to(base):
                continue
            try:
                if policy is not None:
                    policy.check_path(resolved)
                text = _grep_text(file_path, policy)
            except (OSError, ValueError, PermissionError):
                continue
            if text is None:
                continue
            relative = file_path.relative_to(base).as_posix()
            if files_only:
                if regex.search(text):
                    output.append(relative)
                    matches += 1
                continue
            lines = text.splitlines()
            shown = -1
            for index, line in enumerate(lines):
                if not regex.search(line):
                    continue
                if matches >= limit:
                    truncated = True
                    break
                matches += 1
                start = max(shown + 1, index - context)
                if context and output and start > shown + 1:
                    output.append("--")
                for number in range(start, min(len(lines), index + context + 1)):
                    if number <= shown:
                        continue
                    separator = ":" if number == index or regex.search(lines[number]) else "-"
                    output.append(f"{relative}{separator}{number + 1}{separator}{lines[number][:GREP_LINE_CHARS]}")
                    shown = number
        if not output:
            return "(no matches)"
        if truncated:
            output.append(f"... (stopped after {limit} matches; narrow the pattern, path or glob)")
        return "\n".join(output)
    except Exception as exc:
        return f"Error: {exc}"
