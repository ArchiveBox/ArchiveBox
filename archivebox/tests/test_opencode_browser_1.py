# ci-workers: 1
# Each case starts ArchiveBox, OpenCode and Chrome. Concurrent cold starts
# can stall both browsers during navigation on the same runner.

"""Run plugin-owned host integration cases in the ArchiveBox CI matrix."""

import pytest

from abx_plugins.plugins.opencode.archivebox.browser_1_cases import (
    pytestmark as pytestmark,
    test_agent_navigation_stays_inside_mount as test_agent_navigation_stays_inside_mount,
)


@pytest.fixture(autouse=True)
def opencode_server_environment(opencode_archive_config):
    # Keep a second worker for navigation while streams are open, without
    # four workers probing the same OpenCode server during startup.
    opencode_archive_config.env["WEB_CONCURRENCY"] = "2"
    # Use the installed OpenCode release and its bundled provider catalog.
    # Each navigation case has a fresh home and would refresh both on startup.
    opencode_archive_config.env["OPENCODE_DISABLE_AUTOUPDATE"] = "true"
    opencode_archive_config.env["OPENCODE_DISABLE_MODELS_FETCH"] = "true"
