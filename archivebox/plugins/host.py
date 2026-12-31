"""ArchiveBox data and request operations supplied to plugin web integrations."""

from django.http import HttpResponse
import json
import os
from io import BytesIO
from pathlib import Path
from uuid import UUID

from archivebox.core.permissions import require_superuser


def _read_remote_output(path: Path, stop: int) -> bytes:
    """Read a bounded optional viewer input without losing the other files in its batch."""
    import logging

    from botocore.exceptions import ClientError

    from archivebox.storage.replay import RemoteFileReader

    reader = RemoteFileReader(path)
    reader.stop = stop
    try:
        reader.open()
        return b"".join(reader)
    except OSError:
        return b""
    except ClientError as exc:
        # B2 can fail one GetObject even when sibling outputs are readable.
        # Keep the failure visible in server logs without aborting indexing.
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) < 500:
            raise
        logging.getLogger(__name__).warning("Could not read saved output %s: %s", reader.name, exc)
        return b""


def plugin_command_env(config=None) -> dict[str, str]:
    """Serialize resolved application config for a standalone plugin command."""
    from abx_dl.models import PluginEnv
    from abxpkg import BinProvider
    from archivebox.config.common import get_config

    config = config or get_config()
    env: dict[str, str] = {}
    for key, value in config.items():
        key = str(key)
        if value is None:
            continue
        if isinstance(value, bool):
            env[key] = "true" if value else "false"
        elif isinstance(value, (dict, list, tuple)):
            env[key] = json.dumps(value)
        elif isinstance(value, (str, int, float, os.PathLike)):
            env[key] = str(value)
    # Use the same runtime bootstrap as hooks so the installation's abxpkg
    # entrypoint remains available even without an activated virtualenv.
    return BinProvider.build_exec_env(base_env=PluginEnv.model_validate(dict(os.environ)).to_env(), extra_env=env)


PROCESS_RECORD_FIELDS = (
    "id",
    "pid",
    "parent_id",
    "status",
    "process_type",
    "worker_type",
    "cmd__0",
    "started_at",
    "ended_at",
    "exit_code",
    "archiveresult__id",
    "archiveresult__start_ts",
    "archiveresult__plugin",
    "archiveresult__snapshot__url",
    "archiveresult__snapshot_id",
    "archiveresult__hook_name",
    "archiveresult__output_size",
    "archiveresult__snapshot__title",
    "archiveresult__snapshot__crawl_id",
    "archiveresult__snapshot__crawl__label",
    "iface__iface",
    "iface__ip_local",
    "iface__ip_public",
    "iface__modified_at",
)


class ArchiveBoxHost:
    @property
    def machine_id(self):
        from archivebox.config.constants import CONSTANTS
        from archivebox.misc.db import uses_crawl_claims

        return CONSTANTS.MACHINE_ID if uses_crawl_claims() else None

    def plugin_catalog(self):
        from archivebox.plugins.discovery import get_plugin_catalog

        return get_plugin_catalog()

    def request_config(self, request=None):
        from archivebox.config.common import get_config, get_request_config
        from archivebox.config.constants import CONSTANTS

        config = get_request_config(request) if request is not None else get_config()
        return {**config.model_dump(mode="json"), "DATA_DIR": str(CONSTANTS.DATA_DIR)}

    def admin_context(self, request):
        from archivebox.core.admin_site import archivebox_admin

        return archivebox_admin.each_context(request)

    def route_urls(self, request):
        from archivebox.core.routes_util import build_admin_url, get_api_base_url, get_base_url

        # Supervisor services need the configured routes before any HTTP request arrives.
        config = request.__dict__.get("archivebox_config") if request is not None else None
        return {
            "base": get_base_url(request=request, config=config).rstrip("/"),
            "admin": build_admin_url("/admin/", request=request, config=config).rstrip("/"),
            "api": f"{get_api_base_url(request=request, config=config).rstrip('/')}/api/",
        }

    def authenticate(self, request, *, api=False, restricted=False):
        if api:
            from archivebox.api.auth import auth_using_token, token_from_request

            user = auth_using_token(
                token_from_request(request, headers_only=True),
                request,
                allow_restricted=restricted,
                allow_nonstaff=restricted,
            )
            if user is not None:
                request.user = user
            return user
        return request.user

    def capture_context(self, request, *, snapshot_id=None, crawl_id=None):
        from django.http import Http404
        from ninja.errors import HttpError
        from archivebox.api.auth import authenticated_user_from_request
        from archivebox.config.common import get_config
        from archivebox.core.models import Snapshot
        from archivebox.core.permissions import can_view_crawl, can_view_snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.misc.util import filter_queryset_by_uuid_substring

        if (snapshot_id is None) == (crawl_id is None):
            raise ValueError("Select exactly one snapshot or crawl")
        if snapshot_id is not None:
            try:
                snapshot = Snapshot.objects.select_related("crawl__created_by").get(pk=UUID(str(snapshot_id)))
            except (ValueError, Snapshot.DoesNotExist) as error:
                raise Http404("Snapshot not found") from error
            authenticated_user_from_request(request)
            if not can_view_snapshot(request, snapshot):
                raise Http404("Snapshot not found")
            directory = snapshot.get_storage_path_for_version(snapshot.fs_version)
            directories = [directory]
            if directory.name == snapshot.pk.hex:
                directories.append(directory.with_name(str(UUID(snapshot.pk.hex))))
            config = get_config(snapshot=snapshot, resolve_plugins=False)
            context = {
                "id": str(snapshot.id),
                "url": snapshot.url,
                "title": snapshot.title,
                "crawl_id": str(snapshot.crawl_id) if snapshot.crawl_id else None,
                "tags": snapshot.tags_str(),
            }
        else:
            try:
                if not crawl_id:
                    raise HttpError(404, "Crawl not found")
                crawl = filter_queryset_by_uuid_substring(Crawl.objects.all(), crawl_id).get()
            except Crawl.DoesNotExist:
                raise HttpError(404, "Crawl not found")
            authenticated_user_from_request(request)
            # Only a complete crawl reference is an unlisted link.
            direct = crawl_id.replace("-", "").lower() == str(crawl.pk).replace("-", "")
            if not can_view_crawl(request, crawl, direct=direct):
                raise HttpError(404, "Crawl not found")
            directories = crawl.output_dir_candidates
            config = get_config(crawl=crawl, resolve_plugins=False)
            context = {"id": str(crawl.id)}
        tmp_dir = config.TMP_DIR
        if snapshot_id is not None and request.GET.get("machine"):
            import re
            from archivebox.config.constants import CONSTANTS

            # A load balancer can send the JPEG request to a different node.
            # Only substitute a machine prefix in a machine-scoped runtime
            # directory. The authorized snapshot still determines the file.
            machine = request.GET["machine"]
            if not re.fullmatch(r"[0-9a-f]{8}", machine):
                raise Http404("Invalid machine")
            if tmp_dir.name == CONSTANTS.MACHINE_ID:
                tmp_dir = tmp_dir.with_name(machine)
        return {
            **context,
            "output_dirs": [str(path) for path in directories],
            "tmp_dir": str(tmp_dir),
        }

    def websocket_request(self, scope):
        from django.contrib.auth.middleware import AuthenticationMiddleware
        from django.contrib.sessions.middleware import SessionMiddleware
        from django.core.exceptions import PermissionDenied
        from django.core.handlers.asgi import ASGIRequest
        from django.db import close_old_connections
        from archivebox.config.common import get_request_config
        from archivebox.core.middleware import ReverseProxyAuthMiddleware
        from archivebox.core.routes_util import get_admin_host, host_matches

        close_old_connections()
        try:
            request = ASGIRequest(
                {**scope, "type": "http", "method": "GET", "scheme": "https" if scope.get("scheme") == "wss" else "http"},
                BytesIO(),
            )
            config = get_request_config(request, resolve_plugins=False)
            setattr(request, "archivebox_config", config)
            if not config.CONTROL_PLANE_ENABLED or (
                config.USES_SUBDOMAIN_ROUTING
                and config.BASE_URL
                and not host_matches(request.get_host(), get_admin_host(config=config, request=request))
            ):
                raise PermissionDenied
            SessionMiddleware(lambda request: HttpResponse()).process_request(request)
            AuthenticationMiddleware(lambda request: HttpResponse()).process_request(request)
            ReverseProxyAuthMiddleware(lambda request: HttpResponse()).process_request(request)
            return request
        finally:
            close_old_connections()

    def browser_sources(self):
        from archivebox.machine.models import Machine, Process
        from archivebox.personas.models import Persona

        return {
            "processes": list(
                Process.objects.filter(
                    machine=Machine.current_readonly(),
                    status=Process.StatusChoices.RUNNING,
                ).values("pwd", "cmd", "env__CRAWL_DIR", "env__ACTIVE_PERSONA", "env__TMP_DIR"),
            ),
            "personas": list(Persona.objects.values_list("name", flat=True)),
        }

    def open_persona_browser(self, name):
        """Use the same detached browser owner as the CLI, outside the snapshot queue."""
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "archivebox", "persona", "open", "--headless", "--background", "--", name],
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Persona browser failed to start")

    def browser_binding(self, *, persona_name=None, snapshot_id=None, crawl_id=None, browser_id=None, current=False, create=False):
        from archivebox.config.common import get_config
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.personas.models import Persona

        if sum(bool(value) for value in (persona_name, snapshot_id, crawl_id, browser_id, current)) != 1:
            raise ValueError("Select exactly one persona, snapshot, crawl, browser or current UI selection")
        snapshot = Snapshot.objects.select_related("crawl").get(pk=snapshot_id) if snapshot_id else None
        crawl = snapshot.crawl if snapshot else Crawl.objects.get(pk=crawl_id) if crawl_id else None
        persona = (
            (Persona.get_or_create_named(persona_name) if create else Persona.find_named(persona_name))
            if persona_name
            else crawl.resolve_persona()
            if crawl
            else None
        )
        if persona_name and persona is None:
            raise ValueError(f"Persona not found: {persona_name}")
        if create and persona is not None:
            persona.ensure_dirs()
        config = get_config(snapshot=snapshot, crawl=crawl, persona=persona).model_dump(mode="json")
        config["ABX_RUNTIME"] = "archivebox"
        if persona_name and persona is not None:
            config.update(persona.get_derived_config())
            config.update(
                CHROME_USER_DATA_DIR=persona.CHROME_USER_DATA_DIR,
                AUTH_STORAGE_FILE=persona.AUTH_STORAGE_FILE,
                COOKIES_FILE=persona.COOKIES_FILE,
            )
        return {
            "config": config,
            "persona_name": persona.name if persona else persona_name,
            "persona_dir": str(persona.path) if persona else None,
            "output_dir": str(target.output_dir) if (target := snapshot or crawl) else None,
            "scope": "snapshot" if snapshot else "crawl" if crawl else "persona",
            "browser_id": browser_id,
            "current": current,
            "explicit_persona": bool(persona_name),
        }

    def cli_command(self, plugin, command):
        import sys

        return [sys.executable, "-m", "archivebox", "plugin", plugin, command]

    def can_view_snapshots(self, request):
        from archivebox.core.permissions import can_view_snapshots

        return can_view_snapshots(request)

    def _collection_snapshots(self, request):
        """Use the same authorized queryset for every batch of a list viewer."""
        from urllib.parse import urlsplit

        from django.contrib.admin.options import IncorrectLookupParameters
        from django.core.exceptions import PermissionDenied
        from django.urls import reverse

        from archivebox.core.admin_site import archivebox_admin
        from archivebox.core.models import Snapshot
        from archivebox.core.permissions import scoped_records
        from archivebox.search.views import snapshot_view_scope

        if not self.can_view_snapshots(request):
            raise PermissionDenied
        if "search_url" not in request.GET:
            return scoped_records(request.user, Snapshot.objects.all())
        url = request.GET["search_url"]
        if urlsplit(url).path not in (reverse("admin:core_snapshot_changelist"), reverse("admin:grid")):
            raise ValueError("Invalid snapshot list URL")
        try:
            scope = snapshot_view_scope(request, url, model_admin=archivebox_admin.get_model_admin(Snapshot), include_search=True)
        except IncorrectLookupParameters as exc:
            raise ValueError("Invalid snapshot filters") from exc
        # Each reader has its own narrow projection and keyset order.
        return scope.order_by().select_related(None).prefetch_related(None).defer(None)

    def collection_matches(self, request, *, query, ids, domains):
        """Filter a viewer's current selection without hydrating results or reading files."""
        from archivebox.core.domain_grouping import group_domain_key
        from archivebox.search.query import apply_snapshot_filters, apply_snapshot_search
        from django_abx_search.backends import filter_search_ids

        scope = self._collection_snapshots(request)
        if domains:
            scope = apply_snapshot_filters(scope, domain=",".join(domains))
        else:
            scope = filter_search_ids(scope, [UUID(pk) for pk in ids])
        matches = apply_snapshot_search(scope, query, config=request.archivebox_config).order_by()
        if domains:
            # A single grouped node can cover many subdomains. Use the same
            # domain boundaries as the sidebar, without enumerating captures.
            keys = matches.values_list("reversed_domain", flat=True).distinct()
            return list({group_domain_key(key)[1] for key in keys if key})
        return [pk.hex for pk in matches.values_list("pk", flat=True).distinct()]

    def outlink_records(self, request, *, ids):
        """Read the saved URL outputs for one bounded batch in the current selection."""
        from concurrent.futures import ThreadPoolExecutor

        queryset = self._collection_snapshots(request).filter(pk__in=[UUID(pk) for pk in ids[:32]])
        rows = list(
            queryset.select_related("crawl__created_by")
            .only(
                "id",
                "url",
                "fs_version",
                "timestamp",
                "bookmarked_at",
                "created_at",
                "crawl_id",
                "crawl__created_by__username",
            )
            .order_by(),
        )
        records = []
        with ThreadPoolExecutor(max_workers=4) as executor:
            files = list(executor.map(self._saved_url_outputs, (snapshot.storage_path_candidates() for snapshot in rows)))
        local = {snapshot.pk: paths for snapshot, (_, paths) in zip(rows, files, strict=True)}
        remote = self._remote_outlinks(rows, budget=2 << 20, file_limit=6, local=local)
        for snapshot, (directory, saved_paths) in zip(rows, files, strict=True):
            records.append(
                {
                    "id": str(snapshot.pk),
                    "url": snapshot.url,
                    "output_dir": str(directory),
                    "paths": saved_paths,
                    "remote": remote.get(snapshot.pk, []),
                },
            )
        return records

    def snapshot_output_files(self, request, *, ids, paths):
        """Read one preferred saved output per authorized snapshot, including remote-only captures."""
        import stat
        from concurrent.futures import ThreadPoolExecutor

        from archivebox.search.outlinks import snapshot_directory
        from archivebox.storage.backends import archive_storage, valid_name
        from archivebox.storage.models import File

        # The viewer chooses relative output paths. Never accept a directory
        # from the browser, or read beyond the current folder/search scope.
        storage = archive_storage()
        outputs = [Path(name) for name in paths[:8] if valid_name(name)]
        snapshots = self._collection_snapshots(request).filter(pk__in=[UUID(pk) for pk in ids[:8]]).select_related("crawl__created_by")
        candidates = {
            s.pk: [(directory.relative_to(storage.location) / path, path) for path in outputs for directory in s.storage_path_candidates()]
            for s in snapshots
        }
        remote = {}
        if storage.remote is not None:
            # A missing object should cost one manifest query for the whole
            # batch, not a sequence of unsuccessful remote requests.
            names = [str(name) for choices in candidates.values() for name, _ in choices]
            files = File.objects.filter(snapshot_id__in=candidates, path__in=names, size__gt=0)
            remote = {(pk, name): size for pk, name, size in files.values_list("snapshot_id", "path", "size")}

        def read(pk):
            limit = 2 << 20
            for name, path in candidates[pk]:
                try:
                    with snapshot_directory(storage.location, [name.parent]) as directory:
                        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
                        with os.fdopen(os.open(name.name, flags, dir_fd=directory), "rb") as stream:
                            if stat.S_ISREG(os.fstat(stream.fileno()).st_mode) and (data := stream.read(limit)):
                                return str(path), data
                except OSError:
                    pass
                if size := remote.get((pk, str(name))):
                    if data := _read_remote_output(Path(storage.location) / name, min(limit, size)):
                        return str(path), data
            return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            return {str(pk): result for pk, result in zip(candidates, pool.map(read, candidates), strict=True) if result}

    @staticmethod
    def _saved_url_outputs(directories):
        from archivebox.plugins.url_outputs import url_output_candidates

        for directory in directories:
            try:
                paths = sorted(str(path) for path in url_output_candidates(directory) if (directory / path).is_file(follow_symlinks=False))
            except (FileNotFoundError, NotADirectoryError):
                continue
            return directory, paths
        return directories[0], []

    def collection_records(
        self,
        request,
        *,
        after=None,
        limit=1024,
        root=None,
        urls=(),
        domain=None,
        url_plugins=(),
        outputs=(),
        indexed=False,
        connected=False,
        query=None,
    ):
        """Stream narrow snapshot metadata using the existing primary-key index."""
        from archivebox.core.domain_grouping import domain_key_from_url, group_domain_key
        from archivebox.core.routes_util import domain_favicon_url

        scope = self._collection_snapshots(request)
        limit = min(max(limit, 1), 1024)
        queryset = scope
        if query:
            from contextlib import closing
            from itertools import islice
            from threading import Event, Timer

            from archivebox.search.interpreter import SnapshotSearch

            # A viewer needs only the first hits from the same ranked passes
            # as the admin list. Cancel sparse searches as well as full pages.
            stop = Event()
            search = SnapshotSearch(scope, query, config=request.archivebox_config, streaming=True, stop_event=stop)
            timer = Timer(2, stop.set)
            timer.start()
            try:
                with closing(search.stream()) as hits:
                    queryset = scope.filter(pk__in=list(islice(hits, limit)))
            finally:
                stop.set()
                timer.cancel()
        elif connected:
            # A crawl can have millions of independent root captures. Only
            # fetch endpoints of parent relationships inside this selection.
            children = self._crawl_children(scope)
            endpoints = children.values("pk").union(children.values("parent_snapshot_id"), all=True)
            queryset = scope.filter(pk__in=endpoints)
        elif domain is not None:
            queryset = scope.filter_by_domain(domain) if domain else scope.filter(reversed_domain="")
        elif indexed:
            from archivebox.core.models import ArchiveResult
            from archivebox.storage.models import File

            # The viewer accepts links saved by any producer. Include indexed
            # files and retain result-only captures made before file inventories.
            candidates = ArchiveResult.objects.filter(plugin__in=(*url_plugins, *outputs), status="succeeded").order_by()
            files = File.objects.filter(path__endswith="/urls.jsonl", size__gt=0).order_by()
            queryset = scope.filter(pk__in=candidates.values("snapshot_id").union(files.values("snapshot_id"), all=True))
        elif root:
            from django.db.models import Q

            # Open the selected page immediately, even at the end of a large collection.
            root_id = UUID(root)
            root_row = scope.filter(pk=root_id).values("parent_snapshot_id").first()
            if not root_row:
                return {"records": [], "cursor": None}
            parent = root_row["parent_snapshot_id"]
            queryset = scope.filter(Q(pk__in=[root_id, parent]) | Q(parent_snapshot_id=root_id))
            queryset = queryset.annotate(is_root=Q(pk=root_id))
        elif urls:
            queryset = scope.filter(url__in=urls[:512])
        if after:
            queryset = queryset.filter(pk__gt=UUID(after))
        rows = list(
            queryset.order_by(*(["-is_root", "pk"] if root else ["pk"])).values(
                "title",
                "created_at",
                "bookmarked_at",
                "status",
                "id",
                "url",
                "output_size",
                "parent_snapshot_id",
            )[: limit + 1],
        )
        if not rows:
            return {"records": [], "cursor": None}
        # The cursor slices children, not their parents. Check parents
        # against the full selection, including those on other pages.
        parent_ids = {row["parent_snapshot_id"] for row in rows[:limit] if row["parent_snapshot_id"]}
        if parent_ids and scope.query.where:
            parent_ids = set(scope.filter(pk__in=parent_ids).values_list("pk", flat=True))
        ids = [row["id"] for row in rows[:limit]]
        from django.db.models.functions import Substr
        from archivebox.core.models import ArchiveResult
        from archivebox.storage.models import File

        # Limit artifact lookups to this keyset page. Avoid opening an archive
        # directory per snapshot just to discover which ones have links.
        with_links = set(
            File.objects.filter(snapshot_id__in=ids, path__endswith="/urls.jsonl", size__gt=0).values_list("snapshot_id", flat=True),
        )
        # Some installations retain the hook result without a file manifest.
        with_links.update(
            ArchiveResult.objects.filter(snapshot_id__in=ids, status="succeeded", plugin__in=url_plugins).values_list(
                "snapshot_id",
                flat=True,
            ),
        )
        # Only trusted plugin code selects the requested outputs. Keep the
        # raw results server-side, including bounded stdout for older hooks.
        results = ArchiveResult.objects.filter(snapshot_id__in=ids, status="succeeded", plugin__in=outputs)
        metadata = {}
        for pk, name, output, log in results.annotate(log=Substr("process__stdout", 1, 8192)).values_list(
            "snapshot_id",
            "plugin",
            "output_json",
            "log",
        ):
            metadata.setdefault(pk, {}).setdefault(name, []).append((output, log))

        def domain_and_scope(url):
            key = domain_key_from_url(url or "")
            return group_domain_key(key) if key else ("", "")

        records = []
        for row in rows[:limit]:
            domain, _ = domain_and_scope(row["url"])
            parent_id = row["parent_snapshot_id"]
            records.append(
                {
                    "id": row["id"],
                    "url": row["url"],
                    "domain": domain,
                    "parent": parent_id if parent_id in parent_ids else None,
                    "status": row["status"],
                    "title": row["title"] or "",
                    "size": row["output_size"] or 0,
                    "date": (row["bookmarked_at"] or row["created_at"]).date(),
                    "has_urls": row["id"] in with_links,
                    "outputs": metadata.get(row["id"], {}),
                    "favicon": domain_favicon_url(row["url"]),
                },
            )
        return {"records": records, "cursor": str(rows[limit - 1]["id"]) if len(rows) > limit else None}

    @staticmethod
    def _crawl_children(scope):
        from django.db.models import Exists, OuterRef

        # Seek beyond the NULL prefix of the parent index. For a large folder
        # with few edges, probe only those parents that actually occur instead
        # of materializing every matching ID in an IN subquery.
        children = scope.filter(parent_snapshot_id__gte=UUID(int=0)).order_by()
        if scope.query.where:
            children = children.filter(Exists(scope.filter(pk=OuterRef("parent_snapshot_id"))))
        return children

    def domain_records(self, request, *, exclude_url=None):
        """Stream grouped counts and crawl relationships from the same selection."""
        from functools import lru_cache
        from django.db.models import Count
        from archivebox.core.domain_grouping import group_domain_key
        from archivebox.core.models import Snapshot

        scope = self._collection_snapshots(request).order_by()
        if scope.query.distinct:
            # A tag/search join may match more than one row per capture.
            scope = Snapshot.objects.filter(pk__in=scope.values("pk")).order_by()

        @lru_cache(maxsize=32768)
        def domain(key):
            return group_domain_key(key) if key else ("", "")

        # Group the stored reversed-host index first. Public suffix expansion
        # then runs once per host, rather than once per snapshot.
        counts = scope.values("reversed_domain").annotate(n=Count("*")).values_list("reversed_domain", "n")
        # Adjacent source URLs let consumers deduplicate recaptures in one
        # pass. Neither iterator instantiates Snapshot objects.
        pairs = (
            self._crawl_children(scope)
            .values_list("parent_snapshot__url", "parent_snapshot__reversed_domain", "reversed_domain", "url")
            .order_by("parent_snapshot__url")
        )
        return (
            ((*domain(key), n) for key, n in counts.iterator()),
            # Only the viewer knows which destinations matter. Apply its
            # predicate while the full URL is still available on this row.
            (
                (url, domain(a)[0], domain(b)[0])
                for url, a, b, target in pairs.iterator()
                if a and b and a != b and (exclude_url is None or not exclude_url(target))
            ),
        )

    @staticmethod
    def _domain_favicon_paths(domain, *, public_only=True):
        """Bound both lookups by indexed snapshot IDs, including manifest-only imports."""
        from django.db.models import OuterRef, Subquery
        from archivebox.core.list_results_util import favicon_results, snapshot_favicon_paths
        from archivebox.core.models import Snapshot
        from archivebox.core.permissions import public_snapshots_queryset
        from archivebox.plugins.discovery import get_plugin_default_output_path, get_snapshot_role_names
        from archivebox.storage.models import File

        try:
            scope = domain if ":" in domain or "[" in domain else f"*.{domain}"
            # Sorting the entire domain by date would defeat the host index.
            candidates = Snapshot.objects.filter_by_domain(scope)
            if public_only:
                candidates = public_snapshots_queryset(candidates)
            ids = candidates.order_by().values("pk")[:128]
        except ValueError:
            return []
        captures = Snapshot.objects.filter(pk__in=ids).order_by()
        paths = {}
        results = favicon_results().filter(snapshot_id=OuterRef("pk")).order_by()
        saved = captures.alias(icon=Subquery(results.values("pk")[:1])).filter(icon__isnull=False)
        for result in favicon_results().filter(snapshot_id__in=list(saved.values_list("pk", flat=True)[:3])).order_by("-pk"):
            for path in snapshot_favicon_paths([result]):
                paths[result.snapshot_id, path] = None
        # Correlate by snapshot before checking suffixes, so a missing icon
        # never requires a scan of the collection's file inventory.
        for plugin in get_snapshot_role_names("list_icon"):
            if len(paths) >= 3 or not (path := get_plugin_default_output_path(plugin)):
                continue
            files = File.objects.filter(snapshot_id=OuterRef("pk"), size__gt=0, path__endswith=f"/{path}").order_by()
            indexed = captures.alias(icon=Subquery(files.values("pk")[:1])).filter(icon__isnull=False)
            for pk in indexed.values_list("pk", flat=True)[:3]:
                paths[pk, path] = None
        return list(paths)[:3]

    def public_domain_favicon(self, domain):
        """The public icon route runs before authentication on every origin."""
        from django.core.cache import cache
        from archivebox.core.models import Snapshot
        from archivebox.core.permissions import public_snapshots_queryset

        key = f"public-favicon:{domain}"
        cached = cache.get(key)
        if cached is False:
            return None
        if cached:
            pk, icon = cached
            # A bulk permission change or deletion must take effect even
            # when another worker already cached the bytes from storage.
            if public_snapshots_queryset(Snapshot.objects.filter(pk=pk)).exists():
                return icon
        for pk, icon in self._public_favicon_files(domain):
            cache.set(key, (pk, icon), 300)
            return icon
        cache.set(key, False, 30)
        return None

    def domain_favicon_files(self, domain):
        # Older favicon plugins consume the candidate iterator directly.
        for _, icon in self._public_favicon_files(domain):
            yield icon

    def _public_favicon_files(self, domain):
        from abx_plugins.plugins.base.filesystem import resolve_contained_file
        from archivebox.misc.serve_static import favicon_content_type
        from archivebox.storage.backends import archive_storage, valid_name
        from archivebox.storage.models import File

        limit = 256 * 1024
        paths = self._domain_favicon_paths(domain)
        roots = self._snapshot_output_dirs([pk for pk, _ in paths])
        for pk, path in paths:
            if not (root := roots.get(str(pk))) or not valid_name(str(path)):
                continue
            try:
                with resolve_contained_file(Path(root), path) as (source, info):
                    if not 0 < info.st_size <= limit:
                        continue
                    data = source.read_bytes()
            except FileNotFoundError:
                # Remote collections can retain only a manifest locally. Read
                # the indexed icon directly, since replay reserves /favicon.ico
                # for ArchiveBox on older snapshot subdomains.
                storage = archive_storage()
                if storage.remote is None:
                    continue
                source = Path(root) / path
                name = str(source.relative_to(storage.location))
                size = File.objects.filter(snapshot_id=pk, path=name, size__gt=0, size__lte=limit).values_list("size", flat=True).first()
                if not size or len(data := _read_remote_output(source, size)) != size:
                    continue
            except (OSError, ValueError):
                continue
            # A failed download can leave HTML under an .ico name.
            # Try the next saved file instead of caching that error.
            mime = favicon_content_type(data)
            if mime == "image/svg+xml" or data.startswith((b"\0\0\1\0", b"\x89PNG", b"GIF8", b"\xff\xd8", b"RIFF")):
                yield pk, (data, mime)

    def domain_favicons(self, request, domains, *, preferred=None, fallbacks=False):
        """Resolve several archived candidates for each visible domain."""
        from django.core.cache import cache
        from archivebox.core.list_results_util import favicon_results, snapshot_favicon_data
        from archivebox.core.routes_util import build_snapshot_url, domain_favicon_url

        icons = {}
        # Only the full collection administrator can reuse a global list of
        # replay URLs. Other viewers may still request a specific visible icon.
        fallbacks = fallbacks and request.user.is_active and request.user.is_staff and request.user.is_superuser
        # A viewer with a specific capture can use its own icon first.
        preferred = {str(snapshot): domain for domain, snapshot in (preferred or {}).items() if domain in domains[:30]}
        if preferred:
            visible = self._collection_snapshots(request).filter(pk__in=list(preferred))
            for result in favicon_results().filter(snapshot_id__in=visible.values("pk")).order_by("-pk"):
                domain = preferred[str(result.snapshot_id)]
                if domain not in icons and (icon := snapshot_favicon_data(result.snapshot_id, [result], request=request)):
                    icons[domain] = [icon["url"]]
        for domain in dict.fromkeys(domains[:30]):
            if domain in icons and not fallbacks:
                continue
            if not domain or len(domain) > 253:
                continue
            # Single-icon viewers can use the same lazy URL as list rows.
            # Graph requests explicit alternatives for invisible or stale icons.
            if not fallbacks:
                # Replay candidates can include captures outside this viewer's scope.
                if url := domain_favicon_url(f"https://{domain}"):
                    icons[domain] = [url]
                continue
            key = f"domain-favicons:{domain}"
            paths = cache.get(key)
            if paths is None:
                paths = self._domain_favicon_paths(domain, public_only=False)
                cache.set(key, paths, 300 if paths else 30)
            if paths:
                urls = (build_snapshot_url(str(pk), path, request=request) for pk, path in paths)
                icons[domain] = list(dict.fromkeys([*icons.get(domain, []), *urls]))
        return icons if fallbacks else {domain: urls[0] for domain, urls in icons.items()}

    @staticmethod
    def _remote_outlinks(snapshots, *, budget, file_limit, local=None):
        """Read saved URL outputs for a batch of already authorized captures."""
        from collections import defaultdict
        from concurrent.futures import ThreadPoolExecutor

        from archivebox.plugins.url_outputs import parse_url_output
        from archivebox.storage.backends import archive_storage, valid_name
        from archivebox.storage.models import File

        storage = archive_storage()
        if storage.remote is None or not snapshots:
            return {}
        directories = {s.pk: {path.relative_to(storage.location) for path in s.storage_path_candidates()} for s in snapshots}
        # A local restore can cover just one extractor. Check the manifest
        # once for all selected IDs and fetch only the missing outputs.
        rows = File.objects.filter(snapshot_id__in=directories, path__endswith="/urls.jsonl", size__gt=0).order_by("snapshot_id", "path")
        remaining = dict.fromkeys(directories, budget)
        jobs = []
        taken = defaultdict(set)
        for pk, path, size in rows.values_list("snapshot_id", "path", "size").iterator():
            if not remaining[pk] or len(taken[pk]) >= file_limit or not valid_name(path):
                continue
            relative = Path(path)
            if relative.parent.parent not in directories[pk]:
                continue
            method = relative.parent.name
            if method in taken[pk] or (local and f"{method}/urls.jsonl" in local[pk]):
                continue
            taken[pk].add(method)
            stop = min(size, remaining[pk])
            remaining[pk] -= stop
            jobs.append((pk, path, method, size, stop))

        # Reserve the per-capture budget before submitting reads. The storage
        # backend also limits concurrent range requests across all viewers.
        def read(job):
            pk, path, method, size, stop = job
            data = _read_remote_output(Path(storage.location) / path, stop)
            if len(data) < size:
                data = data[: data.rfind(b"\n") + 1]
            links = set()
            for line in data.splitlines():
                record = parse_url_output(line.decode("utf-8", errors="replace"), method)
                if record and record["url"].lower().startswith(("http://", "https://")):
                    links.add((record["url"], method))
            return pk, sorted(links)

        results = defaultdict(list)
        with ThreadPoolExecutor(max_workers=4) as executor:
            for pk, links in executor.map(read, jobs):
                results[pk].extend(links)
        return results

    def group_snapshot_urls(self, request, urls):
        """Map URLs to collection domain groups without reading snapshot rows."""
        from archivebox.core.domain_grouping import domain_label_from_key, domain_key_from_url

        return {url: domain_label_from_key(key) for url in urls[:256] if (key := domain_key_from_url(url))}

    def save_plugin_config(self, request, plugin, values):
        from archivebox.config.schema import PLUGIN_CONFIG_SCHEMAS
        from archivebox.machine.models import Machine

        require_superuser(request)
        if not values.keys() <= PLUGIN_CONFIG_SCHEMAS[plugin]["properties"].keys():
            raise ValueError("Unknown plugin setting")
        # Another server worker may have edited unrelated settings since startup.
        machine = Machine.current_readonly() or Machine.current()
        machine.config = {**(machine.config or {}), **values}
        machine.save(update_fields=["config", "modified_at"])

    @staticmethod
    def recent_hook_starts(seconds, *, persona_setting=None):
        """Read recent hook counts and any outstanding server deadlines."""
        from datetime import timedelta
        from django.conf import settings
        from django.db import DatabaseError, connections
        from django.db.models import Count, Min, Max, Q
        from django.utils import timezone
        from archivebox.config.common import normalize_runtime_config
        from archivebox.core.domain_grouping import domain_authority_from_key, domain_label_from_key
        from archivebox.core.models import ArchiveResult
        from archivebox.plugins.discovery import current_process_attributes, plugin_operation

        now = timezone.now()
        recent = Q(start_ts__gt=now - timedelta(seconds=seconds))
        fields = ["process__iface__ip_public", "snapshot__reversed_domain"]
        if persona_setting:
            fields += ["snapshot__crawl__persona__name", f"snapshot__crawl__persona__config__{persona_setting}"]
        # Both timestamps are indexed. Aggregate before crossing the DB boundary
        # and exclude URL filter decisions, which never spawned a hook process.
        # Older results also used retry_at to park completed work indefinitely.
        # Only a failed hook with a retry hint reports a server deadline. Apply
        # this to the aggregate too, since recent starts include all statuses.
        deadline = Q(retry_at__gt=now, status=ArchiveResult.StatusChoices.FAILED, output_json__has_key="retry_at")
        query = ArchiveResult.objects.filter(recent | deadline, process_id__isnull=False).order_by().values_list(*fields)
        # The background reader runs outside Django's request lifecycle. Close
        # its own connection after materializing the batch, never the UI's.
        try:
            # A background sample can outlive the scheduling pass that requested
            # it. Give the aggregate query its own operation in the reader thread.
            with plugin_operation(
                "ArchiveBoxHost.recent_hook_starts",
                normalize_runtime_config(settings.CONFIG),
                attributes=current_process_attributes(),
            ):
                rows = list(
                    query.annotate(
                        total=Count("id", filter=recent),
                        first=Min("start_ts", filter=recent),
                        until=Max("retry_at", filter=deadline),
                    ),
                )
        except DatabaseError:
            if persona_setting:
                raise
            return []
        finally:
            if not persona_setting:
                connections.close_all()
        return [
            (
                ip,
                domain_label_from_key(key),
                count,
                first.timestamp() if first else now.timestamp(),
                until.timestamp() if until else 0,
                *persona,
                domain_authority_from_key(key) if until else None,
            )
            for ip, key, *persona, count, first, until in rows
            if key
        ]

    def process_records(self, request, *, after=None, ids=(), limit=128):
        """Bounded current-machine processes plus newly created lifecycle rows."""
        from archivebox.machine.models import Machine, Process

        require_superuser(request)
        limit = min(max(limit, 1), 128)
        processes = Process.objects.filter(machine=Machine.current_readonly())
        fields = PROCESS_RECORD_FIELDS
        if after:
            # Advance a bounded primary-key window before filtering by machine.
            # Sorting all historical rows for one machine would grow with the collection.
            keys = list(Process.objects.filter(pk__gt=UUID(after)).order_by("pk").values_list("pk", flat=True)[:limit])
            rows = list(processes.filter(pk__in=keys).values(*fields))
            cursor = str(keys[-1]) if keys else after
        else:
            # Uses the existing (machine, process_type, -modified_at) index.
            rows = list(processes.filter(process_type=Process.TypeChoices.HOOK).order_by("-modified_at").values(*fields)[:limit])
            cursor = str(max(row["id"] for row in rows)) if rows else None
        active = list(processes.filter(status="running").order_by().values(*fields)[:limit])
        tracked = list(processes.filter(pk__in=[UUID(value) for value in ids[:128]]).values(*fields))
        records = list({str(row["id"]): row for row in [*rows, *tracked, *active]}.values())
        snapshot_ids = list(
            dict.fromkeys(row["archiveresult__snapshot_id"] for row in [*active, *rows, *tracked] if row["archiveresult__snapshot_id"]),
        )[:16]
        return {"records": records, "cursor": cursor, "output_dirs": self._snapshot_output_dirs(snapshot_ids)}

    @staticmethod
    def _snapshot_output_dirs(snapshot_ids):
        from archivebox.core.models import Snapshot

        return {
            str(snapshot.pk): str(snapshot.get_storage_path_for_version(snapshot.fs_version))
            for snapshot in Snapshot.objects.filter(pk__in=snapshot_ids)
            .select_related("crawl__created_by")
            .only(
                "id",
                "url",
                "fs_version",
                "timestamp",
                "bookmarked_at",
                "created_at",
                "crawl_id",
                "crawl__created_by__username",
            )
        }

    def process_history_records(self, request, *, before=None, since=None, limit=128):
        """Page recorded downloads for the collection across machine identities."""
        require_superuser(request)
        reporters = self.download_reporters(request, self.plugin_catalog())
        return self._process_history_page(request, reporters, before, since, limit)

    def process_artifact_history_records(self, request, *, plugin, before=None, since=None, limit=32):
        """Page completed plugin captures with their saved output directories."""
        page = self._process_history_page(request, (plugin,), before, since, limit)
        page["output_dirs"] = self._snapshot_output_dirs({row["archiveresult__snapshot_id"] for row in page["records"]})
        return page

    @staticmethod
    def _result_history(request, before, since, *, starts=False):
        from archivebox.core.models import ArchiveResult

        require_superuser(request)
        results = ArchiveResult.objects.all()
        if starts:
            # Admission counts real hook starts only. A URL filter decision
            # can have a result but never launches a process.
            results = results.filter(start_ts__isnull=False, process__isnull=False)
        if since:
            results = results.filter(start_ts__gt=since)
        if since or starts:
            # Use the existing (start_ts, id) index. A snapshot can have many
            # results with identical timestamps, so time alone isn't a cursor.
            results = results.order_by("-start_ts", "-pk")
            if before:
                key = UUID(before)
                start = ArchiveResult.objects.filter(pk=key).values_list("start_ts", flat=True).first()
                if start is None:
                    raise ValueError("Invalid result cursor")
                results = results.filter(start_ts__lte=start).exclude(start_ts=start, pk__gte=key)
        else:
            # Imported output may have neither a start timestamp nor a process.
            results = results.order_by("-pk")
            if before:
                results = results.filter(pk__lt=UUID(before))
        return results

    def hook_start_history(self, request, *, before=None, since=None, limit=2048):
        """Ordered hook starts, grouped by the same public IP and site as admission."""
        from archivebox.core.domain_grouping import domain_label_from_key

        limit = min(max(limit, 1), 2048)
        results = self._result_history(request, before, since, starts=True)
        rows = list(results.values_list("pk", "start_ts", "process__iface__ip_public", "snapshot__reversed_domain")[: limit + 1])
        domains = {key: domain_label_from_key(key) for key in {row[3] for row in rows} if key}
        return {
            "starts": [(start.timestamp(), ip or "", domains[key]) for _, start, ip, key in rows[:limit] if key],
            "cursor": str(rows[limit - 1][0]) if len(rows) > limit else None,
        }

    def archive_result_sizes(self, request, *, before=None, since=None, limit=2048):
        """Page saved output and timing independently of process and log retention."""
        from django.db.models.functions import Substr

        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        limit = min(max(limit, 1), 2048)
        results = self._result_history(request, before, since)
        # Bound work even for pages of skipped hooks. Read each label once,
        # not once for every result in a crawl.
        rows = list(
            results.values_list(
                "pk",
                "start_ts",
                "snapshot__crawl_id",
                "plugin",
                "output_size",
                "snapshot_id",
                "end_ts",
                "hook_name",
                "process_id",
            )[: limit + 1],
        )
        sizes, activity, crawls = [], [], set()
        for pk, start, crawl, plugin, size, snapshot, end, hook, process in rows[:limit]:
            if not plugin or not (size or process):
                continue
            crawls.add(crawl)
            stamp = start.timestamp() if start else 0
            if size:
                sizes.append((str(pk), stamp, str(crawl), plugin, size))
            if start or size:
                elapsed = max(0, (end - start).total_seconds()) if start and end and ".bg." not in (hook or "") else 0
                activity.append((str(pk), stamp, str(crawl), plugin, str(snapshot), elapsed))
        # Crawl input may contain a long list of URLs. Only the first line
        # is useful for distinguishing otherwise identical command labels.
        labels = Crawl.objects.filter(pk__in=crawls).order_by().values_list("pk", "label", Substr("urls", 1, 256))
        snapshots = Snapshot.objects.filter(pk__in={row[4] for row in activity}).order_by().values_list("pk", "url")
        return {
            "snapshots": {str(pk): url for pk, url in snapshots},
            "sizes": sizes,
            "activity": activity,
            "labels": {str(pk): (label, (urls or "").partition("\n")[0]) for pk, label, urls in labels},
            "cursor": str(rows[limit - 1][0]) if len(rows) > limit else None,
        }

    def process_groups(self, request, *, before=None, limit=256):
        """Page the collection's crawl, plugin, and interface identities."""
        from archivebox.core.models import ArchiveResult
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import NetworkInterface

        require_superuser(request)
        limit = min(max(limit, 1), 256)
        crawls = Crawl.objects.order_by("-pk")
        if before:
            crawls = crawls.filter(pk__lt=UUID(before))
        rows = list(crawls.values_list("pk", "label")[: limit + 1])
        plugins, interfaces = [], {}
        if not before:
            plugins = list(ArchiveResult.objects.exclude(plugin="").order_by("plugin").values_list("plugin", flat=True).distinct())
            for name, local, wan in (
                NetworkInterface.objects.exclude(iface="").order_by("-modified_at", "-pk").values_list("iface", "ip_local", "ip_public")
            ):
                interfaces.setdefault(name, {"local": local, "wan": wan})
        return {
            "crawls": [(str(pk), label) for pk, label in rows[:limit]],
            "plugins": plugins,
            "interfaces": interfaces,
            "cursor": str(rows[limit - 1][0]) if len(rows) > limit else None,
        }

    def _process_history_page(self, request, plugins, before, since, limit):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.core.models import ArchiveResult
        from archivebox.machine.models import Machine, Process

        require_superuser(request)
        limit = min(max(limit, 1), 128)
        before_id = UUID(before) if before else None
        complete = Process.objects.filter(status=Process.StatusChoices.EXITED, ended_at__isnull=False)
        if since:
            complete = complete.filter(ended_at__gt=since)
        if since and timezone.now() - since <= timedelta(days=1, seconds=1):
            # Hook completion updates modified_at. Use the existing recent
            # machine/process index before joining archive results or logs.
            recent = Process.objects.filter(
                machine_id__in=Machine.objects.values("pk"),
                process_type=Process.TypeChoices.HOOK,
                modified_at__gt=since,
            ).order_by()
            if before_id:
                recent = recent.filter(pk__lt=before_id)
            query = complete.filter(pk__in=recent.values("pk"), archiveresult__plugin__in=plugins)
            ids = list(query.order_by("-pk").values_list("pk", flat=True)[: limit + 1])
        else:
            # Select a bounded page of actual reporter results before reading
            # Process rows. Old or incomplete captures can yield an empty page.
            reports = ArchiveResult.objects.filter(plugin__in=plugins, process_id__isnull=False)
            if before_id:
                reports = reports.filter(process_id__lt=before_id)
            ids = list(reports.order_by("-process_id").values_list("process_id", flat=True)[: limit + 1])
        rows = list(complete.filter(pk__in=ids[:limit]).order_by("-pk").values(*PROCESS_RECORD_FIELDS))
        return {
            "records": rows,
            "output_dirs": {},
            "cursor": str(ids[limit - 1]) if len(ids) > limit else None,
        }

    def download_reporters(self, request, plugins):
        """Identify plugins that can report completed download measurements."""
        from archivebox.plugins.discovery import plugin_module

        require_superuser(request)
        return {
            name: report
            for name in dict.fromkeys(plugins)
            if (report := getattr(plugin_module(name, "downloads"), "completed_downloads", None)) is not None
        }

    def process_log_tails(self, request, ids):
        """Read bounded stderr tails for a page of completed processes."""
        from django.db.models.functions import Right

        from archivebox.machine.models import Process

        require_superuser(request)
        # Use the primary-key index for the supplied page. Filtering on status
        # in SQL can make SQLite scan every exited process and load its log.
        rows = Process.objects.filter(pk__in=ids[:128]).order_by().annotate(tail=Right("stderr", 65536))
        return {str(pk): tail for pk, status, tail in rows.values_list("pk", "status", "tail") if status == Process.StatusChoices.EXITED}

    def storage_domain(self, request):
        from archivebox.storage.transfers import storage_domain

        require_superuser(request)
        return storage_domain()

    def group_domains(self, request, hosts):
        """Group a bounded set of hostnames using the collection's offline PSL."""
        from archivebox.core.domain_grouping import domain_suffixes

        require_superuser(request)
        return {
            host: domain_suffixes()(host, include_psl_private_domains=False).top_domain_under_public_suffix or host
            for host in hosts[:512]
            if isinstance(host, str) and len(host) <= 253
        }

    def collection_context(self, *, crawl_id=None, limit=20):
        import json
        from datetime import datetime, timezone
        from django.db.models import Count

        from archivebox.config import CONSTANTS
        from archivebox.config.common import get_config
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Machine, Process
        from archivebox.personas.models import Persona
        from archivebox.progressmonitor.metrics import system_metrics_path

        config = get_config(resolve_plugins=False)
        crawls = Crawl.objects.select_related("created_by", "persona").defer(
            "config",
            "notes",
        )
        if crawl_id:
            selected_crawls = [crawls.get(pk=crawl_id)]
        else:
            # Separate limits ensure a large queue cannot hide running or paused work.
            selected_crawls = [
                crawl
                for status in ("started", "queued", "paused", "backoff")
                for crawl in crawls.filter(status=status).order_by("-modified_at")[:limit]
            ]
        queue = {}
        for row in (
            Snapshot.objects.filter(crawl_id__in=[c.pk for c in selected_crawls]).values("crawl_id", "status").annotate(count=Count("id"))
        ):
            queue.setdefault(str(row["crawl_id"]), {})[row["status"]] = row["count"]
        try:
            performance = json.loads(system_metrics_path().read_text())
        except (OSError, ValueError):
            performance = None
        return {
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "limit_per_status": limit,
            "paths": {
                "collection": str(CONSTANTS.DATA_DIR),
                "archive": str(CONSTANTS.ARCHIVE_DIR),
                "config": str(CONSTANTS.CONFIG_FILE),
                "logs": str(CONSTANTS.LOGS_DIR),
                "personas": str(CONSTANTS.PERSONAS_DIR),
                "system_metrics": str(system_metrics_path()),
            },
            "crawls": [
                {
                    "id": str(c.pk),
                    "status": c.status,
                    "label": c.label,
                    "persona": c.persona.name if c.persona else None,
                    "output_dir": str(c.output_dir),
                    "snapshots": queue.get(str(c.pk), {}),
                }
                for c in selected_crawls
            ],
            "running_processes": list(
                Process.objects.filter(
                    machine=Machine.current_readonly(),
                    status=Process.StatusChoices.RUNNING,
                )
                .order_by("-started_at")
                .values("id", "pid", "process_type", "worker_type", "pwd", "started_at")[:limit],
            ),
            "personas": [
                {
                    "name": p.name,
                    "path": str(p.path),
                    "profile": str(p.CHROME_USER_DATA_DIR),
                }
                for p in Persona.objects.only("name").order_by("name")[:limit]
            ],
            "performance": performance,
            "only_new": config.ONLY_NEW,
        }


host = ArchiveBoxHost()
