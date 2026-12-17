# ci-runner: hosted
# ci-workers: 1
# With the shared host at its memory reserve, the OpenCode event stream
# occupies the only ordinary HTTP slot and PTY creation gets a 429.
# Two concurrent Chrome and OpenCode stacks also stall readiness on a hosted VM.

"""Run plugin-owned host integration cases in the ArchiveBox CI matrix."""

from abx_plugins.plugins.opencode.archivebox.browser_1_cases import (
    pytestmark as pytestmark,
    test_agent_navigation_stays_inside_mount as test_agent_navigation_stays_inside_mount,
)
