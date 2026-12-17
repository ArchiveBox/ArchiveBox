from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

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
