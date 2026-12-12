from archivebox.tests.conftest import cli_env, run_archivebox_cmd, run_queued_crawls

import pytest

from archivebox.core.models import Snapshot
from archivebox.tests.test_orm_helpers import use_archivebox_db
from .conftest import resolve_abxpkg_chrome_env

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def title_capture_env(cached_abxpkg_lib_dir):
    # These tests cover title capture, not dependency installation into a new library.
    env = cli_env(
        disable_extractors=True,
        ABXPKG_LIB_DIR=str(cached_abxpkg_lib_dir),
        CHROME_ISOLATION="snapshot",
        SAVE_TITLE="true",
    )
    env.update(resolve_abxpkg_chrome_env(cached_abxpkg_lib_dir, env))
    return env


def test_title_is_extracted(tmp_path, initialized_archive, recursive_test_site, title_capture_env):
    """Test that title is extracted from the page."""
    env = title_capture_env
    add_process = run_archivebox_cmd(
        ["add", "--plugins=chrome,wget,title", recursive_test_site["root_url"]],
        cwd=tmp_path,
        env=env,
    )
    assert add_process.returncode == 0, add_process.stderr or add_process.stdout
    run_queued_crawls(tmp_path, env=env)

    with use_archivebox_db(tmp_path):
        title = Snapshot.objects.get().resolved_title
    assert title is not None
    assert "Root" in title


def test_title_is_listed_by_search_alias(tmp_path, initialized_archive, recursive_test_site, title_capture_env):
    """
    https://github.com/ArchiveBox/ArchiveBox/issues/330
    Unencoded content should not be rendered as it facilitates xss injections
    and breaks the layout.
    """
    env = title_capture_env
    add_process = run_archivebox_cmd(
        ["add", "--plugins=chrome,wget,title", recursive_test_site["root_url"]],
        cwd=tmp_path,
        env=env,
    )
    assert add_process.returncode == 0, add_process.stderr or add_process.stdout
    list_process = run_archivebox_cmd(
        ["search"],
        cwd=tmp_path,
        env=env,
    )
    assert list_process.returncode == 0, list_process.stderr or list_process.stdout

    output = list_process.stdout
    assert recursive_test_site["root_url"] in output
