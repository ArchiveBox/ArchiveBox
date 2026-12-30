"""ArchiveBox settings used by the URL rule editor."""

from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from django_url_filters import rule_views

from archivebox.config.url_presets import normalize_preset_host, url_presets
from archivebox.crawls.models import Crawl


def url_rule_errors(allowlist, denylist) -> list[dict[str, str]]:
    return rule_views.url_rule_errors(allowlist, denylist, presets=url_presets()["urlPresets"])


@never_cache
@require_GET
def persona_exclusions(request):
    """Add selects personas by name, while the admin change URL needs the primary key."""
    from archivebox.config.common import get_request_config
    from archivebox.core.permissions import require_superuser
    from archivebox.personas.models import Persona

    require_superuser(request)
    persona = get_object_or_404(
        Persona.objects.only("id"),
        name__iexact=request.GET.get("persona") or get_request_config(request).DEFAULT_PERSONA,
    )
    url = reverse("admin:personas_persona_change", args=[persona.pk])
    return HttpResponseRedirect(f"{url}#id_plugin_config__archivebox__DISCOVERED_URL_DENYLIST")


def _preview_denylist(payload):
    from archivebox.config.common import get_config

    if not isinstance(payload.get("discovered_denylist", ""), str):
        raise ValueError("discovered_denylist must be text.")
    # The editor can preview an unsaved persona override, including an empty one.
    defaults = payload["default_denylist"] if "default_denylist" in payload else get_config().DEFAULT_URL_DENYLIST
    return Crawl.effective_url_denylist(
        {
            "DEFAULT_URL_DENYLIST": defaults,
            "URL_DENYLIST": payload.get("denylist", ""),
            "DISCOVERED_URL_DENYLIST": payload.get("discovered_denylist", ""),
        },
        depth=int("discovered_denylist" in payload),
    )


def url_rules_preview(request):
    return rule_views.url_rules_preview(
        request,
        presets=url_presets()["urlPresets"],
        normalize_host=normalize_preset_host,
        get_denylist=_preview_denylist,
    )
