"""Model Context Protocol servers over stdio (newline-delimited JSON-RPC 2.0).

Servers are declared by the user in ``~/.pamu/mcp.json``::

    {"mcpServers": {"github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                               "env": {"GITHUB_TOKEN": "..."}}}}

Only the user-level file is read: a workspace cannot make PamuCode start a
process by shipping its own MCP configuration.
"""

from __future__ import annotations

import atexit
import itertools
import json
import os
import subprocess
import threading
import weakref
from collections.abc import Callable
from pathlib import Path

from ..logging_setup import get_logger

PROTOCOL_VERSION = "2025-06-18"
CONNECT_TIMEOUT = 30.0
CALL_TIMEOUT = 120.0
MAX_RESULT_CHARS = 100_000
LOGGER = get_logger("pamu.mcp")
_LIVE_CLIENTS: weakref.WeakSet = weakref.WeakSet()


class MCPServerError(RuntimeError):
    pass


def _normalized_annotations(tool: dict) -> dict:
    # MCP hints default to the cautious reading: a tool that does not claim to
    # be read-only may be destructive, so it is confirmed before running.
    annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
    read_only = bool(annotations.get("readOnlyHint", False))
    destructive = not read_only and bool(annotations.get("destructiveHint", True))
    return {**annotations, "readOnly": read_only, "destructive": destructive}


def _result_text(result: dict) -> str:
    parts = []
    for item in result.get("content") or []:
        kind = item.get("type") if isinstance(item, dict) else None
        if kind == "text":
            parts.append(str(item.get("text", "")))
        elif kind == "resource":
            resource = item.get("resource") or {}
            parts.append(str(resource.get("text") or f"[resource {resource.get('uri', '')}]"))
        elif kind == "resource_link":
            parts.append(f"[resource {item.get('uri', '')}]")
        elif kind in ("image", "audio"):
            parts.append(f"[{kind} {item.get('mimeType', '')}]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    text = "\n".join(parts) or "(no output)"
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + f"\n... ({len(text) - MAX_RESULT_CHARS} characters omitted)"
    return f"MCP error: {text}" if result.get("isError") else text


class StdioMCPClient:
    """One running MCP server process; ``tools`` and ``call_tool`` match MCPClient."""

    def __init__(self, name: str, command: str, args=(), env=None, cwd: Path | None = None,
                 *, connect_timeout: float = CONNECT_TIMEOUT, call_timeout: float = CALL_TIMEOUT,
                 stderr_path: Path | None = None):
        self.name = name
        self.tools: list[dict] = []
        self.call_timeout = call_timeout
        self._ids = itertools.count(1)
        self._pending: dict[int, dict] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._closed = False
        stderr = subprocess.DEVNULL
        if stderr_path is not None:
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
            stderr = stderr_path.open("ab")
        try:
            # A separate session keeps Ctrl-C in the REPL from killing the server.
            self._process = subprocess.Popen(
                [command, *args], cwd=cwd, env={**os.environ, **(env or {})},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, start_new_session=True,
            )
        finally:
            if stderr is not subprocess.DEVNULL:
                stderr.close()
        _LIVE_CLIENTS.add(self)
        self._reader = threading.Thread(target=self._read_loop, name=f"mcp-{name}", daemon=True)
        self._reader.start()
        try:
            self.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pamucode", "version": "0"},
            }, timeout=connect_timeout)
            self.notify("notifications/initialized")
            self.tools = self._list_tools(connect_timeout)
        except BaseException:
            self.close()
            raise

    def _list_tools(self, timeout: float) -> list[dict]:
        tools, cursor = [], None
        while True:
            result = self.request("tools/list", {"cursor": cursor} if cursor else {}, timeout=timeout)
            for tool in result.get("tools") or []:
                if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                    tools.append({**tool, "annotations": _normalized_annotations(tool)})
            cursor = result.get("nextCursor")
            if not cursor:
                return tools

    def _send(self, message: dict) -> None:
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            if self._closed or self._process.stdin is None:
                raise MCPServerError(f"MCP server '{self.name}' is not running")
            try:
                self._process.stdin.write(data)
                self._process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise MCPServerError(f"MCP server '{self.name}' closed its input") from exc

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})})

    def request(self, method: str, params: dict | None = None, *, timeout: float | None = None) -> dict:
        request_id = next(self._ids)
        slot = {"event": threading.Event()}
        with self._lock:
            self._pending[request_id] = slot
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
            if not slot["event"].wait(self.call_timeout if timeout is None else timeout):
                self._cancel(request_id)
                raise MCPServerError(f"MCP server '{self.name}' timed out on {method}")
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if "error" in slot:
            error = slot["error"]
            message = error.get("message", error) if isinstance(error, dict) else error
            raise MCPServerError(f"{method} failed: {message}")
        result = slot.get("result")
        return result if isinstance(result, dict) else {}

    def _cancel(self, request_id: int) -> None:
        try:
            self.notify("notifications/cancelled", {"requestId": request_id, "reason": "timeout"})
        except MCPServerError:
            pass

    def _answer_server_request(self, message: dict) -> None:
        if message.get("method") == "ping":
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": {}}
        else:
            reply = {"jsonrpc": "2.0", "id": message["id"],
                     "error": {"code": -32601, "message": f"Method not supported: {message.get('method')}"}}
        try:
            self._send(reply)
        except MCPServerError:
            pass

    def _read_loop(self) -> None:
        stream = self._process.stdout
        try:
            for raw in iter(stream.readline, b""):
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue  # Servers sometimes log to stdout; skip non-protocol lines.
                if not isinstance(message, dict):
                    continue
                if "method" in message and "id" in message:
                    self._answer_server_request(message)
                    continue
                with self._lock:
                    slot = self._pending.get(message.get("id"))
                if slot is None:
                    continue
                if "error" in message:
                    slot["error"] = message["error"]
                else:
                    slot["result"] = message.get("result")
                slot["event"].set()
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                pending = list(self._pending.values())
            for slot in pending:
                slot.setdefault("error", {"message": f"MCP server '{self.name}' exited"})
                slot["event"].set()

    def call_tool(self, tool_name: str, args: dict) -> str:
        try:
            return _result_text(self.request("tools/call", {"name": tool_name, "arguments": args}))
        except MCPServerError as exc:
            return f"MCP error: {exc}"

    def close(self) -> None:
        with self._write_lock:
            if self._closed:
                return
            self._closed = True
        process = self._process
        try:
            if process.stdin is not None:
                process.stdin.close()
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        finally:
            if process.stdout is not None:
                process.stdout.close()
        _LIVE_CLIENTS.discard(self)


@atexit.register
def _close_live_clients() -> None:
    for client in list(_LIVE_CLIENTS):
        try:
            client.close()
        except Exception:
            pass


def load_server_configs(path: Path) -> tuple[dict[str, dict], str | None]:
    """Read ``mcpServers`` entries; returns the valid entries and a warning, if any."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as exc:
        return {}, f"MCP 配置无法读取（{path}）：{exc}"
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return {}, f"MCP 配置缺少 mcpServers 对象（{path}）"
    valid, skipped = {}, []
    for name, entry in servers.items():
        command = entry.get("command") if isinstance(entry, dict) else None
        args = entry.get("args", []) if isinstance(entry, dict) else None
        env = entry.get("env", {}) if isinstance(entry, dict) else None
        if (not isinstance(name, str) or not name or not isinstance(command, str) or not command
                or not isinstance(args, list) or not all(isinstance(a, str) for a in args)
                or not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values())
                or entry.get("type", "stdio") != "stdio"):
            skipped.append(str(name))
            continue
        valid[name] = {"command": command, "args": list(args), "env": dict(env)}
    warning = f"MCP 配置中以下服务器无效或不是 stdio 类型，已忽略：{', '.join(skipped)}" if skipped else None
    return valid, warning


def server_factories(configs: dict[str, dict], cwd: Path, logs_dir: Path | None = None) -> dict[str, Callable]:
    def factory(name, entry):
        return lambda: StdioMCPClient(
            name, entry["command"], entry["args"], entry["env"], cwd,
            stderr_path=None if logs_dir is None else logs_dir / f"mcp-{name}.log",
        )
    return {name: factory(name, entry) for name, entry in configs.items()}
