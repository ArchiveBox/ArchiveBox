#!/usr/bin/env python3
"""Tests for the ArchiveBox MCP server and CLI entry point."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from archivebox.mcp.server import MCPServer, PUBLIC_TOOLS
from archivebox.tests.conftest import run_archivebox_cmd


pytestmark = pytest.mark.django_db(transaction=True)


def test_mcp_help_runs_successfully(tmp_path):
    """The mcp command should be registered and expose help."""

    result = run_archivebox_cmd(["mcp", "--help"])

    assert result.returncode == 0
    assert "mcp" in result.stdout.lower()


def test_mcp_stdio_handles_handshake_notification_and_ping(initialized_archive):
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "archivebox-test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
    ]
    result = run_archivebox_cmd(
        ["mcp"],
        cwd=initialized_archive,
        input="".join(json.dumps(request) + "\n" for request in requests),
        default_cli_env=True,
    )
    responses = [json.loads(line) for line in result.stdout.splitlines()]

    assert result.returncode == 0
    assert [response["id"] for response in responses] == [1, 2]
    assert responses[0]["result"]["protocolVersion"] == "2025-11-25"
    assert responses[1]["result"] == {}


def test_mcp_exposes_local_and_remote_tools():
    tools = MCPServer().handle_tools_list({})["tools"]
    tools_by_name = {tool["name"]: tool for tool in tools}

    assert set(tools_by_name) == {
        "help",
        "api",
        "servers",
        "add",
        "search",
        "crawl",
        "snapshot",
        "archiveresult",
        "folder",
        "importer",
        "shell",
    }
    assert len(tools) == 11
    assert all("outputSchema" in tool for tool in tools)

    crawl_schema = tools_by_name["crawl"]["inputSchema"]
    assert crawl_schema["properties"]["action"]["enum"] == ["create", "delete", "list", "update"]
    assert crawl_schema["properties"]["urls"]["type"] == "array"
    assert crawl_schema["properties"]["records"]["type"] == "array"
    assert tools_by_name["search"]["annotations"]["readOnlyHint"] is True
    assert tools_by_name["shell"]["inputSchema"]["required"] == ["code"]
    assert tools_by_name["shell"]["annotations"]["destructiveHint"] is True


def test_mcp_crawl_create_returns_structured_json(initialized_archive):
    os.chdir(initialized_archive)
    result = MCPServer().handle_tools_call(
        {
            "name": "crawl",
            "arguments": {
                "action": "create",
                "urls": ["https://mcp-test.example.com/"],
                "depth": 1,
                "tag": "mcp-test",
            },
        },
    )

    assert result["isError"] is False, result
    assert result["structuredContent"]["success"] is True
    assert result["structuredContent"]["error"] is None
    assert result["structuredContent"]["command"] == "archivebox crawl create"
    assert result["structuredContent"]["exitCode"] == 0
    assert result["structuredContent"]["records"][0]["urls"] == "https://mcp-test.example.com/"
    assert result["structuredContent"]["records"][0]["max_depth"] == 1
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_mcp_snapshot_update_accepts_records_without_a_jsonl_pipeline(initialized_archive):
    os.chdir(initialized_archive)
    server = MCPServer()
    created = server.handle_tools_call(
        {
            "name": "snapshot",
            "arguments": {
                "action": "create",
                "urls": ["https://mcp-update.example.com/"],
            },
        },
    )
    assert created["isError"] is False, created
    snapshot = created["structuredContent"]["records"][0]

    updated = server.handle_tools_call(
        {
            "name": "snapshot",
            "arguments": {
                "action": "update",
                "records": [{"id": snapshot["id"]}],
                "tag": "updated-through-mcp",
            },
        },
    )

    assert updated["isError"] is False
    assert updated["structuredContent"]["records"][0]["id"] == snapshot["id"]
    assert "updated-through-mcp" in updated["structuredContent"]["records"][0]["tags"]


def test_mcp_cli_errors_are_structured_for_agents(initialized_archive):
    os.chdir(initialized_archive)
    result = MCPServer().handle_tools_call(
        {
            "name": "crawl",
            "arguments": {"action": "create"},
        },
    )

    assert result["isError"] is True
    assert result["structuredContent"]["success"] is False
    assert result["structuredContent"]["exitCode"] == 1
    assert "No URLs provided" in result["structuredContent"]["error"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_mcp_invalid_action_is_a_protocol_error():
    response = MCPServer().handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "crawl", "arguments": {"action": "bogus"}},
        },
    )

    assert response is not None
    assert response["error"]["code"] == -32602
    assert response is not None
    assert "Choose one of: create, delete, list, update" in response["error"]["message"]


def test_mcp_shell_runs_python_through_archivebox_shell(initialized_archive):
    os.chdir(initialized_archive)
    result = MCPServer().handle_tools_call(
        {
            "name": "shell",
            "arguments": {
                "code": "from archivebox.core.models import Snapshot; print(f'shell_ok={Snapshot.objects.count() >= 0}')",
            },
        },
    )

    assert result["isError"] is False, result
    assert result["structuredContent"]["command"] == "archivebox shell"
    assert result["structuredContent"]["stdout"] == "shell_ok=True\n"


@pytest.mark.parametrize("client", ["chatgpt", "claude", "desktop"])
def test_mcp_plugin_uses_selected_collection(client, initialized_archive):
    """Launch the installed command from outside the collection, as desktop clients do."""
    root = Path(__file__).resolve().parents[2]
    if client == "desktop":
        plugin = root / "archivebox/mcp/plugin"
        config = json.loads((plugin / "manifest.json").read_text())["server"]["mcp_config"]
    else:
        market = ".agents/plugins" if client == "chatgpt" else ".claude-plugin"
        entries = json.loads((root / market / "marketplace.json").read_text())["plugins"]
        source = next(entry["source"] for entry in entries if entry["name"] == "archivebox")
        plugin = root / (source["path"] if client == "chatgpt" else source)
        manifest = "mcp.json" if client == "chatgpt" else ".claude-plugin/plugin.json"
        config = json.loads((plugin / manifest).read_text())["mcpServers"]["archivebox"]

    # A space in a real collection path catches shell interpolation and quoting mistakes.
    collection = initialized_archive.rename(initialized_archive.with_name(initialized_archive.name + " data"))
    key = {"chatgpt": "PLUGIN_ROOT", "claude": "CLAUDE_PLUGIN_ROOT", "desktop": "__dirname"}[client]
    args = [arg.replace("${" + key + "}", str(plugin)) for arg in config["args"]]
    env = {"ARCHIVEBOX_DATA_DIR": str(collection)}
    if client == "desktop":
        options = {"${user_config.data_dir}": str(collection), "${user_config.binary}": "archivebox"}
        env = {key: options[value] for key, value in config["env"].items()}
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "folder", "arguments": {"action": "create", "name": "Research"}},
        },
    ]
    result = subprocess.run(
        [config["command"], *args],
        cwd=collection.parent,
        env={**os.environ, **env},
        input="".join(json.dumps(item) + "\n" for item in requests),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    init, inventory, created = map(json.loads, result.stdout.splitlines())
    assert init["result"]["serverInfo"]["name"] == "archivebox-mcp"
    assert {tool["name"] for tool in inventory["result"]["tools"]} == set(PUBLIC_TOOLS) | {"help", "servers", "api"}
    assert created["result"]["structuredContent"]["success"]
    folders = run_archivebox_cmd(["folder", "list"], cwd=collection, check=True)
    assert "Research" in folders.stdout


def test_mcp_help_discovers_commands_actions_and_api(initialized_archive):
    os.chdir(initialized_archive)
    server = MCPServer()
    instructions = server.handle_initialize({})["instructions"]
    assert "help" in instructions and "/docs/" in instructions and "https://archivebox.io" in instructions

    def help_for(command=""):
        result = server.handle_tools_call({"name": "help", "arguments": {"command": command}})
        assert result["isError"] is False
        return result["structuredContent"]

    overview = help_for()["stdout"]
    assert all(name in overview for name in server.cli_group.all_subcommands)
    assert "/api/v1/docs" in overview and "/admin/" in overview
    assert "move-snapshots" in help_for("folder")["stdout"]
    assert "--limit" in help_for("archivebox snapshot list --help")["stdout"]
    schema = help_for("importer action")["records"][0]["inputSchema"]
    assert set(schema["required"]) == {"source_id", "operation", "action"}
    assert schema["properties"]["action"]["enum"] == ["action"]
    assert "pause" in schema["properties"]["operation"]["enum"]
    assert "settings" not in schema["properties"]
    assert help_for("shell")["records"][0]["inputSchema"]["required"] == ["code"]
    assert "archivebox persona" in help_for("persona")["stdout"]
    assert "/api/v1/core/" in help_for("/api/v1/")["stdout"]
    assert "/api/v1/core/snapshots" in help_for("/api/v1/core/")["stdout"]
    assert "get" in help_for("/api/v1/core/snapshots")["records"][0]

    # Discovery must never invoke callbacks, even for destructive commands or extra arguments.
    assert "delete" in help_for("folder delete")["stdout"]
    with pytest.raises(ValueError, match="folder create"):
        help_for("folder create --name Research")
    assert "Research" not in run_archivebox_cmd(["folder", "list"], cwd=initialized_archive, check=True).stdout


def test_mcp_remote_servers(tmp_path, free_tcp_port_factory):
    """Use two independent ArchiveBox servers and two addresses for the first."""
    from contextlib import ExitStack

    import requests

    from archivebox.tests.conftest import create_admin_and_token, stop_archivebox_process, wait_for_log

    os.environ["HOME"] = str(tmp_path)
    mcp = MCPServer(remote_only=True)
    assert {tool["name"] for tool in mcp.get_public_tool_definitions()} == {"help", "api", "servers"}
    with pytest.raises(ValueError, match="Unknown tool"):
        mcp.handle_tools_call({"name": "shell", "arguments": {"code": "print(1)"}})
    setup = mcp.handle_tools_call({"name": "servers"})["structuredContent"]["stdout"].split()[-1]
    page = requests.get(setup, timeout=5)
    assert page.ok and "Scan QR code" in page.text
    headers = {"Origin": setup.rsplit("/", 2)[0]}
    names = ["Reading", "Projects"]
    with ExitStack() as stack:
        for name in names:
            collection = tmp_path / name
            collection.mkdir()
            run_archivebox_cmd(["init", "--quick"], cwd=collection, check=True)
            token = create_admin_and_token(collection)
            port = free_tcp_port_factory()
            log_path = collection / "server.log"
            log = stack.enter_context(log_path.open("w"))
            proc = run_archivebox_cmd(
                ["manage", "runserver", f"127.0.0.1:{port}", "--noreload"],
                cwd=collection,
                env={"SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay"},
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                wait=False,
            )
            stack.callback(stop_archivebox_process, proc)
            wait_for_log(log_path, "Listening on TCP")
            addresses = [f"http://127.0.0.1:{port}"]
            if name == "Reading":
                addresses.append(f"http://localhost:{port}")
            connection = requests.post(setup + "servers", headers=headers, json={"discover": addresses}, timeout=10)
            assert connection.ok, connection.text
            assert connection.json()["addresses"] == addresses
            credentials = {"token": token} if name == "Reading" else {"username": "apitestadmin", "password": "testpass123"}
            saved = requests.post(setup + "servers", headers=headers, json={**connection.json(), "name": name, **credentials}, timeout=10)
            assert saved.ok and token not in saved.text
            assert token not in json.dumps(mcp.handle_tools_call({"name": "servers"}))

        args = {"servers": names, "path": "/api/v1/core/folders", "method": "POST", "body": {"name": "Research"}}
        request = {"name": "api", "arguments": args}
        result = mcp.handle_tools_call(request)
        assert not result["isError"], result
        rows = result["structuredContent"]["records"]
        assert [row["server"] for row in rows] == names
        assert len({row["result"]["id"] for row in rows}) == 2
        assert all(row["result"]["name"] == "Research" for row in rows)
        for name in names:
            folders = run_archivebox_cmd(["folder", "list"], cwd=tmp_path / name, check=True)
            assert folders.stdout.count("Research") == 1
        with pytest.raises(ValueError, match="once"):
            mcp.handle_tools_call({"name": "api", "arguments": {**args, "servers": names * 2}})
        with pytest.raises(ValueError, match="collection endpoint"):
            mcp.handle_tools_call({"name": "api", "arguments": {**args, "path": "/api/v1/auth/browser_session"}})
