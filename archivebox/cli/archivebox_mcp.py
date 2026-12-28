#!/usr/bin/env python3
"""
archivebox mcp

Start the Model Context Protocol (MCP) server in stdio mode.
Exposes ArchiveBox workflow commands as MCP tools for AI agents.
"""

__package__ = "archivebox.cli"
__command__ = "archivebox mcp"

import rich_click as click

from archivebox.misc.util import docstring, enforce_types


@enforce_types
def mcp(remote: bool = False):
    """
    Start the MCP server in stdio mode for AI agent control.

    The MCP (Model Context Protocol) server exposes ArchiveBox workflow commands
    as tools that AI agents can discover and execute. It communicates via JSON-RPC
    2.0 over stdin/stdout.

    Local tools require an unrestricted superuser API key from a saved
    connection to this collection or ARCHIVEBOX_API_KEY.

    Example usage with an MCP client:
        archivebox mcp < requests.jsonl > responses.jsonl

    Or interactively:
        archivebox mcp
        {"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
        {"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
    """

    from archivebox.mcp.server import run_mcp_server

    # Run the stdio server (blocks until stdin closes)
    run_mcp_server(remote=remote)


@click.command()
@click.option("--remote/--local", default=False, help="Connect to saved servers or use the local collection with a superuser API key.")
@docstring(mcp.__doc__)
def main(**kwargs):
    """Start the MCP server in stdio mode"""
    mcp(**kwargs)


if __name__ == "__main__":
    main()
