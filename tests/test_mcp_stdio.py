import json
import sys
import textwrap

import pytest

from agent_app.features import mcp
from agent_app.features.mcp_stdio import StdioMCPClient, load_server_configs, server_factories
from agent_app.tools.registry import ToolRegistry

SERVER = textwrap.dedent('''
    import json, sys, time
    print("server log line on stdout", flush=True)
    for raw in sys.stdin:
        message = json.loads(raw)
        method, mid = message.get("method"), message.get("id")
        if mid is None:
            continue
        if method == "initialize":
            result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "tools/list" and not message["params"].get("cursor"):
            result = {"tools": [{"name": "echo", "description": "Echo text", "annotations": {"readOnlyHint": True},
                                 "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}],
                      "nextCursor": "page2"}
        elif method == "tools/list":
            result = {"tools": [{"name": "drop", "description": "Drop table", "inputSchema": {"type": "object"}}]}
        elif method == "tools/call" and message["params"]["name"] == "echo":
            result = {"content": [{"type": "text", "text": "echo:" + message["params"]["arguments"]["text"]}]}
        elif method == "tools/call" and message["params"]["name"] == "slow":
            time.sleep(5)
            result = {}
        else:
            result = {"content": [{"type": "text", "text": "refused"}], "isError": True}
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}), flush=True)
''')


@pytest.fixture
def server_script(tmp_path):
    path = tmp_path / "server.py"
    path.write_text(SERVER)
    return path


def test_stdio_client_discovers_paginated_tools_and_calls_them(server_script, tmp_path):
    client = StdioMCPClient("fake", sys.executable, [str(server_script)], cwd=tmp_path, call_timeout=1)
    try:
        assert [tool["name"] for tool in client.tools] == ["echo", "drop"]
        assert client.tools[0]["annotations"]["readOnly"] is True
        assert client.tools[0]["annotations"]["destructive"] is False
        assert client.tools[1]["annotations"]["destructive"] is True
        assert client.call_tool("echo", {"text": "hi"}) == "echo:hi"
        assert client.call_tool("drop", {}) == "MCP error: refused"
        assert client.call_tool("slow", {}) == "MCP error: MCP server 'fake' timed out on tools/call"
    finally:
        client.close()
    assert client.call_tool("echo", {"text": "x"}).startswith("MCP error:")


def test_configured_server_connects_through_the_connect_tool(server_script, tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {
        "fake": {"command": sys.executable, "args": [str(server_script)]},
        "remote": {"type": "http", "url": "https://example.invalid"},
    }}))
    configs, warning = load_server_configs(config)
    assert list(configs) == ["fake"] and "remote" in warning

    state = mcp.MCPState(servers=server_factories(configs, tmp_path, tmp_path / "logs"))
    registry = ToolRegistry()
    mcp.register_mcp_connection_tool(registry, state)
    tools, handlers = registry.snapshot()
    assert tools[0]["input_schema"]["properties"]["name"]["enum"] == ["fake"]
    try:
        assert handlers["connect_mcp"]("fake").startswith("Connected to MCP server 'fake'. Discovered 2 tools")
        tools, handlers = mcp.snapshot_mcp_tools(state, *registry.snapshot())
        assert handlers["mcp__fake__echo"](text="yo") == "echo:yo"
        assert state.metadata["mcp__fake__drop"]["destructive"] is True
    finally:
        mcp.close_mcp_clients(state)
    assert state.clients == {}


def test_missing_or_broken_configuration(tmp_path):
    assert load_server_configs(tmp_path / "absent.json") == ({}, None)
    (tmp_path / "bad.json").write_text("{")
    assert load_server_configs(tmp_path / "bad.json")[1].startswith("MCP 配置无法读取")
    state = mcp.MCPState(servers=server_factories({"x": {"command": str(tmp_path / "nope"), "args": [], "env": {}}}, tmp_path))
    assert mcp.connect_mcp(state, "x").startswith("Error connecting to MCP server 'x': FileNotFoundError")
    assert "No MCP servers are configured" in mcp.connect_mcp(mcp.MCPState(), "x")
