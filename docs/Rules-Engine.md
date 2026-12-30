# ⚡ Rules Engine

Use **Rules** to skip a download you already have, save a repository when you archive one of its issues, or tag a page that shows a CAPTCHA instead of the article.

A `Crawl` collects URLs. Each saved page is a `Snapshot`. Each [plugin](https://github.com/ArchiveBox/abx-plugins) reports its work on that page as an `ArchiveResult`.

As a superuser, open [the Web UI](Usage#ui-usage) → **Admin → Rules** (`/admin/rules/`). Search by rule or plugin name, then click a row to edit it. Use the switch to enable or disable a rule, or click **New rule** to create your own.

Click **Plugin** to sort by the plugin that supplies each rule. Click a plugin name to open its documentation. ArchiveBox's own rules show **Defaults**. Rules you create have a blank Plugin column.

[![Skip-recent-gallerydl checks for a successful gallerydl result in the past 90 days before disabling the plugin for this snapshot](screenshots/rules/gallery-rule.jpg)](screenshots/rules/gallery-rule.jpg)

## What can I automate?

- **Skip repeat downloads** — `gallerydl`, `ytdlp`, `papersdl` and `citationgraph` each skip URLs they successfully captured in the past 90 days. If `ytdlp` succeeded yesterday and `gallerydl` failed, the next capture can skip `ytdlp` and try `gallerydl` again. The files stay with the original snapshot.
- **Save a repository** — `Capture-repository-homepage` follows the repository URL that `git` reports when you save a subpage, such as a GitHub issue list.
- 🏷️ **Find block pages** — `Tag-blocked-snapshots` adds `blocked` when a capture ends on an HTTP error, a login redirect, or a recognizable challenge page. A challenge can return `200 OK`.
- **Track CAPTCHAs** — The `twocaptcha` rules add `captcha`, `captcha-solved` and `captcha-failed` independently. A page with several challenges can have both outcome tags. A solved CAPTCHA followed by the article can have `captcha-solved` without `blocked`.
- ↻ **Retry failed captures** — `Auto-retry-failed-snapshots` checks for failures periodically and starts a new crawl after a delay. Each attempt gets its own snapshot and keeps explicit crawl tags. Rerunning a single plugin clears only that plugin’s outcome tags.
- 🚫 **Skip unwanted links** — `Exclude-Amazon-ads` and `Exclude-GitHub-Actions-job-logs` append URL patterns to [`DISCOVERED_URL_DENYLIST`](Configuration) before a crawl starts. Follow links to products and source code while skipping ad clicks and build logs.
- 🔗 **Save the links on a page** — Tag a conference program `depth=1`. `Set-depth-via-tags` starts a new crawl that follows links one level deep, e.g. from the program to each paper. [`ONLY_NEW`](Configuration#only_new) skips links you've already saved.

## How a rule works

Choose an **Object type** and an **Event**. The event determines what you can search. For each match, ArchiveBox runs the **Actions** in order.

To adjust how often you download a gallery, open `Skip-recent-gallerydl` in **Admin → Rules**.

1. Choose **Snapshot → Before capture**.
2. In **Previous ArchiveResult for this URL**, enter `plugin:gallerydl status:succeeded end_ts__past_days:90`. One result from another snapshot of the same URL must match all three terms.
3. Choose **Disable plugin → gallerydl**. Other plugins keep their settings for this snapshot.
4. To let `gallerydl` run on the next capture after a week, change `90` to `7`. Check **Preview**, then click **Save rule**.

**Preview** shows queued snapshots that would skip the download. If you have successful gallery downloads but no queued repeats, you'll see zero matches.

To use a URL from a plugin’s output, open `Capture-repository-homepage`.

1. Choose **ArchiveResult → Capture completed** to check each plugin as it finishes.
2. In **ArchiveResult search**, enter `plugin:git status:noresults output_json__has_key:repo_url`. On a repository subpage, `git` reports `noresults` and supplies the repository homepage in `repo_url`.
3. Choose **Start a new crawl** and enter `{{output_json.repo_url}}` as the URL. Select **Depth 0** and **Only new URLs**.
4. In **Preview**, expand **Event input** to find `repo_url`. Check **Planned actions** for the homepage URL. In the example below, saving `github.com/akefadel-lang/DualSwitch/issues` starts a crawl of `github.com/akefadel-lang/DualSwitch`.

[![Capture-repository-homepage matches the DualSwitch issues page and previews a depth-zero crawl of the repository homepage](screenshots/rules/git-rule.jpg)](screenshots/rules/git-rule.jpg)

At **Depth 0**, **Only new URLs** skips the crawl if a snapshot of the destination already exists, even if that capture failed. Choose **All URLs** to revisit it. At **Depth 1** or higher, ArchiveBox revisits the starting page to discover links and applies **Only new URLs** to those links.

**🏷️ Find pages that returned HTTP 429 (Too Many Requests)**

Open `Tag-blocked-snapshots` and check **Preview**. The rule checks the final HTTP status from the [`headers` plugin](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/headers). A `429` gets the same `blocked` tag as a `403`, a `503` or a CAPTCHA that never cleared.

- Search for `tags:blocked` to see all the pages the rule tagged.
- Use [`Snapshot search`](Setting-up-Search) to narrow the results to `tags:blocked headers__status:429`.
- In the rule editor, use `headers__status__regex:"^4[0-9]{2}$"` to match all HTTP 4xx responses. Use `__iregex` for case-insensitive text matches, e.g. `title__iregex:"^just a moment"`.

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

## Which records match?

| Object type | Event | As it happens | Existing records |
| --- | --- | --- | --- |
| `Snapshot` | `Capture completed` | A page finishes capturing | Finished snapshots with no pending retry |
| `Snapshot` | `Periodic` | ArchiveBox rechecks the search in batches | Snapshots matching the search now |
| `Snapshot` | `Tagged` | You add a tag | Each matching tag on each snapshot |
| `Snapshot` | `Added to folder` | A page enters a folder | Current members, including Smart Folders |
| `Snapshot` | `Before queuing` | Before ArchiveBox prepares the snapshot for capture | Queued snapshots with no plugin results |
| `Snapshot` | `Before capture` | Just before plugins run | Queued snapshots with no plugin results, filtered by previous results for the same URL |
| `Crawl` | `Before queuing` | Before links are queued | Queued crawls |
| `Crawl` | `Completed` | The crawl finishes | Finished crawls, including [scheduled crawls](Scheduled-Archiving) |
| `ArchiveResult` | `Capture completed` | One plugin finishes | Results with status `succeeded`, `failed`, `skipped` or `noresults` |
| `Process` | `Exited` | A command exits | Commands that have exited |
| `ImporterRun` | `Completed` | An import ends | Finished imports, including failures |
| `User` | `Relationship added` | You add a user to a group | Users who belong to a group when you choose `Groups` |
| Any object | `Created`, `Updated` | A record is saved | Existing records with their current fields |

Use **Snapshot search** for `Updated`, `Capture completed` and `Periodic` on a snapshot. Use **ArchiveResult search** for `Created`, `Updated` and `Capture completed` on a plugin result. For example, `status:succeeded output_size__gt:1MB` matches individual successful results larger than 1 MB.

Open **Events** for the full list. Plugins can supply matches for custom events. `Deleted`, `Untagged` and `Removed from folder` need the original change and run when it happens.

## What does each action receive?

New events and existing records pass the same fields to the same actions. Expand `Event input` in **Preview** to see the JSON for a match. For example, `Any tag` on a paper tagged `research` and `physics` gives two matches, each with its own `tag_name`.

- **Enable plugin**, **Disable plugin** and **Set configuration** change settings for the matching crawl or snapshot. Use **Before queuing** or **Before capture** so the settings take effect before plugins run.
- **Add tags**, **Move to folder** and **Set visibility** act on the matching snapshot.
- **Start a new crawl** accepts a URL or an event field such as `{{output_json.repo_url}}`. Leave the URL blank to revisit the original page. The new crawl uses the original crawl’s persona.
- **Send HTTP request** fills in fields like `{{url}}`, `{{tag_name}}` and `{{event}}` in the URL, headers and JSON body. Send `{"paper": "{{url}}", "topic": "{{tag_name}}"}` to your reading list.
- **Run a Python snippet** and **Run a shell command** receive the full JSON on stdin. The first three arguments are `id`, `object_type` and `event`. Folder events add `folder_id` as the fourth.

If an action fails or times out, two settings control what happens next.

- **Stop the actions in this rule if any step fails** skips the remaining actions for that match.
- **Stop processing other rules if this one fails** skips later rules for that event.

The next match still runs.
