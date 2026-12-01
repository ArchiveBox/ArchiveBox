"""Run Uvicorn with explicit listeners so [::] serves both IP families."""

import argparse
import asyncio
import logging
import os
import socket
from contextlib import ExitStack, contextmanager
from ipaddress import IPv6Address, ip_address
from logging.handlers import RotatingFileHandler

import uvicorn
from uvicorn.supervisors import Multiprocess

from archivebox.workers.memory_observer import MemoryObserver


class WorkerApplication:
    """Initialize and close each spawned worker through ASGI lifespan."""

    def __init__(self, *, manage_process=True):
        self.application = None
        self.workers = 1
        self.manage_process = manage_process

    async def update_request_limit(self):
        from archivebox.workers.resource_admission import resource_admission

        assert self.application is not None, "Worker startup has not completed"
        # Read local resource/cgroup measurements off the event loop, once per
        # sampling interval rather than adding filesystem work to each request.
        limit = await asyncio.to_thread(resource_admission.http_limit, self.workers, self.application.active)
        self.application.resource_sample = resource_admission.http_sample
        if limit != self.application.max_active:
            self.application.max_active = limit
            logging.getLogger("uvicorn.error").info("HTTP request limit: total=%d workers=%d", limit, self.workers)

    @staticmethod
    def load(*, register_process=True):
        # Django startup reads the collection database. Do that outside the
        # event loop, independently in each worker rather than in the manager.
        from archivebox.core.asgi import application
        from archivebox.core.replay_admission import ReplayAdmission
        from archivebox.config import CONSTANTS
        from archivebox.machine.models import Process
        from django.urls import reverse

        # Uvicorn spawns these children directly, bypassing Django runserver's
        # registration. Each child owns a distinct Process row and log files.
        if register_process:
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

        assert isinstance(application, ReplayAdmission)
        return application

    @staticmethod
    def shutdown():
        from archivebox.machine.models import Process

        # A graceful lifespan shutdown ends this child, not its Supervisor or
        # Uvicorn manager. Abrupt exits remain the existing recovery's job.
        process = Process.current_readonly()
        if process is not None:
            process.mark_exited(exit_code=0)

        WorkerApplication.shutdown_plugins()

    @staticmethod
    def shutdown_plugins():
        from django.apps import apps

        for app in apps.get_app_configs():
            shutdown = getattr(app, "shutdown", None)
            if callable(shutdown):
                try:
                    shutdown()
                except Exception:
                    logging.getLogger(__name__).exception("Application shutdown failed: %s", app.name)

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
        self.application = await asyncio.to_thread(self.load, register_process=self.manage_process)
        self.workers = max(1, int(os.environ.get("WEB_CONCURRENCY", "1")))
        await self.update_request_limit()
        observer = MemoryObserver().start()
        shutdown = asyncio.create_task(receive())
        try:
            await send({"type": "lifespan.startup.complete"})
            from archivebox.workers.resource_admission import RESOURCE_RECHECK_SECONDS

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
            # The server parent can stop HTTP while a newer command owns the
            # collection, then resume it. Keep its identity and plugin exporters
            # alive until the parent itself exits, not merely this HTTP lifetime.
            if self.manage_process:
                await asyncio.to_thread(self.shutdown)
        await send({"type": "lifespan.shutdown.complete"})


application = WorkerApplication()


@contextmanager
def http_server(host, port, *, workers=None, ws_max_size=1048576, app="archivebox.workers.http_server:application", log_file=None):
    address = ip_address(host.strip("[]"))
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        if address.scope_id is not None:
            raise ValueError("IPv4-mapped addresses cannot have an IPv6 interface scope")
        address = address.ipv4_mapped
    host = str(address)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        lifespan="on",
        workers=workers,
        ws_max_size=ws_max_size,
        # Django owns proxy trust and must receive the original socket peer.
        proxy_headers=False,
        # A pipelined/keepalive request must not inherit the previous request's
        # context when the transport resumes reading during response delivery.
        reset_contextvars=True,
        # The parent already installed Django's access-log redaction and plugin
        # handlers. Uvicorn's defaults must not replace them after setup.
        log_config=None if log_file else uvicorn.config.LOGGING_CONFIG,
    )
    if config.workers < 1:
        raise ValueError("workers must be at least one")
    # Spawned workers must divide the machine's budget by the actual CLI/env
    # worker count rather than each admitting the entire host's capacity.
    os.environ["WEB_CONCURRENCY"] = str(config.workers)
    addresses = [(host, socket.AF_INET6 if ":" in host else socket.AF_INET)]
    if host == "::":
        # asyncio otherwise silently makes [::] IPv6-only. Separate sockets
        # also retain ordinary IPv4 peer addresses for Django's proxy checks.
        addresses.append(("0.0.0.0", socket.AF_INET))
    with ExitStack() as stack:
        if log_file:
            from archivebox.core.settings_logging import NoisyRequestsFilter, StripANSIColorCodesFilter, SETTINGS_LOGGING

            # Keep the existing worker log surface even without a Supervisor
            # stdout pipe. Only HTTP records go here; they still reach the CLI.
            handler = RotatingFileHandler(log_file, maxBytes=25 * 1024 * 1024, backupCount=10)
            stack.callback(handler.close)
            handler.setFormatter(logging.Formatter(SETTINGS_LOGGING["formatters"]["plain"]["format"]))
            handler.addFilter(NoisyRequestsFilter())
            handler.addFilter(StripANSIColorCodesFilter())
            for name in ("uvicorn", "uvicorn.access"):
                logger = logging.getLogger(name)
                logger.addHandler(handler)
                stack.callback(logger.removeHandler, handler)
        sockets = []
        for address, family in addresses:
            # Preserve sin6_scope_id for link-local listeners. Passing only
            # (host%interface, port) to bind loses the scope on Linux.
            sockaddr = socket.getaddrinfo(address, port, family, socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)[0][4]
            sockets.append(stack.enter_context(socket.create_server(sockaddr, family=family)))
        # Match Uvicorn's bind_socket announcement for prebound listeners.
        for listener in sockets:
            logging.getLogger("uvicorn.error").info("Uvicorn running on socket %s", listener.getsockname())
        yield uvicorn.Server(config), sockets


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--ws-max-size", type=int, default=1048576)
    parser.add_argument("--workers", type=int, default=None)
    args = parser.parse_args()
    if args.workers is not None and args.workers < 1:
        parser.error("workers must be at least one")
    with http_server(args.host, args.port, workers=args.workers, ws_max_size=args.ws_max_size) as (server, sockets):
        if server.config.workers > 1:
            Multiprocess(server.config, sockets=sockets).run()
        else:
            server.run(sockets=sockets)


if __name__ == "__main__":
    main()
