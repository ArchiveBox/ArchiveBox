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

        if provider in ("b2", "s3", "gcloud", "libcloud"):
            fields["bucket_name"] = text(label="Bucket")
        if provider in ("b2", "s3"):
            b2 = provider == "b2"
            fields["endpoint_url"] = forms.URLField(label="S3 endpoint", required=b2)
            if not b2:
                fields["region_name"] = text(label="Region", required=False)
            fields["access_key"] = password("Key ID" if b2 else "Access key ID")
            fields["secret_key"] = password("Application key" if b2 else "Secret access key")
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
        fields["upload"] = forms.BooleanField(label="Upload sealed snapshots and crawls", required=False, initial=True)

    def clean_endpoint_url(self):
        value = self.cleaned_data["endpoint_url"]
        url = urlsplit(value)
        if value and (
            url.username or url.query or url.fragment or url.scheme != "https" and url.hostname not in ("localhost", "127.0.0.1", "::1")
        ):
            raise forms.ValidationError("Enter an HTTPS endpoint.")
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
        data = super().clean()
        module = {"sftp": "paramiko", "azure": "azure", "gcloud": "google", "libcloud": "libcloud", "dropbox": "dropbox"}.get(self.provider)
        if module and not find_spec(module):
            raise forms.ValidationError("Install archivebox[storage] to use this provider.")
        if self.errors:
            return data
        if self.provider == "b2":
            host = urlsplit(data["endpoint_url"]).hostname or ""
            if not host.startswith("s3.") or not host.endswith(".backblazeb2.com"):
                self.add_error("endpoint_url", "Enter the S3 endpoint shown in your Backblaze bucket settings.")
                return data
            data["region_name"] = host.removeprefix("s3.").removesuffix(".backblazeb2.com")
        if self.provider == "gcloud":
            import json
            from google.oauth2.service_account import Credentials

            try:
                data["credentials"] = json.loads(data["credentials"])
                Credentials.from_service_account_info(data["credentials"])
            except (ValueError, TypeError, KeyError, AttributeError):
                raise forms.ValidationError("Enter a valid service account key.") from None
        if self.provider == "libcloud":
            from libcloud.storage.types import Provider

            if not hasattr(Provider, data["type"].upper()):
                raise forms.ValidationError("Choose a Libcloud storage provider.")
        return data

    def connection(self):
        options = {key: value for key, value in self.cleaned_data.items() if value != ""}
        data = {"provider": self.provider, "upload": options.pop("upload", False)}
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
