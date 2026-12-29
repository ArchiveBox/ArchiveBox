# ArchiveBox MCP Server

Search saved pages, start crawls and manage ArchiveBox collections in ChatGPT or Claude.
Ask “Help me set up a new ArchiveBox server” or “Which original PDFs would I lose if I retired my local server?”

## Overview

The [desktop plugins](#usage) share one list of servers on your computer. Each server
runs its own MCP endpoint. For guided workflows, see [ArchiveBox Agent](https://archivebox.io/agent/#tools)
and the [ArchiveBox skill](https://github.com/ArchiveBox/ArchiveBox/blob/dev/skills/archivebox/SKILL.md).
For one-off captures to a directory, see the [abx-dl skill](https://github.com/ArchiveBox/abx-dl/blob/main/skills/abx-dl/SKILL.md).

## Features

- Browse model lists as resources and read individual records using URI templates.
- Query and edit a collection with [tools](#available-tools) backed by its live API.
- Start or continue an OpenCode session in `/admin/agent/`.

## Usage

Run the commands for your app from the root of an [ArchiveBox dev checkout](https://github.com/ArchiveBox/ArchiveBox/tree/dev).
Keep the checkout in place for marketplace updates.

**ChatGPT Desktop / Codex** — Install the plugin, then start a new local chat.

```sh
codex plugin marketplace add ./archivebox/mcp
codex plugin add archivebox@archivebox
```

**Claude Desktop** — Build the bundle, open `ArchiveBox.mcpb` and choose **Install**.
Leave **Local data directory** empty when connecting by URL.

```sh
npx @anthropic-ai/mcpb pack archivebox/mcp ArchiveBox.mcpb
```

<p>
  <img align="top" width="49%" alt="ArchiveBox in the Claude Desktop Extensions list" src="https://github.com/user-attachments/assets/a376e6fa-4d3e-4b3e-8b30-4cfda4308abe">
  <img align="top" width="49%" alt="ArchiveBox enabled in Claude Desktop with Local data directory empty" src="https://github.com/user-attachments/assets/a62cabfe-b7a8-4313-a5ff-d74e60751092">
</p>

**Claude Code** — Run `claude plugin marketplace add ./archivebox/mcp` then `claude plugin install archivebox@archivebox`.

**Connect a server** — Ask “Open ArchiveBox settings” in either app. Scan a server QR code or enter its base URLs.
Group the LAN, [Tailscale](https://archivebox.io/guide/tailscale/) and public addresses
of one collection together. Add other collections separately. Sign in through the
server’s admin page with an active staff superuser account. ArchiveBox creates a
persistent API key on first connection or reuses an existing valid key. You can
also paste an unrestricted superuser key in settings. Use HTTPS for network
connections. The plugins share owner-only files in `~/.config/archivebox/mcp/servers/`.
Removing a connection deletes its local file. Revoke the key on the server under
`/admin/api/apitoken/` to end access for all clients using it.

<img width="720" alt="ArchiveBox settings shared by ChatGPT Desktop and Claude Desktop showing three servers, their addresses and latency" src="https://github.com/user-attachments/assets/9c387e8e-54db-46e2-8692-f7dad1123dab">

The first server in **Servers** is the default. Pass any saved address as `server`
to target another collection for one call. For a comparison, issue one call per
collection. The client can run independent calls in parallel. No server switch is needed.

> If I retired localhost:18941 and kept web.archivebox.io, which pages would I lose?
> Check what’s actually saved for each one and give me a short recovery plan. Don’t change anything yet.

<img width="800" alt="Claude Desktop comparing eight pages on two servers and identifying a PDF saved only locally" src="https://github.com/user-attachments/assets/98ea1e29-9535-4299-9aed-8b138e78aff9">

For the National Security Archive’s [Amtrunk briefing](https://nsarchive.gwu.edu/briefing-book/cuba/2026-11-17/cias-covert-playbook-cuba-amtrunk-precedent), try these requests in order.

- “Archive the briefing and follow Documents 1 and 2 to their original PDF scans. Skip unrelated links. Tag the crawl `amtrunk`.”
- “Create a [Rules Engine](https://github.com/ArchiveBox/ArchiveBox/wiki/Rules-Engine) rule that tags those two scans `primary-source` when capture completes. Preview the matches before applying it.”
- “Build a custom importer for the briefing. Keep each scan’s document number, title and catalog link. Compare the Dry Run with the saved PDFs and flag missing scans.”

**Direct HTTP.** Send each JSON-RPC request to `POST /api/v1/mcp` using
`Authorization: Bearer` with the server’s key. Every request requires an active
staff superuser. The admin site also accepts a same-origin superuser session with
CSRF protection. Send `Accept: application/json, text/event-stream`,
`Content-Type: application/json`, `MCP-Protocol-Version: 2026-07-28`,
`Mcp-Method` and matching request metadata. Set `Mcp-Name` to the tool name
or resource URI for `tools/call` or `resources/read`. Discovery is optional.

**Local stdio.** The desktop launcher downloads a private Python runtime on first
use. Only a local data directory requires the full ArchiveBox CLI. Select an
initialized directory in Claude Desktop or link it to `~/.config/archivebox/mcp/data`
and restart the client. This enables local CLI and Python shell access as the
collection owner. With the CLI installed, run `archivebox mcp` in the collection
or `archivebox mcp --remote` for saved servers only. Send one JSON-RPC message per line.

### Example Client

```python
import json
import subprocess

request = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": {"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}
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
assert response["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "archivebox-mcp"
```

### Example Requests

**Discover capabilities**
```json
{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}
```

**List tools**
```json
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}
```

**Read snapshots over HTTP or through a saved connection**
```json
{
  "jsonrpc":"2.0",
  "id":3,
  "method":"tools/call",
  "params":{
    "_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}},
    "name":"list",
    "arguments":{"path":"/api/v1/core/snapshots","limit":5}
  }
}
```

## Supported MCP Methods

- `server/discover` - Inspect supported versions and capabilities when needed
- `resources/list` and `resources/templates/list` - Browse model listings and record URI templates
- `resources/read` - Read a listing or record by URI
- `tools/list` - List the public tools and their schemas
- `tools/call` - Run a tool with the arguments from its schema

Follow `nextCursor` by passing it unchanged as `cursor` to the same listing method.
The desktop plugins page by collection. Use the returned URI for `resources/read`.
For example, a direct HTTP client can read `archivebox://collection/api/v1/core/snapshots`.
Use `list` with the endpoint’s filters and pagination options for more records.

## Available Tools

| Tool | When to use it |
| --- | --- |
| `list` | Read records from an approved listing. Pass filters alongside `path`. |
| `config_search` / `config_set` | Inspect or change Machine defaults or a named Persona’s settings. Set a value to `null` to inherit. |
| `api` | Call another JSON operation using its OpenAPI path, method and fields. Check the scope before a write. |
| `agent` | Pass a prompt to start a session. Reuse `session_id` on the same server to read progress or send another prompt. |
| `servers` | In a desktop client, manage connections or check which URLs are saved. Text-only clients get a local settings link valid for up to 15 minutes. |
| `help` | Optional reference. Try `setup`, `snapshot list`, `/api/v1/` or a schema reference as `command`. |

The local collection tools are `add`, `search`, `crawl`, `snapshot`, `archiveresult`,
`folder`, `importer`, and `shell`. Model tools group their native CLI subcommands
under an `action` argument. `folder` includes CRUD, rule discovery, and membership
moves. `importer` includes CRUD, catalog discovery, source actions, and run history.
The `snapshot` list action exposes folder selection and static ZIP/unified WACZ
exports using the same options as the CLI.

## Architecture

### Dynamic Introspection

The server validates JSON operations against its OpenAPI schema. New JSON routes
are available through `api` and `help` without rebuilding either plugin. Register
readable model listings and detail templates in `LIST_PATHS` and `DETAIL_PATHS`
on the server. Authentication endpoints and binary downloads stay outside these tools.

Inspect the local tool definitions in an initialized collection.

```python
from archivebox.mcp.server import MCPServer

tools = MCPServer().get_public_tool_definitions()
assert {tool["name"] for tool in tools}
assert all("inputSchema" in tool for tool in tools)
```

### Tool Execution

HTTP operations use the registered Django Ninja views. Local commands use Click’s `CliRunner`. This check lists tools without executing them.

```python
from archivebox.mcp.server import MCPServer

response = MCPServer(remote_only=True).handle_request(
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": {"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}},
)
assert response["id"] == 2
assert response["result"]["tools"]
assert all("name" in tool and "inputSchema" in tool for tool in response["result"]["tools"])
```

## Files

- `server.py` - Discovery, tools, model resources and local CLI execution
- `views.py` - Authenticated Streamable HTTP endpoint
- `remote.py` - Saved connections and HTTP requests
- `archivebox.sh`, `setup.py` and `login.py` - Desktop launcher, settings and sign-in
- `archivebox/cli/archivebox_mcp.py` - CLI entry point
- `apps.py`, `__init__.py` - Django app boilerplate

## MCP Specification

Uses the [MCP 2026-07-28 specification](https://modelcontextprotocol.io/specification/2026-07-28).

## Sources

- [ArchiveBox development guide](https://github.com/ArchiveBox/ArchiveBox/blob/dev/AGENTS.md) and [abx-dl development guide](https://github.com/ArchiveBox/abx-dl/blob/main/AGENTS.md)
- [OpenAI plugin guidelines](https://developers.openai.com/plugins/plugin-guidelines) and [skills](https://developers.openai.com/plugins/build/skills)
- [Anthropic tool design](https://www.anthropic.com/research/writing-tools-for-agents) and [skill authoring](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices)
