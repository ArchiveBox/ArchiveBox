"""Run Supervisor with ArchiveBox's private Unix control socket."""

import os
import socket
from pathlib import Path

import supervisor
from supervisor.http import LogWrapper, logtail_handler, mainlogtail_handler, supervisor_http_server
from supervisor.medusa import default_handler, filesys
from supervisor.options import ServerOptions
from supervisor.states import SupervisorStates
from supervisor.supervisord import go
from supervisor.web import supervisor_ui_handler
from supervisor.xmlrpc import SystemNamespaceRPCInterface, supervisor_xmlrpc_handler


class UnixHTTPServer(supervisor_http_server):
    def __init__(self, path, logger):
        self.ip = self.port = path
        self.server_name = "<unix domain socket>"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # Supervisor 4.x calls chown(path, -1, -1) even with no chown setting.
        # A systemd filter can kill the daemon on that call. Bind as the service
        # user with mode 0700 from creation, before any workers are started.
        previous_mask = os.umask(0o077)
        try:
            sock.bind(path)
            # A parent directory's default ACL can override the umask.
            # Enforce the configured mode before accepting connections.
            os.chmod(path, 0o700)
        except OSError:
            sock.close()
            raise
        finally:
            os.umask(previous_mask)
        self.prebind(sock, LogWrapper(logger))
        self.postbind()


class ArchiveBoxServerOptions(ServerOptions):
    first: bool
    test = False

    def make_http_servers(self, supervisord):
        # Only the generated, owner-only socket uses this binding. Never
        # silently ignore authentication or ownership in another config.
        (config,) = self.server_configs
        if config["family"] != socket.AF_UNIX or config["username"] or config["chmod"] != 0o700 or config["chown"] != (-1, -1):
            raise ValueError("Expected ArchiveBox's private Supervisor socket")

        interfaces = [(name, factory(supervisord, **kwargs)) for name, factory, kwargs in self.rpcinterface_factories]
        interfaces.append(("system", SystemNamespaceRPCInterface(interfaces)))
        server = UnixHTTPServer(config["file"], self.logger)
        # Supervisor dispatches in reverse order, with static files last.
        ui = Path(supervisor.__file__).with_name("ui")
        server.install_handler(default_handler.default_handler(filesys.os_filesystem(str(ui))))
        server.install_handler(supervisor_ui_handler(supervisord))
        server.install_handler(logtail_handler(supervisord))
        server.install_handler(mainlogtail_handler(supervisord))
        server.install_handler(supervisor_xmlrpc_handler(supervisord, interfaces))
        return [(config, server)]


if __name__ == "__main__":
    # Like supervisord.main, recreate options after SIGHUP so reloads use
    # the same socket policy and release the old descriptors.
    first = True
    while True:
        options = ArchiveBoxServerOptions()
        options.realize()
        options.first = first
        go(options)
        options.close_httpservers()
        options.close_logger()
        if options.mood < SupervisorStates.RESTARTING:
            break
        first = False
