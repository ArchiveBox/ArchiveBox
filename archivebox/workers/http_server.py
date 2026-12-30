"""Run Uvicorn with explicit listeners so [::] serves both IP families."""

import argparse
import asyncio
import logging
import os
import socket
from contextlib import ExitStack
from ipaddress import IPv6Address, ip_address

import uvicorn
from uvicorn.supervisors import Multiprocess

from archivebox.workers.memory_observer import MemoryObserver


def _check_postgres_writer(conn):
    # Replace the pool's empty-query ping with one round trip that also
    # detects a demotion. libpq only checks target_session_attrs on connect.
    from psycopg import OperationalError

    with conn.cursor() as cursor:
        cursor.execute("SHOW transaction_read_only")
        if cursor.fetchone() == ("off",):
            return
    conn.close()
    raise OperationalError("PostgreSQL session became read-only")


class WorkerApplication:
    """Initialize and close each spawned worker through ASGI lifespan."""

    def __init__(self):
        self.application = None
        self.workers = 1

    async def update_request_limit(self):
        from archivebox.workers.resource_admission import resource_admission

        assert self.application is not None, "Worker startup has not completed"
        # Read local resource/cgroup measurements off the event loop, once per
        # sampling interval rather than adding filesystem work to each request.
        limit = await asyncio.to_thread(resource_admission.http_request_limit, self.workers, self.application.active)
        self.application.resource_sample = resource_admission.http_sample
        if limit != self.application.max_active:
            self.application.max_active = limit
            logging.getLogger("uvicorn.error").info("HTTP request limit: total=%s workers=%d", limit, self.workers)

    @staticmethod
    def load():
        # Select the worker's SQLite defaults before Django opens a connection.
        from archivebox.core.sqlite_backend import use_sqlite_default_page_cache

        use_sqlite_default_page_cache()

        # Django startup reads the collection database. Do that outside the
        # event loop, independently in each worker rather than in the manager.
        from archivebox.core.asgi import application
        from archivebox.core.replay_admission import ReplayAdmission
        from archivebox.config import CONSTANTS
        from archivebox.machine.models import Process
        from django.db import connection
        from django.urls import reverse

        # Uvicorn spawns these children directly, bypassing Django runserver's
        # registration. Each child owns a distinct Process row and log files.
        Process.current().mark_running(
            process_type=Process.TypeChoices.WORKER,
            worker_type=os.environ.get("SUPERVISOR_PROCESS_NAME", "worker_uvicorn"),
            pwd=str(CONSTANTS.DATA_DIR),
            timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
        )

        # Register admin URLs before accepting requests. Public-index templates,
        # SVG sprites and the public suffix list remain cached on first use by
        # their views. Admin uses individual icon assets, so prewarming public
        # symbols adds filesystem reads and SVG parsing to every HTTP worker.
        reverse("public-index")

        if connection.vendor == "postgresql":
            # ASGI closes each request's thread-local connection. Reuse the
            # underlying sessions across requests (including thumbnail bursts)
            # without multiplying idle connections in CLI and capture processes.
            # Close the startup connection before Django starts using the pool.
            connection.close()
            options = connection.settings_dict["OPTIONS"]
            # Each Uvicorn process owns a pool. Psycopg releases only one
            # unused session per max_idle interval, so its ten-minute default
            # can pin a short thumbnail burst across the cluster for over an
            # hour. Shrink on the same timescale as HTTP keep-alive.
            pool = options.setdefault("pool", {"min_size": 0, "max_size": 8, "max_idle": 5, "timeout": 10})
            # A single DNS name or proxy can also change writers. Respect
            # the same libpq requirement on checkout as on first connect.
            if options.get("target_session_attrs", os.environ.get("PGTARGETSESSIONATTRS")) == "read-write":
                pool.setdefault("check", _check_postgres_writer)
            connection.settings_dict["CONN_HEALTH_CHECKS"] = True

        assert isinstance(application, ReplayAdmission)
        return application

    @staticmethod
    def shutdown():
        from django.apps import apps
        from django.db import connection
        from archivebox.machine.models import Process

        # A graceful lifespan shutdown ends this child, not its Supervisor or
        # Uvicorn manager. Abrupt exits remain the existing recovery's job.
        process = Process.current_readonly()
        if process is not None:
            process.mark_exited(exit_code=0)

        for app in apps.get_app_configs():
            shutdown = getattr(app, "shutdown", None)
            if callable(shutdown):
                try:
                    shutdown()
                except Exception:
                    logging.getLogger(__name__).exception("Application shutdown failed: %s", app.name)

        if connection.vendor == "postgresql":
            connection.close()
            getattr(connection, "close_pool")()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "lifespan":
            assert self.application is not None, "Worker startup has not completed"
            from archivebox.plugins.discovery import current_process_attributes

            # Core startup already registered this worker. Expose its cached
            # identity to application plugins without a query on every request.
            scope = {**scope, "archivebox.process": current_process_attributes()}
            return await self.application(scope, receive, send)

        message = await receive()
        assert message["type"] == "lifespan.startup"
        self.application = await asyncio.to_thread(self.load)
        self.workers = max(1, int(os.environ.get("WEB_CONCURRENCY", "1")))
        await self.update_request_limit()
        observer = MemoryObserver().start()
        shutdown = asyncio.create_task(receive())
        try:
            await send({"type": "lifespan.startup.complete"})
            from django_model_workers.resource_admission import RESOURCE_RECHECK_SECONDS

            # Reuse the lifespan wait to refresh available capacity. Requests
            # never wait for a sample, and lower budgets don't cancel work that
            # was already admitted. No separate admission queue is created.
            while not shutdown.done():
                await asyncio.wait({shutdown}, timeout=RESOURCE_RECHECK_SECONDS)
                if not shutdown.done():
                    await self.update_request_limit()
            message = shutdown.result()
            assert message["type"] == "lifespan.shutdown"
        finally:
            shutdown.cancel()
            await asyncio.gather(shutdown, return_exceptions=True)
            stopped = await asyncio.to_thread(observer.stop)
            logging.getLogger("uvicorn.error").log(
                logging.INFO if stopped else logging.WARNING,
                "worker_memory_stopped" if stopped else "worker_memory_stop_pending",
            )
            await asyncio.to_thread(self.shutdown)
        await send({"type": "lifespan.shutdown.complete"})


application = WorkerApplication()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--ws-max-size", type=int, default=1048576)
    parser.add_argument("--workers", type=int, default=None)
    args = parser.parse_args()
    if args.workers is not None and args.workers < 1:
        parser.error("workers must be at least one")
    address = ip_address(args.host.strip("[]"))
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        if address.scope_id is not None:
            parser.error("IPv4-mapped addresses cannot have an IPv6 interface scope")
        address = address.ipv4_mapped
    host = str(address)
    config = uvicorn.Config(
        "archivebox.workers.http_server:application",
        host=host,
        port=args.port,
        lifespan="on",
        workers=args.workers,
        ws_max_size=args.ws_max_size,
        # Django owns proxy trust and must receive the original socket peer.
        proxy_headers=False,
        # A pipelined/keepalive request must not inherit the previous request's
        # context when the transport resumes reading during response delivery.
        reset_contextvars=True,
    )
    if config.workers < 1:
        parser.error("workers must be at least one")
    # Spawned workers must divide the machine's budget by the actual CLI/env
    # worker count rather than each admitting the entire host's capacity.
    os.environ["WEB_CONCURRENCY"] = str(config.workers)
    addresses = [(host, socket.AF_INET6 if ":" in host else socket.AF_INET)]
    if host == "::":
        # asyncio otherwise silently makes [::] IPv6-only. Separate sockets
        # also retain ordinary IPv4 peer addresses for Django's proxy checks.
        addresses.append(("0.0.0.0", socket.AF_INET))
    with ExitStack() as stack:
        sockets = []
        for address, family in addresses:
            # Preserve sin6_scope_id for link-local listeners. Passing only
            # (host%interface, port) to bind loses the scope on Linux.
            sockaddr = socket.getaddrinfo(address, args.port, family, socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)[0][4]
            sockets.append(stack.enter_context(socket.create_server(sockaddr, family=family)))
        # Match Uvicorn's bind_socket announcement for prebound listeners.
        for listener in sockets:
            logging.getLogger("uvicorn.error").info("Uvicorn running on socket %s", listener.getsockname())
        if config.workers > 1:
            Multiprocess(config, sockets=sockets).run()
        else:
            uvicorn.Server(config).run(sockets=sockets)


if __name__ == "__main__":
    main()
