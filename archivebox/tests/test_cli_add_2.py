#!/usr/bin/env python3
"""
Comprehensive tests for archivebox add command.
Verify add creates snapshots in DB, crawls, source files, and archive directories.
"""

import os
import json
import pty
import select
import time
import termios

from pathlib import Path

import pytest
import psutil
from django.test import Client
from django.urls import reverse

from archivebox.core.models import ArchiveResult, Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.personas.models import Persona
from archivebox.tests import user_manager
from archivebox.tests.conftest import (
    ADMIN_TEST_HOST,
    cli_env,
    run_archivebox_cmd,
    run_queued_crawls,
)

from archivebox.tests.test_orm_helpers import use_archivebox_db

from .test_cli_add_1 import (
    pytestmark as pytestmark,
    IMPORT_FORMAT_EXPECTATIONS as IMPORT_FORMAT_EXPECTATIONS,
    write_import_format_files as write_import_format_files,
    IMPORT_FORMAT_ENV as IMPORT_FORMAT_ENV,
    assert_expected_import_snapshots as assert_expected_import_snapshots,
    malicious_add_inputs as malicious_add_inputs,
    assert_no_file_or_shell_payload_snapshots as assert_no_file_or_shell_payload_snapshots,
)


NOTE_PARSERS_OFF = {"PARSE_TXT_URLS_ENABLED": "False", "PARSE_HTML_URLS_ENABLED": "False"}


@pytest.fixture
def progress_page(httpserver):
    # Exercise the real HTTP fetch and parser with fixed content. example.com's
    # outgoing IANA link has changed independently of ArchiveBox releases.
    httpserver.expect_request("/").respond_with_data(
        '<html><body><a href="https://iana.org/domains/example">Example domains</a></body></html>',
        content_type="text/html",
    )
    return httpserver.url_for("/")


@pytest.mark.parametrize("terminal_stream", ["stdout", "stderr"])
def test_add_renders_live_progress_in_foreground_terminal(initialized_archive, terminal_stream, progress_page):
    master, slave = pty.openpty()
    termios.tcsetwinsize(slave, (40, 160))
    output = bytearray()
    result = None
    try:
        result = run_archivebox_cmd(
            ["add", "--plugins=parse_txt_urls", progress_page],
            cwd=initialized_archive,
            env=cli_env(USE_COLOR="True", SHOW_PROGRESS="True"),
            stdout=slave if terminal_stream == "stdout" else None,
            stderr=slave if terminal_stream == "stderr" else None,
            wait=False,
            start_new_session=True,
        )
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                output.extend(os.read(master, 65536))
            elif result.poll() is not None:
                break
        assert result.poll() == 0, output.decode(errors="replace")
        assert b"\x1b[?25l" in output, output.decode(errors="replace")
        assert b"\x1b[?25h" in output, output.decode(errors="replace")
        assert b"on_Snapshot__71_parse_txt_urls" in output
        assert b"\x1b[2K" in output
        with use_archivebox_db(initialized_archive):
            assert Crawl.objects.get().status == Crawl.StatusChoices.SEALED
            snapshot = Snapshot.objects.get()
            assert snapshot.url == progress_page
            parsed_urls = Path(snapshot.output_dir) / "parse_txt_urls" / "urls.jsonl"
            assert json.loads(parsed_urls.read_text())["url"] == "https://iana.org/domains/example"
    finally:
        if result is not None and result.poll() is None:
            result.terminate()
            result.wait(timeout=10)
        os.close(slave)
        os.close(master)


def test_add_redirected_progress_remains_plain_text(initialized_archive, progress_page):
    result = run_archivebox_cmd(
        ["add", "--plugins=parse_txt_urls", progress_page],
        cwd=initialized_archive,
        env=cli_env(),
    )
    assert result.returncode == 0, result.stderr
    assert "on_Snapshot__71_parse_txt_urls" in result.stderr
    assert "\x1b[?25l" not in result.stdout + result.stderr


@pytest.mark.timeout(360)
def test_add_stdin_import_formats_preserve_metadata_and_crawl_inner_urls(initialized_archive):
    """`archivebox add < import-file` should normalize rich import formats before crawling URLs."""
    import_files = write_import_format_files(initialized_archive)
    expected_urls = {case["url"] for case in IMPORT_FORMAT_EXPECTATIONS.values()}
    env = cli_env(overrides=IMPORT_FORMAT_ENV)
    # Parsing precedes crawl setup, so an empty collection needs its import tools explicitly installed.
    run_archivebox_cmd(["install", *env["PLUGINS"].split(",")], cwd=initialized_archive, env=env, check=True, timeout=180)

    for import_path in import_files.values():
        source_text = import_path.read_text(encoding="utf-8")
        result = run_archivebox_cmd(
            ["add", "--bg", "--depth=0", "--tag=cli-stdin-import"],
            cwd=initialized_archive,
            env=env,
            stdin=source_text,
            timeout=360,
        )
        assert result.returncode == 0, result.stderr or result.stdout
        with use_archivebox_db(initialized_archive):
            crawl = Crawl.objects.order_by("-created_at").first()
            assert crawl is not None
            assert crawl.snapshot_set.count() == 0
        assert crawl.urls == source_text

    run_queued_crawls(initialized_archive, env=env, timeout=240)
    with use_archivebox_db(initialized_archive):
        for crawl in Crawl.objects.all():
            assert not crawl.snapshot_set.filter(url__startswith="archivebox://").exists()
            root_input = (crawl.output_dir / "input" / "staticfile" / "stdin.txt").read_text(encoding="utf-8")
            assert root_input == crawl.urls
    assert_expected_import_snapshots(initialized_archive, expected_urls)

    list_result = run_archivebox_cmd(
        ["list", "--json"],
        cwd=initialized_archive,
        env=env,
        timeout=60,
    )
    assert list_result.returncode == 0, list_result.stderr or list_result.stdout
    for expected_url in expected_urls:
        assert expected_url in list_result.stdout

    with use_archivebox_db(initialized_archive):
        crawls = list(Crawl.objects.order_by("created_at"))
        snapshots_by_url = {snapshot.url: snapshot for snapshot in Snapshot.objects.prefetch_related("tags").filter(url__in=expected_urls)}
        tags_by_url = {snapshot.url: set(snapshot.tags.values_list("name", flat=True)) for snapshot in snapshots_by_url.values()}

    assert len(crawls) == len(import_files)
    assert [crawl.urls for crawl in crawls] == [path.read_text(encoding="utf-8") for path in import_files.values()]
    assert all(crawl.tags_str == "cli-stdin-import" for crawl in crawls)
    assert all(crawl.status in {Crawl.StatusChoices.STARTED, Crawl.StatusChoices.SEALED} for crawl in crawls)
    assert len(snapshots_by_url) == len(expected_urls)

    for import_name, expected in IMPORT_FORMAT_EXPECTATIONS.items():
        snapshot = snapshots_by_url.get(expected["url"])
        assert snapshot is not None, f"{import_name} did not create Snapshot for {expected['url']}"
        assert snapshot.status in {Snapshot.StatusChoices.QUEUED, Snapshot.StatusChoices.STARTED, Snapshot.StatusChoices.SEALED}
        if "title" in expected and expected["title"]:
            assert snapshot.title == expected["title"]
        if "date" in expected and expected["date"]:
            assert snapshot.bookmarked_at.date().isoformat() == expected["date"]
        if "tags" in expected and expected["tags"]:
            assert expected["tags"] | {"cli-stdin-import"} <= tags_by_url[snapshot.url]


@pytest.mark.timeout(180)
def test_add_bookmarks_import_reuses_tags_in_any_case(initialized_archive, httpserver):
    for path in ("/one", "/two"):
        httpserver.expect_request(path).respond_with_data("<title>Saved</title>", content_type="text/html")
    one, two = httpserver.url_for("/one"), httpserver.url_for("/two")
    bookmarks = f"""<!DOCTYPE NETSCAPE-Bookmark-file-1>
<TITLE>Bookmarks</TITLE>
<H1>Bookmarks</H1>
<DL><p>
<DT><A HREF="{one}" ADD_DATE="1700000000" TAGS="python,Linux">One</A>
<DT><A HREF="{two}" ADD_DATE="1700000100" TAGS="PYTHON,linux">Two</A>
</DL><p>
"""
    run_archivebox_cmd(["tag", "create", "Python"], cwd=initialized_archive, env=cli_env(), check=True)

    result = run_archivebox_cmd(
        ["add", "--plugins=parse_netscape_urls"],
        cwd=initialized_archive,
        env=cli_env(),
        stdin=bookmarks,
        timeout=150,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    with use_archivebox_db(initialized_archive):
        tags_by_url = {snapshot.url: set(snapshot.tags.values_list("name", flat=True)) for snapshot in Snapshot.objects.all()}
        assert tags_by_url == {one: {"Python", "Linux"}, two: {"Python", "Linux"}}
        assert Tag.objects.filter(name__iexact="python").count() == 1
        assert Tag.objects.filter(name__iexact="linux").count() == 1


@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    ("args", "env", "machine_config", "persona_config", "imported"),
    [
        (["--plugins=wget"], {}, {}, {}, ["/bookmark", "/note"]),
        ([], {"PLUGINS": "wget"}, {}, {}, ["/bookmark", "/note"]),
        ([], {}, {"PLUGINS": "wget"}, {}, ["/bookmark", "/note"]),
        # Parsers disabled by themselves stay off. Only the bookmark parser is left.
        (["--plugins=wget"], NOTE_PARSERS_OFF, {}, {}, ["/bookmark"]),
        ([], {}, {"PLUGINS": "wget", **NOTE_PARSERS_OFF}, {}, ["/bookmark"]),
        (["--plugins=wget"], {}, {}, NOTE_PARSERS_OFF, ["/bookmark"]),
        # A parser enabled by itself, or selected, still reads the import alone.
        (["--plugins=wget"], {"PARSE_NETSCAPE_URLS_ENABLED": "True"}, {}, {}, ["/bookmark"]),
        (["--plugins=wget,parse_netscape_urls"], {}, {}, {}, ["/bookmark"]),
        # A parser that cannot read the source must not trigger auto detection.
        (["--plugins=wget", "--parser=jsonl"], {}, {}, {}, []),
        (["--plugins=wget,parse_netscape_urls"], {"PARSE_NETSCAPE_URLS_ENABLED": "False"}, {}, {}, []),
    ],
    ids=[
        "cli",
        "env",
        "machine",
        "env-parsers-off",
        "machine-parsers-off",
        "persona-parsers-off",
        "env-parser-on",
        "selected-parser",
        "explicit-parser",
        "disabled-selection",
    ],
)
def test_add_reads_import_with_selected_capture_plugins(
    initialized_archive,
    httpserver,
    args,
    env,
    machine_config,
    persona_config,
    imported,
):
    for path in ("/bookmark", "/note"):
        httpserver.expect_request(path).respond_with_data("<title>Saved</title>", content_type="text/html")
    bookmarks = f"""<!DOCTYPE NETSCAPE-Bookmark-file-1>
<DL><p>
<DT><A HREF="{httpserver.url_for("/bookmark")}" ADD_DATE="1700000000">Bookmark</A>
<DD>See also {httpserver.url_for("/note")}
</DL><p>
"""
    if machine_config:
        settings = [f"{key}={value}" for key, value in machine_config.items()]
        run_archivebox_cmd(["config", "--set", *settings], cwd=initialized_archive, env=cli_env(), check=True)
    if persona_config:
        with use_archivebox_db(initialized_archive):
            admin = user_manager().create_superuser(username="reader")
            client = Client()
            client.force_login(admin)
            response = client.post(
                reverse("admin:personas_persona_add"),
                {
                    "name": "Reading",
                    "created_by": str(admin.pk),
                    "permissions": "private",
                    "config": json.dumps(persona_config),
                    "import_mode": "none",
                    "_save": "Save",
                },
                HTTP_HOST=ADMIN_TEST_HOST,
            )
            assert response.status_code == 302, response.context["adminform"].form.errors
            saved_config = Persona.objects.get(name="Reading").config
            assert saved_config is not None
            assert persona_config.items() <= saved_config.items()
        args = [*args, "--persona=Reading"]

    result = run_archivebox_cmd(["add", "--depth=0", *args], cwd=initialized_archive, env=cli_env(env), stdin=bookmarks, timeout=150)

    assert result.returncode == 0, result.stderr or result.stdout
    with use_archivebox_db(initialized_archive):
        assert set(Snapshot.objects.values_list("url", flat=True)) == {httpserver.url_for(path) for path in imported}
        # Parsing the import must not add parsers to each page's capture.
        captured = set(ArchiveResult.objects.values_list("plugin", flat=True))
        expected = {"wget", "parse_netscape_urls"} if "--plugins=wget,parse_netscape_urls" in args else {"wget"}
        assert captured == (expected if imported else set())


@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    ("plugins", "imported"),
    [("wget", ["/custom", "/one"]), ("wget,parse_custom_urls", ["/custom"])],
    ids=["not-selected", "selected"],
)
def test_add_reads_import_with_custom_parser_that_has_no_enabled_setting(initialized_archive, httpserver, plugins, imported):
    """ENABLED is optional in a plugin manifest, so choosing parsers for an import must not require it."""
    for path in ("/custom", "/one"):
        httpserver.expect_request(path).respond_with_data("<title>Saved</title>", content_type="text/html")
    plugin_dir = initialized_archive / "custom_plugins" / "parse_custom_urls"
    plugin_dir.mkdir(parents=True)
    manifest = {"name": plugin_dir.name, "title": "Parse Custom URLs", "properties": {}, "x-accepts-internal-input": True}
    (plugin_dir / "config.json").write_text(json.dumps(manifest))
    hook = plugin_dir / "on_Snapshot__75_parse_custom_urls.sh"
    # It reads addresses without a scheme, which the built-in parsers skip.
    hook.write_text(r"""#!/bin/sh
for arg; do
    case $arg in
        --url=file://*) sed -n 's|^page: \(.*\)$|{"type": "Snapshot", "url": "http://\1", "depth": 1, "plugin": "parse_custom_urls"}|p' "${arg#--url=file://}" ;;
    esac
done
""")
    hook.chmod(0o755)

    result = run_archivebox_cmd(
        ["add", "--depth=0", f"--plugins={plugins}"],
        cwd=initialized_archive,
        env=cli_env(),
        stdin=f"Reading list\npage: {httpserver.url_for('/custom').removeprefix('http://')}\n{httpserver.url_for('/one')}\n",
        timeout=150,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    with use_archivebox_db(initialized_archive):
        assert set(Snapshot.objects.values_list("url", flat=True)) == {httpserver.url_for(path) for path in imported}


def test_add_bg_queues_direct_url_snapshot(initialized_archive):
    """Background add queues explicit URL arguments as real URL snapshots."""
    env = cli_env(disable_extractors=True)
    result = run_archivebox_cmd(
        ["add", "--bg", "--depth=0", "https://example.com"],
        cwd=initialized_archive,
        env=env,
    )

    assert result.returncode == 0

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.get()
        snapshots = list(Snapshot.objects.all())

    assert crawl.status == Crawl.StatusChoices.QUEUED
    assert crawl.retry_at is not None
    assert crawl.urls == "https://example.com"
    assert snapshots == []


@pytest.mark.timeout(180)
def test_add_title_hook_env_gets_canonical_runtime_config_without_archivebox_selectors_or_aliases(initialized_archive):
    env = os.environ.copy()
    env.update(
        {
            "USE_COLOR": "False",
            "SHOW_PROGRESS": "False",
            "PLUGINS": "title",
            "SAVE_TITLE": "True",
            "SECRET_KEY": "hook-env-secret-must-not-leak",
            "PUBLIC_ADD_VIEW": "True",
            "BIND_ADDR": "127.0.0.1:9292",
            "CSRF_TRUSTED_ORIGINS": "https://admin.archive.example",
            "SERVER_SECURITY_MODE": "safe-subdomains-fullreplay",
            "BASE_URL": "https://archive.example",
            "SONIC_DIR": str(initialized_archive / "sonic"),
            "OPENCODE_STATE_DIR": str(initialized_archive / "opencode"),
            "TWOCAPTCHA_API_KEY": "hook-env-plugin-secret-must-survive",
            "ADMIN_PASSWORD": "hook-env-admin-password-must-not-leak",
            "URL_BLACKLIST": "$^",
            "ARCHIVEBOX_TEST_ARBITRARY_ENV": "preserved-user-env",
            "LD_PRELOAD": "",
            "TIMEOUT": "60",
            "CRAWL_MAX_CONCURRENT_SNAPSHOTS": "1",
        },
    )
    result = run_archivebox_cmd(
        [
            "add",
            "--depth=0",
            "--plugins=title",
            "https://archivebox.io/tests/?archivebox-title-env=1",
        ],
        cwd=initialized_archive,
        env=env,
        timeout=180,
        wait=False,
    )
    live_hook_envs = {}
    try:
        parent = psutil.Process(result.pid)
        deadline = time.monotonic() + 170
        while result.poll() is None and time.monotonic() < deadline:
            for child in parent.children(recursive=True):
                try:
                    hook = next((arg for arg in child.cmdline() if Path(arg).name.startswith("on_Snapshot__")), None)
                    if hook is None:
                        continue
                    hook_env = child.environ()
                    # procfs can return a nonempty prefix of a multi-page
                    # environment if the hook exits during the read. Verify
                    # the same hook is still running even for nonempty reads.
                    if hook not in child.cmdline():
                        continue
                    live_hook_envs[(child, hook, tuple(hook_env.items()))] = hook_env
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            time.sleep(0.01)
        result.communicate(timeout=10)
    finally:
        if result.poll() is None:
            result.terminate()
            result.wait(timeout=10)
    assert result.returncode == 0, result.stderr or result.stdout
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
    assert "Crawl.save() outside runner process" not in result.stdout + result.stderr

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.get()
        snapshot = Snapshot.objects.get()
        title_result = ArchiveResult.objects.select_related("process").get(snapshot=snapshot, plugin="title")
        process_env = title_result.process.env

    assert crawl.config["PLUGINS"] == "title"
    assert snapshot.url == "https://archivebox.io/tests/?archivebox-title-env=1"
    assert snapshot.status == Snapshot.StatusChoices.SEALED
    assert snapshot.title == "ArchiveBox Test Page"
    assert title_result.status == ArchiveResult.StatusChoices.SUCCEEDED
    assert title_result.output_str == "ArchiveBox Test Page"
    assert title_result.process.exit_code == 0
    # Check the durable record as well as every live sample, even if the
    # title hook itself finishes between two polls.
    assert process_env["BASE_URL"] == env["BASE_URL"]
    assert process_env["TITLE_ENABLED"] == "True"
    assert process_env["CHROME_ENABLED"] == "True"
    assert process_env["WGET_ENABLED"] == "False"
    assert process_env["ARCHIVEBOX_TEST_ARBITRARY_ENV"] == "preserved-user-env"
    assert process_env["LD_PRELOAD"] == ""
    assert "PLUGINS" not in process_env
    assert "SAVE_TITLE" not in process_env
    assert "SEARCH_BACKEND_ENGINE" not in process_env
    assert "SECRET_KEY" not in process_env
    assert "ADMIN_PASSWORD" not in process_env
    assert "PUBLIC_ADD_VIEW" not in process_env
    assert "URL_BLACKLIST" not in process_env
    assert "hook-env-secret-must-not-leak" not in json.dumps(process_env)
    assert "hook-env-admin-password-must-not-leak" not in json.dumps(process_env)
    assert live_hook_envs, "No real hook subprocess environment was observed"
    for (_, hook, _), hook_env in live_hook_envs.items():
        for key in (
            "BIND_ADDR",
            "CSRF_TRUSTED_ORIGINS",
            "SERVER_SECURITY_MODE",
            "SECRET_KEY",
            "PUBLIC_ADD_VIEW",
            "PLUGINS",
            "SAVE_TITLE",
            "URL_BLACKLIST",
            "SEARCH_BACKEND_ENGINE",
        ):
            assert key not in hook_env, key
        for key in ("BASE_URL", "SONIC_DIR", "OPENCODE_STATE_DIR", "TWOCAPTCHA_API_KEY", "ARCHIVEBOX_TEST_ARBITRARY_ENV", "LD_PRELOAD"):
            assert key in hook_env, (Path(hook).name, key, len(hook_env))
            assert hook_env[key] == env[key], key
    assert env["BIND_ADDR"] == "127.0.0.1:9292"


def test_add_creates_crawl_record(initialized_archive):
    """Test that add command creates a Crawl record in the database."""
    env = cli_env(disable_extractors=True)
    run_archivebox_cmd(
        ["add", "--index-only", "--depth=0", "https://example.com"],
        cwd=initialized_archive,
        env=env,
    )

    with use_archivebox_db(initialized_archive):
        crawl_count = Crawl.objects.count()

    assert crawl_count == 1


def test_add_rejects_file_path_argument(initialized_archive):
    """Local files must be piped through stdin, not passed as archiveable path arguments."""
    env = cli_env(disable_extractors=True)
    urls_file = initialized_archive / "urls.txt"
    urls_file.write_text("https://example.com\nhttps://example.org\n")

    result = run_archivebox_cmd(
        ["add", "--index-only", "--depth=0", str(urls_file)],
        cwd=initialized_archive,
        env=env,
    )

    assert result.returncode != 0

    with use_archivebox_db(initialized_archive):
        assert Crawl.objects.count() == 0
        assert Snapshot.objects.count() == 0

    assert "No URLs provided" in (result.stderr or result.stdout)


def test_add_records_url_filter_overrides_on_crawl(initialized_archive):
    env = cli_env(disable_extractors=True)
    result = run_archivebox_cmd(
        [
            "add",
            "--index-only",
            "--depth=0",
            "--domain-allowlist=example.com,*.example.com",
            "--domain-denylist=static.example.com",
            "https://example.com",
        ],
        cwd=initialized_archive,
        env=env,
    )

    assert result.returncode == 0

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.get()

    assert crawl.config["URL_ALLOWLIST"] == "example.com,*.example.com"
    assert crawl.config["URL_DENYLIST"] == "static.example.com"
    assert not (initialized_archive / "personas" / "Default" / "chrome_extensions").exists()


def test_add_help_shows_depth_and_tag_options(initialized_archive):
    """Test that add --help documents the main filter and crawl options."""

    result = run_archivebox_cmd(
        ["add", "--help"],
    )

    assert result.returncode == 0
    assert "--depth" in result.stdout
    assert "--max-urls" in result.stdout
    assert "--crawl-max-size" in result.stdout
    assert "--crawl-timeout" in result.stdout
    assert "--snapshot-max-size" in result.stdout
    assert "--tag" in result.stdout


def test_add_index_only_creates_direct_url_snapshot(initialized_archive):
    """Index-only add seeds explicit URL args for the runner to snapshot."""
    env = cli_env(disable_extractors=True)
    run_archivebox_cmd(
        ["add", "--index-only", "--depth=0", "https://example.com"],
        cwd=initialized_archive,
        env=env,
    )
    run_queued_crawls(initialized_archive, env)

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.get()
        snapshot = Snapshot.objects.get()

    assert crawl.urls == "https://example.com"
    assert snapshot.url == "https://example.com"
    assert snapshot.depth == 0


def test_snapshot_create_sets_snapshot_timestamp(initialized_archive):
    """Test the user-facing snapshot creation path sets a timestamp."""
    env = cli_env(disable_extractors=True)
    run_archivebox_cmd(
        ["snapshot", "create", "https://example.com"],
        cwd=initialized_archive,
        env=env,
        check=True,
    )

    with use_archivebox_db(initialized_archive):
        timestamp = Snapshot.objects.values_list("timestamp", flat=True).get()

    assert timestamp is not None
    assert len(str(timestamp)) > 0


@pytest.mark.timeout(180)
def test_cli_recursive_crawl_processes_discovered_html_urls(initialized_archive, recursive_test_site):

    env = os.environ.copy()
    env.update(
        {
            "USE_COLOR": "false",
            "SHOW_PROGRESS": "false",
            "TIMEOUT": "60",
            "SAVE_WGET": "true",
            "SAVE_HEADERS": "false",
            "SAVE_TITLE": "false",
            "SAVE_READABILITY": "false",
            "SAVE_SINGLEFILE": "false",
            "SAVE_MERCURY": "false",
            "SAVE_SCREENSHOT": "false",
            "SAVE_PDF": "false",
            "SAVE_DOM": "false",
            "SAVE_ARCHIVEDOTORG": "false",
            "SAVE_GIT": "false",
            "SAVE_YTDLP": "false",
            "SAVE_FAVICON": "false",
            "PARSE_HTML_URLS_ENABLED": "true",
            "PARSE_DOM_OUTLINKS_ENABLED": "false",
            "URL_ALLOWLIST": r"127\.0\.0\.1[:/].*",
        },
    )
    root_url = recursive_test_site["root_url"]
    child_url = recursive_test_site["child_urls"][0]

    result = run_archivebox_cmd(
        [
            "add",
            "--depth=2",
            "--max-urls=2",
            "--crawl-max-size=50mb",
            "--tag=recursive-flow",
            "--parser=url_list",
            "--plugins=wget,parse_html_urls",
            root_url,
        ],
        cwd=initialized_archive,
        env=env,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr or result.stdout

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.order_by("-created_at").values_list("max_depth", "tags_str", "config").first()
        snapshots = list(Snapshot.objects.order_by("depth", "url").values_list("url", "depth", "status"))
        archive_results = list(
            ArchiveResult.objects.select_related("snapshot")
            .order_by("snapshot__depth", "snapshot__url", "plugin")
            .values_list("snapshot__url", "plugin", "status", "output_files"),
        )

    assert crawl is not None
    assert crawl[0] == 2
    assert crawl[1] == "recursive-flow"
    crawl_config = crawl[2] or {}
    assert crawl_config["CRAWL_MAX_URLS"] == 2
    assert crawl_config["CRAWL_MAX_SIZE"] == 50 * 1024 * 1024
    assert crawl_config["SNAPSHOT_MAX_SIZE"] == 786_432_000
    assert (root_url, 0, "sealed") in snapshots
    assert any(url == child_url and depth == 1 and status == "sealed" for url, depth, status in snapshots)

    by_url_plugin = {(url, plugin): status for url, plugin, status, _files in archive_results}
    assert by_url_plugin[(root_url, "wget")] == "succeeded"
    assert by_url_plugin[(root_url, "parse_html_urls")] == "succeeded"
    assert by_url_plugin[(child_url, "wget")] == "succeeded"

    urls_outputs = list((initialized_archive / "archive/users/system/snapshots").rglob("parse_html_urls/urls.jsonl"))
    assert urls_outputs
    assert any(child_url in path.read_text() for path in urls_outputs)


@pytest.mark.parametrize("source", ["crawl", "environment"])
def test_add_plugin_selection_precedence(initialized_archive, recursive_test_site, source):
    from archivebox.plugins.discovery import get_plugin_catalog
    from archivebox.tests.conftest import find_snapshot_dir

    plugin = next(p for p in get_plugin_catalog().values() if {"text/html", "application/warc"}.issubset(p.config.output_mimetypes))
    name, enabled_key = plugin.name, plugin.enabled_key
    env = cli_env()
    selection = name
    if source == "crawl":
        run_archivebox_cmd(["config", "--set", f"{enabled_key}=False"], cwd=initialized_archive, env=env, check=True)
    else:
        # The worker's selector controls execution. Keep the submitted selection
        # on the Crawl so a different worker can still use it.
        env["PLUGINS"] = name
        selection = IMPORT_FORMAT_ENV["PLUGINS"]

    queued = source == "environment"
    run_archivebox_cmd(
        ["add", *(["--bg"] if queued else []), f"--plugins={selection}", recursive_test_site["root_url"]],
        cwd=initialized_archive,
        check=True,
    )
    if queued:
        with use_archivebox_db(initialized_archive):
            crawl_id = str(Crawl.objects.get().pk)
        run_archivebox_cmd(["run", f"--crawl-id={crawl_id}"], cwd=initialized_archive, env=env, check=True)
    with use_archivebox_db(initialized_archive):
        snapshot = Snapshot.objects.select_related("crawl").get()
        assert snapshot.crawl.config["PLUGINS"] == selection
        assert snapshot.status == Snapshot.StatusChoices.SEALED
        result = ArchiveResult.objects.get(snapshot=snapshot, plugin=name)
        assert result.status == ArchiveResult.StatusChoices.SUCCEEDED
        assert result.process.exit_code == 0
        output_dir = find_snapshot_dir(initialized_archive, str(snapshot.pk))
        assert output_dir is not None and (output_dir / result.output_str).is_file()
        assert not ArchiveResult.objects.filter(plugin__in=IMPORT_FORMAT_ENV["PLUGINS"].split(",")).exists()
