#!/usr/bin/env python3
"""Tests for the ArchiveBox MCP server and CLI entry point."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from archivebox.mcp.server import MCPServer, PUBLIC_TOOLS
from archivebox.tests.conftest import create_admin_and_token, run_archivebox_cmd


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
        "list",
        "api",
        "config_search",
        "config_set",
        "agent",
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
    assert len(tools) == 15
    assert all(tool["annotations"]["title"] for tool in tools)
    for tool in ("crawl", "folder", "snapshot", "importer", "archiveresult", "shell"):
        assert tools_by_name[tool]["annotations"]["destructiveHint"]
        assert not tools_by_name[tool]["annotations"]["readOnlyHint"]
    assert tools_by_name["shell"]["annotations"]["openWorldHint"]
    assert all("outputSchema" in tool for tool in tools)

    for tool in ("help", "list", "servers", "config_search"):
        assert tools_by_name[tool]["annotations"]["readOnlyHint"]
        assert tools_by_name[tool]["annotations"]["idempotentHint"]
    assert tools_by_name["config_search"]["inputSchema"]["additionalProperties"] is False
    assert not tools_by_name["config_set"]["annotations"]["readOnlyHint"]
    assert tools_by_name["config_set"]["inputSchema"]["required"] == ["key", "value"]
    assert not tools_by_name["api"]["annotations"]["readOnlyHint"]
    assert set(tools_by_name["help"]["inputSchema"]["properties"]) == {"command"}
    for name in ("list", "api", "config_search", "config_set", "agent"):
        schema = tools_by_name[name]["inputSchema"]
        assert schema["properties"]["server"]["description"] == "Server URL" and "server" not in schema["required"]
        assert not {"servers", "query", "body", "path_params", "patch"}.intersection(schema["properties"])
    crawl_schema = tools_by_name["crawl"]["inputSchema"]
    assert crawl_schema["properties"]["action"]["enum"] == ["create", "delete", "list", "update"]
    assert crawl_schema["properties"]["urls"]["type"] == "array"
    assert crawl_schema["properties"]["records"]["type"] == "array"
    assert tools_by_name["search"]["annotations"]["readOnlyHint"] is True
    assert tools_by_name["shell"]["inputSchema"]["required"] == ["code"]
    assert tools_by_name["shell"]["annotations"]["destructiveHint"] is True


def test_mcp_crawl_create_returns_structured_json(initialized_archive, api_token):
    os.chdir(initialized_archive)
    result = MCPServer(api_key=api_token.token).handle_tools_call(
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


def test_mcp_snapshot_update_accepts_records_without_a_jsonl_pipeline(initialized_archive, api_token):
    os.chdir(initialized_archive)
    server = MCPServer(api_key=api_token.token)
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


def test_mcp_cli_errors_are_structured_for_agents(initialized_archive, api_token):
    os.chdir(initialized_archive)
    result = MCPServer(api_key=api_token.token).handle_tools_call(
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


def test_mcp_invalid_action_is_a_protocol_error(api_token):
    response = MCPServer(api_key=api_token.token).handle_request(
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


def test_mcp_shell_runs_python_through_archivebox_shell(initialized_archive, api_token):
    os.chdir(initialized_archive)
    result = MCPServer(api_key=api_token.token).handle_tools_call(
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


def test_mcp_plugin_bootstraps_without_archivebox(tmp_path):
    """A GUI host can start the plugin with only OS utilities and a fresh home."""
    root = Path(__file__).resolve().parents[1] / "mcp"
    for market in (".agents/plugins", ".claude-plugin"):
        assert not (root.parents[1] / market / "marketplace.json").exists()
    plugin = root / json.loads((root / ".agents/plugins/marketplace.json").read_text())["plugins"][0]["source"]["path"]
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "servers"}},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "ui://archivebox/servers.html"}},
    ]
    result = subprocess.run(
        ["/bin/sh", str(plugin / "archivebox.sh")],
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        input="".join(json.dumps(item) + "\n" for item in messages),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    init, inventory, setup, resources, page = map(json.loads, result.stdout.splitlines())
    assert "resources" in init["result"]["capabilities"]
    servers = next(tool for tool in inventory["result"]["tools"] if tool["name"] == "servers")
    resource = resources["result"]["resources"][0]
    assert resource["uri"] == servers["_meta"]["ui"]["resourceUri"]
    content = page["result"]["contents"][0]
    assert content["uri"] == resource["uri"]
    assert content["mimeType"] == "text/html;profile=mcp-app"
    assert "ui/notifications/tool-result" in content["text"]
    assert init["result"]["serverInfo"]["name"] == "archivebox-mcp"
    assert inventory["result"]["tools"] == MCPServer(remote_only=True).get_public_tool_definitions()
    assert "servers()" not in init["result"]["instructions"]
    assert "http://127.0.0.1:" in setup["result"]["structuredContent"]["stdout"]


def test_mcp_plugin_uses_only_the_directory_chosen_in_settings(tmp_path):
    import requests

    home = tmp_path / "home"
    config = home / ".config/archivebox/mcp"
    config.mkdir(parents=True)
    collection = tmp_path / "Local collection"
    collection.mkdir()
    run_archivebox_cmd(["init", "--quick"], cwd=collection, check=True)
    # A link left by an earlier install must not grant local shell access.
    (config / "data").symlink_to(collection, target_is_directory=True)
    env = {**os.environ, "HOME": str(home), "ARCHIVEBOX_BINARY": "archivebox"}
    env.pop("ARCHIVEBOX_DATA_DIR", None)
    launcher = Path(__file__).resolve().parents[1] / "mcp/archivebox.sh"
    inventory = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
    settings = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "servers"}}) + "\n"
    # Claude's empty native picker must override a path saved by another app.
    for selected in ("", None, str(collection)):
        with subprocess.Popen(
            ["/bin/sh", str(launcher)],
            cwd=home,
            env=env if selected is not None else {**env, "ARCHIVEBOX_DATA_DIR": ""},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as proc:
            assert proc.stdin and proc.stdout
            proc.stdin.write(inventory + settings)
            proc.stdin.flush()
            names = {tool["name"] for tool in json.loads(proc.stdout.readline())["result"]["tools"]}
            assert ("shell" in names) == bool(selected)
            url = json.loads(proc.stdout.readline())["result"]["structuredContent"]["stdout"].split()[-1]
            headers = {"Origin": url.rsplit("/", 2)[0]}
            assert requests.get(url + "data_dir", timeout=5).json() == selected
            if selected is None:
                continue
            assert requests.post(url + "servers", json={"data_dir": str(home)}, headers=headers, timeout=5).status_code == 400
            choice = "" if selected else str(collection)
            response = requests.post(url + "servers", json={"data_dir": choice}, headers=headers, timeout=5)
            assert response.ok and response.json() == choice
            assert requests.get(url + "data_dir", timeout=5).json() == choice
        assert proc.returncode == 0
    assert not (config / "data_dir").exists()
    assert (collection / "index.sqlite3").exists()


@pytest.mark.parametrize("client", ["chatgpt", "claude", "desktop"])
def test_mcp_plugin_uses_selected_collection(client, initialized_archive):
    """Launch the installed command from outside the collection, as desktop clients do."""
    root = Path(__file__).resolve().parents[1] / "mcp"
    if client == "desktop":
        plugin = root
        config = json.loads((plugin / "manifest.json").read_text())["server"]["mcp_config"]
    else:
        market = ".agents/plugins" if client == "chatgpt" else ".claude-plugin"
        entries = json.loads((root / market / "marketplace.json").read_text())["plugins"]
        source = next(entry["source"] for entry in entries if entry["name"] == "archivebox")
        plugin = root / (source["path"] if client == "chatgpt" else source)
        assert plugin.resolve() == root
        manifest = "mcp.json" if client == "chatgpt" else ".claude-plugin/plugin.json"
        config = json.loads((plugin / manifest).read_text())["mcpServers"]["archivebox"]

    # A space in a real collection path catches shell interpolation and quoting mistakes.
    collection = initialized_archive.rename(initialized_archive.with_name(initialized_archive.name + " data"))
    key = {"chatgpt": "PLUGIN_ROOT", "claude": "CLAUDE_PLUGIN_ROOT", "desktop": "__dirname"}[client]
    args = [arg.replace("${" + key + "}", str(plugin)) for arg in config["args"]]
    env = {"ARCHIVEBOX_DATA_DIR": str(collection)}
    if client == "desktop":
        assert config["env"] == {"ARCHIVEBOX_DATA_DIR": "${user_config.data_dir}"}
        assert set(json.loads((plugin / "manifest.json").read_text())["user_config"]) == {"data_dir"}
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
        env={**os.environ, **env, "ARCHIVEBOX_BINARY": "archivebox"},
        input="".join(json.dumps(item) + "\n" for item in requests),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    init, inventory, created = map(json.loads, result.stdout.splitlines())
    assert init["result"]["serverInfo"]["name"] == "archivebox-mcp"
    assert "POST /api/v1/auth/browser_session" in init["result"]["instructions"]
    assert "POST /api/v1/auth/get_api_token" in init["result"]["instructions"]
    assert {tool["name"] for tool in inventory["result"]["tools"]} == set(PUBLIC_TOOLS) | {
        "help",
        "servers",
        "api",
        "config_search",
        "config_set",
        "agent",
        "list",
    }
    assert created["result"]["structuredContent"]["success"]
    assert created["result"]["structuredContent"]["records"][0]["created_by_username"] == "system"
    folders = run_archivebox_cmd(["folder", "list"], cwd=collection, check=True)
    assert "Research" in folders.stdout


def test_mcp_help_discovers_commands_actions_and_api(initialized_archive, api_token):
    os.chdir(initialized_archive)
    server = MCPServer(api_key=api_token.token)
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
    assert "--set" in help_for("archivebox config --help")["stdout"]
    assert "persona" in help_for("config_search")["records"][0]["inputSchema"]["properties"]
    assert "/api/v1/config" in help_for("/api/v1/")["stdout"].splitlines()
    config = help_for("/api/v1/config")["records"][0]
    assert "requestBody" not in config["get"] and "requestBody" in config["patch"]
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

    from archivebox.tests.conftest import stop_archivebox_process, wait_for_log

    os.environ["HOME"] = str(tmp_path)
    mcp = MCPServer(remote_only=True)
    assert {tool["name"] for tool in mcp.get_public_tool_definitions()} == {
        "help",
        "api",
        "servers",
        "config_search",
        "config_set",
        "agent",
        "list",
    }
    with pytest.raises(ValueError, match="Unknown tool"):
        mcp.handle_tools_call({"name": "shell", "arguments": {"code": "print(1)"}})
    assert "help(command='setup')" in mcp.handle_initialize({})["instructions"]
    guide = mcp.handle_tools_call({"name": "help", "arguments": {"command": "setup"}})["structuredContent"]["stdout"]
    assert "ArchiveBox Server.app" in guide and "/api/v1/personas/sync" in guide and "archivebox persona create" in guide
    empty = mcp.handle_tools_call({"name": "servers"})["structuredContent"]
    assert empty["records"] == []
    assert not next(t for t in mcp.get_public_tool_definitions() if t["name"] == "servers")["inputSchema"]["properties"]
    setup = empty["stdout"].split()[-1]
    page = requests.get(setup, timeout=5)
    assert page.ok and "Scan QR code" in page.text
    assert (
        page.text.index("New to ArchiveBox?")
        < page.text.index("Help me set up a new ArchiveBox server")
        < page.text.index("Use ArchiveBox in chat")
    )
    assert "Sign in to ArchiveBox" in page.text and "current-password" not in page.text
    assert "Server name" not in page.text and "Paste an API key" in page.text
    assert "Tailscale setup guide" in page.text and "Report an issue" in page.text
    assert "Read-only access" not in page.text
    headers = {"Origin": setup.rsplit("/", 2)[0]}
    names = ["Reading", "Projects"]
    forms = {}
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
            endpoint = addresses[0] + "/api/v1/mcp"
            auth = {"Authorization": f"Bearer {token}"}
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
            assert requests.post(endpoint, json=init, timeout=10).status_code == 401
            assert requests.post(endpoint, headers={**auth, "Origin": "https://archivebox.io"}, json=init, timeout=10).status_code == 403
            if name == "Projects":
                wrong = {**auth, "X-ArchiveBox-Collection": forms["Reading"]["collection_id"]}
                assert requests.post(endpoint, headers=wrong, json=init, timeout=10).status_code == 409
            response = requests.post(endpoint, headers=auth, json=init, timeout=10)
            assert response.ok, response.text
            assert response.json()["result"]["serverInfo"]["name"] == "archivebox-mcp"
            assert response.json()["result"]["capabilities"]["resources"] == {}
            notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            assert requests.post(endpoint, headers=auth, json=notification, timeout=10).status_code == 202
            inventory = requests.post(endpoint, headers=auth, json={**init, "method": "tools/list"}, timeout=10).json()
            assert {t["name"] for t in inventory["result"]["tools"]} == {"help", "api", "config_search", "config_set", "agent", "list"}
            for name_to_reject in ("shell", "servers", "setup"):
                denied = requests.post(
                    endpoint,
                    headers=auth,
                    json={**init, "method": "tools/call", "params": {"name": name_to_reject}},
                    timeout=10,
                )
                assert denied.json()["error"]["code"] == -32602
            connection = requests.post(setup + "servers", headers=headers, json={"discover": addresses}, timeout=10)
            assert connection.ok, connection.text
            assert connection.json()["addresses"] == addresses
            assert connection.json()["url"] == addresses[0]
            if len(addresses) > 1:
                reversed_urls = requests.post(setup + "servers", headers=headers, json={"discover": addresses[::-1]}, timeout=10)
                assert reversed_urls.json()["url"] == addresses[-1]
            forms[name] = {**connection.json(), "token": token}
            saved = requests.post(setup + "servers", headers=headers, json=forms[name], timeout=10)
            assert saved.ok and token not in saved.text
            instructions = mcp.handle_initialize({})["instructions"]
            description = next(t["description"] for t in mcp.handle_tools_list({})["tools"] if t["name"] == "servers")
            assert token not in instructions and token not in description
            assert all(address in description for address in addresses)
            assert all(address in instructions for address in addresses)
            assert ("servers()" in instructions) == (len(forms) > 1)
            assert "127.0.0.1" not in response.json()["result"]["instructions"]
            check = requests.post(setup + "servers", headers=headers, json={"check": addresses[0]}, timeout=10)
            assert check.json()["transport"] == "MCP"
            assert check.json()["latency_ms"] >= 0
            assert check.json()["url"] in addresses
            assert token not in json.dumps(mcp.handle_tools_call({"name": "servers"}))

        # Desktop controls depend on this request's capabilities. The model
        # never needs a management URL when the host can open settings itself.
        def call(method, capabilities, **params):
            meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": capabilities}
            reply = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": meta, **params}})
            assert reply and "result" in reply
            return reply["result"]

        ui = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}
        controls = {t["name"] for t in call("tools/list", ui)["tools"] if t.get("_meta", {}).get("ui", {}).get("visibility") == ["app"]}
        assert controls == {"open_settings", "server_status"}
        listing_ui = call("tools/call", ui, name="servers")
        assert "setup_url" not in json.dumps(listing_ui) and not listing_ui["structuredContent"]["stdout"]
        assert not controls.intersection(t["name"] for t in call("tools/list", {})["tools"])
        assert not controls.intersection(t["name"] for t in mcp.handle_tools_list({})["tools"])
        assert "http://127.0.0.1:" in json.dumps(call("tools/call", {}, name="servers"))

        urls = [forms[name]["addresses"][0] for name in names]
        alternate = forms["Reading"]["addresses"][1]
        accounts = requests.get(setup + "servers", timeout=5).json()
        assert mcp.handle_tools_call({"name": "servers"})["structuredContent"]["records"] == [
            dict(account, setup_url=setup) for account in accounts
        ]
        assert all("name" not in account for account in accounts)
        # A regular tool call needs one MCP POST, even with multiple addresses.
        access_log = tmp_path / "Reading" / "server.log"
        before = access_log.stat().st_size
        lookup = mcp.handle_tools_call({"name": "config_search", "arguments": {"server": alternate, "search": "TIMEOUT"}})
        assert lookup["structuredContent"]["records"][0]["result"]["settings"]["TIMEOUT"]["value"]
        requests_seen = access_log.read_bytes()[before:]
        assert requests_seen.count(b"POST /api/v1/mcp") == 1
        assert b"/health/" not in requests_seen and b"openapi.json" not in requests_seen
        for selector in ({}, {"server": None}, {"server": alternate}):
            response = mcp.handle_tools_call({"name": "list", "arguments": {"path": "/api/v1/core/snapshots", "limit": 1, **selector}})
            (row,) = response["structuredContent"]["records"]
            assert row["server"] == (urls[0] if selector.get("server") else accounts[0]["url"])
            assert row["result"]["limit"] == 1
        for invalid in ("", [], False):
            with pytest.raises(ValueError):
                mcp.handle_tools_call({"name": "list", "arguments": {"path": "/api/v1/core/tags", "server": invalid}})
        assert {url for account in accounts for url in account["addresses"]} == {*urls, alternate}
        # The pencil edits one collection in place without returning its key to the browser.
        edit = {"edit": urls[0], "addresses": [urls[0]]}
        updated = requests.post(setup + "servers", headers=headers, json=edit, timeout=10)
        assert updated.ok and len(updated.json()) == 2 and alternate not in updated.text
        assert forms["Reading"]["token"] not in updated.text
        for changes in ({"addresses": [urls[1]]}, {"token": forms["Projects"]["token"]}):
            rejected = requests.post(setup + "servers", headers=headers, json={**edit, **changes}, timeout=10)
            assert rejected.status_code == 400 and all(form["token"] not in rejected.text for form in forms.values())
        restored = requests.post(setup + "servers", headers=headers, json={**edit, "addresses": [urls[0], alternate]}, timeout=10)
        assert restored.ok and alternate in restored.text and len(restored.json()) == 2
        args = {"server": urls[0], "path": "/api/v1/core/folders", "method": "POST", "name": "Research"}

        def config(tool, **options):
            return mcp.handle_tools_call({"name": tool, "arguments": {"server": urls[0], **options}})

        for persona in (None, "Default"):
            scope = {"persona": persona} if persona else {}
            if persona:
                for name in names:
                    run_archivebox_cmd(["persona", "create", persona], cwd=tmp_path / name, check=True)
            with pytest.raises(ValueError):
                config("config_search", **scope, TIMEOUT=167)
            updated = config("config_set", **scope, key="TIMEOUT", value=167)
            assert not updated["isError"], updated
            for row in config("config_search", **scope, search="TIMEOUT")["structuredContent"]["records"]:
                assert row["result"]["config"]["TIMEOUT"] == 167
                assert row["result"]["settings"]["TIMEOUT"]["value"] == 167
                assert not any("SECRET" in key for key in row["result"]["config"])
            assert config("config_set", **scope, key="TIMEOUT", value=-1)["isError"]
            assert config("config_set", **scope, key="SECRET_KEY", value="********")["isError"]
            reset = config("config_set", **scope, key="TIMEOUT", value=None)
            for row in reset["structuredContent"]["records"]:
                assert "TIMEOUT" not in row["result"]["config"]

        rows = []
        for url in urls:
            result = mcp.handle_tools_call({"name": "api", "arguments": {**args, "server": url}})
            assert not result["isError"], result
            (row,) = result["structuredContent"]["records"]
            assert row["server"] == url and row["transport"] == "mcp"
            rows.append(row)
            if url == urls[0]:
                assert "Research" not in run_archivebox_cmd(["folder", "list"], cwd=tmp_path / "Projects", check=True).stdout
        folder = mcp.handle_tools_call(
            {
                "name": "api",
                "arguments": {"server": urls[0], "path": "/api/v1/core/folder/{folder_id}", "folder_id": rows[0]["result"]["id"]},
            },
        )
        assert folder["structuredContent"]["records"][0]["result"]["name"] == "Research"
        assert "Usage:" in mcp.help("snapshot list")[0]
        assert "get" in mcp.help("/api/v1/personas/personas")[1][0]
        page = mcp.resources("resources/list", {})
        resources = page["resources"] + mcp.resources("resources/list", {"cursor": page["nextCursor"]})["resources"]
        assert len([r for r in resources if r["uri"].endswith("/core/folders")]) == 2
        live = mcp.handle_tools_call({"name": "help", "arguments": {"command": "list", "server": alternate}})
        assert "/api/v1/core/folders" in live["structuredContent"]["records"][0]["inputSchema"]["properties"]["path"]["enum"]
        folders_uri = next(r["uri"] for r in resources if r["name"] == urls[0] + " · folders")
        folders_page = mcp.resources("resources/read", {"uri": folders_uri})["contents"][0]
        assert folders_page["uri"] == folders_uri and "Research" in folders_page["text"]
        folder_uri = folders_uri.removesuffix("folders") + "folder/" + str(rows[0]["result"]["id"])
        detail = mcp.resources("resources/read", {"uri": folder_uri})["contents"][0]
        assert json.loads(detail["text"])["name"] == "Research"
        assert len({row["result"]["id"] for row in rows}) == 2
        assert all(row["result"]["name"] == "Research" for row in rows)
        assert all(row["result"]["created_by_username"] == "apitestadmin" for row in rows)
        for name in names:
            folders = run_archivebox_cmd(["folder", "list"], cwd=tmp_path / name, check=True)
            assert folders.stdout.count("Research") == 1
        for path in (
            "machine/processes",
            "machine/networkinterfaces",
            "machine/configsets",
            "crawls/schedules",
            "storage/files",
            "rules",
            "users",
            "groups",
            "apitokens",
            "core/shareinvitations",
            "core/snapshottags",
        ):
            response = mcp.handle_tools_call({"name": "list", "arguments": {"server": urls[0], "path": "/api/v1/" + path, "limit": 2}})
            assert not response["isError"], (path, response)
            result = response["structuredContent"]["records"][0]["result"]
            assert result["limit"] == 2
            if path in {"users", "apitokens"}:
                assert result["items"]
            for item in result["items"]:
                assert not item.keys() & {"token", "password", "cmd", "env", "config", "actions"}
        listing = {"server": urls[0], "path": "/api/v1/personas/personas"}
        listed = mcp.handle_tools_call({"name": "list", "arguments": listing})
        assert not listed["isError"], listed
        for row in listed["structuredContent"]["records"]:
            assert "Default" in [persona["name"] for persona in row["result"]["items"]]
        for invalid in ({"method": "POST"}, {"path": "/api/v1/personas/sync"}):
            with pytest.raises(ValueError):
                mcp.handle_tools_call({"name": "list", "arguments": {**listing, **invalid}})
        assert not mcp.handle_tools_call({"name": "api", "arguments": {"server": urls[0], "path": args["path"]}})["isError"]
        search = {"path": "/api/v1/cli/search", "method": "POST", "server": urls[0], "limit": 2}
        assert not mcp.handle_tools_call({"name": "api", "arguments": search})["isError"]
        with pytest.raises(ValueError, match="saved URL"):
            mcp.handle_tools_call({"name": "api", "arguments": {**args, "server": [*urls, alternate]}})
        with pytest.raises(ValueError, match="saved URL"):
            mcp.handle_tools_call({"name": "api", "arguments": {**args, "server": urls * 2}})
        with pytest.raises(ValueError):
            mcp.handle_tools_call(
                {"name": "api", "arguments": {"servers": urls, "method": "POST", "path": args["path"], "name": "Literature"}},
            )
        with pytest.raises(ValueError, match="collection endpoint"):
            mcp.handle_tools_call({"name": "api", "arguments": {**args, "path": "/api/v1/auth/browser_session"}})

        # Revoking one connection must not prevent another selected server from working.
        run_archivebox_cmd(
            [
                "manage",
                "shell",
                "-c",
                "from archivebox.api.models import APIToken; APIToken.objects.filter(created_by__username='apitestadmin').update(restricted=True)",
            ],
            cwd=tmp_path / "Projects",
            check=True,
        )
        result = mcp.handle_tools_call({"name": "api", "arguments": {**args, "name": "Literature"}})
        assert result["structuredContent"]["records"][0]["success"]
        result = mcp.handle_tools_call({"name": "api", "arguments": {**args, "server": urls[1], "name": "Literature"}})
        (projects,) = result["structuredContent"]["records"]
        assert result["isError"] and not projects["success"]
        assert "401" in projects["error"] or "403" in projects["error"]
        assert "Literature" not in run_archivebox_cmd(["folder", "list"], cwd=tmp_path / "Projects", check=True).stdout
        for tool, options in (("config_set", {"key": "TIMEOUT", "value": 167}), ("agent", {"prompt": "Which snapshots were saved today?"})):
            denied = mcp.handle_tools_call({"name": tool, "arguments": {"server": urls[1], **options}})
            assert denied["isError"]
            assert denied["structuredContent"]["records"][0]["error"] == projects["error"]


@pytest.mark.parametrize("kind", ["restricted", "staff", "inactive", "expired", "nonstaff"])
def test_mcp_denies_non_superuser_credentials(client, api_token, api_admin_user, kind):
    """A valid login or a delegated snapshot key does not confer collection-wide access."""
    from datetime import timedelta

    from django.utils import timezone
    from archivebox.core.models import Folder
    from archivebox.tests.conftest import API_TEST_HOST, api_client_request

    if kind == "restricted":
        api_token.restricted = True
        api_token.save()
    elif kind == "expired":
        api_token.expires = timezone.now() - timedelta(minutes=1)
        api_token.save()
    else:
        setattr(api_admin_user, {"staff": "is_superuser", "inactive": "is_active", "nonstaff": "is_staff"}[kind], False)
        api_admin_user.save()
    path = "/api/v1/mcp"
    for method, params in [
        ("initialize", {}),
        ("tools/list", {}),
        ("tools/call", {"name": "help"}),
        ("tools/call", {"name": "api", "arguments": {"path": "/api/v1/core/snapshots"}}),
        ("tools/call", {"name": "api", "arguments": {"path": "/api/v1/core/folders", "method": "POST", "body": {"name": "Denied"}}}),
    ]:
        response = api_client_request(
            client,
            "post",
            path,
            payload={"jsonrpc": "2.0", "method": method, "id": 1, "params": params},
            headers={"HTTP_HOST": API_TEST_HOST, "HTTP_AUTHORIZATION": f"Bearer {api_token.token}"},
        )
        assert response.status_code in (401, 403)
        assert api_token.token not in response.content.decode()
    local = MCPServer(api_key=api_token.token)
    with pytest.raises(ValueError, match="superuser"):
        local.handle_tools_call({"name": "folder", "arguments": {"action": "create", "name": "Denied"}})
    assert not Folder.objects.filter(name="Denied").exists()


def test_stdio_mcp_uses_collection_owner_or_validates_explicit_key(initialized_archive):
    payload = {"jsonrpc": "2.0", "method": "tools/call", "id": 1, "params": {"name": "folder", "arguments": {"action": "list"}}}
    for key in ("", create_admin_and_token(initialized_archive)):
        result = run_archivebox_cmd(["mcp"], cwd=initialized_archive, input=json.dumps(payload) + "\n", env={"ARCHIVEBOX_API_KEY": key})
        reply = json.loads(result.stdout)
        assert reply["result"]["structuredContent"]["success"]
        if key:
            assert key not in result.stdout + result.stderr


def test_mcp_rechecks_revoked_key(client, api_token, api_admin_user):
    from archivebox.tests.conftest import api_client_request

    local = MCPServer(api_key=api_token.token)
    payload = {"jsonrpc": "2.0", "method": "tools/call", "id": 1, "params": {"name": "help", "arguments": {"command": "snapshot list"}}}
    allowed = local.handle_request(payload)
    assert allowed is not None and "Usage:" in allowed["result"]["structuredContent"]["stdout"]
    assert api_client_request(client, "post", "/api/v1/mcp", payload=payload, api_token=api_token.token).status_code == 200
    api_admin_user.is_superuser = False
    api_admin_user.save(update_fields=["is_superuser"])
    denied = local.handle_request(payload)
    assert denied is not None and "superuser" in denied["error"]["message"]
    assert api_client_request(client, "post", "/api/v1/mcp", payload=payload, api_token=api_token.token).status_code == 403


def test_cli_queryset_applies_model_and_record_permissions(api_admin_user):
    from django.contrib.auth.models import User
    from archivebox.cli import cli_queryset
    from archivebox.core.models import Folder
    from archivebox.tests.conftest import grant

    reader = User.objects.create_user("reader", is_staff=True)
    shared = Folder.objects.create(name="Shared", created_by=api_admin_user, permissions="private")
    hidden = Folder.objects.create(name="Private", created_by=api_admin_user, permissions="private")
    shared.shared_with.add(reader)
    assert not cli_queryset(Folder, user=reader).exists()
    grant(reader, "core.view_folder", "core.change_folder")
    reader = User.objects.get(pk=reader.pk)
    assert set(cli_queryset(Folder, user=reader)) == {shared, *Folder.objects.filter(permissions="public")}
    assert not cli_queryset(Folder, "change", user=reader).exists()
    shared.editors.add(reader)
    assert list(cli_queryset(Folder, "change", user=reader)) == [shared]
    assert not cli_queryset(Folder, "delete", user=reader).exists()
    assert cli_queryset(Folder, "delete", user=api_admin_user).filter(pk=hidden.pk).exists()


def test_mcp_admin_session_requires_csrf(api_admin_user):
    from django.conf import settings
    from django.test import Client

    from archivebox.api.models import APIToken
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    client = Client(enforce_csrf_checks=True)
    headers = {"Host": ADMIN_TEST_HOST, "Origin": f"http://{ADMIN_TEST_HOST}"}
    client.get("/admin/login/", headers=headers)
    login = client.post(
        "/admin/login/",
        {"username": api_admin_user.username, "password": "testpass123"},
        headers=headers | {"X-CSRFToken": client.cookies[settings.CSRF_COOKIE_NAME].value},
    )
    assert login.status_code == 302
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "api", "arguments": {"path": "/api/v1/core/folders"}}}

    def call(extra):
        return client.post("/api/v1/mcp", payload, content_type="application/json", headers=headers | extra)

    assert call({}).status_code == 403
    csrf = {"X-CSRFToken": client.cookies[settings.CSRF_COOKIE_NAME].value}
    assert call(csrf | {"Authorization": "Bearer invalid"}).status_code == 401
    keys = APIToken.objects.filter(created_by=api_admin_user)
    assert not keys.exists()
    response = call(csrf)
    assert response.status_code == 200
    assert response.json()["result"]["structuredContent"]["success"]
    key = keys.get()
    assert key.is_valid() and not key.restricted
    again = call(csrf)
    assert again.status_code == 200 and keys.get().pk == key.pk
    assert key.token not in response.content.decode() and key.token not in again.content.decode()


def test_mcp_owner_resources_reuse_persistent_api_key(initialized_archive):
    from archivebox.api.models import APIToken

    os.chdir(initialized_archive)
    server = MCPServer()
    keys = APIToken.objects.filter(created_by=server.local_user())
    assert not keys.exists()
    key_ids = set()
    for path in ("core/snapshots", "core/folders"):
        uri = "archivebox://collection/api/v1/" + path
        result = server.resources("resources/read", {"uri": uri})
        data = json.loads(result["contents"][0]["text"])
        assert (data["items"] if path == "core/snapshots" else data) == []
        key = keys.get()
        assert key.is_valid() and not key.restricted
        assert key.token not in result["contents"][0]["text"]
        key_ids.add(key.pk)
    assert len(key_ids) == 1


def test_mcp_discovery_and_resources(client, api_token, api_admin_user):
    from archivebox.tests.conftest import api_auth_headers

    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}

    def call(method, *, headers=None, **params):
        auth = api_auth_headers(api_token.token, django_client=True)
        auth.update(HTTP_MCP_PROTOCOL_VERSION="2026-07-28", HTTP_MCP_METHOD=method)
        if method in {"resources/read", "tools/call"}:
            auth["HTTP_MCP_NAME"] = params["uri"] if method == "resources/read" else params["name"]
        payload = {"jsonrpc": "2.0", "id": 6, "method": method, "params": {"_meta": meta, **params}}
        return client.post("/api/v1/mcp", payload, content_type="application/json", **(auth | (headers or {})))

    discovery = call("server/discover").json()["result"]
    assert discovery["resultType"] == "complete"
    assert discovery["supportedVersions"] == ["2026-07-28"]
    assert {"resources", "tools"} <= discovery["capabilities"].keys()
    assert discovery["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "archivebox-mcp"
    assert discovery["cacheScope"] == "private" and discovery["ttlMs"] == 0
    assert call("ping").status_code == 404
    for cursor in ("", False, 0, "collection"):
        assert call("resources/list", cursor=cursor).json()["error"]["code"] == -32602
    for arguments in ({"path": "/api/v1/core/snapshots", "limit": True}, {"search": 0}, {"persona": ""}):
        name = "list" if "path" in arguments else "config_search"
        assert call("tools/call", name=name, arguments=arguments).json()["error"]["code"] == -32602
    assert call("tools/list", headers={"HTTP_MCP_METHOD": "tools/call"}).json()["error"]["code"] == -32020
    assert call("resources/list", _meta={}).status_code == 400
    unknown = "2099-12-31"
    error = call(
        "tools/list",
        headers={"HTTP_MCP_PROTOCOL_VERSION": unknown},
        _meta={**meta, "io.modelcontextprotocol/protocolVersion": unknown},
    )
    assert error.status_code == 400 and error.json()["error"]["code"] == -32022
    assert error.json()["error"]["data"] == {"requested": unknown, "supported": ["2026-07-28"]}
    tools = call("tools/list").json()["result"]["tools"]
    paths = next(t for t in tools if t["name"] == "list")["inputSchema"]["properties"]["path"]["enum"]
    resources = call("resources/list").json()["result"]["resources"]
    assert {r["uri"] for r in resources} == {"archivebox://collection" + path for path in paths}
    uri = "archivebox://collection/api/v1/users"
    users = call("resources/read", uri=uri).json()["result"]["contents"][0]
    assert users["uri"] == uri and users["mimeType"] == "application/json"
    assert api_admin_user.username in [user["username"] for user in json.loads(users["text"])["items"]]
    assert "password" not in users["text"]
    assert call("resources/read", uri=uri, headers={"HTTP_MCP_NAME": "archivebox://collection/api/v1/groups"}).status_code == 400
    templates = call("resources/templates/list").json()["result"]["resourceTemplates"]
    assert any(t["uriTemplate"].endswith("/core/snapshot/{snapshot_id}") for t in templates)
    for invalid in ("file:///etc/passwd", "ui://archivebox/servers.html", uri + "/../config", uri + "?method=POST"):
        assert call("resources/read", uri=invalid).json()["error"]["code"] == -32602
    api_token.restricted = True
    api_token.save()
    assert call("resources/read", uri=uri).status_code == 401
