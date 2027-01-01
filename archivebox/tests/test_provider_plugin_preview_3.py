# ci-runner: hosted
# ci-workers: 1
"""Public provider captures sharing the CLI and UI snapshot assertions."""

import pytest

from .test_provider_plugin_preview import capture_and_preview


@pytest.mark.parametrize("plugin", ["drawio", "tldraw", "excalidraw", "wetransfer"])
def test_public_provider_capture_and_preview(plugin, initialized_archive, browser_runtime):
    capture_and_preview(plugin, initialized_archive, browser_runtime)
