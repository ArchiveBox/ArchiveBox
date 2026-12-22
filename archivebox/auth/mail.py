"""Django mail delivery using the current machine's SMTP settings."""

from collections.abc import Sequence
from copy import copy

from django.conf import settings
from django.core.mail import EmailMessage
from django.core.mail.backends import console, smtp
from django.core.mail.backends.base import BaseEmailBackend

from archivebox.config.common import get_config


class EmailBackend(BaseEmailBackend):
    def __init__(self, *, alias: str, fail_silently: bool = False, **kwargs):
        super().__init__(alias=alias, **kwargs)
        self.alias = alias
        self.fail_silently = fail_silently

    def send_messages(self, email_messages: Sequence[EmailMessage]) -> int:
        # The settings POST and the reset request can land on different workers.
        # Read one committed configuration for the whole delivery, including the
        # sender Django already filled in when constructing each message.
        config = get_config(resolve_plugins=False)
        messages = []
        for message in email_messages:
            if message.from_email == settings.DEFAULT_FROM_EMAIL:
                message = copy(message)
                message.from_email = config.DEFAULT_FROM_EMAIL
            messages.append(message)
        if not config.EMAIL_HOST:
            return console.EmailBackend(alias=self.alias, fail_silently=self.fail_silently).send_messages(messages)
        return smtp.EmailBackend(
            alias=self.alias,
            fail_silently=self.fail_silently,
            host=config.EMAIL_HOST,
            port=config.EMAIL_PORT,
            username=config.EMAIL_HOST_USER,
            password=config.EMAIL_HOST_PASSWORD,
            use_tls=config.EMAIL_USE_TLS,
            use_ssl=config.EMAIL_USE_SSL,
        ).send_messages(messages)
