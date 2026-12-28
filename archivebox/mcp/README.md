# ArchiveBox MCP Server

ArchiveBox workflow tools over JSON-RPC 2.0 using Streamable HTTP or stdin/stdout.

## Overview

Remote requests use each server’s OpenAPI schema. Local tool arguments come from the selected Click commands. Model tools expose their subcommands through an `action` argument.

## Features

- Reuses CLI command definitions, validation, and execution.
- Returns structured records, stdout, stderr, and exit status.

## Usage

MCP requires an active staff superuser and an unrestricted API key from
`/admin/api/apitoken/`. Send the key as a Bearer token to `/api/v1/mcp`.
On the admin origin you can also use a superuser session with CSRF protection.
The default HTTP endpoint supports `help` and `api` for the authenticated collection.
The desktop plugins add QR setup and concurrent requests to multiple servers.
They download a private Python runtime under `~/.config/archivebox/mcp/runtime/`
on first launch and use REST for older servers. Only selecting a local collection
directory downloads the ArchiveBox CLI from the dev branch.

- In ChatGPT desktop, add the ArchiveBox repository with `codex plugin marketplace add ArchiveBox/ArchiveBox --ref dev`, then install `archivebox@archivebox` from Plugins.
- In Claude Code, run `/plugin marketplace add ArchiveBox/ArchiveBox#dev`, then `/plugin install archivebox@archivebox`.
- For Claude Desktop, run `npx @anthropic-ai/mcpb pack archivebox/mcp ArchiveBox.mcpb` from the repository root and open the bundle.

In a new chat, ask to connect an ArchiveBox server. Open the link returned by
`servers`, scan the server app’s QR code or enter its addresses one per line,
then sign in through the server’s admin page or paste a superuser API key.
Use HTTPS for network connections. Saved keys are in owner-only files under
`~/.config/archivebox/mcp/servers/`. Use `servers(configure=true)` to edit or
remove saved servers. Each setup link lasts up to 15 minutes.

For local stdio, connect the matching collection first or provide its key in
`ARCHIVEBOX_API_KEY` through the client's secret settings. To enable the
local CLI tools including Python shell access, select the data
directory in Claude Desktop or link the initialized collection to
`~/.config/archivebox/mcp/data`. Restart the client after changing the link.

### Start the MCP Server

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | archivebox mcp --remote
```

The server runs in stdio mode, reading JSON-RPC 2.0 requests from stdin and writing responses to stdout.

### Example Client

```python
import json
import subprocess

request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
completed = subprocess.run(
    ["archivebox", "mcp", "--remote"],
    input=json.dumps(request) + "\n",
    capture_output=True,
    text=True,
    check=True,
    timeout=30,
)
response = json.loads(completed.stdout)
assert response["id"] == 1
assert response["result"]["serverInfo"]["name"] == "archivebox-mcp"
```

### Example Requests

**Initialize:**
```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
```

**List all available tools:**
```json
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
```

**Call a tool:**
```json
{
  "jsonrpc":"2.0",
  "id":3,
  "method":"tools/call",
  "params":{
    "name":"folder",
    "arguments":{"action":"list"}
  }
}
```

## Supported MCP Methods

- `initialize` - Handshake and capability negotiation
- `tools/list` - List the public tools and their schemas
- `tools/call` - Execute a CLI command with arguments

## Available Tools

Use `help()` for an overview, `help(command="snapshot list")` for one action,
or `help(server=URL, command="/api/v1/")` to browse live REST paths. Follow
a path or schema reference with the same help call. Pass the exact path template
and one saved URL per collection from `servers` to `api`. Each server gets one request
with the supplied method, path parameters, query and body. Check each result
before retrying a partial write.

The local collection tools are `add`, `search`, `crawl`, `snapshot`, `archiveresult`,
`folder`, `importer`, and `shell`. Model tools group their native CLI subcommands
under an `action` argument. `folder` includes CRUD, rule discovery, and membership
moves. `importer` includes CRUD, catalog discovery, source actions, and run history.
The `snapshot` list action exposes folder selection and static ZIP/unified WACZ
exports using the same options as the CLI.

## Architecture

### Dynamic Introspection

Inspect the public tool definitions:

```python
from archivebox.mcp.server import MCPServer

tools = MCPServer().get_public_tool_definitions()
assert {tool["name"] for tool in tools}
assert all("inputSchema" in tool for tool in tools)
```

### Tool Execution

Commands are executed using Click's `CliRunner`:

```python
from archivebox.mcp.server import MCPServer

response = MCPServer(remote_only=True).handle_request(
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
)
assert response["id"] == 2
assert response["result"]["tools"]
assert all("name" in tool and "inputSchema" in tool for tool in response["result"]["tools"])
```

## Files

- `server.py` - Core MCP server with Click introspection
- `archivebox/cli/archivebox_mcp.py` - CLI entry point
- `apps.py`, `__init__.py` - Django app boilerplate

## MCP Specification

Implements the [MCP 2025-11-25 specification](https://modelcontextprotocol.io/specification/2025-11-25).

## Sources

- [MCP Specification](https://modelcontextprotocol.io/specification/2025-11-25)
- [MCP Introduction](https://www.anthropic.com/news/model-context-protocol)
- [MCP GitHub](https://github.com/modelcontextprotocol/modelcontextprotocol)
