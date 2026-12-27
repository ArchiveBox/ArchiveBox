from archivebox.tests.conftest import set_machine_config
from archivebox.tests import user_manager
from typing import Any
import time
from types import SimpleNamespace

from asgiref.sync import async_to_sync

import pytest
from django.utils import timezone

pytestmark = pytest.mark.django_db(transaction=True)


SENSITIVE_SECRET = "raw-twocaptcha-secret-for-frozen-crawl-test"
UPDATED_SECRET = "updated-secret-that-must-not-affect-old-crawl"


@pytest.fixture
def archivebox_db(initialized_archive):
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    with use_archivebox_db(initialized_archive):
        yield initialized_archive


def _user(username="frozen-config-admin"):

    return user_manager().create_superuser(
        username=username,
        email=f"{username}@example.com",
        password="testpassword",
    )


def _persona(user, *, name="Frozen Persona", secret=SENSITIVE_SECRET, user_agent="Frozen UA"):
    from archivebox.personas.models import Persona

    persona = Persona.objects.create(
        name=name,
        created_by=user,
        config={
            "PERMISSIONS": "private",
            "USER_AGENT": user_agent,
            "TWOCAPTCHA_API_KEY": secret,
            "DELETE_AFTER": "2h",
        },
    )
    persona.ensure_dirs()
    return persona


def test_crawl_algorithm_is_independent_of_depth(archivebox_db):
    from archivebox.config.common import get_config
    from archivebox.crawls.models import Crawl

    user = _user()
    for depth in (0, 1, 2):
        crawl = Crawl.objects.create(urls="https://archivebox.io/", created_by=user, max_depth=depth)
        assert get_config(crawl=crawl).CRAWL_ALGORITHM == "urls-all-at-once"

    crawl = Crawl.objects.create(urls="https://archivebox.io/", created_by=user, max_depth=2, config={"CRAWL_ALGORITHM": "urls-one-by-one"})
    assert get_config(crawl=crawl).CRAWL_ALGORITHM == "urls-one-by-one"


def test_default_url_denylist_is_inherited_and_crawl_rules_extend_it(archivebox_db):
    from archivebox.config.common import get_config
    from archivebox.crawls.models import Crawl

    user = _user()
    set_machine_config(DEFAULT_URL_DENYLIST=r"/machine$")
    root = "https://archivebox.io/"
    crawl = Crawl.objects.create(urls=root, created_by=user, config={"URL_DENYLIST": r"/extra$"})
    assert not crawl.url_passes_filters(root + "machine")
    assert not crawl.url_passes_filters(root + "extra")
    assert crawl.config["URL_DENYLIST"] == r"/extra$"
    assert crawl.get_url_denylist(use_effective_config=True) == [r"/machine$", r"/extra$"]

    persona = _persona(user)
    persona.config["DEFAULT_URL_DENYLIST"] = "cdn.archivebox.io\n/persona$"
    persona.save(update_fields=["config"])
    crawl = Crawl.objects.create(urls=root, created_by=user, persona=persona, max_depth=1, config={"URL_DENYLIST": r"/extra$"})
    parent = crawl.create_snapshots_from_urls()[0]
    persona.config["DEFAULT_URL_DENYLIST"] = ""
    persona.save(update_fields=["config"])
    crawl.refresh_from_db()
    assert crawl.config["DEFAULT_URL_DENYLIST"] == "cdn.archivebox.io\n/persona$"
    assert crawl.url_passes_filters(root + "machine")
    assert not crawl.url_passes_filters(root + "persona")
    assert not crawl.url_passes_filters(root + "extra")
    assert not crawl.url_passes_filters("https://cdn.archivebox.io/assets")
    assert get_config(crawl=crawl).URL_DENYLIST_PTN.search(root + "persona")
    assert get_config(crawl=crawl).URL_DENYLIST_PTN.search(root + "extra")
    records = [{"url": root + path} for path in ("persona", "extra", "news")]
    assert [s.url for s in crawl.create_discovered_snapshots(parent, records, depth=1)] == [root + "news"]
    crawl.set_url_filters("", "")
    crawl.save(update_fields=["config"])
    assert not crawl.url_passes_filters(root + "persona")
    assert crawl.url_passes_filters(root + "extra")


def test_crawl_save_freezes_full_raw_persona_config_and_redacts_public_serialization(archivebox_db):
    from archivebox.config.common import SENSITIVE_CONFIG_VALUE_REDACTED, get_config
    from archivebox.crawls.models import Crawl

    user = _user()
    persona = _persona(user)

    crawl = Crawl.objects.create(
        urls="https://example.com/frozen",
        persona=persona,
        created_by=user,
        config={"CRAWL_MAX_CONCURRENT_SNAPSHOTS": 3},
        status=Crawl.StatusChoices.QUEUED,
        retry_at=timezone.now(),
    )

    assert "TIMEOUT" in crawl.config
    assert "CHECK_SSL_VALIDITY" in crawl.config
    assert crawl.config["USER_AGENT"] == "Frozen UA"
    assert "TWOCAPTCHA_API_KEY" not in crawl.config
    assert crawl.config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] == 3
    assert "ACTIVE_PERSONA" not in crawl.config
    assert "DEFAULT_PERSONA" not in crawl.config
    assert "CRAWL_DIR" not in crawl.config
    assert "SNAP_DIR" not in crawl.config
    assert "DEBUG" not in crawl.config
    assert "SECRET_KEY" not in crawl.config
    assert "PUBLIC_ADD_VIEW" not in crawl.config
    assert "DATABASE_NAME" not in crawl.config

    persona.config["USER_AGENT"] = "Mutated UA"
    persona.config["TWOCAPTCHA_API_KEY"] = UPDATED_SECRET
    persona.save(update_fields=["config"])

    runtime_config = get_config(crawl=crawl)
    assert runtime_config.USER_AGENT == "Frozen UA"
    assert runtime_config["TWOCAPTCHA_API_KEY"] == UPDATED_SECRET
    redacted_runtime_config = get_config(crawl=crawl, redact_sensitive=True)
    assert redacted_runtime_config.USER_AGENT == "Frozen UA"
    assert redacted_runtime_config["TWOCAPTCHA_API_KEY"] == SENSITIVE_CONFIG_VALUE_REDACTED
    execution_config = runtime_config.for_crawl()
    assert execution_config["DEBUG"] is False
    assert "CRAWL_DIR" not in execution_config
    assert "SNAP_DIR" not in execution_config
    assert "SECRET_KEY" not in execution_config
    assert "PUBLIC_ADD_VIEW" not in execution_config
    assert "DATABASE_NAME" not in execution_config

    public_json = crawl.to_json()
    assert "TWOCAPTCHA_API_KEY" not in public_json["config"]
    assert SENSITIVE_SECRET not in str(public_json)


def test_snapshot_config_overlays_frozen_crawl_but_uses_live_persona_credentials(archivebox_db):
    from archivebox.config.common import SENSITIVE_CONFIG_VALUE_REDACTED, get_config
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    user = _user("frozen-config-snapshot-admin")
    persona = _persona(user, name="Frozen Snapshot Persona", user_agent="Crawl UA")
    persona.config["ANTHROPIC_API_KEY"] = "synthetic-original-persona-key"
    persona.save(update_fields=["config"])
    crawl = Crawl.objects.create(urls="https://example.com/root", persona=persona, created_by=user, config={"TIMEOUT": 11})
    snapshot = Snapshot.objects.create(
        url="https://example.com/root",
        crawl=crawl,
        config={"TIMEOUT": 22, "ANTHROPIC_API_KEY": "synthetic-ignored-snapshot-key"},
    )

    assert "ANTHROPIC_API_KEY" not in crawl.config
    persona.config.update(TIMEOUT=99, USER_AGENT="Changed Persona UA", ANTHROPIC_API_KEY="synthetic-rotated-persona-key")
    persona.save(update_fields=["config"])

    runtime_config = get_config(crawl=crawl, snapshot=snapshot)
    assert runtime_config.USER_AGENT == "Crawl UA"
    assert runtime_config.TIMEOUT == 22
    assert runtime_config["ANTHROPIC_API_KEY"] == "synthetic-rotated-persona-key"
    assert get_config(crawl=crawl, snapshot=snapshot, redact_sensitive=True)["ANTHROPIC_API_KEY"] == SENSITIVE_CONFIG_VALUE_REDACTED
    snapshot.refresh_from_db()
    assert snapshot.config["TIMEOUT"] == 22
    assert snapshot.config["PERMISSIONS"] == "private"


def test_server_config_stays_available_without_entering_crawl_or_snapshot_runtime(archivebox_db):
    from archivebox.config.common import get_config
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine
    from archivebox.workers.runner import CrawlRunner
    import asyncio

    user = _user("config-boundaries-admin")
    server_config = {
        "BIND_ADDR": "127.0.0.1:9292",
        "CSRF_TRUSTED_ORIGINS": "https://admin.archive.example",
        "SERVER_SECURITY_MODE": "safe-subdomains-fullreplay",
    }
    retained = {"BASE_URL": "https://archive.example", "SONIC_DIR": "/tmp/sonic", "OPENCODE_STATE_DIR": "/tmp/opencode"}
    machine = Machine.current()
    machine.config = {**(machine.config or {}), **server_config, **retained}
    machine.save(update_fields=["config"])
    persona = _persona(user)
    crawl = Crawl.objects.create(urls="https://example.com", persona=persona, created_by=user, config={"TIMEOUT": 11})
    assert all(get_config()[key] == value for key, value in server_config.items())
    assert not retained.keys() & crawl.config.keys()
    assert not server_config.keys() & crawl.config.keys()
    assert all(get_config(crawl=crawl)[key] == value for key, value in server_config.items())
    crawl.config.update({**server_config, "FAVICON_PROVIDER": "https://example.com/explicit.ico", "CUSTOM_PLUGIN_OPTION": "preserve"})
    crawl.save(update_fields=["config"])
    crawl.refresh_from_db()
    assert not server_config.keys() & crawl.config.keys()
    assert crawl.config["FAVICON_PROVIDER"] == "https://example.com/explicit.ico"
    assert crawl.config["CUSTOM_PLUGIN_OPTION"] == "preserve"

    # Self-archive protection follows the current server, not old crawl metadata.
    from django.core.exceptions import ValidationError

    machine.config = {**(machine.config or {}), "BIND_ADDR": "127.0.0.1:9393"}
    machine.save(update_fields=["config"])
    with pytest.raises(ValidationError, match="cannot archive its own"):
        Snapshot.objects.create(url="http://127.0.0.1:9393/admin/", crawl=crawl)
    assert crawl.create_discovered_snapshots(None, [{"url": "http://127.0.0.1:9393/admin/"}], depth=0) == []
    machine.config = {**(machine.config or {}), **server_config}
    machine.save(update_fields=["config"])

    # Legacy rows and explicit overrides must pass through the same projection.
    Crawl.objects.filter(pk=crawl.pk).update(config={**crawl.config, **server_config})
    snapshot = Snapshot.objects.create(url="https://example.com", crawl=crawl, config={**server_config, "TIMEOUT": 22})
    runner = CrawlRunner(crawl)
    try:
        runner.load_run_state()
        runtime = async_to_sync(runner.load_snapshot_payload)(str(snapshot.id))["config"]
        assert runtime["TIMEOUT"] == 22
        assert {key: runtime[key] for key in retained} == retained
        assert not server_config.keys() & runtime.keys()
        assert (
            not server_config.keys() & get_config(crawl=crawl, snapshot=snapshot).for_crawl_runtime(runtime_overrides=server_config).keys()
        )
        assert all(get_config()[key] == value for key, value in server_config.items())
    finally:
        asyncio.run(runner.bus.destroy(clear=False))


def test_config_scopes_are_derived_from_section_and_field_metadata():
    from archivebox.config.common import ArchiveBoxConfig

    assert ArchiveBoxConfig.scope_for_key("TIMEOUT") == "crawl_frozen"
    assert ArchiveBoxConfig.scope_for_key("DEBUG") == "server"
    assert ArchiveBoxConfig.scope_for_key("DEFAULT_PERSONA") == "crawl_execution"
    assert ArchiveBoxConfig.scope_for_key("WGET_ENABLED") == "crawl_execution"
    assert ArchiveBoxConfig.scope_for_key("SEARCH_BACKEND_SQLITE_ENABLED") == "server"
    assert ArchiveBoxConfig.scope_for_key("SEARCH_BACKEND_ENGINE") == "server"
    assert ArchiveBoxConfig.scope_for_key("WGET_WARC_ENABLED") == "crawl_frozen"
    assert ArchiveBoxConfig.scope_for_key("SECRET_KEY") == "server"
    assert ArchiveBoxConfig.scope_for_key("DATABASE_NAME") == "server"


def test_search_backend_engine_derives_default_backend_enabled_without_entering_hook_env():
    from archivebox.config.common import ArchiveBoxConfig

    default_config = ArchiveBoxConfig()
    assert default_config.SEARCH_BACKEND_ENGINE == "sonic"

    default_runtime_config = default_config.for_crawl_runtime(extra_context={"snapshot_id": "default-runtime-config"})
    assert default_runtime_config["SEARCH_BACKEND_SQLITE_ENABLED"] is False
    assert default_runtime_config["SEARCH_BACKEND_SONIC_ENABLED"] is True

    sqlite_runtime_config = ArchiveBoxConfig(SEARCH_BACKEND_ENGINE="sqlite").for_crawl_runtime(
        extra_context={"snapshot_id": "sqlite-runtime-config"},
    )
    assert sqlite_runtime_config["SEARCH_BACKEND_SQLITE_ENABLED"] is True

    config = ArchiveBoxConfig.model_validate(
        {
            "SEARCH_BACKEND_ENGINE": "sonic",
            "SEARCH_BACKEND_SQLITE_ENABLED": False,
            "SEARCH_BACKEND_SONIC_ENABLED": True,
            "SECRET_KEY": "server-secret",
            "DATABASE_NAME": "server-db.sqlite3",
        },
    )

    runtime_config = config.for_crawl_runtime(extra_context={"snapshot_id": "runtime-config"})

    assert "SEARCH_BACKEND_ENGINE" not in runtime_config
    assert runtime_config["SEARCH_BACKEND_SQLITE_ENABLED"] is False
    assert runtime_config["SEARCH_BACKEND_SONIC_ENABLED"] is True
    assert "SECRET_KEY" not in runtime_config
    assert "DATABASE_NAME" not in runtime_config


def test_plugin_selection_enabled_keys_are_derived_from_plugins_instead_of_stale_machine_flags(archivebox_db):
    from archivebox.config.common import get_config
    from archivebox.machine.models import Machine
    from archivebox.crawls.models import Crawl
    from archivebox.plugins.discovery import get_plugin_special_config

    machine = Machine.current()
    machine.config = {"ARCHIVEDOTORG_ENABLED": False}
    machine.save(update_fields=["config"])
    user = _user("frozen-config-enabled-admin")
    persona = _persona(user, name="Enabled Persona")

    default_crawl = Crawl(
        urls="https://example.com/env-enabled",
        persona=persona,
        created_by=user,
        config={},
        status=Crawl.StatusChoices.QUEUED,
        retry_at=timezone.now(),
    )
    default_crawl.save()
    default_config = get_config(crawl=default_crawl)
    assert default_config["ARCHIVEDOTORG_ENABLED"] is False

    crawl = Crawl(
        urls="https://example.com/enabled",
        persona=persona,
        created_by=user,
        config={"PLUGINS": "archivedotorg", "ARCHIVEDOTORG_ENABLED": True, "DEFAULT_PERSONA": "Other"},
        status=Crawl.StatusChoices.QUEUED,
        retry_at=timezone.now(),
    )
    crawl.save()

    assert crawl.config is not None
    assert crawl.config["PLUGINS"] == "archivedotorg"
    assert "ARCHIVEDOTORG_ENABLED" not in crawl.config
    assert "DEFAULT_PERSONA" not in crawl.config
    runtime_config = get_config(crawl=crawl)
    assert runtime_config["ARCHIVEDOTORG_ENABLED"] is True
    assert runtime_config["WGET_ENABLED"] is False
    assert get_plugin_special_config("archivedotorg", runtime_config)["enabled"] is True
    assert get_plugin_special_config("wget", runtime_config)["enabled"] is False

    assert crawl.config is not None
    Crawl.objects.filter(id=crawl.id).update(
        config={
            **crawl.config,
            "ARCHIVEDOTORG_ENABLED": False,
            "YTDLP_ENABLED": True,
            "WGET_ENABLED": True,
        },
    )
    crawl.refresh_from_db()
    stale_runtime_config = get_config(crawl=crawl)
    assert stale_runtime_config["ARCHIVEDOTORG_ENABLED"] is True
    assert stale_runtime_config["YTDLP_ENABLED"] is False
    assert stale_runtime_config["WGET_ENABLED"] is False


def test_crawl_config_projections_stay_under_hot_path_budget():
    from archivebox.config.common import ArchiveBoxConfig

    config = ArchiveBoxConfig.model_validate({"TIMEOUT": 12, "USER_AGENT": "Perf UA", "CHROME_BINARY": "perf-chrome"})
    persona = SimpleNamespace(
        config={"USER_AGENT": "Persona UA"},
        get_derived_config=lambda: {
            "ACTIVE_PERSONA": "Perf Persona",
            "USER_AGENT": "Persona UA",
            "CHROME_USER_DATA_DIR": "/tmp/persona/chrome",
        },
    )
    crawl = SimpleNamespace(config={"TIMEOUT": 13, "CHROME_BINARY": "crawl-chrome"})
    snapshot = SimpleNamespace(config={"TIMEOUT": 14, "CHROME_BINARY": "snapshot-chrome"})
    runtime_kwargs: dict[str, Any] = {
        "crawl": crawl,
        "snapshot": snapshot,
        "persona": persona,
        "crawl_output_dir": "/tmp/archivebox/crawls/perf",
        "snapshot_output_dir": "/tmp/archivebox/crawls/perf/snapshots/example",
        "extra_context": {"snapshot_id": "perf"},
    }

    methods = {
        "for_crawl": config.for_crawl,
        "for_crawl_frozen": config.for_crawl_frozen,
        "for_crawl_runtime": lambda: config.for_crawl_runtime(**runtime_kwargs),
    }
    iterations = 250
    max_average_seconds = 0.020

    for name, method in methods.items():
        method()
        started_at = time.perf_counter()
        for _ in range(iterations):
            method()
        average_seconds = (time.perf_counter() - started_at) / iterations
        assert average_seconds < max_average_seconds, f"{name} averaged {average_seconds * 1000:.3f}ms"


@pytest.mark.parametrize("key", ["GALLERYDL_ENABLED", "SAVE_GALLERYDL"])
def test_schedule_honors_plugin_overrides_on_each_dispatch(archivebox_db, key):
    from archivebox.config.common import get_config
    from archivebox.crawls.models import Crawl, CrawlSchedule
    from archivebox.plugins.discovery import get_enabled_plugins

    user = _user()
    persona = _persona(user)
    persona.config["PLUGINS"] = "gallerydl,title"
    persona.save(update_fields=["config"])
    template = Crawl.objects.create(urls="https://x.com/i/history/likes", persona=persona, created_by=user)
    schedule = CrawlSchedule.objects.create(template=template, schedule="daily", created_by=user, config={key: False})

    assert "gallerydl" in get_enabled_plugins(config=get_config(crawl=template))
    first = schedule.enqueue()
    first.refresh_from_db()
    assert get_config(crawl=first)["GALLERYDL_ENABLED"] is False
    assert "title" in get_enabled_plugins(config=get_config(crawl=first))
    persona.config["PLUGINS"] = "gallerydl,wget"
    persona.save(update_fields=["config"])
    schedule.refresh_from_db()
    second = schedule.enqueue()
    assert get_config(crawl=second)["GALLERYDL_ENABLED"] is False
    assert get_config(crawl=second)["WGET_ENABLED"] is True
    assert get_config(crawl=first)["TITLE_ENABLED"] is True
    assert schedule.config == {key: False}

    schedule.template.persona = None
    schedule.template.save(update_fields=["persona"])
    inherited = schedule.enqueue()
    assert not get_config(crawl=inherited)["GALLERYDL_ENABLED"]
    assert "gallerydl" not in get_enabled_plugins(config=get_config(crawl=inherited))
    schedule.config = {"PLUGINS": "title,wget", key: "true", "WGET_ENABLED": False}
    explicit = schedule.enqueue()
    assert get_config(crawl=explicit)["GALLERYDL_ENABLED"]
    assert not get_config(crawl=explicit)["WGET_ENABLED"]
    assert get_config(crawl=explicit)["TITLE_ENABLED"]


def test_scheduled_media_download_history(archivebox_db):
    import asyncio
    from pathlib import Path

    from archivebox.config.constants import CONSTANTS
    from archivebox.crawls.models import Crawl, CrawlSchedule
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner

    def payload(crawl, url, depth=0):
        snapshot = Snapshot.objects.create(crawl=crawl, url=url, depth=depth)
        runner = CrawlRunner(crawl)
        try:
            return async_to_sync(runner.load_snapshot_payload)(str(snapshot.id), prepare=False)["config"]
        finally:
            asyncio.run(runner.bus.destroy(clear=False))

    def args(crawl, url, depth=0):
        return payload(crawl, url, depth)["GALLERYDL_ARGS_EXTRA"]

    user = _user()
    feed = "https://x.com/i/history/likes"
    bookmarks = "https://x.com/i/bookmarks"
    template = Crawl.objects.create(urls=f"{feed}\n{bookmarks}", created_by=user, max_depth=1, config={"PLUGINS": "gallerydl,ytdlp"})
    manual = payload(template, feed)
    assert manual["GALLERYDL_ARGS_EXTRA"] == manual["YTDLP_ARGS_EXTRA"] == []
    schedule = CrawlSchedule.objects.create(template=template, schedule="48h", created_by=user, config={"PLUGINS": "gallerydl,ytdlp"})
    first = schedule.enqueue()
    config = payload(first, feed)
    assert config["GALLERYDL_CACHE_TTL"] == config["YTDLP_CACHE_TTL"] == 7776000
    assert schedule.config is not None
    schedule.config.update(GALLERYDL_CACHE_TTL=0, YTDLP_CACHE_TTL=-1)
    override = payload(schedule.enqueue(), feed)
    assert override["GALLERYDL_ARGS_EXTRA"] == []
    assert override["YTDLP_CACHE_TTL"] == -1
    assert "--download-archive" in override["YTDLP_ARGS_EXTRA"]
    del schedule.config["GALLERYDL_CACHE_TTL"], schedule.config["YTDLP_CACHE_TTL"]
    initial = config["GALLERYDL_ARGS_EXTRA"]
    video = config["YTDLP_ARGS_EXTRA"]
    assert video[0] == "--download-archive"
    plugins = CONSTANTS.CACHE_DIR / "users" / user.username / "plugins"
    assert Path(video[1]).parent == plugins / "ytdlp"
    assert manual["PLUGIN_CACHE_DIR"] == config["PLUGIN_CACHE_DIR"] == str(plugins)
    assert not plugins.exists()
    assert payload(schedule.enqueue(), feed)["YTDLP_ARGS_EXTRA"] == video
    assert schedule.config is not None
    schedule.config["DELETE_AFTER"] = "7d"
    expiring = payload(schedule.enqueue(), feed)
    assert expiring["GALLERYDL_ARGS_EXTRA"] == expiring["YTDLP_ARGS_EXTRA"] == []
    del schedule.config["DELETE_AFTER"]
    schedule.config["YTDLP_ARGS_EXTRA"] = ["--no-download-archive"]
    assert payload(schedule.enqueue(), feed)["YTDLP_ARGS_EXTRA"] == ["--no-download-archive"]
    assert "--download-archive" in initial
    assert "extractor.twitter.likes.skip=abort:50" in initial
    assert "extractor.twitter.bookmark.skip=abort:50" in initial
    history = Path(initial[initial.index("--download-archive") + 1])
    assert history.parent == plugins / "gallerydl"
    # Upgrading an existing schedule should not replay its entire remote library.
    import sqlite3

    legacy = CONSTANTS.CACHE_DIR / "gallerydl" / history.name
    legacy.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(legacy) as db:
        db.execute("CREATE TABLE archive (entry TEXT PRIMARY KEY)")
        db.execute("INSERT INTO archive VALUES ('twitter_123_1')")
    previous = legacy.read_bytes()
    root = Snapshot.objects.create(crawl=schedule.enqueue(), url=feed)
    runner = CrawlRunner(root.crawl)
    try:
        prepared = async_to_sync(runner.load_snapshot_payload)(str(root.id))["config"]
    finally:
        asyncio.run(runner.bus.destroy(clear=False))
    assert prepared["GALLERYDL_ARGS_EXTRA"] == initial
    assert history.read_bytes() == previous
    assert not legacy.exists()

    # Appending new items cannot push out the original expiry indefinitely.
    import os

    start = history.with_suffix(".start")
    os.utime(start, (1, 1))
    for ttl in (-1, 7776000):
        assert schedule.config is not None
        schedule.config["GALLERYDL_CACHE_TTL"] = ttl
        revisit = Snapshot.objects.create(crawl=schedule.enqueue(), url=feed)
        runner = CrawlRunner(revisit.crawl)
        try:
            async_to_sync(runner.load_snapshot_payload)(str(revisit.id))
        finally:
            asyncio.run(runner.bus.destroy(clear=False))
        if ttl == -1:
            assert history.read_bytes() == previous
        else:
            assert not history.exists()
            assert start.stat().st_mtime > 1
    assert schedule.config is not None
    del schedule.config["GALLERYDL_CACHE_TTL"]
    assert args(first, bookmarks) != initial
    child = payload(first, "https://x.com/ArchiveBox/status/1352359281709924352", depth=1)
    assert child["GALLERYDL_ARGS_EXTRA"] == child["YTDLP_ARGS_EXTRA"] == []
    assert args(schedule.enqueue(), feed) == initial
    template.persona = _persona(user)
    template.save(update_fields=["persona"])
    assert args(schedule.enqueue(), feed) == []  # Persona expires captures after two hours.
    assert schedule.config is not None
    schedule.config.update(DELETE_AFTER="0", PERMISSIONS=first.permissions)
    isolated = args(schedule.enqueue(), feed)
    assert "--download-archive" in isolated and isolated != initial
    custom = ["--download-archive", "/tmp/custom.sqlite3", "--abort", "8"]
    schedule.config["GALLERYDL_ARGS_EXTRA"] = custom
    assert args(schedule.enqueue(), feed) == custom
    schedule.config["GALLERYDL_ARGS_EXTRA"] = ["--abort", "8"]
    overridden = args(schedule.enqueue(), feed)
    assert overridden[:3] == ["--abort", "8", "--download-archive"]
    assert not any("skip=" in arg for arg in overridden)


def test_schedule_enqueue_refreezes_using_current_template_persona_defaults(archivebox_db):
    from archivebox.crawls.models import Crawl, CrawlSchedule

    user = _user("frozen-config-schedule-admin")
    persona = _persona(user, name="Frozen Schedule Persona", user_agent="Initial schedule UA")
    template = Crawl.objects.create(
        urls="https://example.com/scheduled",
        persona=persona,
        created_by=user,
        config={"TIMEOUT": 55, "SECRET_KEY": "template-secret-must-not-freeze", "PUBLIC_ADD_VIEW": True},
        status=Crawl.StatusChoices.PAUSED,
    )
    schedule = CrawlSchedule.objects.create(
        template=template,
        schedule="daily",
        created_by=user,
        config={"TIMEOUT": 55, "SECRET_KEY": "schedule-secret-must-not-freeze", "PUBLIC_ADD_VIEW": True},
    )

    assert schedule.config is not None
    assert schedule.config["TIMEOUT"] == 55
    assert "SECRET_KEY" in schedule.config

    persona.config["USER_AGENT"] = "Current schedule UA"
    persona.config["TWOCAPTCHA_API_KEY"] = UPDATED_SECRET
    persona.save(update_fields=["config"])

    child = schedule.enqueue()
    assert child.config is not None
    assert child.config["TIMEOUT"] == 55
    assert child.config["USER_AGENT"] == "Current schedule UA"
    assert "TWOCAPTCHA_API_KEY" not in child.config
    assert "SECRET_KEY" not in child.config
    assert "PUBLIC_ADD_VIEW" not in child.config
    assert template.config["USER_AGENT"] == "Initial schedule UA"
    assert "TWOCAPTCHA_API_KEY" not in template.config


def test_crawl_config_backfill_migration_uses_frozen_config_helper(archivebox_db):
    import importlib

    from django.apps import apps
    from django.db import connection

    from archivebox.crawls.models import Crawl

    import os
    from archivebox.config.common import get_config

    migration = importlib.import_module("archivebox.crawls.migrations.0018_freeze_crawl_config_snapshots")
    user = _user("frozen-config-migration-admin")
    persona = _persona(user, name="Migration Persona", user_agent="Migration UA")
    crawl = Crawl(
        urls="https://example.com/migration",
        persona=persona,
        created_by=user,
        config={"TIMEOUT": 44, "CHROME_BINARY": "migration-chrome"},
        status=Crawl.StatusChoices.QUEUED,
        retry_at=timezone.now(),
    )
    crawl.save()

    Crawl.objects.filter(id=crawl.id).update(config={"TIMEOUT": 44, "CHROME_BINARY": "migration-chrome"})
    # A migration can run on a different host from the eventual worker.
    # Persist the old job's preferences and apply this process's env only at run time.
    os.environ["TIMEOUT"] = "91"
    migration.freeze_existing_crawl_configs(apps, SimpleNamespace(connection=connection))

    crawl.refresh_from_db()
    assert crawl.config is not None
    assert crawl.config["TIMEOUT"] == 44
    assert get_config(crawl=crawl).TIMEOUT == 91
    assert "CHROME_BINARY" not in crawl.config
    assert crawl.config["USER_AGENT"] == "Migration UA"
    assert "TWOCAPTCHA_API_KEY" not in crawl.config
    assert "ACTIVE_PERSONA" not in crawl.config
    assert "DEFAULT_PERSONA" not in crawl.config
    assert "CRAWL_DIR" not in crawl.config
    assert "SNAP_DIR" not in crawl.config
    assert "SECRET_KEY" not in crawl.config


def test_host_config_does_not_follow_persona_crawl_or_snapshot(archivebox_db):
    import json
    import sys
    from django.test import Client

    from abx_dl.config import dump_to_dotenv_format
    from abx_dl.models import PluginEnv
    from archivebox.config.common import filter_crawl_env, get_config
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine

    admin = _user("settings-scope-admin")
    machine = Machine.current()
    machine_keys = {"BASE_URL": "https://machine.example", "DEBUG": True, "USE_COLOR": True, "SHOW_PROGRESS": True}
    stale_values = {
        "BASE_URL": "https://old-crawl.example",
        "DEBUG": False,
        "USE_COLOR": False,
        "SHOW_PROGRESS": False,
        "IS_TTY": not sys.stdout.isatty(),
        "IN_DOCKER": True,
        "IN_QEMU": True,
        "ANSI": {"reset": "legacy"},
    }
    machine.config = {**(machine.config or {}), **machine_keys, **{k: stale_values[k] for k in ("IS_TTY", "ANSI")}}
    machine.save(update_fields=["config"])
    persona = _persona(admin)
    persona.config.update(stale_values)
    persona.save(update_fields=["config"])
    crawl = Crawl.objects.create(
        urls="https://example.com/settings-scope",
        persona=persona,
        created_by=admin,
        config={"TIMEOUT": 11, **stale_values},
    )
    assert not stale_values.keys() & crawl.config.keys()

    # Re-create a legacy row without invoking normal config snapshot logic.
    old_crawl_config = {**crawl.config, **stale_values}
    Crawl.objects.filter(pk=crawl.pk).update(config=old_crawl_config)
    crawl.refresh_from_db()
    crawl.save(update_fields=["label"])
    crawl.refresh_from_db()
    assert crawl.config == old_crawl_config
    snapshot = Snapshot.objects.create(url="https://example.com/settings-scope", crawl=crawl, config={"TIMEOUT": 22, **stale_values})
    # Compare the saved Machine values independently of the runner's
    # USE_COLOR environment override.
    current = get_config(machine=machine, include_env=False)
    assert current.IS_TTY is sys.stdout.isatty()
    assert current.ANSI != stale_values["ANSI"]

    effective = get_config(crawl=crawl, snapshot=snapshot, machine=machine, include_env=False)
    assert effective.TIMEOUT == 22 and effective.USER_AGENT == "Frozen UA"
    hook = effective.for_crawl_runtime(crawl=crawl, snapshot=snapshot, persona=persona, runtime_overrides=stale_values)
    assert {key: hook[key] for key in stale_values} == {key: current[key] for key in stale_values}
    assert {key: hook[key] for key in machine_keys} == machine_keys
    wire_env = filter_crawl_env(PluginEnv.from_config(hook, run_output_dir=snapshot.output_dir).to_env())
    assert {key: wire_env[key] for key in stale_values} == {key: dump_to_dotenv_format(current[key]) for key in stale_values}

    from archivebox.machine.forms import MachineAdminForm

    machine_form = MachineAdminForm(instance=machine)
    groups = {
        card["name"]: card["config_fields"] for group in machine_form.plugin_groups for card in group["plugins"] if card.get("is_core")
    }
    for key in machine_keys:
        assert key not in {field["key"] for field in groups["crawl_defaults"]}
        assert key in {field["key"] for field in groups["server"]}
    for key in set(stale_values) - machine_keys.keys():
        assert key not in {field["key"] for field in groups["server"]}

    client = Client(HTTP_HOST="machine.example")
    client.force_login(admin)
    for path in (f"/admin/personas/persona/{persona.pk}/change/", f"/admin/crawls/crawl/{crawl.pk}/change/"):
        response = client.get(path, secure=True)
        assert response.status_code == 200
        html = response.content.decode()
        for key in stale_values:
            assert f'value="{key}"' not in html
            assert f'plugin_config__archivebox__{key}"' not in html

    changed = client.post(
        f"/admin/personas/persona/{persona.pk}/change/",
        {
            "name": persona.name,
            "created_by": str(admin.pk),
            "permissions": "private",
            "config": json.dumps({"BASE_URL": "https://forged.example", "TIMEOUT": 41}),
            "import_mode": "none",
            "_save": "Save",
        },
        secure=True,
    )
    assert changed.status_code == 302
    persona.refresh_from_db()
    assert persona.config["TIMEOUT"] == 41
    assert {key: persona.config[key] for key in stale_values} == stale_values

    details = client.get("/admin/environment/config/ANSI/", secure=True)
    assert details.status_code == 200
    assert "read-only, calculated at runtime" in details.content.decode()
    assert "Edit <code>ANSI</code> in Machine.config" not in details.content.decode()


def test_open_code_and_search_are_system_settings_without_removing_base_capture_fields(archivebox_db):
    from archivebox.config.common import ArchiveBoxConfig, get_config, host_config_keys
    from archivebox.crawls.models import Crawl
    from archivebox.machine.forms import MachineAdminForm
    from archivebox.machine.models import Machine
    from archivebox.personas.forms import PersonaAdminForm

    admin = _user("service-settings-admin")
    machine = Machine.current()
    settings = {
        "OPENCODE_ENABLED": True,
        "OPENCODE_PORT": 4503,
        "OPENCODE_STATE_DIR": "/tmp/opencode-service",
        "SEARCH_BACKEND_ENGINE": "sqlite",
        "SEARCH_BACKEND_SQLITE_ENABLED": True,
        "SEARCH_BACKEND_SONIC_ENABLED": False,
        "SEARCH_BACKEND_SONIC_HOST_NAME": "127.0.0.2",
    }
    machine.config = {**(machine.config or {}), **settings}
    machine.save(update_fields=["config"])
    persona = _persona(admin, name="Service scope persona")
    legacy = {
        "OPENCODE_ENABLED": False,
        "OPENCODE_PORT": 4502,
        "OPENCODE_STATE_DIR": "/tmp/legacy-persona",
        "SEARCH_BACKEND_ENGINE": "ripgrep",
        "SEARCH_BACKEND_SQLITE_ENABLED": False,
        "SEARCH_BACKEND_SONIC_ENABLED": True,
        "SONIC_HOST": "legacy.example",
    }
    persona.config.update(legacy)
    persona.save(update_fields=["config"])
    crawl = Crawl.objects.create(
        urls="https://example.com/service-settings",
        persona=persona,
        config={**legacy, "PLUGINS": "title", "TIMEOUT": 61},
    )
    assert not legacy.keys() & crawl.config.keys()
    Crawl.objects.filter(pk=crawl.pk).update(config={**crawl.config, **legacy})
    crawl.refresh_from_db()
    effective = get_config(crawl=crawl)
    assert effective.TIMEOUT == 61
    assert {key: effective[key] for key in settings} == settings
    wire = effective.for_crawl_runtime(crawl=crawl, runtime_overrides=legacy)
    assert "SEARCH_BACKEND_ENGINE" not in wire
    assert {key: wire[key] for key in set(settings) - {"SEARCH_BACKEND_ENGINE"}} == {
        key: value for key, value in settings.items() if key != "SEARCH_BACKEND_ENGINE"
    }
    assert ArchiveBoxConfig.scope_for_key("NODE_BINARY") == "crawl_execution"
    assert ArchiveBoxConfig.scope_for_key("GIT_BINARY") == "crawl_execution"
    assert "NODE_V8_COVERAGE" in host_config_keys()

    def fields(form):
        return {card["name"]: card["config_fields"] for group in form.plugin_groups for card in group["plugins"] if card["config_fields"]}

    persona_cards = fields(PersonaAdminForm(instance=persona))
    machine_cards = fields(MachineAdminForm(instance=machine))
    names = {"opencode", "search_backend_sqlite", "search_backend_sonic"}
    assert not names & persona_cards.keys()
    assert names <= machine_cards.keys()
    assert "base" not in persona_cards
    assert {field["key"] for field in persona_cards["crawl_defaults"]} >= {"TIMEOUT", "MEMORY_LIMIT", "MEMORY_MIN_FREE", "USER_AGENT"}
    assert next(field for field in machine_cards["base"] if field["key"] == "NODE_V8_COVERAGE")["advanced"]


def test_app_and_host_toolchain_settings_only_render_and_resolve_on_machine(archivebox_db):
    import json

    from django.test import Client

    from archivebox.config.common import get_config
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine

    admin = _user("app-settings-admin")
    machine = Machine.current()
    overrides = {
        "BANDWIDTH_ENABLED": True,
        "BANDWIDTH_POLL_MS": 2530,
        "BANDWIDTH_MAX_PROCESSES": 111,
        "NETWORKGRAPH_ENABLED": False,
        "NETWORKGRAPH_BATCH_SIZE": 7,
        "NODE_PATH": "/tmp/machine-node-path",
        "NODE_V8_COVERAGE": "/tmp/machine-coverage",
    }
    machine.config = {**(machine.config or {}), **overrides, "BASE_URL": "https://machine.example"}
    machine.save(update_fields=["config"])
    persona = _persona(admin, name="App settings Persona")
    forged = {
        "BANDWIDTH_ENABLED": False,
        "BANDWIDTH_POLL_MS": 4130,
        "BANDWIDTH_MAX_PROCESSES": 112,
        "NETWORKGRAPH_ENABLED": True,
        "NETWORKGRAPH_BATCH_SIZE": 9,
        "NODE_PATH": "/tmp/persona-node-path",
        "NODE_V8_COVERAGE": "/tmp/persona-coverage",
        "DATA_DIR": "/tmp/forged-data",
        "ABX_RUNTIME": "forged-runtime",
        "PLUGIN_CACHE_DIR": "/tmp/forged-cache",
        "CACHE_CANDIDATES": '[{"url":"https://example.net/forged-cache"}]',
    }
    persona.config.update(forged)
    persona.save(update_fields=["config"])

    client = Client(HTTP_HOST="machine.example")
    client.force_login(admin)
    persona_url = f"/admin/personas/persona/{persona.pk}/change/"
    response = client.get(persona_url, secure=True)
    assert response.status_code == 200
    html = response.content.decode()
    assert all(f'data-plugin-name="{name}"' not in html for name in ("bandwidth", "networkgraph", "base"))
    assert all(f'data-config-key="{key}"' not in html for key in forged)
    for key in ("TIMEOUT", "USER_AGENT", "MEMORY_LIMIT", "MEMORY_MIN_FREE"):
        assert f'name="plugin_config__archivebox__{key}"' in html

    machine_response = client.get(f"/admin/machine/machine/{machine.pk}/change/", secure=True)
    assert machine_response.status_code == 200
    machine_html = machine_response.content.decode()
    assert all(f'data-plugin-name="{name}"' in machine_html for name in ("bandwidth", "networkgraph", "base"))
    assert all(f'data-config-key="{key}"' in machine_html for key in overrides)
    assert all(f'data-config-key="{key}"' not in machine_html for key in set(forged) - set(overrides))

    # Posted host-only values are ignored, without destructively rewriting a
    # user's older configuration. Persona capture defaults still save normally.
    saved = client.post(
        persona_url,
        {
            "name": persona.name,
            "created_by": str(admin.pk),
            "permissions": "private",
            "config": json.dumps({"BANDWIDTH_POLL_MS": 4999}),
            "plugin_config__bandwidth__BANDWIDTH_POLL_MS": "4998",
            "plugin_config__archivebox__TIMEOUT": "83",
            "settings_editor": "1",
            "settings_changed": ["BANDWIDTH_POLL_MS", "TIMEOUT"],
            "import_mode": "none",
            "_save": "Save",
        },
        secure=True,
    )
    assert saved.status_code == 302
    persona.refresh_from_db()
    assert persona.config["TIMEOUT"] == 83
    assert persona.config["BANDWIDTH_POLL_MS"] == forged["BANDWIDTH_POLL_MS"]
    assert not forged.keys() & persona.get_derived_config().keys()
    persona_config = get_config(persona=persona, machine=machine)
    assert {key: persona_config[key] for key in overrides} == overrides

    crawl = Crawl.objects.create(
        urls="https://example.net/app-settings",
        persona=persona,
        created_by=admin,
        config={**forged, "PLUGINS": "title"},
    )
    assert not forged.keys() & crawl.config.keys()
    effective = get_config(crawl=crawl, machine=machine)
    assert effective.TIMEOUT == 83
    assert {key: effective[key] for key in overrides} == overrides
    wire = effective.for_crawl_runtime(crawl=crawl, persona=persona, runtime_overrides=forged)
    assert {key: wire[key] for key in overrides} == overrides
    # The Snapshot payload adds the trusted owner cache after building the base runtime config.
    assert "PLUGIN_CACHE_DIR" not in wire
    assert all(wire[key] != value for key, value in forged.items() if key != "PLUGIN_CACHE_DIR")


@pytest.mark.django_db
def test_crawl_filters_save_with_masked_stagehand_variables(client, admin_user):
    import json

    from archivebox.crawls.models import Crawl

    variables = {"fixture": {"value": "typed"}}
    crawl = Crawl.objects.create(
        created_by=admin_user,
        urls="https://archivebox.io/",
        config={"STAGEHAND_VARIABLES": variables},
    )
    client.force_login(admin_user)
    response = client.post(
        crawl.admin_change_url,
        {
            "status": crawl.status,
            "max_depth": crawl.max_depth,
            "label": "Updated Crawl",
            "urls": crawl.urls,
            "config": json.dumps({"STAGEHAND_VARIABLES": ""}),
            "url_filters_allowlist": "",
            "url_filters_denylist": "",
            "_continue": "Save",
        },
        HTTP_HOST="admin.archivebox.localhost:5797",
    )
    assert response.status_code == 302
    crawl.refresh_from_db()
    assert crawl.label == "Updated Crawl"
    assert crawl.config["STAGEHAND_VARIABLES"] == variables


def test_worker_environment_wins_over_saved_config_and_runtime_paths(archivebox_db):
    import os

    from archivebox.config.common import get_config
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine

    user = _user()
    persona = _persona(user)
    machine = Machine.current()
    saved = {"TIMEOUT": 31, "WGET_USER_AGENT": "saved", "WGET_ENABLED": True, "PERMISSIONS": "public"}
    machine.config = {**(machine.config or {}), **saved}
    machine.save(update_fields=["config"])
    crawl = Crawl.objects.create(created_by=user, urls="https://www.kernel.org/", persona=persona, config=saved)
    snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls, config=saved)

    # A different worker may pick up the same rows. Its environment must win
    # even for false, empty and aliased values, without changing the saved job.
    jar = str(archivebox_db / "explicit.txt")
    os.environ.update(TIMEOUT="44", WGET_USER_AGENT="", SAVE_WGET="false", PERMISSIONS="private", COOKIES_FILE=jar)
    for resolve_plugins in (True, False):
        config = get_config(snapshot=snapshot, overrides=saved, resolve_plugins=resolve_plugins)
        assert config.TIMEOUT == 44
        assert config["WGET_ENABLED"] is False
        assert config["WGET_USER_AGENT"] == ""
        assert config.PERMISSIONS == "private"
        runtime = config.for_crawl_runtime(
            persona=persona,
            runtime_overrides={"COOKIES_FILE": str(persona.path / "cookies.txt"), "TIMEOUT": 31},
        )
        assert runtime["COOKIES_FILE"] == jar
        assert runtime["TIMEOUT"] == 44
    snapshot.refresh_from_db()
    assert snapshot.config["TIMEOUT"] == 31
    assert snapshot.permissions == "public"
