from typing import Any

from archivebox.core.routes_util import canonical_base_host_for_request, get_base_url, request_base_url, split_host_port


def _request_scheme(request) -> str:
    forwarded_scheme = (request.META.get("HTTP_X_FORWARDED_PROTO") or "").split(",", 1)[0].strip().lower()
    if forwarded_scheme in {"http", "https"}:
        return forwarded_scheme
    return request.scheme or "http"


def is_setup_editor(request, config):
    """Keep first-run layout and same-origin framing limited to the editors."""
    return (
        request.GET.get("setup") == "1"
        and not config.BASE_URL
        and getattr(request.user, "is_superuser", False)
        and getattr(request.resolver_match, "view_name", "")
        in {
            "storage:index",
            "storage:configure",
            "admin:personas_persona_change",
            "importers:index",
            "admin:machine_machine_change",
        }
    )


def get_setup_wizard_context(request, config, *, storage=None) -> dict[str, Any]:
    """Build the first-run setup context when ``BASE_URL`` is unset."""
    context = {
        "mode": "unconfigured",
        "canonical_host": "",
        "display_host": "",
        "suggested_base_url": "",
        "machine_admin_url": "",
        "can_configure": False,
        "public_index": config.PUBLIC_INDEX,
        "public_add_view": config.PUBLIC_ADD_VIEW,
        "permissions": config.PERMISSIONS,
        "archivedotorg_enabled": config.ARCHIVEDOTORG_ENABLED,
    }
    if request is None:
        return context

    scheme = _request_scheme(request)
    canonical_host = canonical_base_host_for_request(request.get_host() or "")
    display_hostname, display_port = split_host_port(canonical_host)
    display_host = canonical_host
    if (scheme, display_port) in (("http", "80"), ("https", "443")):
        display_host = display_hostname

    user = request.user
    is_superuser = bool(user and user.is_authenticated and user.is_superuser)
    machine_admin_url = ""
    if is_superuser:
        try:
            from django.urls import reverse
            from archivebox.storage.connection import storage_summary
            from archivebox.config.common import find_config_source, get_request_config
            from archivebox.core.models import Snapshot
            from archivebox.personas.models import Persona
            from archivebox.plugins.discovery import get_opencode_provider_keys
            from archivebox.machine.models import Machine

            # Rendering the banner must not register a machine and take the SQLite writer on a GET.
            machine = Machine.current_readonly(fields=("config",))
            if machine is not None:
                machine_admin_url = reverse("admin:machine_machine_change", args=[machine.pk])
            current = get_request_config(request, resolve_plugins=True)
            values = current.model_dump()
            # The banner appears on ordinary GETs, including Add. Only init
            # and explicit setup actions should create a browser persona.
            persona = Persona.find_named(current.DEFAULT_PERSONA)
            # Init creates the default persona before first login. Only propose
            # private for a fresh collection, preserving explicit visibility.
            if find_config_source("PERMISSIONS", values, machine=machine) == "Default":
                if persona and (persona.config != {"PERMISSIONS": "public"} or Snapshot.objects.exists()):
                    context["permissions"] = persona.permissions
                elif persona:
                    context["permissions"] = "private"
            context.update(
                archivedotorg_enabled=current["ARCHIVEDOTORG_ENABLED"],
                storage=storage or storage_summary(),
                persona_name=current.DEFAULT_PERSONA,
                # Init seeds Default with PERMISSIONS and empty directories.
                # Permissions have their own section in the wizard.
                has_persona=bool(
                    persona
                    and (
                        persona.name.casefold() != "default"
                        or (persona.config or {}).keys() - {"PERMISSIONS"}
                        or persona.COOKIES_FILE
                        or persona.AUTH_STORAGE_FILE
                        or (persona.path / "chrome_profile" / "Local State").is_file()
                    ),
                ),
                persona_url=reverse("admin:personas_persona_change", args=[persona.pk])
                if persona
                else reverse("admin:personas_persona_add"),
                has_provider=any(
                    str(values.get(key) or "").strip()
                    for key in get_opencode_provider_keys()
                    if key.endswith("_API_KEY") or key == "OPENAI_COMPATIBLE_BASE_URL"
                ),
            )
        except (ImportError, RuntimeError, TypeError, ValueError):
            machine_admin_url = ""

    context.update(
        canonical_host=canonical_host,
        display_host=display_host,
        suggested_base_url=f"{scheme}://{canonical_host}" if canonical_host else "",
        machine_admin_url=machine_admin_url,
        can_configure=is_superuser,
    )
    return context


def get_base_url_mismatch_context(request, config) -> dict[str, str] | None:
    """Describe a request origin that does not resolve to the configured base."""
    if request is None or not config.BASE_URL or request_base_url(request, config):
        return None

    scheme = _request_scheme(request)
    browser_url = f"{scheme}://{request.get_host()}".rstrip("/")
    browser_base_url = browser_url
    if config.USES_SUBDOMAIN_ROUTING:
        browser_base_url = f"{scheme}://{canonical_base_host_for_request(request.get_host())}".rstrip("/")
    configured_base_url = get_base_url(config=config).rstrip("/")
    if browser_base_url.lower() == configured_base_url.lower():
        return None

    return {
        "mode": "base_url_mismatch",
        "browser_url": browser_url,
        "configured_base_url": configured_base_url,
    }
