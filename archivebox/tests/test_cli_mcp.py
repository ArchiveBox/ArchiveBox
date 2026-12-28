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
        env={"ARCHIVEBOX_API_KEY": create_admin_and_token(initialized_archive)},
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
    root = Path(__file__).resolve().parents[2]
    plugin = root / json.loads((root / ".agents/plugins/marketplace.json").read_text())["plugins"][0]["source"]["path"]
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "servers"}},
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
    init, inventory, setup = map(json.loads, result.stdout.splitlines())
    assert init["result"]["serverInfo"]["name"] == "archivebox-mcp"
    assert inventory["result"]["tools"] == MCPServer(remote_only=True).get_public_tool_definitions()
    assert "http://127.0.0.1:" in setup["result"]["structuredContent"]["stdout"]


@pytest.mark.parametrize("client", ["chatgpt", "claude", "desktop"])
def test_mcp_plugin_uses_selected_collection(client, initialized_archive):
    """Launch the installed command from outside the collection, as desktop clients do."""
    root = Path(__file__).resolve().parents[2]
    if client == "desktop":
        plugin = root / "archivebox/mcp"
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
        options = {
            "${user_config.data_dir}": str(collection),
            "${user_config.api_key}": "",
            "${user_config.server_urls}": "",
            "${user_config.read_only}": "false",
        }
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
        env={**os.environ, **env, "ARCHIVEBOX_BINARY": "archivebox", "ARCHIVEBOX_API_KEY": create_admin_and_token(collection)},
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
    assert created["result"]["structuredContent"]["records"][0]["created_by_username"] == "apitestadmin"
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
    assert {tool["name"] for tool in mcp.get_public_tool_definitions()} == {"help", "api", "servers"}
    with pytest.raises(ValueError, match="Unknown tool"):
        mcp.handle_tools_call({"name": "shell", "arguments": {"code": "print(1)"}})
    setup = mcp.handle_tools_call({"name": "servers"})["structuredContent"]["stdout"].split()[-1]
    page = requests.get(setup, timeout=5)
    assert page.ok and "Scan QR code" in page.text
    assert "Sign in to ArchiveBox" in page.text and "current-password" not in page.text
    assert "Server name" not in page.text and "Paste an API key" in page.text
    assert "Tailscale setup guide" in page.text and "Report an issue" in page.text
    assert requests.get(setup + "defaults", timeout=5).json() == {"addresses": [], "read_only": False}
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
            response = requests.post(endpoint, headers=auth, json=init, timeout=10)
            assert response.ok, response.text
            assert response.json()["result"]["serverInfo"]["name"] == "archivebox-mcp"
            notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            assert requests.post(endpoint, headers=auth, json=notification, timeout=10).status_code == 202
            inventory = requests.post(endpoint, headers=auth, json={**init, "method": "tools/list"}, timeout=10).json()
            assert {t["name"] for t in inventory["result"]["tools"]} == {"help", "api"}
            for name_to_reject in ("shell", "servers"):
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
            forms[name] = {**connection.json(), "token": token}
            saved = requests.post(setup + "servers", headers=headers, json=forms[name], timeout=10)
            assert saved.ok and token not in saved.text
            check = requests.post(setup + "servers", headers=headers, json={"check": addresses[0]}, timeout=10)
            assert check.json()["transport"] == "MCP"
            assert check.json()["latency_ms"] >= 0
            assert check.json()["url"] in addresses
            assert token not in json.dumps(mcp.handle_tools_call({"name": "servers"}))

        urls = [forms[name]["addresses"][0] for name in names]
        alternate = forms["Reading"]["addresses"][1]
        accounts = requests.get(setup + "servers", timeout=5).json()
        assert all("name" not in account for account in accounts)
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
        args = {"servers": urls, "path": "/api/v1/core/folders", "method": "POST", "body": {"name": "Research"}}
        request = {"name": "api", "arguments": args}
        result = mcp.handle_tools_call(request)
        assert not result["isError"], result
        rows = result["structuredContent"]["records"]
        assert [row["server"] for row in rows] == urls
        assert all(row["transport"] == "mcp" for row in rows)
        assert "Usage:" in mcp.help("snapshot list", server=alternate)[0]
        assert len({row["result"]["id"] for row in rows}) == 2
        assert all(row["result"]["name"] == "Research" for row in rows)
        assert all(row["result"]["created_by_username"] == "apitestadmin" for row in rows)
        for name in names:
            folders = run_archivebox_cmd(["folder", "list"], cwd=tmp_path / name, check=True)
            assert folders.stdout.count("Research") == 1
        # A read-only preference applies to that connection, even in a multi-server call.
        saved = requests.post(
            setup + "servers",
            headers=headers,
            json={**forms["Projects"], "read_only": True},
            timeout=10,
        )
        assert saved.ok and next(row for row in saved.json() if urls[1] in row["addresses"])["read_only"]
        result = mcp.handle_tools_call({"name": "api", "arguments": {**args, "body": {"name": "Literature"}}})
        reading, projects = result["structuredContent"]["records"]
        assert result["isError"] and reading["success"] and not projects["success"]
        assert "Read-only" in projects["error"]
        assert "Literature" not in run_archivebox_cmd(["folder", "list"], cwd=tmp_path / "Projects", check=True).stdout
        assert not mcp.handle_tools_call({"name": "api", "arguments": {"servers": urls, "path": args["path"]}})["isError"]
        search = {"path": "/api/v1/cli/search", "method": "POST", "servers": urls, "body": {"limit": 2}}
        assert not mcp.handle_tools_call({"name": "api", "arguments": search})["isError"]
        with pytest.raises(ValueError, match="once"):
            mcp.handle_tools_call({"name": "api", "arguments": {**args, "servers": [*urls, alternate]}})
        with pytest.raises(ValueError, match="once"):
            mcp.handle_tools_call({"name": "api", "arguments": {**args, "servers": urls * 2}})
        with pytest.raises(ValueError, match="collection endpoint"):
            mcp.handle_tools_call({"name": "api", "arguments": {**args, "path": "/api/v1/auth/browser_session"}})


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


def test_stdio_mcp_requires_a_collection_superuser_key(initialized_archive):
    payload = {"jsonrpc": "2.0", "method": "tools/call", "id": 1, "params": {"name": "folder", "arguments": {"action": "list"}}}
    for key in ("", create_admin_and_token(initialized_archive)):
        result = run_archivebox_cmd(["mcp"], cwd=initialized_archive, input=json.dumps(payload) + "\n", env={"ARCHIVEBOX_API_KEY": key})
        reply = json.loads(result.stdout)
        if key:
            assert reply["result"]["structuredContent"]["success"]
            assert key not in result.stdout + result.stderr
        else:
            assert "superuser" in reply["error"]["message"].lower()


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
    response = call(csrf)
    assert response.status_code == 200
    assert response.json()["result"]["structuredContent"]["success"]
