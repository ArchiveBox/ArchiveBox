import json
import subprocess
import sys

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.files import locks
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from archivebox.config.constants import CONSTANTS
from archivebox.core.admin_site import archivebox_admin
from archivebox.machine.models import Machine
from .connection import BACKENDS, TOKEN, save_connection, storage_settings
from .forms import ConnectionForm, DestinationForm


@archivebox_admin.admin_view
def index(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    configs = Machine.objects.filter(config__has_key=TOKEN).values_list("config", flat=True)
    saved = storage_settings(configs, settings.SECRET_KEY)
    provider = saved.get("provider", "local")
    return render(
        request,
        "storage/index.html",
        {
            **archivebox_admin.each_context(request),
            "title": "Storage",
            "form": DestinationForm(initial={"provider": provider}),
            "current": BACKENDS[provider][0],
            "upload": saved.get("upload"),
        },
    )


@archivebox_admin.admin_view
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def configure(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    selection = DestinationForm(request.GET)
    if not selection.is_valid():
        return redirect("storage:index")
    provider = selection.cleaned_data["provider"]
    form = ConnectionForm(provider, request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        save_connection(form.connection())
        messages.success(request, "Storage saved. Restart each ArchiveBox server to apply the change.")
        return redirect("storage:index")
    return render(
        request,
        "storage/index.html",
        {
            **archivebox_admin.each_context(request),
            "title": "Storage",
            "provider_name": BACKENDS[provider][0],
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
    # network timeout. Isolate draft credentials from live reads and bound
    # the cost of concurrent checks. Pass secrets only through stdin.
    try:
        # Web workers share this machine's temp directory. Never wait for a
        # probe or hold a database transaction during the transfer.
        path = CONSTANTS.DEFAULT_TMP_DIR / "storage-check.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as lock:
            if not locks.lock(lock, locks.LOCK_EX | locks.LOCK_NB):
                return JsonResponse({"error": "Storage check in progress."}, status=429)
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
