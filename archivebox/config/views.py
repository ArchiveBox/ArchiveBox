__package__ = "archivebox.config"

from django_abx_model_workers.views import WorkerViews
from django_supervisord_takeover.workers import SupervisordWorkers
from archivebox.workers.supervisord_util import supervisord
from django_supervisord_takeover.supervisord_util import CONFIG_FILE_NAME
from typing import Any, cast
from urllib.parse import quote, urlencode

# SectionData recursively nests dictionaries and lists. Cast completed sections
# at the admin-data-views boundary so ty need not expand that union for each key.
from admin_data_views.typing import ItemContext, SectionData, TableContext
from admin_data_views.utils import ItemLink, render_with_item_view, render_with_table_view
from django.db.models import Exists, OuterRef, Q
from django.http import HttpRequest
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from archivebox.core.permissions import superuser_required
from archivebox.config import CONSTANTS
from archivebox.machine.models import Binary, Machine, Process
from archivebox.misc.util import parse_date

ENVIRONMENT_BINARIES_BASE_URL = "/admin/environment/binaries/"
INSTALLED_BINARIES_BASE_URL = "/admin/machine/binary/"


def get_environment_binary_url(name: str) -> str:
    return f"{ENVIRONMENT_BINARIES_BASE_URL}{quote(name)}/"


def get_installed_binary_change_url(name: str, binary: Binary | None) -> str | None:
    if binary is None or not binary.id:
        return None

    base_url = binary.admin_change_url
    changelist_filters = urlencode({"q": name})
    return f"{base_url}?{urlencode({'_changelist_filters': changelist_filters})}"


def render_binary_detail_description(name: str, merged: dict[str, Any], db_binary: Any) -> str:
    installed_binary_url = get_installed_binary_change_url(name, db_binary)

    if installed_binary_url:
        return str(
            format_html(
                '<code>{}</code><br/><a href="{}">View Installed Binary Record</a>',
                merged["abspath"],
                installed_binary_url,
            ),
        )

    return str(format_html("<code>{}</code>", merged["abspath"]))


def _binary_sort_key(binary: Binary) -> tuple[int, int, int, Any]:
    return (
        int(binary.status == Binary.StatusChoices.INSTALLED),
        int(bool(binary.version)),
        int(bool(binary.abspath)),
        binary.modified_at,
    )


def get_db_binaries_by_name() -> dict[str, Binary]:
    """Group Binary rows by a URL-safe canonical name.

    Hooks occasionally emit ``BinaryEvent.name`` carrying an abspath rather
    than a short binary name (see ``services/binary_service.py``). That used
    to leak ``name='/Users/.../bin/foo'`` rows into the DB, which then broke
    ``/admin/environment/binaries`` because the admin URL regex is
    ``(?P<key>[^/]+)``. Canonicalize at the keying step so duplicates fold
    into the real binary and the admin link key stays slash-free regardless
    of legacy DB state.
    """
    from django_machine_process.models import canonical_binary_name

    grouped: dict[str, Binary] = {}
    binary_name_aliases = {
        "youtube-dl": "yt-dlp",
    }
    # Legacy Process-link repairs manufactured installed env records from
    # argv[0], including captured filenames. Keep those rows for historical
    # Process references, but don't present unverified backfills as dependencies.
    links = Process.objects.filter(binary_id=OuterRef("pk"))
    inferred = Q(
        status=Binary.StatusChoices.INSTALLED,
        binprovider="env",
        binproviders="env",
        version="",
        sha256="",
        overrides={},
        retry_at__isnull=True,
        num_uses_failed=0,
        num_uses_succeeded=0,
    ) & Exists(links)
    binaries = Binary.objects.exclude(inferred)
    for binary in binaries.iterator(chunk_size=500):
        canonical_name = canonical_binary_name(binary.name)
        canonical_name = binary_name_aliases.get(canonical_name, canonical_name)
        if not canonical_name:
            continue
        previous = grouped.get(canonical_name)
        if previous is None or _binary_sort_key(binary) > _binary_sort_key(previous):
            grouped[canonical_name] = binary

    return grouped


@superuser_required
@render_with_table_view
def binaries_list_view(request: HttpRequest, **kwargs) -> TableContext:
    rows = {
        "Binary Name": [],
        "Recorded Version": [],
        "Provided By": [],
        "Recorded Abspath": [],
    }

    db_binaries = get_db_binaries_by_name()
    all_binary_names = sorted(db_binaries.keys())

    for name in all_binary_names:
        binary = db_binaries[name]
        rows["Binary Name"].append(ItemLink(name, key=name))
        rows["Recorded Version"].append(binary.version or "-")
        rows["Provided By"].append(binary.binprovider or "-")
        rows["Recorded Abspath"].append(binary.abspath or "-")

    return TableContext(
        title="Binaries",
        table=rows,
    )


@superuser_required
@render_with_item_view
def binary_detail_view(request: HttpRequest, key: str, **kwargs) -> ItemContext:
    key = {
        "youtube-dl": "yt-dlp",
    }.get(key, key)
    db_binary = get_db_binaries_by_name().get(key)
    if db_binary is not None and db_binary.is_valid:
        binary_data = db_binary.to_json()
        section = cast(
            SectionData,
            {
                "name": key,
                "description": mark_safe(render_binary_detail_description(key, binary_data, db_binary)),
                "fields": {
                    "name": key,
                    "binprovider": db_binary.binprovider or "-",
                    "abspath": db_binary.abspath or "not found",
                    "version": db_binary.version or "unknown",
                    "sha256": db_binary.sha256,
                    "status": db_binary.status,
                },
                "help_texts": {},
            },
        )
        return ItemContext(
            slug=key,
            title=key,
            data=[section],
        )

    section = cast(
        SectionData,
        {
            "name": key,
            "description": "No persisted Binary record found",
            "fields": {
                "name": key,
                "binprovider": db_binary.binprovider if db_binary else "not recorded",
                "abspath": db_binary.abspath if db_binary else "not recorded",
                "version": db_binary.version if db_binary else "N/A",
                "status": db_binary.status if db_binary else "unrecorded",
            },
            "help_texts": {},
        },
    )
    return ItemContext(
        slug=key,
        title=key,
        data=[section],
    )


_workers = WorkerViews(
    protect=superuser_required,
    logs=CONSTANTS.LOGS_DIR,
    parse_date=parse_date,
    source=SupervisordWorkers(
        supervisor=lambda: supervisord().get_existing_supervisord_process(),
        config_file=lambda: supervisord().get_sock_file().parent / CONFIG_FILE_NAME,
        processes=lambda: Process.objects.filter(machine=Machine.current()),
        command="supervisord --configuration=tmp/supervisord.conf",
        logs=CONSTANTS.LOGS_DIR,
        parse_date=parse_date,
    ),
    process_url=lambda pk: f"/admin/machine/process/{pk}/change/",
    log_url=lambda key: f"/admin/environment/logs/{key}/",
)
worker_list_view = _workers.worker_list_view
worker_detail_view = _workers.worker_detail_view
log_list_view = _workers.log_list_view
log_detail_view = _workers.log_detail_view
