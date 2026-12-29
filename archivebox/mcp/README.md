# ArchiveBox MCP Server

[ArchiveBox](https://archivebox.io/) is an open source, self-hosted web archiving app.
Save pages as HTML, PDFs, screenshots and more so you can still search and
read them years after the originals disappear.

## Usage

- **[archivebox SKILL.md](https://github.com/ArchiveBox/ArchiveBox/blob/dev/skills/archivebox/SKILL.md)** — Set up ArchiveBox, import bookmarks, schedule crawls and manage your collection.
- **[abx-dl SKILL.md](https://github.com/ArchiveBox/abx-dl/blob/main/skills/abx-dl/SKILL.md)** — Save a single page and its files to a directory without setting up a server.
- **[`archivebox mcp`](#archivebox-mcp)** — Connect Claude Code, Codex, OpenCode, Pi or any other agent that supports the Model Context Protocol (MCP).
- **[ChatGPT Desktop Plugin](#chatgpt-desktop-plugin)** — Install ArchiveBox in ChatGPT and connect your servers from a local chat.
- **[Claude Desktop Plugin](#claude-desktop-plugin)** — Install the ArchiveBox extension in Claude and connect a server or open a local collection.

## Features

Archive the sources you cite as you write a report, find an earlier version of
a story after a correction, or compare two archives before retiring a server.

- **Crawl a site recursively.** Follow links to articles and PDFs, set a depth
  limit and skip login pages and calendars.
- **Back up your bookmarks, social media posts, photos & videos.** Schedule
  recurring imports to pick up new posts.
- **Check what actually got saved.** Find pages that returned a login screen
  and retry them with a browser profile signed in to the site.

## ChatGPT Desktop Plugin

Run these commands with the Codex CLI from the root of an
[ArchiveBox dev checkout](https://github.com/ArchiveBox/ArchiveBox/tree/dev).
Keep the checkout for marketplace updates.

```sh
codex plugin marketplace add ./archivebox/mcp
codex plugin add archivebox@archivebox
```

<p>
  <img align="top" width="42%" alt="ArchiveBox in ChatGPT Desktop Plugins" src="https://github.com/user-attachments/assets/abcd7c41-d729-4cc5-920a-56fa6763ee3d">
  <img align="top" width="56%" alt="ArchiveBox plugin settings in ChatGPT Desktop" src="https://github.com/user-attachments/assets/417f4734-ac25-49cb-82f5-b18d37a75824">
</p>

Start a new local chat with ArchiveBox. If you're new to ArchiveBox, ChatGPT
can help you [set up a server](https://github.com/ArchiveBox/ArchiveBox#quickstart).
If you already run one, open [ArchiveBox settings](#connect-to-archivebox) from chat.

<img width="720" alt="Starting ArchiveBox setup in a local ChatGPT Desktop chat" src="https://github.com/user-attachments/assets/aeded320-6504-458c-afdb-df9820ac3e39">

## Claude Desktop Plugin

Build the extension from the root of an
[ArchiveBox dev checkout](https://github.com/ArchiveBox/ArchiveBox/tree/dev),
then open `ArchiveBox.mcpb` in Claude Desktop and choose **Install**.

```sh
npx @anthropic-ai/mcpb pack archivebox/mcp ArchiveBox.mcpb
```

<p>
  <img align="top" width="49%" alt="ArchiveBox in the Claude Desktop Extensions list" src="https://github.com/user-attachments/assets/a376e6fa-4d3e-4b3e-8b30-4cfda4308abe">
  <img align="top" width="49%" alt="ArchiveBox enabled in Claude Desktop with Local data directory empty" src="https://github.com/user-attachments/assets/a62cabfe-b7a8-4313-a5ff-d74e60751092">
</p>

To use a server, leave **Local data directory** empty and open
[ArchiveBox settings](#connect-to-archivebox) from chat. To work directly
with files on this computer, select an initialized ArchiveBox data directory.
This gives Claude access to the ArchiveBox CLI and Python shell as the collection owner.

<img width="100%" alt="Claude Desktop compares eight pages across two ArchiveBox servers and identifies a PDF and page images saved only locally." src="https://github.com/user-attachments/assets/0094b9b8-da5d-476e-9cd8-79e7f7239b2a">

## `archivebox mcp`

Connect your agent directly to ArchiveBox over HTTP, or have it start
`archivebox mcp` on your computer. Both give your agent access to the
[tools](#available-tools) and [resources](#supported-mcp-methods) in your archive.
See the [MCP specification](#mcp-specification) for the HTTP headers and JSON-RPC format.

[Claude Code](https://code.claude.com/docs/en/mcp) · [Codex](https://developers.openai.com/codex/mcp/) · [OpenCode](https://opencode.ai/docs/mcp-servers) · [Pi with pi-mcp-adapter](https://pi.dev/packages/pi-mcp-adapter)

**HTTP** — Append `/api/v1/mcp` to your ArchiveBox URL and
choose Streamable HTTP. Use an unrestricted superuser API key as the bearer
token. You can connect without installing ArchiveBox on your computer.

**Saved servers** — With the ArchiveBox CLI installed, configure your
agent to run `archivebox mcp --remote` over stdio. It uses the servers in
[ArchiveBox settings](#connect-to-archivebox). In Codex, run the following command once.

```sh
codex mcp add archivebox -- archivebox mcp --remote
```

<img width="100%" alt="ArchiveBox servers in MCP Inspector" src="https://github.com/user-attachments/assets/a1188cc3-074d-4065-8f5d-47b675a328f4">

**Local collection** — Set your agent's working directory to the initialized
ArchiveBox data directory and use `archivebox mcp` as its stdio command.
The agent can run local CLI commands and Python as the collection owner.

**Claude Code** also supports installing the plugin from the root of the
[ArchiveBox dev checkout](https://github.com/ArchiveBox/ArchiveBox/tree/dev).

```sh
claude plugin marketplace add ./archivebox/mcp
claude plugin install archivebox@archivebox
```

### Connect to ArchiveBox

Open ArchiveBox settings from chat. Scan the QR code from the ArchiveBox
server app or enter your server URL. Use HTTPS for network connections.
Sign in as a superuser to get an API key automatically, or paste an existing
unrestricted superuser key.

If you use the same server at home and on the road, enter its LAN,
[Tailscale](https://archivebox.io/guide/tailscale/) and public URLs together.
Add each server once to use it in both ChatGPT and Claude on this computer.
The first server is the default.

<img width="720" alt="ArchiveBox settings shared by ChatGPT Desktop and Claude Desktop showing three servers, their addresses and latency" src="https://github.com/user-attachments/assets/9c387e8e-54db-46e2-8692-f7dad1123dab">

**API keys** — On first connection ArchiveBox creates a persistent key or reuses
a valid one. The plugins save it in `~/.config/archivebox/mcp/servers/` with
access restricted to your user account. Removing a server deletes the local file.
To revoke the key for all apps using it, delete it in `/admin/api/apitoken/`.

The plugins download a private Python runtime on first use. Only a local
data directory requires the full ArchiveBox CLI. To use one outside Claude
Desktop, link it to `~/.config/archivebox/mcp/data` and restart the plugin.

### MCP Specification

ArchiveBox implements the [MCP 2026-07-28 specification](https://modelcontextprotocol.io/specification/2026-07-28).
Over stdio, send one JSON-RPC message per line.

**Direct HTTP.** Send each JSON-RPC request to `POST /api/v1/mcp` using
`Authorization: Bearer` with the server’s key. Every request requires an active
staff superuser. The admin site also accepts a same-origin superuser session with
CSRF protection. Send `Accept: application/json, text/event-stream`,
`Content-Type: application/json`, `MCP-Protocol-Version: 2026-07-28`,
`Mcp-Method` and matching request metadata. Set `Mcp-Name` to the tool name
or resource URI for `tools/call` or `resources/read`. Discovery is optional.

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

### Supported MCP Methods

- `server/discover` - Inspect supported versions and capabilities when needed
- `resources/list` - Find the URIs for snapshots, crawls, tags, folders, Personas and other resources
- `resources/templates/list` - Find the URI pattern for a single snapshot, crawl, tag, etc.
- `resources/read` - Read a resource by URI, e.g. the details of one crawl
- `tools/list` - List the public tools and their schemas
- `tools/call` - Run a tool with the arguments from its schema

With multiple servers connected, the plugins return one collection per page.
Pass `nextCursor` unchanged as `cursor` to the same method to get the next page.
Use the returned URI for `resources/read`.
For example, a direct HTTP client can read `archivebox://collection/api/v1/core/snapshots`.
Use `list` with the endpoint’s filters and pagination options for more records.

### Available Tools

To use a server other than the first one in settings, pass any of its saved URLs
as `server`. A client comparing two collections can make one call to each in parallel.

| Tool | When to use it |
| --- | --- |
| `list` | Find snapshots by URL, look up the results of a crawl or see which imports ran. Pass filters alongside `path`. |
| `config_search` / `config_set` | Inspect or change Machine defaults or a named Persona’s settings. Set a value to `null` to inherit. |
| `api` | Call another JSON operation using its OpenAPI path, method and fields. Check the scope before a write. |
| `agent` | For work that should continue after you close your chat, send the task to [ArchiveBox Agent](https://archivebox.io/agent/#tools) on the server. Follow up in `/admin/agent/` or from your chat. Requires OpenCode. |
| `servers` | Check which servers are connected or open ArchiveBox settings. Text-only clients get a local settings link valid for up to 15 minutes. |
| `help` | Optional reference. Try `setup`, `snapshot list`, `/api/v1/` or a schema reference as `command`. |

For `agent`, send a `prompt` and open the returned `session_url` to follow along
in ArchiveBox. Reuse `session_id` on the same server to read partial results or
send a follow-up.

With a local data directory you can also use `add`, `search`, `crawl`, `snapshot`,
`archiveresult`, `folder`, `importer` and `shell`. Pass the CLI subcommand as
`action` to move snapshots between folders, inspect folder rules, manage import
sources or check their run history. Use `snapshot` with `action=list` to export
a folder as a static ZIP or unified WACZ.

### Architecture

#### Dynamic Introspection

The server validates JSON operations against its OpenAPI schema. New JSON routes
are available through `api` and `help` without rebuilding either plugin. To expose
a route as an MCP resource, add its list URL to `LIST_PATHS` or its URL template
for individual records to `DETAIL_PATHS` in `server.py`. Authentication endpoints
and binary downloads stay outside these tools.

Inspect the local tool definitions in an initialized collection.

```python
from archivebox.mcp.server import MCPServer

tools = MCPServer().get_public_tool_definitions()
assert {tool["name"] for tool in tools}
assert all("inputSchema" in tool for tool in tools)
```

#### Tool Execution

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

### Files

- `server.py` - Discovery, tools, resources and local CLI execution
- `views.py` - Authenticated Streamable HTTP endpoint
- `remote.py` - Saved connections and HTTP requests
- `archivebox.sh`, `setup.py` and `login.py` - Desktop launcher, settings and sign-in
- `archivebox/cli/archivebox_mcp.py` - CLI entry point
- `apps.py`, `__init__.py` - Django app boilerplate

## Sources

- [ArchiveBox development guide](https://github.com/ArchiveBox/ArchiveBox/blob/dev/AGENTS.md) and [abx-dl development guide](https://github.com/ArchiveBox/abx-dl/blob/main/AGENTS.md)
- [OpenAI plugin guidelines](https://developers.openai.com/plugins/plugin-guidelines) and [skills](https://developers.openai.com/plugins/build/skills)
- [Anthropic tool design](https://www.anthropic.com/research/writing-tools-for-agents) and [skill authoring](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices)
