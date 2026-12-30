# ci-runner: hosted
# ci-workers: 1
"""Public provider captures sharing the CLI and UI replay assertions."""

import pytest

from .test_provider_plugin_replay import capture_and_replay


@pytest.mark.parametrize("plugin", ["drawio", "tldraw", "excalidraw", "wetransfer"])
def test_public_provider_capture_and_replay(plugin, initialized_archive, browser_runtime):
    capture_and_replay(plugin, initialized_archive, browser_runtime)
