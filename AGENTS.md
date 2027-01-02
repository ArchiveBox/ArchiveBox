<!-- This guide includes verbatim copies of shared rules from https://github.com/ArchiveBox/monorepo/blob/main/AGENTS.md -->
# ArchiveBox Agent Guide

ArchiveBox is the full self-hosted web archiving app. Keep this repo on the `dev` branch.

See the [ArchiveBox skill](https://github.com/ArchiveBox/ArchiveBox/blob/dev/skills/archivebox/SKILL.md), [MCP setup and tools](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/mcp/README.md#usage) and [ArchiveBox Agent](https://archivebox.io/agent/#tools). For standalone captures, see the [abx-dl skill](https://github.com/ArchiveBox/abx-dl/blob/main/skills/abx-dl/SKILL.md).

## Shared Standards

- **Code Review Rules** — Apply the [monorepo Shared Standards](https://github.com/ArchiveBox/monorepo/blob/main/AGENTS.md#shared-standards), all applicable `AGENTS.md` files and the [ArchiveBox Plugin Specification](https://github.com/ArchiveBox/ArchiveBox/blob/dev/docs/ArchiveBox-Plugin-Specification.md). **Every violation is P0 and must be fixed before merge.** Cite the changed line or PR description, explain WHY it matters and specify the required correction.
- Use the single canonical checkout. Never create extra worktrees or duplicate clones. Before editing, read this guide and any local workspace guide, check the branch and inspect local changes.
- Read `README.md` for setup instructions, CLI commands, Docker configuration and API documentation.
- Use `uv` and `uv run` for Python commands. Do not use system `python`, direct `.venv/bin/python`, or `pip` commands.
- **Never invent new terminology, names or high-level labels.** Preserve established spelling and capitalization across code, UI, config, filenames, test filenames and test names. Reuse or extend existing schemas and follow the repo’s implementation patterns. Use existing helper APIs, fixtures, scripts and CLI commands.
- Keep edits focused and minimal. Never introduce redundant aliases or unnecessary wrappers, shims or abstraction layers.
- **Always write WHY comments around complex code.** Explain the constraint or tradeoff and why you ruled out alternatives. Exclude comments and docstrings from line counts and diff size limits.

- Start behavior fixes with a failing test when a test is requested or practical. Do not weaken tests or assertions, skip tests, xfail tests, or accept flaky behavior.
- For tests and verification, use real CLI commands, REST/API calls, browser UI flows, hooks, installs, subprocesses, data directories, DB rows, files, and existing fixtures. Use existing ArchiveBox CLI, API, UI and runner paths for setup and side effects. Never bypass user-facing flows. Never use mocks, monkeypatches, fakes or simulations, including for handlers, binaries, hooks or buses.
- Assert the actual exit codes, returned values, DB state, filesystem contents, field values, rendered output, and side effects.
- Verify the full workflow through the same UI or CLI a user would use, with live sites and real data. Never use placeholder URLs, invented people or contrived examples. Never piece together a substitute from separate commands, browser sessions, hooks or saved outputs. Diagnose failures and rerun the workflow. Report blocked workflows as unverified.
- **Run all snapshot plugins for every archiving demo, capture verification and plugin change.** Archive multiple randomly chosen live URLs from Hacker News, even for changes to one plugin or none. Wait for completion, inspect saved outputs, report failures and skips, and use that run for all results, screenshots and demos.
- **Screenshots are mandatory for every change without exception**, including backend, CLI, tests, configuration, documentation and rules. Before pushing any batch, opening a PR or reporting completion, show the user inspected screenshots of the change working. If taking a screenshot fails, troubleshoot and retry until you get it. Switch tools if needed. Never substitute other evidence.
- **Capture the running app, browser, device or terminal directly.** Show the actual UI for UI changes. Never fabricate or reconstruct screenshots, even from real output. No `termshot`, generated images, mockups, composites or scripts that recreate a display.
- **For logs, take a screenshot of the real terminal window showing verbatim application output.** Trigger the changed application through its normal UI, CLI or public API with real data. Show only logs it naturally emits while receiving and handling the action. Never retype, reformat, splice, simulate or add output.
- Open and visually inspect every screenshot at its captured size before showing it. Check correctness, alignment of text and icons, spacing, contrast, readability, clipping, overlap, missing assets, loading states and rendering glitches. Fix problems, recapture and inspect again.

- Never open a PR, including a draft, without an explicit user request.
- Never push a database migration, schema change or persistent index directly to `dev`. Include these changes in a PR and explain their benefit. The same PR can include the related feature or fix. Wait for the user’s review and explicit approval before merging or publishing. General feature or performance requests do not authorize these changes.
- **Every PR description must start with WHY the change is needed.** Explain the alternatives actually considered and why you chose this approach. Include relevant reasoning from WHY comments and links to related issues, code or references. Embed inspected workflow screenshots directly beside the behavior they demonstrate and verify they render. Never add “Validation” or “Evidence” sections.

- Each plugin owns its dependencies, SDK imports, requests, decisions, rules, output parsing and presentation. Hooks must run independently of ArchiveBox and `abx-dl`. Never special-case individual plugins in ArchiveBox, `abx-dl`, `abxpkg` or `base`. Never import a plugin or its SDK there, even lazily, or branch on its name, settings, service, filenames or output paths. Use existing discovery, hook and presentation contracts.
- Never mention a specific plugin by name in `base`. The same rule applies to ArchiveBox, `abx-dl` and `abxpkg`. Document optional use of another plugin’s saved output. Validate it locally and handle missing or malformed data without running that plugin. Disabled plugins must make no external requests.
- Every plugin must have `config.json`, `conftest.py`-based pytest tests under `tests/test_*.py` and a `screenshot.json` gallery scenario.
- For every plugin change, inspect ArchiveBox, `abx-dl`, `abxpkg` and `base` for violations. Verify independent and disabled operation. Update the gallery scenario and inspect desktop, tablet and mobile screenshots of the saved result in action. Never substitute settings screens or failed captures.
- Follow the plugin specification for `required_plugins`, hook ordering, readiness, stdout JSONL and stderr diagnostics.
- Plugins using Chrome must use `chrome_utils.js`. Never open independent browser connections.
- Chrome snapshot hooks must select the page from the persisted `target_id.txt`. Never infer it from the active tab, last tab or URL. Hooks that read the settled page must also require the completed `navigation.json` marker.

- Reserve `archivebox/services/` for `BaseService` implementations. Keep helpers with the model or subsystem that owns them.
- Enforce permissions at the lowest shared layer possible. Check ordinary users and administrators across every affected surface, including views, APIs, previews and exports. Verify public records, owned and shared private records, and unlisted access by link.
- List views must never read the archive filesystem. Preserve output icons, links, ordering, sizes and tooltips. Verify query and list changes on both SQLite and PostgreSQL.
- Streamed search must preserve sorting across all matching Snapshots, live counts and selection across pages.
- Support 1M+ domains, 100k+ tags and 10k+ folders with bounded lazy loading. Load parents first and preserve hierarchy. Measure sidebar loading and live filtering. Aim for under 150 ms.

## Concurrency Contract

- Multiple machines can run crawls concurrently in one collection. Give each node a distinct, stable `ARCHIVEBOX_MACHINE_ID`. Enforce one active runner per (`Machine`, `DATA_DIR`) locally. PID checks only apply within the local PID namespace.
- Coordinate runners through database-backed `Process` claims. One runner owns a whole crawl and its snapshots at a time. A runner can hold separate claims for several crawls. Never use file leases or timer-based orchestrator election to coordinate machines.
- SQLite remains supported with concurrent short writes from CLI and server processes. Keep the SQLite database on a local filesystem, never NFS/SMB, and use short autocommit/CAS updates instead of long transactions or database locks.
- Network calls, hook execution, filesystem migrations, and other long work belong in the orchestrator. Never hold a database transaction or lock across that work.

## Development Setup

```bash
uv sync --dev --all-extras
mkdir -p data
cd data
uv run --project .. archivebox init --install
```

Run collection commands from inside an initialized data directory:

```bash
cd data
uv run --project .. archivebox status
uv run --project .. archivebox add --help
uv run --project .. archivebox run
```

## User-Facing Setup

Recommended CLI install:

```bash
uv tool install --python 3.13 --prerelease explicit --upgrade 'git+https://github.com/ArchiveBox/ArchiveBox.git@dev'
mkdir -p ~/archivebox/data
cd ~/archivebox/data
archivebox init --install
archivebox add --help
```

Alternative install methods:

- Docker Compose / Docker
- Homebrew
- Debian package
- pip

## Basic Usage

Choose two current links at random from [Hacker News](https://news.ycombinator.com/) for each run. Replace both URLs below. Run the deletion command only for a capture you intend to delete.

```bash
cd ~/archivebox/data
archivebox version
archivebox help
archivebox status
archivebox install
url='https://hforsten.com/simulating-audio-effects-with-spice.html'
archivebox add "$url" 'https://alexandershov.github.io/playing-chess-with-astra-and-fable/'
archivebox list --json --with-headers
archivebox search "$url"
archivebox update --filter-type=exact "$url"
archivebox remove --yes --delete --filter-type=exact "$url"
archivebox run
```

## Verification

Run the test suite with `uv run pytest archivebox/tests -x` and repository checks
with `uv run prek run --all-files`. For focused work, select the relevant tests.

`.github/workflows/prepare-release.yml` prepares stable patches on `main` only for package or image changes. On `dev` it prepares release candidates unless synchronizing with the stable release. `.github/workflows/release.yml` publishes after complete CI passes for the exact commit. Version selection and dependency repinning are owned by CI and the monorepo coordinator. Local development and deployment commands must not publish packages, images, tags, or GitHub releases.
