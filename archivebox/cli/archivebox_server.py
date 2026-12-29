#!/usr/bin/env python3

__package__ = "archivebox.cli"

import sys
import os
import socket
import subprocess
import time
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address, IPv6Address
from collections.abc import Iterable

import rich_click as click
from rich import print
from rich.style import Style
from rich.text import Text

from archivebox.config import CONSTANTS
from archivebox.misc.util import docstring, enforce_types


_LOCAL_BIND_HOSTS = frozenset({"0.0.0.0", "::", "::0", "127.0.0.1", "::1"})


def _is_ipv4_literal(host: str) -> bool:
    try:
        IPv4Address(host)
    except ValueError:
        return False
    return True


def _is_ipv6_literal(host: str) -> bool:
    if host.startswith("[") != host.endswith("]"):
        return False
    try:
        IPv6Address(host.removeprefix("[").removesuffix("]"))
    except ValueError:
        return False
    return True


def _bind_host_looks_like_ip(host: str) -> bool:
    host = host.strip("[]")
    if not host or host in _LOCAL_BIND_HOSTS:
        return False
    return _is_ipv4_literal(host) or _is_ipv6_literal(host)


def _split_bind_spec(spec: str) -> tuple[str, str]:
    """Split a ``host:port`` / ``host`` / ``port`` spec into ``(host, port)``.

    The empty strings stand in for "not provided"; the caller fills in
    defaults. Bracketed IPv6 literals like ``[::1]:5797`` are handled.
    """
    spec = (spec or "").strip()
    if not spec:
        return "", ""
    if spec.startswith("["):
        # Bracketed IPv6: ``[::1]`` or ``[::1]:5797``
        end = spec.find("]")
        if end == -1:
            return spec, ""  # malformed; let validator reject it
        host = spec[: end + 1]
        rest = spec[end + 1 :]
        if rest.startswith(":"):
            return host, rest[1:]
        if rest:
            return spec, ""  # reject trailing text after a bracketed literal
        return host, ""
    if _is_ipv6_literal(spec):
        # A bare IPv6 literal has no port. Ports require [address]:port.
        return f"[{spec}]", ""
    if ":" in spec:
        host, _, port = spec.rpartition(":")
        return host, port
    # Bare token: digits = port, anything else = host
    if spec.isdigit():
        return "", spec
    return spec, ""


def _parse_and_validate_bind_spec(spec: str) -> tuple[str, str]:
    """Resolve a CLI/config bind spec to ``(host, port)`` or hard-error.

    Accepts only IP literals (v4 or v6) or the special string ``localhost``
    (normalized to ``127.0.0.1``). Bare hostnames are rejected because the
    bind address feeds the HTTP worker, which listens on a numeric address;
    public hostnames belong in ``BASE_URL`` instead. Empty values fall back
    to ``127.0.0.1`` / ``5797``.
    """
    raw_host, raw_port = _split_bind_spec(spec)
    host = raw_host.strip()
    port = (raw_port or "").strip() or "5797"

    if host == "" or host.lower() == "localhost":
        host = "127.0.0.1"
    elif _is_ipv6_literal(host):
        address = IPv6Address(host.strip("[]"))
        if address.ipv4_mapped:
            if address.scope_id:
                print("[red][X] IPv4-mapped BIND_ADDR addresses cannot have a zone identifier; use the IPv4 address.[/red]")
                sys.exit(1)
            # Mapped literals denote an IPv4 listener. Keep IPv4 peers native
            # so their reverse-proxy trust rules retain the same meaning.
            host = str(address.ipv4_mapped)
        else:
            scope = address.scope_id
            if scope and not scope.isdecimal():
                # Linux getaddrinfo rejects interface names on loopback and
                # global addresses. Normalize once before port probes,
                # Uvicorn, and Django's reloader so every path binds the same
                # interface, including scoped loopback/global literals.
                try:
                    scope = str(socket.if_nametoindex(scope))
                except OSError as error:
                    print(f"[red][X] Invalid BIND_ADDR interface {scope!r}: {error}[/red]")
                    sys.exit(1)
            literal = address.compressed.split("%", 1)[0]
            host = f"[{literal}%{scope}]" if scope else f"[{literal}]"
    elif _is_ipv4_literal(host):
        pass
    else:
        print(
            f"[red][X] Invalid BIND_ADDR host {host!r}: must be an IP literal or 'localhost'.[/red]",
        )
        print(
            "[red]    Hostnames like archive.example.com are not valid bind addresses. The server[/red]",
        )
        print(
            "[red]    listens on numeric addresses only. Bind to 0.0.0.0 and set BASE_URL instead:[/red]",
        )
        print(
            f"[red]      BASE_URL=https://{host} archivebox server 0.0.0.0:{port}[/red]",
        )
        sys.exit(1)

    try:
        port_int = int(port)
    except ValueError:
        print(f"[red][X] Invalid BIND_ADDR port {port!r}: must be an integer 1-65535.[/red]")
        sys.exit(1)
    if not (0 < port_int < 65536):
        print(f"[red][X] Invalid BIND_ADDR port {port_int}: must be 1-65535.[/red]")
        sys.exit(1)

    return host, port


def _print_server_startup_warnings(config, host: str, port: str) -> None:
    """Print startup-time security / routing warnings for the server command.

    Runs only from ``archivebox server`` so other entry points (manage shell,
    plugin lookups, etc.) don't repeat this banner on every config load.
    """
    if config.IS_LOWER_SECURITY_MODE:
        print(
            f"[yellow][!] WARNING: ArchiveBox is running with SERVER_SECURITY_MODE={config.SERVER_SECURITY_MODE}[/yellow]",
        )
        print("[yellow]    Archived pages may share an origin with privileged app routes in this mode.[/yellow]")
        print("[yellow]    To switch to the safer isolated setup:[/yellow]")
        print("[yellow]      1. Set SERVER_SECURITY_MODE=safe-subdomains-fullreplay[/yellow]")
        print("[yellow]      2. Point *.archivebox.localhost (or your chosen base domain) at this server[/yellow]")
        print(
            "[yellow]      3. Configure wildcard DNS/TLS or your reverse proxy so admin., web., api., and snapshot subdomains resolve[/yellow]",
        )
        print()

    # ``config.BASE_URL`` is the merged value (env > Machine.config > file >
    # default), which is what the running server will actually use. Earlier we
    # gated the "BASE_URL not set" warning on ``os.environ["BASE_URL"]`` alone,
    # which fired noisily when the user pinned BASE_URL via Machine.config /
    # ArchiveBox.conf instead of via env.
    from archivebox.core.routes_util import configured_base_urls

    base_urls = configured_base_urls(config.BASE_URL)
    if base_urls:
        # BASE_URL is pinned. The only thing left to surface is a port
        # mismatch — bind port ≠ BASE_URL's explicit port usually means the
        # operator started the server with the wrong ``archivebox server PORT``
        # argument (or forgot to update one side after moving the listener).
        # A reverse-proxy setup typically omits the port in BASE_URL
        # (``https://archive.example.com``), so we only warn when BASE_URL
        # carries an explicit port — otherwise we'd nag every proxy deployment.
        from urllib.parse import urlparse

        try:
            base_port = urlparse(base_urls[0]).port
            # A reverse proxy and the direct listener can have different
            # ports. A matching direct origin makes that setup intentional.
            if any(str(urlparse(url).port) == str(port) for url in base_urls):
                return
        except (ValueError, TypeError):
            base_port = None
        if base_port is not None:
            print(
                f"[yellow][!] BASE_URL ({base_urls[0]}) port {base_port} does not match the port the server is running on ({port}). "
                "Make sure this is intentional![/yellow]",
            )
            print()
        return

    # If the user is upgrading from 0.7.3 and already had
    # CSRF_TRUSTED_ORIGINS set, get_base_url() will silently use that as the
    # implicit BASE_URL. Surface what we picked so the user knows where their
    # links / redirects are going — and tell them how to make it explicit.
    from archivebox.core.routes_util import derive_base_url_from_csrf

    csrf_derived = derive_base_url_from_csrf(config)
    if csrf_derived:
        print(
            f"[yellow][!] BASE_URL is not set; auto-derived [bold]{csrf_derived}[/bold] from a single CSRF_TRUSTED_ORIGINS entry.[/yellow]",
        )
        print(
            "[yellow]    Links / redirects / cookies will use that origin. To silence this hint, set BASE_URL[/yellow]",
        )
        print(
            f"[yellow]    explicitly: [bold]BASE_URL={csrf_derived}[/bold] (matches your existing CSRF_TRUSTED_ORIGINS).[/yellow]",
        )
        print()
        return

    # BASE_URL was not set explicitly. The routes_util derivation gives one of
    # three results, with very different risk profiles — show a tailored hint
    # so new users coming from the 0.7.x single-domain world know whether the
    # default is fine for them or needs attention.
    if _bind_host_looks_like_ip(host):
        # Real IP literal: subdomain routing can't work, URLs leak the IP.
        # This is the most urgent case.
        print(
            f"[yellow][!] WARNING: BASE_URL is not set and BIND_ADDR resolves to an IP literal ({host}).[/yellow]",
        )
        print(
            "[yellow]    Snapshot / admin / api URLs will be generated with the IP, and subdomain[/yellow]",
        )
        print(
            "[yellow]    routing cannot work against an IP address. Set BASE_URL explicitly, e.g.[/yellow]",
        )
        print(
            "[yellow]      BASE_URL=https://archive.example.com archivebox server 0.0.0.0:5797[/yellow]",
        )
        if config.USES_SUBDOMAIN_ROUTING:
            print(
                "[yellow]    Or switch SERVER_SECURITY_MODE to a one-domain mode if you can't run a hostname.[/yellow]",
            )
        print()
    else:
        # Loopback / wildcard bind. The routes_util default of
        # http://archivebox.localhost:PORT works in a browser on the same
        # machine, but anything else (reverse proxy, k8s ingress, LAN client)
        # needs BASE_URL set. (Real hostnames can't reach this branch — the
        # bind validator rejects them upfront.)
        print(
            "[yellow][!] BASE_URL is not set. Generated URLs will fall back to http://archivebox.localhost:<port>.[/yellow]",
        )
        print(
            "[yellow]    That's fine for local browsing on this machine. Set BASE_URL when running behind[/yellow]",
        )
        print(
            "[yellow]    a reverse proxy / ingress / public hostname, e.g.[/yellow]",
        )
        print(
            "[yellow]      BASE_URL=https://archive.example.com archivebox server 0.0.0.0:5797[/yellow]",
        )
        print()


@enforce_types
def server(
    runserver_args: Iterable[str] | None = None,
    reload: bool = False,
    debug: bool = False,
    daemonize: bool = False,
    nothreading: bool = False,
    web_only: bool = False,
    createsuperuser: bool = False,
) -> None:
    """Run the ArchiveBox HTTP server"""
    from archivebox.config.common import get_config

    config = get_config()
    runserver_args = list(runserver_args or (config.BIND_ADDR,))

    run_in_debug = config.DEBUG or debug or reload
    if debug or reload:
        os.environ["DEBUG"] = "True"

    from django.contrib.auth.models import User

    if createsuperuser:
        from archivebox.cli.archivebox_manage import manage

        manage(args=["createsuperuser"])
        print()

    # First non-empty positional arg is the bind spec; otherwise inherit from
    # config (which defaults to "127.0.0.1:5797"). _parse_and_validate_bind_spec
    # hard-errors on hostnames so the rest of the server can assume a numeric
    # bind host.
    bind_spec = next((arg for arg in runserver_args if arg), "")
    host, port = _parse_and_validate_bind_spec(bind_spec)

    from archivebox.personas.models import Persona

    # Validate local profile paths before Chrome uses them. Startup must not
    # recreate a fixture the owner removed after the migration.
    if persona := Persona.find_named("Default"):
        persona.ensure_dirs()

    if not User.objects.filter(is_superuser=True).exclude(username="system").exists():
        from archivebox.core.routes_util import build_admin_url

        print()
        print("[violet]Hint:[/violet] Open the Admin UI to create the first admin and finish web setup:")
        runtime_config = config.model_copy(update={"BIND_ADDR": f"{host}:{port}"})
        print(f"      [green]{build_admin_url('/admin/', config=runtime_config)}[/green]")
        if not config.BASE_URL and host not in ("127.0.0.1", "localhost"):
            print("      (When running remotely, replace localhost with this server's IP address or hostname.)")
        print()

    if daemonize and os.environ.get("ARCHIVEBOX_SERVER_DAEMON_CHILD") != "1":
        from archivebox.workers.supervisord_util import resolve_env_binary, writable_log_path

        log_path = writable_log_path(CONSTANTS.LOGS_DIR / "server.log")
        daemon_env = os.environ.copy()
        daemon_env["ARCHIVEBOX_SERVER_DAEMON_CHILD"] = "1"
        daemon_cmd = [str(resolve_env_binary("archivebox")), "server"]
        if debug:
            daemon_cmd.append("--debug")
        if reload:
            daemon_cmd.append("--reload")
        if nothreading:
            daemon_cmd.append("--nothreading")
        if web_only:
            daemon_cmd.append("--web-only")
        daemon_cmd.extend(runserver_args)
        with log_path.open("a", encoding="utf-8") as log_file:
            proc = subprocess.Popen(
                daemon_cmd,
                cwd=os.getcwd(),
                env=daemon_env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=log_file,
                start_new_session=True,
            )
        deadline = time.monotonic() + 30
        probe_host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host.strip("[]"), host.strip("[]"))
        while (remaining := deadline - time.monotonic()) > 0:
            if proc.poll() is not None:
                print(f"[red][X] ArchiveBox daemon server exited early with code {proc.returncode}. See {log_path}[/red]")
                sys.exit(proc.returncode or 1)
            # Uvicorn binds before any worker has finished ASGI startup.
            connection = HTTPConnection(probe_host, int(port), timeout=min(0.25, remaining))
            try:
                connection.request("HEAD", "/health/")
                response = connection.getresponse()
                if response.status == 200 and response.getheader("X-ArchiveBox-Health") == "OK":
                    break
            except (OSError, HTTPException):
                pass
            finally:
                connection.close()
            time.sleep(0.1)
        else:
            print(f"[red][X] ArchiveBox daemon server pid={proc.pid} did not become ready. See {log_path}[/red]")
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            sys.exit(1)
        return

    os.environ["BIND_ADDR"] = f"{host}:{port}"
    from archivebox.core.routes_util import get_base_url

    # Reload once after setting the bind address so the admin URL and
    # startup warnings agree on the effective routing and security settings.
    runtime_config = get_config()
    base_url = get_base_url(config=runtime_config).rstrip("/")
    admin_url = f"{base_url}/admin/"

    from archivebox.workers.supervisord_util import (
        active_supervisord_runtime_components,
        format_runtime_components,
        start_server_workers,
        stop_existing_supervisord_process,
        is_port_in_use,
    )
    from archivebox.machine.models import Process
    from archivebox.core.takeover_util import (
        RUNTIME_STACK_STARTING,
        command_owns_runtime_stack,
        current_command,
        foreground_runner_owner,
        runtime_stack_owner,
        standby_until_runtime_stack_needed,
        wait_for_foreground_update,
    )
    from archivebox.core.shutdown_util import (
        configured_stopwaitsecs,
        foreground_parent_watchdog,
        foreground_shutdown_phase,
        foreground_shutdown_signals,
    )

    if run_in_debug:
        print("[green][+] Starting ArchiveBox webserver in DEBUG mode...[/green]")
    else:
        print("[green][+] Starting ArchiveBox webserver...[/green]")
    bind_url = f"http://{host}:{port}"
    bind_message = Text.from_markup(
        "    [blink][green]>[/green][/blink] Starting ArchiveBox webserver on [dim]BIND_ADDR[/dim] ",
    )
    bind_message.append(bind_url, style=Style(color="deep_sky_blue4", link=bind_url))
    print(bind_message)
    admin_message = Text.from_markup("    [green]>[/green] Log in to ArchiveBox Admin UI on [dim]BASE_URL [/dim] ")
    admin_message.append(admin_url, style=Style(color="deep_sky_blue3", link=admin_url))
    print(admin_message)
    print("    > Writing ArchiveBox error log to ./logs/errors.log")
    print()

    _print_server_startup_warnings(runtime_config, host, port)
    command = current_command(Process.TypeChoices.SERVER, data_dir=CONSTANTS.DATA_DIR, url=bind_url, worker_type=RUNTIME_STACK_STARTING)

    def workers_started() -> None:
        command.worker_type = ""
        command.save(update_fields=["worker_type"])

    from archivebox.config.common import normalize_runtime_config
    from archivebox.plugins.discovery import current_process_attributes, plugin_operation

    operation_config = normalize_runtime_config(runtime_config)
    operation_attributes = current_process_attributes()

    def still_owns_runtime_stack() -> bool:
        # This is polled at the log-tail cadence. Keep the autocommit
        # connection open so SQLite can reuse its page cache between polls;
        # reconnecting here repeatedly rereads the process table while idle.
        with plugin_operation("command_owns_runtime_stack", operation_config, attributes=operation_attributes):
            return command_owns_runtime_stack(command, data_dir=CONSTANTS.DATA_DIR)

    try:
        with (
            foreground_shutdown_signals(),
            foreground_parent_watchdog(enabled=os.environ.get("ARCHIVEBOX_SERVER_DAEMON_CHILD") != "1"),
        ):
            while True:
                standby_result = standby_until_runtime_stack_needed(command, data_dir=CONSTANTS.DATA_DIR)
                if command.worker_type != RUNTIME_STACK_STARTING:
                    command.worker_type = RUNTIME_STACK_STARTING
                    command.save(update_fields=["worker_type"])
                older_owner = runtime_stack_owner(data_dir=CONSTANTS.DATA_DIR, exclude_id=command.id) or foreground_runner_owner(
                    data_dir=CONSTANTS.DATA_DIR,
                    exclude_id=command.id,
                )
                takeover_components = active_supervisord_runtime_components()
                if older_owner and takeover_components:
                    print(
                        "[yellow][*] Taking over "
                        f"{format_runtime_components(takeover_components)} from older existing archivebox process (pid={older_owner.pid}).[/yellow]",
                    )
                wait_for_foreground_update(data_dir=CONSTANTS.DATA_DIR, timeout=configured_stopwaitsecs(()))
                if not still_owns_runtime_stack():
                    continue
                with plugin_operation("stop_existing_supervisord_process", operation_config, attributes=operation_attributes):
                    stop_existing_supervisord_process()
                if is_port_in_use(host, int(port)):
                    print(f"[red][X] Error: Port {port} is already in use[/red]")
                    print(f"    Another process outside this ArchiveBox runtime is listening on {host}:{port}")
                    sys.exit(1)

                result = start_server_workers(
                    host=host,
                    port=port,
                    daemonize=False,
                    debug=run_in_debug,
                    reload=reload,
                    nothreading=nothreading,
                    web_only=web_only,
                    keep_running=still_owns_runtime_stack,
                    should_stop_supervisord=still_owns_runtime_stack,
                    on_started=workers_started,
                    startup_operation=plugin_operation("start_server_workers", operation_config, attributes=operation_attributes),
                    resumed_from_pid=standby_result.get("previous_owner_pid") if standby_result.get("resumed") else None,
                )
                if result == "interrupted":
                    break
                if not still_owns_runtime_stack():
                    continue
                if result == "exited":
                    print("[yellow][*] Runtime stack exited while this parent is still leader; restarting...[/yellow]")
                    continue
                break
    except KeyboardInterrupt:
        pass
    finally:
        from django.db import connections

        try:
            # A handled shutdown signal has already unwound worker cleanup.
            # Persist our own exit: a later Compose container cannot validate
            # this PID namespace and must not mistake this row for a live owner.
            # Abrupt death still requires independent startup liveness checks;
            # this only records cleanup that actually finished in this process.
            with foreground_shutdown_phase("record server exit"):
                command.mark_exited()
        finally:
            with foreground_shutdown_phase("close DB connections"):
                connections.close_all()
    print("\n[i][green][🟩] ArchiveBox server shut down gracefully.[/green][/i]")


@click.command()
@click.argument("runserver_args", nargs=-1)
@click.option("--reload", is_flag=True, help="Enable auto-reloading when code or templates change")
@click.option("--debug", is_flag=True, help="Enable DEBUG=True mode with more verbose errors")
@click.option("--nothreading", is_flag=True, help="Force runserver to run in single-threaded mode")
@click.option("--daemonize", is_flag=True, help="Run the server in the background as a daemon")
@click.option("--web-only", is_flag=True, help="Serve the web UI and REST API only. Other servers run queued jobs and services.")
@click.option("--createsuperuser", is_flag=True, help="Run archivebox manage createsuperuser before starting the server")
@docstring(server.__doc__)
def main(**kwargs):
    server(**kwargs)


if __name__ == "__main__":
    main()
