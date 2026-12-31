"""Exercise the browser target lifecycle through a real multi-page CLI crawl."""

import hashlib
import json
import os
import sqlite3
import subprocess
from itertools import pairwise

import pytest

from archivebox.tests.conftest import resolve_abxpkg_chrome_env


# Provision the real browser before measuring the multi-page capture lifecycle.
@pytest.mark.timeout(180, func_only=True)
def test_cli_crawl_captures_background_screenshots(tmp_path, browser_runtime):
    env = {**os.environ, "ABXPKG_LIB_DIR": str(browser_runtime["lib_dir"]), "SCREENSHOT_TIMEOUT": "5"}
    env.update(resolve_abxpkg_chrome_env(browser_runtime["lib_dir"], env))
    initialized = subprocess.run(
        ["archivebox", "init", "--quick"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert initialized.returncode == 0, initialized.stderr
    captured = subprocess.run(
        ["archivebox", "add", "--plugins=title,wget,screenshot", "https://example.com", "https://example.org"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert captured.returncode == 0, captured.stderr
    with sqlite3.connect(tmp_path / "index.sqlite3") as db:
        results = db.execute("SELECT status, output_str FROM core_archiveresult WHERE plugin='screenshot'").fetchall()
    assert len(results) == 2, captured.stdout
    if any(status != "succeeded" for status, _ in results):
        print(captured.stdout, captured.stderr)
    assert all(status == "succeeded" for status, _ in results), (results, captured.stdout, captured.stderr)
    images = list((tmp_path / "archive" / "users").glob("*/snapshots/**/screenshot/screenshot.png"))
    assert len(images) == 2
    assert all(image.read_bytes().startswith(b"\x89PNG\r\n\x1a\n") and image.stat().st_size > 1000 for image in images)


@pytest.mark.timeout(180, func_only=True)
@pytest.mark.parametrize("algorithm", ["urls-one-by-one", "urls-all-at-once"])
def test_downloads_are_hashed_after_cleanup(initialized_archive, recursive_test_site, browser_runtime, algorithm):
    from archivebox.tests.conftest import run_archivebox_cmd, run_queued_crawls

    env = {**os.environ, "ABXPKG_LIB_DIR": str(browser_runtime["lib_dir"])}
    env.update(resolve_abxpkg_chrome_env(browser_runtime["lib_dir"], env))
    urls = [recursive_test_site["root_url"], *recursive_test_site["child_urls"][:2]]
    plugins = "--plugins=title,wget,git,headers,staticfile,hashes"
    captured = run_archivebox_cmd(
        ["add", "--bg", plugins, "--crawl-max-concurrent-snapshots=2", f"--crawl-algorithm={algorithm}", *urls],
        cwd=initialized_archive,
        env=env,
    )
    assert captured.returncode == 0, captured.stderr
    run_queued_crawls(initialized_archive, env=env)
    with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
        snapshots = db.execute("SELECT id, status FROM core_snapshot").fetchall()
        assert len(snapshots) == len(urls)
        intervals = []
        for snapshot_id, status in snapshots:
            assert status == "sealed"
            rows = db.execute(
                "SELECT plugin, status, start_ts, end_ts FROM core_archiveresult "
                "WHERE snapshot_id=? AND (plugin IN ('wget','git','headers','staticfile','hashes') OR hook_name LIKE '%chrome_navigate')",
                (snapshot_id,),
            ).fetchall()
            assert len(rows) == 6
            results = {plugin: (status, start, end) for plugin, status, start, end in rows}
            assert results["wget"][0] == results["chrome"][0] == results["hashes"][0] == "succeeded"
            assert results["headers"][0] == "succeeded"
            assert results["git"][0] == results["staticfile"][0] == "noresults"
            intervals.append((min(start for _, _, start, _ in rows), results["hashes"][2]))
            for plugin in ("wget", "git"):
                if algorithm == "urls-all-at-once":
                    assert results[plugin][1] < results["chrome"][1]
                assert results[plugin][2] <= results["hashes"][1]
        # Setup installs dependencies before either algorithm starts capturing.
        # Cache entries projected after cleanup record 'abxpkg run' instead.
        installs = db.execute(
            "SELECT pwd, ended_at, exit_code FROM machine_process WHERE process_type='binary' AND json_extract(cmd, '$[1]')='install'",
        ).fetchall()
        assert any(pwd.endswith("/chrome") for pwd, _, _ in installs)
        first_capture = min(start for start, _ in intervals)
        assert all(code == 0 and end and end <= first_capture for _, end, code in installs), installs
    if algorithm == "urls-all-at-once":
        for earlier, later in pairwise(sorted(intervals)):
            assert earlier[1] <= later[0]
        # A cold browser must not hold up the first independent download.
        with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
            assert db.execute(
                "SELECT (SELECT min(start_ts) FROM core_archiveresult WHERE plugin='wget') < "
                "(SELECT min(ended_at) FROM machine_process WHERE cmd LIKE '%on_CrawlSetup__91_chrome_wait%')",
            ).fetchone() == (1,)
    manifests = list((initialized_archive / "archive" / "users").glob("*/snapshots/**/hashes/hashes.json"))
    assert len(manifests) == len(urls)
    for manifest in manifests:
        assert any(entry["path"].startswith("wget/") for entry in json.loads(manifest.read_text())["files"])


@pytest.mark.timeout(180, func_only=True)
@pytest.mark.parametrize("isolation", ["crawl", "snapshot"])
def test_next_tab_opens_while_previous_snapshot_is_indexed(initialized_archive, recursive_test_site, browser_runtime, isolation):
    from archivebox.tests.conftest import run_archivebox_cmd, run_queued_crawls

    env = {
        **os.environ,
        "ABXPKG_LIB_DIR": str(browser_runtime["lib_dir"]),
        "SEARCH_BACKEND_SQLITE_ENABLED": "true",
        "CHROME_ISOLATION": isolation,
    }
    env.update(resolve_abxpkg_chrome_env(browser_runtime["lib_dir"], env))
    first, second = recursive_test_site["child_urls"][:2]
    # Use two hosts so the per-host queue doesn't serialize these captures.
    # These articles are tiny. Run the article extractors on the saved DOM
    # so the next browser hook can overlap real work even on a busy runner.
    result = run_archivebox_cmd(
        [
            "add",
            "--bg",
            "--crawl-algorithm=urls-all-at-once",
            "--crawl-max-concurrent-snapshots=1",
            "--plugins=wget,title,dom,defuddle,readability,htmltotext,trafilatura,hashes,search_backend_sqlite",
            first,
            second.replace("127.0.0.1", "localhost"),
        ],
        cwd=initialized_archive,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    run_queued_crawls(initialized_archive, env=env)
    browsers = None
    with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
        rows = db.execute(
            "SELECT s.status, tab.started_at, tab.ended_at, hashes.end_ts, idx.start_ts "
            "FROM core_snapshot s JOIN core_archiveresult r ON r.snapshot_id=s.id "
            "JOIN machine_process tab ON r.process_id=tab.id "
            "JOIN core_archiveresult article ON article.snapshot_id=s.id AND article.plugin='defuddle' "
            "JOIN core_archiveresult hashes ON hashes.snapshot_id=s.id AND hashes.plugin='hashes' "
            "JOIN core_archiveresult idx ON idx.snapshot_id=s.id AND idx.plugin='search_backend_sqlite' "
            "WHERE r.hook_name LIKE '%chrome_tab.daemon.bg' AND r.status='succeeded' "
            "AND article.status='succeeded' AND article.end_ts <= hashes.start_ts "
            "AND hashes.status='succeeded' AND idx.status='succeeded' ORDER BY tab.started_at",
        ).fetchall()
        if isolation == "snapshot":
            browsers = db.execute(
                "SELECT p.started_at, p.ended_at FROM core_archiveresult r JOIN machine_process p ON p.id=r.process_id "
                "WHERE r.hook_name LIKE '%chrome_launch.daemon.bg' AND r.status='succeeded' ORDER BY p.started_at",
            ).fetchall()
    assert len(rows) == 2
    for status, opened, closed, hashed, indexed in rows:
        assert status == "sealed"
        assert opened < closed <= hashed <= indexed
    assert rows[0][2] <= rows[1][1]
    # A dedicated browser takes the slot at launch. Its tab can take
    # seconds to open, by which time hashing may have already finished.
    if isolation == "snapshot":
        assert browsers is not None
        assert len(browsers) == 2
        for (start, end), (_, opened, closed, hashed, _) in zip(browsers, rows, strict=True):
            assert start <= opened < closed <= end <= hashed
        assert browsers[0][1] <= browsers[1][0] < rows[0][3]
    else:
        assert rows[1][1] < rows[0][3]


@pytest.mark.timeout(180, func_only=True)
def test_recursive_crawl_hashes_complete_parser_outputs_at_url_limit(initialized_archive, recursive_test_site, browser_runtime):
    from archivebox.tests.conftest import run_archivebox_cmd, run_queued_crawls

    env = {**os.environ, "ABXPKG_LIB_DIR": str(browser_runtime["lib_dir"]), "CRAWL_MAX_CONCURRENT_SNAPSHOTS": "5"}
    env.update(resolve_abxpkg_chrome_env(browser_runtime["lib_dir"], env))
    result = run_archivebox_cmd(
        ["add", "--bg", "--depth=2", "--max-urls=5", "--plugins=title,wget,dom,parse_html_urls,hashes", recursive_test_site["root_url"]],
        cwd=initialized_archive,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    run_queued_crawls(initialized_archive, env=env)
    with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
        depths = db.execute("SELECT depth, count(*) FROM core_snapshot WHERE status='sealed' GROUP BY depth").fetchall()
        assert depths == [(0, 1), (1, 3), (2, 1)]
        assert db.execute("SELECT count(*) FROM core_snapshot WHERE url LIKE '%/favicon.ico'").fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM core_snapshot s JOIN core_archiveresult r ON r.snapshot_id=s.parent_snapshot_id "
            "WHERE r.plugin='parse_html_urls' AND s.created_at < r.start_ts",
        ).fetchone() == (4,)
        # The crawl limit applies to new snapshots, not parser outputs. Its
        # on-disk output must still include even the two unvisited deep URLs.
        assert db.execute(
            "SELECT count(*) FROM core_archiveresult d JOIN core_archiveresult p USING(snapshot_id) "
            "WHERE d.plugin='dom' AND d.status='succeeded' AND p.plugin='parse_html_urls' AND d.end_ts <= p.start_ts",
        ).fetchone() == (5,)
    links = set()
    for path in (initialized_archive / "archive" / "users").glob("*/snapshots/**/parse_html_urls/urls.jsonl"):
        manifest = json.loads((path.parents[1] / "hashes/hashes.json").read_text())
        data = path.read_bytes()
        assert {"path": "parse_html_urls/urls.jsonl", "hash": hashlib.sha256(data).hexdigest(), "size": len(data)} in manifest["files"]
        links.update(json.loads(line)["url"] for line in data.splitlines())
    # The parser records assets too, but they never consume a crawl slot.
    assert links == set(recursive_test_site["child_urls"] + recursive_test_site["deep_urls"]) | {
        recursive_test_site["root_url"] + "favicon.ico",
    }
