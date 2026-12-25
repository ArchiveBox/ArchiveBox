__package__ = "archivebox.core"

import re
import os
import sys
import logging
from logging.handlers import RotatingFileHandler


from archivebox.config import CONSTANTS
from archivebox.misc.logging import STDERR
from archivebox.misc.monkey_patches import SENSITIVE_QUERY_PARAM_RE


# Both access log handlers see every request. Compile the same alternatives
# once, instead of rebuilding a pair of expressions per URL per handler.
IGNORABLE_URL_PATTERNS = (
    r"/.*/?apple-touch-icon.*\.png",
    r"/.*/?favicon\.ico",
    r"/.*/?robots\.txt",
    r"/.*/?.*\.(css|js)\.map",
    r"/static/.*",
    r"/admin/jsi18n/",
    r"/health/",
    r"/progress\.json(?:\?.*)?",
)
_IGNORABLE_URL = "(?:" + "|".join(IGNORABLE_URL_PATTERNS) + ")"
_IGNORABLE_GET = re.compile(f'"GET {_IGNORABLE_URL} HTTP/.*" (2..|30.|404) .+$', re.I | re.M)
_IGNORABLE_404 = re.compile(f"Not Found: {_IGNORABLE_URL}", re.I | re.M)


class NoisyRequestsFilter(logging.Filter):
    def filter(self, record) -> bool:
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            # Apply the existing secret redaction and quiet-route policy to
            # Uvicorn's structured access records before any handler emits them.
            client, method, path, version, status = record.args
            path = SENSITIVE_QUERY_PARAM_RE.sub(r"\1[REDACTED]", str(path))
            record.args = (client, method, path, version, status)
            logline = f'"{method} {path} HTTP/{version}" {status} 0'
        else:
            logline = record.getMessage()
        return not (_IGNORABLE_GET.match(logline) or _IGNORABLE_404.match(logline))


class DaphneCloseTimeoutFilter(logging.Filter):
    """Drop daphne's noisy "killed slow response after client disconnect" warning.

    Daphne emits this whenever a request handler is still running when the
    client disconnects (e.g. iframe gets navigated away mid-response while
    fetching favicon / screenshot / preview html). For our use case these are
    always benign — the disconnect is the browser cancelling a request, not a
    server-side fault — so we suppress them outright rather than spamming
    WARNING. Other daphne.server lines pass through unchanged.
    """

    def filter(self, record) -> bool:
        if record.name != "daphne.server":
            return True
        logline = record.getMessage()
        if (
            "Application instance" in logline
            and "for connection <WebRequest" in logline
            and "took too long to shut down" in logline
            and "was killed" in logline
        ):
            return False
        return True


class AsyncioCancelledShieldFilter(logging.Filter):
    """Drop asyncio's "CancelledError exception in shielded future" noise.

    When a browser disconnects mid-request, daphne cancels the asgi task and
    asgiref's ``sync_to_async`` shields the synchronous Django view via
    ``asyncio.shield(exec_coro)``. The shield wakes up to find its parent
    cancelled and re-raises ``CancelledError``; asyncio's default exception
    handler then logs the full traceback via the ``asyncio`` logger. There's
    nothing the server can do (the client is already gone), so these tracebacks
    are pure noise and cause hundreds of lines of spam per disconnect.

    We match conservatively: only drop the specific shielded-future message
    that points back into asgiref's shield path. Other asyncio errors fall
    through unchanged.
    """

    def filter(self, record) -> bool:
        if record.name != "asyncio":
            return True
        logline = record.getMessage()
        if "CancelledError exception in shielded future" in logline:
            return False
        exc_info = record.exc_info
        if exc_info and exc_info[0] is not None:
            try:
                import asyncio as _asyncio

                if issubclass(exc_info[0], _asyncio.CancelledError):
                    return False
            except Exception:
                pass
        return True


class StripANSIColorCodesFilter(logging.Filter):
    _ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    _bare_re = re.compile(r"\[[0-9;]*m")

    def filter(self, record) -> bool:
        msg = record.getMessage()
        if isinstance(msg, str) and ("\x1b[" in msg or "[m" in msg):
            msg = self._ansi_re.sub("", msg)
            msg = self._bare_re.sub("", msg)
            record.msg = msg
            record.args = ()
        return True


class ArchiveBoxLogHandler(RotatingFileHandler):
    """Keep console logging alive when the collection cannot store logs."""

    warned = False

    def handleError(self, record: logging.LogRecord) -> None:
        error = sys.exception()
        if not isinstance(error, OSError):
            super().handleError(record)
            return

        # Dispose of buffered data after a failed flush. The next record
        # reopens the log, so freeing space restores logging without a restart.
        stream, self.stream = self.stream, None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        # Never try to log a file error through this handler, or print the
        # command line and its arguments in logging's default traceback.
        if not self.warned:
            self.warned = True
            try:
                os.write(2, f"Cannot write {self.baseFilename}: {error}. Continuing without file logging.\n".encode())
            except OSError:
                pass  # stderr may be redirected to the same full disk.


LOGS_DIR = CONSTANTS.LOGS_DIR
ERROR_LOG = LOGS_DIR / "errors.log"

LOG_LEVEL_DATABASE = "WARNING"  # change to DEBUG to log all SQL queries
LOG_LEVEL_REQUEST = "WARNING"  # if DEBUG else 'WARNING'

if LOG_LEVEL_DATABASE == "DEBUG":
    db_logger = logging.getLogger("django.db.backends")
    db_logger.setLevel(logging.DEBUG)
    db_logger.addHandler(logging.StreamHandler())


SETTINGS_LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "rich": {
            "datefmt": "[%Y-%m-%d %H:%M:%S]",
            "format": "%(name)s %(message)s",
        },
        "plain": {
            "datefmt": "[%Y-%m-%d %H:%M:%S]",
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        },
    },
    "filters": {
        "noisyrequestsfilter": {
            "()": NoisyRequestsFilter,
        },
        "daphneclosetimeout": {
            "()": DaphneCloseTimeoutFilter,
        },
        "asynciocancelledshield": {
            "()": AsyncioCancelledShieldFilter,
        },
        "stripansi": {
            "()": StripANSIColorCodesFilter,
        },
        "require_debug_false": {
            "()": "django.utils.log.RequireDebugFalse",
        },
        "require_debug_true": {
            "()": "django.utils.log.RequireDebugTrue",
        },
    },
    "handlers": {
        "default": {
            # Rich's table layout hard-wraps messages and tracebacks even when
            # Console.soft_wrap is set. Pipes need complete, unpadded lines.
            **(
                {
                    "class": "rich.logging.RichHandler",
                    "markup": False,
                    "enable_link_path": False,
                    "rich_tracebacks": False,
                    "console": STDERR,
                }
                if sys.stderr.isatty()
                else {"class": "logging.StreamHandler", "stream": "ext://sys.stderr"}
            ),
            "formatter": "rich" if sys.stderr.isatty() else "plain",
            "level": "DEBUG",
            "filters": ["noisyrequestsfilter", "daphneclosetimeout", "asynciocancelledshield", "stripansi"],
        },
        "logfile": {
            "level": "INFO",
            # Opening during dictConfig would make a log failure abort django.setup().
            "()": ArchiveBoxLogHandler,
            "delay": True,
            "filename": ERROR_LOG,
            "maxBytes": 1024 * 1024 * 25,  # 25 MB
            "backupCount": 10,
            "formatter": "plain",
            "filters": ["noisyrequestsfilter", "daphneclosetimeout", "asynciocancelledshield", "stripansi"],
        }
        if LOGS_DIR.is_dir()
        else {"class": "logging.NullHandler"},
        "httpx": {
            **(
                {
                    "class": "rich.logging.RichHandler",
                    "markup": False,
                    "enable_link_path": False,
                    "rich_tracebacks": False,
                    "console": STDERR,
                }
                if sys.stderr.isatty()
                else {"class": "logging.StreamHandler", "stream": "ext://sys.stderr"}
            ),
            "formatter": "rich" if sys.stderr.isatty() else "plain",
        },
        # "mail_admins": {
        #     "level": "ERROR",
        #     "filters": ["require_debug_false"],
        #     "class": "django.utils.log.AdminEmailHandler",
        # },
        "null": {
            "class": "logging.NullHandler",
        },
    },
    "root": {
        "handlers": ["default", "logfile"],
        "level": "INFO",
        "formatter": "rich",
    },
    "loggers": {
        # The command line belongs only in the file, never on stdout/stderr.
        "archivebox.startup": {
            "handlers": ["logfile"],
            "level": "INFO",
            "propagate": False,
        },
        "uvicorn": {
            "handlers": ["default", "logfile"],
            "level": "INFO",
            "propagate": False,
        },
        "uvicorn.access": {
            "handlers": ["default", "logfile"],
            "level": "INFO",
            "propagate": False,
        },
        "api": {
            "handlers": ["default", "logfile"],
            "level": "DEBUG",
            "propagate": False,
        },
        "checks": {
            "handlers": ["default", "logfile"],
            "level": "DEBUG",
            "propagate": False,
        },
        "core": {
            "handlers": ["default", "logfile"],
            "level": "DEBUG",
            "propagate": False,
        },
        "httpx": {
            "handlers": ["httpx"],
            "level": "INFO",
            "propagate": False,
        },
        "django": {
            "handlers": ["default", "logfile"],
            "level": "INFO",
            "filters": ["noisyrequestsfilter"],
            "propagate": False,
        },
        "django.utils.autoreload": {
            "propagate": False,
            "handlers": [],
            "level": "ERROR",
        },
        "django.channels.server": {
            # see archivebox.misc.monkey_patches.ModifiedAccessLogGenerator for dedicated daphne server logging settings
            "propagate": False,
            "handlers": ["default", "logfile"],
            "level": "INFO",
            "filters": ["noisyrequestsfilter"],
        },
        "django.server": {  # logs all requests (2xx, 3xx, 4xx)
            "propagate": False,
            "handlers": ["default", "logfile"],
            "level": "INFO",
            "filters": ["noisyrequestsfilter"],
        },
        "django.request": {  # only logs 4xx and 5xx errors
            "propagate": False,
            "handlers": ["default", "logfile"],
            "level": "ERROR",
            "filters": ["noisyrequestsfilter"],
        },
        "django.db.backends": {
            "propagate": False,
            "handlers": ["default"],
            "level": LOG_LEVEL_DATABASE,
        },
    },
}
