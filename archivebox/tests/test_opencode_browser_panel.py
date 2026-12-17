# ci-runner: hosted
# ci-workers: 1
# The panel already starts two browser owners concurrently. Additional
# Django test workers consume resources during the same startup measurement.
# The panel measures subsecond latency, including startup. Use its own runner
# and dependency cache so an interrupted browser-harness install in another
# job cannot leave the panel with a partial Python environment.
"""Run plugin-owned preview integration and cost checks in the host suite."""

from abx_plugins.plugins.opencode.archivebox.browser_panel_cases import (
    pytestmark as pytestmark,
    test_agent_browser_panel_cost_and_isolation as test_agent_browser_panel_cost_and_isolation,
    test_agent_context_uses_real_queue_paths_and_shared_metrics as test_agent_context_uses_real_queue_paths_and_shared_metrics,
)
