from importlib.util import find_spec
from urllib.parse import urlsplit

from django import forms

from .connection import BACKENDS


class DestinationForm(forms.Form):
    provider = forms.ChoiceField(choices=[(key, name) for key, (name, _) in BACKENDS.items()])


class ConnectionForm(forms.Form):
    def __init__(self, provider, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.label_suffix = ""
        self.provider = provider
        if provider == "local":
            return
        fields = self.fields
        text = forms.CharField

        def password(label):
            return text(label=label, strip=False, widget=forms.PasswordInput)

        if provider in ("s3", "gcloud", "libcloud"):
            fields["bucket_name"] = text(label="Bucket")
        if provider == "s3":
            fields["endpoint_url"] = text(label="Endpoint URL", required=False)
            fields["region_name"] = text(label="Region", required=False)
            fields["addressing_style"] = forms.ChoiceField(
                label="Bucket addressing",
                choices=[("auto", "Automatic"), ("path", "Path style"), ("virtual", "Virtual hosted")],
                required=False,
            )
            fields["if_none_match"] = forms.ChoiceField(
                label="If-None-Match on upload",
                choices=[("", "Automatic"), ("always", "Always"), ("never", "Never")],
                required=False,
            )
            fields["access_key"] = password("Access key ID")
            fields["secret_key"] = password("Secret access key")
        elif provider == "azure":
            fields["azure_container"] = text(label="Container")
            fields["account_name"] = text(label="Storage account")
            fields["account_key"] = password("Account key")
        elif provider == "gcloud":
            fields["project_id"] = text(label="Project ID")
            fields["credentials"] = password("Service account JSON")
        elif provider == "dropbox":
            fields["app_key"] = password("App key")
            fields["app_secret"] = password("App secret")
            fields["oauth2_refresh_token"] = password("Refresh token")
        elif provider == "sftp":
            fields["host"] = text()
            fields["port"] = forms.IntegerField(min_value=1, max_value=65535, initial=22)
            fields["username"] = text()
            fields["password"] = password("Password")
        elif provider == "ftp":
            fields["location"] = password("Connection URL (ftps://user:password@host:port/path)")
        elif provider == "libcloud":
            fields["type"] = text(label="Libcloud provider")
            fields["user"] = text(label="User")
            fields["key"] = password("Key")
            fields["region"] = text(required=False)
        if provider not in ("ftp", "libcloud"):
            fields["root_path" if provider in ("sftp", "dropbox") else "location"] = text(label="Folder", required=False)
        fields["cache_max_bytes"] = forms.IntegerField(
            label="Local cache limit",
            widget=forms.NumberInput(attrs={"data-quantity-kind": "bytes", "data-quantity-preferred-unit": "GB"}),
            min_value=0,
            required=False,
            initial=0,
        )
        fields["upload"] = forms.BooleanField(label="Upload sealed snapshots and crawls", required=False, initial=True)
        if provider == "s3":
            # Keep the destination and its credentials together. Most buckets
            # do not need overrides for addressing or conditional uploads.
            self.order_fields(["bucket_name", "location", "endpoint_url", "region_name", "access_key", "secret_key"])
            self.fields["endpoint_url"].widget.attrs["placeholder"] = "https://…"
            self.fields["region_name"].widget.attrs["placeholder"] = "us-east-1"

    def clean_endpoint_url(self):
        value = self.cleaned_data["endpoint_url"]
        if not value:
            return value
        # Django URLField rejects single-label DNS names such as the service
        # name on a Compose network. Require an explicit HTTP(S) origin.
        try:
            url = urlsplit(value)
            if (
                url.scheme not in ("https", "http")
                or not url.hostname
                or url.port == 0
                or url.username is not None
                or url.query
                or url.fragment
                or "\\" in value
                or any(c.isspace() for c in value)
            ):
                raise ValueError
        except ValueError:
            raise forms.ValidationError("Enter an endpoint URL starting with https:// or http://.") from None
        return value.rstrip("/")

    def clean_location(self):
        value = self.cleaned_data["location"]
        if self.provider == "ftp":
            from storages.backends.ftp import FTPStorage

            try:
                FTPStorage(location=value)
            except Exception:
                raise forms.ValidationError("Enter the connection URL including the port and path.") from None
            return value
        return self.folder(value.strip("/"))

    def clean_root_path(self):
        return self.folder(self.cleaned_data["root_path"])

    def folder(self, value):
        if "\\" in value or ".." in value.split("/"):
            raise forms.ValidationError("Enter a folder inside the archive.")
        return value

    def clean(self):
        super().clean()
        data = self.cleaned_data
        module = {
            "sftp": "paramiko",
            "azure": "azure.storage.blob",
            "gcloud": "google.cloud.storage",
            "libcloud": "libcloud",
            "dropbox": "dropbox",
        }.get(self.provider)
        try:
            available = not module or find_spec(module)
        except ModuleNotFoundError:
            available = False
        if not available:
            raise forms.ValidationError("Install archivebox[storage] to use this provider.")
        if self.errors:
            return data
        if self.provider == "s3" and data["endpoint_url"] and not data["region_name"]:
            # A private endpoint can contain any DNS label. Only infer the
            # region from documented regional service hostnames.
            host = urlsplit(data["endpoint_url"]).hostname or ""
            parts = host.split(".")
            if parts[0] == "s3" and ".".join(parts[2:]) in {"backblazeb2.com", "amazonaws.com"}:
                data["region_name"] = parts[1]
        if self.provider == "gcloud":
            import json
            from google.auth.exceptions import GoogleAuthError
            from google.oauth2.service_account import Credentials

            try:
                data["credentials"] = json.loads(data["credentials"])
                Credentials.from_service_account_info(data["credentials"])
            except (GoogleAuthError, ValueError, TypeError, KeyError, AttributeError):
                raise forms.ValidationError("Enter a valid service account key.") from None
        if self.provider == "libcloud":
            from libcloud.storage.types import Provider

            if not hasattr(Provider, data["type"].upper()):
                raise forms.ValidationError("Choose a Libcloud storage provider.")
        return data

    def connection(self):
        options = {key: value for key, value in self.cleaned_data.items() if value != ""}
        if "if_none_match" in options:
            options["if_none_match"] = options["if_none_match"] == "always"
        data = {"provider": self.provider, "upload": options.pop("upload", False)}
        data["cache_max_bytes"] = options.pop("cache_max_bytes", 0) or 0
        if self.provider == "sftp":
            options["params"] = {key: options.pop(key) for key in ("port", "username", "password")}
            options["params"].update(look_for_keys=False, allow_agent=False)
        if self.provider == "libcloud":
            options["bucket"] = options.pop("bucket_name")
            options["type"] = "libcloud.storage.types.Provider." + options["type"].upper()
            data["providers"] = {"default": options}
            options = {}
        data["options"] = options
        return data
