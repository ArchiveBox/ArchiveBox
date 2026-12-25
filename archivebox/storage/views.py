import json
import subprocess
import sys

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from archivebox.core.admin_site import archivebox_admin
from archivebox.machine.models import Machine
from .connection import BACKENDS, TOKEN, save_connection, storage_settings
from .forms import ConnectionForm, DestinationForm


STORAGE_DOCS = "https://django-storages.readthedocs.io/en/latest/backends/"
RCLONE_GUIDES = (("google-drive", "Google Drive"), ("onedrive", "OneDrive"), ("icloud", "iCloud Drive"))
# These services share the S3 form but have provider-specific endpoints and credentials.
S3_GUIDES = (
    ("s3", "Amazon S3", f"{STORAGE_DOCS}amazon-S3.html"),
    ("backblaze", "Backblaze B2", "https://www.backblaze.com/docs/cloud-storage-use-the-aws-sdk-for-python-with-backblaze-b2"),
    ("cloudflare", "Cloudflare R2", "https://developers.cloudflare.com/r2/examples/aws/boto3/"),
    ("digital-ocean", "DigitalOcean Spaces", "https://docs.digitalocean.com/products/spaces/reference/aws-sdks/"),
    (
        "oracle",
        "Oracle Cloud",
        "https://docs.oracle.com/en-us/iaas/Content/Object/Tasks/s3compatibleapi_topic-Amazon_S3_Compatibility_API_Support.htm",
    ),
    ("scaleway", "Scaleway", "https://www.scaleway.com/en/docs/object-storage/quickstart/"),
)


@archivebox_admin.admin_view
def index(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    configs = Machine.objects.filter(config__has_key=TOKEN).values_list("config", flat=True)
    managed = settings.ARCHIVE_STORAGE_PROVIDER
    saved = {} if managed else storage_settings(configs, settings.SECRET_KEY)
    provider = managed or saved.get("provider", "local")
    return render(
        request,
        "storage/index.html",
        {
            **archivebox_admin.each_context(request),
            "title": "Storage",
            "rclone_guides": RCLONE_GUIDES,
            "form": DestinationForm(initial={"provider": provider}),
            "current": BACKENDS[provider][0],
            "managed": managed,
            "upload": settings.ARCHIVE_STORAGE_UPLOAD if managed else saved.get("upload"),
        },
    )


@archivebox_admin.admin_view
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def configure(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    if settings.ARCHIVE_STORAGE_PROVIDER:
        return redirect("storage:index")
    selection = DestinationForm(request.GET)
    if not selection.is_valid():
        return redirect(reverse("storage:index", query={"setup": "1"} if request.GET.get("setup") == "1" else None))
    provider = selection.cleaned_data["provider"]
    form = ConnectionForm(provider, request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        save_connection(form.connection())
        messages.success(request, "Storage saved. Restart each ArchiveBox server to apply the change.")
        return redirect(reverse("storage:index", query={"setup": "1"} if request.GET.get("setup") == "1" else None))
    return render(
        request,
        "storage/index.html",
        {
            **archivebox_admin.each_context(request),
            "title": "Storage",
            "rclone_guides": RCLONE_GUIDES,
            "provider_name": BACKENDS[provider][0],
            "guides": S3_GUIDES if provider == "s3" else [(provider, BACKENDS[provider][0], f"{STORAGE_DOCS}{provider}.html")],
            "provider": provider,
            "form": form,
        },
    )


@archivebox_admin.admin_view
@sensitive_post_parameters()
@require_POST
def check(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    selection = DestinationForm(request.GET)
    if not selection.is_valid() or selection.cleaned_data["provider"] == "local":
        return JsonResponse({"error": "Choose a remote provider."}, status=400)
    form = ConnectionForm(selection.cleaned_data["provider"], request.POST)
    if not form.is_valid():
        field, errors = next(iter(form.errors.items()))
        label = form[field].label if field in form.fields else ""
        return JsonResponse({"field": field, "error": f"{label} · {errors[0]}" if label else errors[0]}, status=400)

    # Some storage drivers use process-wide settings, and some have no
    # network timeout. Isolate draft credentials and send them only via stdin.
    try:
        # The form serializes checks and coalesces edits. A slow provider
        # must never hold a filesystem lock across the transfer.
        result = subprocess.run(
            [sys.executable, "-m", "archivebox.storage.check"],
            input=json.dumps(form.connection()),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=True,
        )
        return JsonResponse(json.loads(result.stdout))
    except subprocess.TimeoutExpired:
        return JsonResponse({"error": "Storage timed out."}, status=504)
    except (OSError, subprocess.CalledProcessError, ValueError):
        return JsonResponse({"error": "Connection test failed."}, status=502)
