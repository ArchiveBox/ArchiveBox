# ⚡ Rules Engine

Saved a paper and got “Just a moment…” instead of the article? Even a page that returned `200 OK` can be a CAPTCHA. Use **Rules** to tag block pages automatically, find older copies with the same problem, and [retry failed captures](#what-can-i-automate).

A `Crawl` collects URLs. Each saved page is a `Snapshot`. Each [plugin](https://github.com/ArchiveBox/abx-plugins) reports its work on that page as an `ArchiveResult`.

Open [the Web UI](Usage#ui-usage) → **Admin → Rules** (`/admin/rules/`). Pick an existing rule to edit, or click **New rule**.

![Tag-blocked-snapshots in the Rules editor](screenshots/rules/blocked.png)

## What can I automate?

- 🏷️ **Find block pages** — `Tag-blocked-snapshots` adds `blocked` when a capture ends on an HTTP error, a login redirect, or a recognizable challenge page. A solved CAPTCHA followed by the article is a successful capture.
- ↻ **Retry failed captures** — `Auto-retry-failed-snapshots` checks for failures periodically and starts a new crawl after a delay. Each attempt gets its own snapshot.
- 🚫 **Skip unwanted links** — `Exclude-Amazon-ads` and `Exclude-GitHub-Actions-job-logs` append URL patterns to [`DISCOVERED_URL_DENYLIST`](Configuration) before a crawl starts. Follow links to products and source code while skipping ad clicks and build logs.
- 🔗 **Save the links on a page** — Tag a conference program `depth=1`. `Set-depth-via-tags` starts a new crawl that follows links one level deep, e.g. from the program to each paper. [`ONLY_NEW`](Configuration#only_new) skips links you've already saved.

## How a rule works

    Object type    Event                 Snapshot search      Actions
    Snapshot ----> Capture completed --> Block page? -- yes -> Add tags
                                             |                 blocked
                                             no
                                             |
                                            Stop

**🏷️ Find pages that returned HTTP 429 (Too Many Requests)**

Open `Tag-blocked-snapshots` and check **Preview**. The rule checks the final HTTP status from the [`headers` plugin](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/headers). A `429` gets the same `blocked` tag as a `403`, a `503` or a CAPTCHA that never cleared.

- Search for `tags:blocked` to see all the pages the rule tagged.
- Use [`Snapshot search`](Setting-up-Search) to narrow the results to `tags:blocked headers__status:429`.

**🔗 Follow links only on GitHub issue lists**

1. Choose `Snapshot` → `Capture completed`.
2. Search for `domain:github.com url__iendswith:/issues crawl__max_depth__exact:0`.
3. Choose `Start a new crawl` → `Depth 1` → `Only new URLs`.

ArchiveBox follows links from [the issue list](https://github.com/ArchiveBox/ArchiveBox/issues) to individual issues. Checking `max_depth` keeps the new copy of the list from starting another crawl.

## When do rules run?

    Event ------------+
                      +--> Match --> Event input --> Actions in order
    Existing records -+      |           |
                             +-----------+--> Preview

**Preview** updates as you edit. It shows up to five matches with their `Event input` and `Planned actions`. A count like `1,024+` means at least 1,024 matches.

| Choose under `Save rule` | What happens |
| --- | --- |
| `Match new records going forward` | Apply the rule as events happen, e.g. when you add a tag. |
| `Also apply to all existing records` | Also run the actions on every current match in batches. |

- **Tag older captures** — Open `Tag-blocked-snapshots` → **Save rule** → **Also apply to all existing records**. Follow progress in **Activity** to pause, resume or cancel.
- **Run once** — Switch `Enabled` off and choose `Apply to existing records only`.
- **Recheck a search** — Choose `Snapshot` → `Periodic` to run a search on a schedule. For example, `Stalled-snapshot-cleanup` looks for captures with no activity for two days.

![Preview of matching pages and actions in the Rules editor](screenshots/rules/preview.png)

## Which records match?

| Object type | Event | As it happens | Existing records |
| --- | --- | --- | --- |
| `Snapshot` | `Capture completed` | A page finishes capturing | Finished snapshots with no pending retry |
| `Snapshot` | `Periodic` | ArchiveBox rechecks the search in batches | Snapshots matching the search now |
| `Snapshot` | `Tagged` | You add a tag | Each matching tag on each snapshot |
| `Snapshot` | `Added to folder` | A page enters a folder | Current members, including Smart Folders |
| `Snapshot` | `Before capture` | Just before plugins run | Pages still waiting for capture |
| `Crawl` | `Before queuing` | Before links are queued | Queued crawls |
| `Crawl` | `Completed` | The crawl finishes | Finished crawls, including [scheduled crawls](Scheduled-Archiving) |
| `ArchiveResult` | `Capture completed` | One plugin finishes | Finished plugin results, including failures |
| `Process` | `Exited` | A command exits | Commands that have exited |
| `ImporterRun` | `Completed` | An import ends | Finished imports, including failures |
| `User` | `Relationship added` | You add a user to a group | Users who belong to a group when you choose `Groups` |
| Any object | `Created`, `Updated` | A record is saved | Existing records with their current fields |

Open **Events** for the full list. Plugins can supply matches for custom events. `Deleted`, `Untagged` and `Removed from folder` need the original change and run when it happens.

## What does each action receive?

New events and existing records pass the same fields to the same actions. Expand `Event input` in **Preview** to see the JSON for a match. For example, `Any tag` on a paper tagged `research` and `physics` gives two matches, each with its own `tag_name`.

- **Add tags**, **Move to folder** and **Set visibility** act on the matching snapshot.
- **Send HTTP request** fills in fields like `{{url}}`, `{{tag_name}}` and `{{event}}` in the URL, headers and JSON body. Send `{"paper": "{{url}}", "topic": "{{tag_name}}"}` to your reading list.
- **Run a Python snippet** and **Run a shell command** receive the full JSON on stdin. The first three arguments are `id`, `object_type` and `event`. Folder events add `folder_id` as the fourth.

If an action fails or times out, two settings control what happens next.

- **Stop the actions in this rule if any step fails** skips the remaining actions for that match.
- **Stop processing other rules if this one fails** skips later rules for that event.

The next match still runs.
