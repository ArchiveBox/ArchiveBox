"""Django mail delivery using the current machine's SMTP settings."""

from typing import Any
from collections.abc import Sequence
from copy import copy
from email.utils import make_msgid
from ipaddress import ip_address
from urllib.parse import urlsplit

from django.conf import settings
from django.core.mail import EmailMessage
from django.core.mail.backends import console, smtp
from django.core.mail.backends.base import BaseEmailBackend

from archivebox.config.common import get_config
from archivebox.core.routes_util import get_base_url


class EmailBackend(BaseEmailBackend):
    def __init__(self, *, alias: str, fail_silently: bool = False, **kwargs):
        super().__init__(alias=alias, **kwargs)
        self.alias = alias
        self.fail_silently = fail_silently

    def send_messages(self, email_messages: Sequence[EmailMessage], *, config=None) -> int:
        # The settings POST and the reset request can land on different workers.
        # Read one committed configuration for the whole delivery, including the
        # sender Django already filled in when constructing each message.
        if config is None:
            config = get_config(resolve_plugins=False)
        if not email_messages:
            return 0
        # Django otherwise performs reverse DNS on the machine hostname for
        # both EHLO and Message-ID. Use the configured site, never a request Host.
        hostname = urlsplit(get_base_url(config=config)).hostname or "localhost"
        try:
            ip = ip_address(hostname)
        except ValueError:
            domain = hostname.encode("idna").decode("ascii")
        else:
            domain = f"[IPv6:{ip}]" if ip.version == 6 else f"[{ip}]"

        messages = []
        for message in email_messages:
            message = copy(message)
            if not any(name.lower() == "message-id" for name in message.extra_headers):
                message.extra_headers = {**message.extra_headers, "Message-ID": make_msgid(domain=domain)}
            if message.from_email == settings.DEFAULT_FROM_EMAIL:
                message.from_email = config.DEFAULT_FROM_EMAIL
            messages.append(message)
        if not config.EMAIL_HOST:
            return console.EmailBackend(alias=self.alias, fail_silently=self.fail_silently).send_messages(messages)
        backend = smtp.EmailBackend(
            alias=self.alias,
            fail_silently=self.fail_silently,
            host=config.EMAIL_HOST,
            port=config.EMAIL_PORT,
            username=config.EMAIL_HOST_USER,
            password=config.EMAIL_HOST_PASSWORD,
            use_tls=config.EMAIL_USE_TLS,
            use_ssl=config.EMAIL_USE_SSL,
        )
        # Django accepts an open connection, but its open() does not take
        # smtplib's local_hostname. Keep its TLS context and message handling.
        options: dict[str, Any] = {"context": backend.ssl_context} if backend.use_ssl else {}
        try:
            backend.connection = backend.connection_class(backend.host, backend.port, local_hostname=domain, **options)
            if backend.use_tls:
                backend.connection.starttls(context=backend.ssl_context)
            if backend.username and backend.password:
                backend.connection.login(backend.username, backend.password)
            return backend.send_messages(messages)
        except OSError:
            if not self.fail_silently:
                raise
            return 0
        finally:
            backend.close()
