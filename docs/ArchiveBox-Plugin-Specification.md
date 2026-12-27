# ArchiveBox Plugin Specification

ArchiveBox and `abx-dl` share the [Plugin Contract](https://github.com/ArchiveBox/abx-plugins#plugin-contract). Each plugin is a directory under [`abx_plugins/plugins/`](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins). Its directory name identifies the plugin in commands, dependencies and saved paths.

## 🧩 Plugin files

[Chrome](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/chrome) has hooks for both events, an application module and custom settings. These are the files to look at first.

```text
abx_plugins/plugins/chrome/
├── config.json
├── app.py
├── services.py
├── on_CrawlSetup__89_chrome_kill_zombies.js
├── on_CrawlSetup__90_chrome_launch.daemon.bg.js
├── on_CrawlSetup__91_chrome_wait.js
├── on_Snapshot__00_chrome_launch.daemon.bg.js
├── on_Snapshot__01_chrome_tab.daemon.bg.js
├── on_Snapshot__30_chrome_navigate.js
├── templates/
│   ├── icon.html
│   ├── card.html
│   ├── full.html
│   └── config/
│       ├── CHROME_RESOLUTION.html
│       └── CHROME_WAIT_FOR.html
├── screenshot.json
└── tests/
```

ArchiveBox discovers files by their location in the plugin directory. A plugin can supply just the files it uses. A viewer such as Vidgrid needs no capture hook. A standalone hook needs no Django module.

Place a gallery recipe in `screenshot.json` beside `config.json`. The gallery reads the recipe directly. Use `url` for a capture, `app_page` for a collection view or `view` with `config: true` for a settings panel. Each visible plugin in the published catalog includes a recipe.

Open a plugin in the [catalog](https://archivebox.io/plugins/) and click **config.json** to read its manifest. The [Title](https://archivebox.io/plugins/title/) hook saves `title.txt` and supplies the Snapshot title. [SocialList](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/sociallist) uses templates and Python modules to display posts and replies from existing Snapshots.

![Title’s Chrome dependency, Snapshot hook, templates and output declarations](screenshots/reference/plugin-manifest.png)

## ⚙️ Settings and dependencies

The catalog supplies a Draft 7 object schema with `additionalProperties: false`. The `properties`, `required_plugins`, `required_binaries` and `output_mimetypes` fields are optional. Omit fields with no entries. A plugin with no settings of its own can still read settings inherited from Base and its dependencies. Each entry in `properties` defines a setting. For example, [yt-dlp](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/ytdlp/config.json) declares its download timeout in seconds.

```json
{
  "YTDLP_TIMEOUT": {
    "type": "integer",
    "default": 120,
    "minimum": 10,
    "x-fallback": "TIMEOUT",
    "x-aliases": ["MEDIA_TIMEOUT"],
    "description": "Timeout for yt-dlp downloads in seconds"
  }
}
```

- `x-aliases` accepts other names for the same setting. In the same environment, `YTDLP_TIMEOUT` takes precedence over `MEDIA_TIMEOUT`.
- `x-fallback` uses an explicitly set [`TIMEOUT`](https://archivebox.io/docs/dev/Configuration.html#timeout) when both names are unset. With all three unset, the timeout is 120 seconds.
- `enum`, `pattern`, `minimum` and `maximum` constrain values. [Chrome](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/chrome/config.json) accepts `crawl` or `snapshot` for `CHROME_ISOLATION`. The default, `crawl`, shares one browser across the Crawl. With `snapshot`, each Snapshot gets its own browser.

| Manifest field | Example |
| --- | --- |
| `required_plugins` | Title requires `chrome` to read the rendered page. |
| `required_binaries` | yt-dlp declares `{YTDLP_BINARY}`, `{NODE_BINARY}` and `{FFMPEG_BINARY}`. Each placeholder resolves to a setting. |
| `binproviders`, `overrides` | yt-dlp uses `env,uv`. The `uv` override specifies which package to install. |
| `min_version`, `max_version` | Inclusive bounds for an installed program. Equal bounds require an exact version. |
| `x-python-dependencies` | Sonic declares the `sonic-client` Python package separately from the Sonic server binary. |

### Installing dependencies with abxpkg

A script can use `--deps-from` to request the binary environment of a specific plugin. Include only selectors for populated dependency lists. A script that uses Chrome alone can select `../chrome/config.json:required_binaries` without declaring any binaries itself.

For each entry in `required_binaries`, [abxpkg](https://github.com/ArchiveBox/abxpkg) tries the listed providers in order. `overrides` supplies provider-specific installation arguments.

```text
yt-dlp
├── {YTDLP_BINARY}   env → uv
├── {NODE_BINARY}    env → node → apt → brew
└── {FFMPEG_BINARY}  env → apt → brew
```

[2Captcha](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/twocaptcha/config.json) uses the same mechanism for a browser extension. It requires the `chrome` plugin and declares `twocaptcha` with `binproviders: "env,chromewebstore"`. Its `chromewebstore` override supplies the extension ID and `--name=twocaptcha`.

### Match a hook to a URL

[Bluesky](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/bluesky/config.json) restricts capture to URLs on its own domain.

```json
{"urls": ["https://*.bsky.app/*"]}
```

The wildcard `*.` includes the domain itself and subdomains. The runner considers the requested URL and observed URLs in `chrome/navigation.json`. It skips the hook only when it can rule out a match. A hook can override the plugin’s list in `hooks.<action>.urls`. To filter which URLs enter a crawl, use [`URL_ALLOWLIST` and `URL_DENYLIST`](https://archivebox.io/docs/dev/Configuration.html#url-allowlist).

## 🪝 Hook lifecycle

Hook filenames follow `on_<event>__<order>_<name>` followed by the script extension. The [runner](https://github.com/ArchiveBox/abx-dl/blob/main/abx_dl/models.py) sorts each event’s hooks by number, then by name. An omitted number sorts as `0`. Mark the script executable and set the interpreter in its first line. JavaScript and Python hooks share the same arguments, environment and stdout format.

1. [`on_CrawlSetup__90_chrome_launch.daemon.bg.js`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/chrome/on_CrawlSetup__90_chrome_launch.daemon.bg.js) starts the browser shared by the Crawl.
2. [`on_Snapshot__30_chrome_navigate.js`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/chrome/on_Snapshot__30_chrome_navigate.js) opens the URL and writes `chrome/navigation.json`.
3. [`on_Snapshot__31_ytdlp.finite.bg.py`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/ytdlp/on_Snapshot__31_ytdlp.finite.bg.py) downloads media and sidecar files while later hooks run.
4. [`on_Snapshot__99_index_sonic.py`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/search_backend_sonic/on_Snapshot__99_index_sonic.py) indexes saved text and metadata by Snapshot ID.

### Foreground and background hooks

```text
Crawl setup
├── 90  Launch Chrome → ready
└── 91  Wait for Chrome → exit
    │
    ├── For each Snapshot
    │   ├── 30  Navigate → exit
    │   ├── 31  yt-dlp → ready → download in background
    │   ├── 54  Title → exit
    │   ├──     Stop background hooks and finish writes
    │   ├── 93  Hashes → exit
    │   └── 99  Sonic → exit
    │
    └── Crawl cleanup → stop Chrome
```

A foreground hook releases the next hook when it exits. A background hook flushes a JSON line to stdout when its dependents can start. Send diagnostics to stderr. For example, Chrome signals readiness after starting its browser session.

```json
{"type":"Process","status":"ready"}
```

`.finite.` describes a job that finishes on its own. `.daemon.` describes a service. Both use the same `.bg.` readiness and cleanup rules. If a required `.daemon.bg` process fails after startup, [abx-dl stops the affected Snapshot](https://github.com/ArchiveBox/abx-dl/blob/main/abx_dl/services/snapshot_service.py).

### Hook dependencies

The ID of `chrome/on_Snapshot__30_chrome_navigate.js` is `chrome/Snapshot/navigate`. The action is the description without the optional leading plugin name and underscore. A hook named only for its plugin uses that name as its action. Number, extension and background flags control execution independently of this ID.

```json
{
  "hooks": {
    "parse_txt_urls": {"inputs": ["wget/**"]}
  }
}
```

- `after` lists hook IDs in the same event. Selected predecessors must finish or signal readiness before the hook starts. The runner chooses the lowest numbered ready hook and rejects cycles.
- `inputs` identifies saved files. A consumer waits for earlier background writers in those plugin directories to finish. It can use existing files even when no writer ran.
- `run: "each"` invokes a foreground hook for each distinct matching nonempty path published by a successful result. The hook receives `--source` (absolute path) and `--source-index` (zero-based). Calls to the same consumer run serially. Input parsers marked `x-accepts-internal-input` can also parse a direct input at their numbered position if no file has matched.
- `run: "all"` flushes and stops earlier background hooks before reading their final outputs. Hashes and the search indexes use this mode.
- `concurrency` gives a positive per-plugin snapshot limit. A dynamic limit can be computed by `get_max_concurrent_snapshots` in `app.py`. The crawl algorithm handles admission and host limits.

For example, the HTML parser reads each producer’s primary HTML document. It streams discovered Snapshot records and merges links and embedded resources into `urls.jsonl`. A path list such as `["wget/*.html"]` selects files by snapshot-relative path instead.

```json
{
  "hooks": {
    "parse_html_urls": {
      "inputs": {"mimetype": ["text/html", "application/xhtml+xml"], "primary": true},
      "run": "each"
    }
  }
}
```

`archivebox pluginmap` lists the selected hooks in execution order with their IDs, input paths, dependencies, URL patterns and configured limits.

### Cleanup and signals

| When | What the hook receives |
| --- | --- |
| Snapshot cleanup | `SIGTERM` for running Snapshot hooks. Dependents stop before their dependencies, so a recorder can finish writing while Chrome is still running. |
| Crawl cleanup | `SIGTERM` for the remaining Crawl setup hooks after the Snapshots finish. |
| Grace period expires | `SIGKILL` for processes still running. Normal cleanup allows the hook’s timeout. During an abort the runner caps the grace period at 15 seconds. |

Handle `SIGTERM` by flushing output, emitting the final result and exiting. yt-dlp blocks `SIGTERM` during downloads so FFmpeg can finish merging files within the grace period. [Hashes](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/hashes/config.json) and Sonic use `run: "all"` to read the finished files.

ArchiveBox handles [`SIGHUP`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/core/shutdown_util.py) in the parent process. The hook shutdown sequence starts with `SIGTERM`.

## 📥 Inputs and outputs

Snapshot hooks receive `--url`, `--snapshot-id` and `--depth` as command-line arguments. The host supplies settings through the environment. Crawl hooks write to `CRAWL_DIR/<plugin>/`. Snapshot hooks run in `SNAP_DIR/<plugin>/` and can read sibling outputs via relative paths such as `../chrome/navigation.json`.

Crawl setup hooks communicate through files and running services. Snapshot hooks write one JSON object per line to stdout and diagnostics to stderr. They can emit `Snapshot` and `Tag` records before the final `ArchiveResult`.

```json
{"type":"ArchiveResult","status":"succeeded","output_str":"page loaded http=200"}
```

| `status` | Meaning | Exit code |
| --- | --- | --- |
| `succeeded` | The hook completed its work. | 0 |
| `noresults` | The hook ran and found nothing to save. | 0 |
| `skipped` | The hook skipped this input. | 0 |
| `failed` | The hook encountered an error. | Nonzero |

`output_str` can carry a relative path, text or a status message. Title sets `output_str_type: "text"` and `default_output_path: "title.txt"`. yt-dlp declares the formats it saves in `output_mimetypes` and groups its previews under **Embedded media** with `snapshot_output_group: "embedded_media"`.

### JSONL records

| `type` | What to emit | What ArchiveBox saves |
| --- | --- | --- |
| `Snapshot` | `url`, optionally `title`, `tags` and `bookmarked_at` | A discovered URL. Crawl depth and URL filters determine which links ArchiveBox follows. |
| `Tag` | `name` and the current `snapshot_id` | A Tag and its assignment to that Snapshot |
| `ArchiveResult` | `status` and `output_str`, optionally `output_json` and `output_files` | The hook’s status, output, structured metadata and file inventory |

Use the [Python](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/base/utils.py) or [JavaScript](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/base/utils.js) helpers to include `snapshot_id`, `plugin` and `hook_name` from `EXTRA_CONTEXT`. [AutoTag](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/autotag/on_Snapshot__85_autotag.py) calls `emit_tag_record(**record)` for each tag. [Title](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/title/on_Snapshot__54_title.js) calls `emitArchiveResultRecord(status, extractedTitle || output || error || "")`.

[Parse Text URLs](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/parse_txt_urls/on_Snapshot__71_parse_txt_urls.py) writes discovered links to `urls.jsonl` for link search and emits a `Snapshot` for each URL to follow. The runner assigns each child its parent’s depth plus one.

```python
record = {
    "type": "Snapshot",
    "url": found_url,
    "plugin": PLUGIN_NAME,
    "depth": depth + 1,
}
emit_snapshot_record(record)
```

Save files relative to the hook’s working directory. For a file result, put the primary path in `output_str` and any additional paths in `output_files`. ArchiveBox reads their sizes from disk and collects remaining files during cleanup.

### Record versions

The [hook JSONL interface](https://github.com/ArchiveBox/abx-plugins#hook-jsonl-interface) dispatches each line by `type`. The [record definitions](https://github.com/ArchiveBox/abx-dl/blob/main/abx_dl/models.py) ship with `abx-dl`. ArchiveBox sets `schema_version` to its own release version when serializing model records.

| `type` | Key fields in ArchiveBox JSONL |
| --- | --- |
| [Crawl](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/crawls/models.py) | `id`, `urls`, `max_depth`, `status`, `persona_id`, `folder_id` |
| [Snapshot](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/core/models.py) | `id`, `crawl_id`, `url`, `title`, `bookmarked_at`, comma-separated `tags` |
| Tag | `id`, `name` |
| ArchiveResult | `id`, `snapshot_id`, `plugin`, `hook_name`, `status`, `output_str`, `start_ts`, `end_ts` |
| [Machine](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/machine/models.py) | `id` identifies the host running processes. |
| BinaryRequest | `name`, `machine_id`, `binproviders`, `overrides` |
| Binary | `id`, `machine_id`, `binprovider`, `abspath`, `version`, `sha256` |
| Process | `id`, `machine_id`, `parent_id`, `cmd`, `pwd`, `status`, `exit_code` |

## 🖼️ Previewers, cards, the file browser and viewers

Each component has a scope. Supply any combination of them. A capture hook can write files and emit records without any UI. A plugin can provide a previewer or a viewer without capturing anything.

| Component | Scope | Responsibility |
| --- | --- | --- |
| Previewer | One saved file | Render the file wherever it appears, regardless of which hook saved it. |
| Thumbnail card | One snapshot | Summarize an output on the detail page and choose what opens when clicked. |
| Full card | One snapshot | Let the user work with related outputs together, as in a playlist, a Git repository or an archived website in a WACZ. |
| File browser | A directory or selection of files | Navigate, sort, filter, select, preview and download files. It owns breadcrumbs, layout, fullscreen and URL state. |
| Viewer | An authorized queryset of snapshots | Present a collection, such as Music, Vidgrid, Articles, PDFs, Social or Graph. |

### Thumbnail cards and full cards

ArchiveBox can generate a thumbnail card from an output. Supply `templates/icon.html` for the icon and `templates/card.html` for a custom thumbnail, image or metadata summary. Most thumbnail cards open the file browser with a file selected in preview mode. A card can also open a directory, a selection of files or a full card.

Use `templates/full.html` for a full card when the relationship between files matters. For example, yt-dlp can present tracks, subtitles, thumbnails and metadata together. A full card can embed individual previewers or the file browser. Set `snapshot_files: true` to open the file browser from the thumbnail even when a full card is available.

| What to customize | Where to put it |
| --- | --- |
| Snapshot page | SEO adds metadata in `snapshot_head.html` and `snapshot_header.html`. SocialList adds `snapshot_footer.html`. |
| Settings | `templates/config/CHROME_RESOLUTION.html` renders the `CHROME_RESOLUTION` field. |
| Directory listing | [Responses](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/responses/templates/directory_grid.html) uses `directory_grid.html` to show the files Chrome loaded. |
| Styles and scripts | Put files in `static/<plugin>/` and load them with Django’s `{% static "vidgrid/vidgrid.js" %}` tag. |

![Captured responses with previews of images, scripts and text](https://archivebox.io/screenshots/snapshot-view-responses-desktop.png)

### Previewers and the file browser

The file browser can open the whole snapshot, a plugin directory, a subdirectory or a selection spanning several directories. A previewer handles one selected file. For example, an article previewer can render HTML from Readability, Defuddle or Mercury. Citation Graph renders `works.json`. A video previewer plays one video, including a video selected from a playlist.

ArchiveBox discovers each optional module by filename. A package with the same name and an `__init__.py` can contain a larger implementation.

| Module | Responsibility |
| --- | --- |
| `previewers.py` | Test one file with `matches_file` and optionally generate a preview with `render_file_preview`. |
| `viewers.py` | Declare collection viewers in `VIEWERS`. |
| `cards.py` | Supply template data with `template_context`, contribute thumbnail cards or render a full card with `matches_full_card` and `render_full_response`. |
| `staticfiles.py` | Serve installed assets with `serve_static_asset_response`. Declare paths for portable exports in `static_assets` by format. Ordinary scripts, styles and images go in `static/`. |
| `documents.py` | Resolve saved resources with `saved_page_roots` and `saved_resource_path`. Apply `rewrite_document` to saved HTML and CSS matching `document_patterns`. |

Add a named selection to the [file browser](https://github.com/ArchiveBox/ArchiveBox/tree/dev/archivebox/templates/snapshot_files) with `templates/snapshot_files/<name>/filetypes.txt`. Enter one MIME type (`application/pdf`), top-level type (`image`) or path glob (`*.glb`) per line. `title.txt` sets the label. `layout.txt` selects `list`, `grid` or `preview`.

### Register a previewer

In `config.json`, map each previewer name to the files it accepts. Base registers the native image, audio, video, PDF, Article and Source previewers here. A named template lives at `templates/previewers/<name>.html`. A Python renderer can implement `render_file_preview(filename, output_path, *, static_base)` for a format that needs installed assets, as CAD does for 3D models.

```json
{
  "previewers": {
    "article": [".html", ".htm", ".md", ".markdown", "text/html", "text/markdown"],
    "source": ["*"]
  }
}
```

Each entry can match a snapshot-relative glob, filename, extension such as `.glb`, MIME type or top-level MIME category. Every matching previewer appears in the file browser toolbar. The built-in **Source** previewer displays text, including code and JSON. **Article** renders HTML or Markdown. File browser selections determine which files are listed independently of previewer matching.

For a cheap content check, define `matches_file` in `previewers.py`. The host passes the previewer name, snapshot-relative path, MIME type and a callable that reads at most 4 KiB once per selection. Citation Graph registers `"previewers": {"citations": ["works.json"]}` and recognizes an array of papers.

```python
def matches_file(name, *, path, mimetype, read_prefix):
    return read_prefix().removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"[")
```

### File browser links

See the [URL reference](ArchiveBox-Plugin-URLs.md) for the viewers, previewers, full cards and thumbnail cards.

A standalone browser uses a directory URL with `?files=1`. On a snapshot detail page, put the directory and its query after `#`. Use snapshot-relative paths so the same fragment works on web, admin and isolated snapshot hosts and in single-domain mode. The surrounding page owns its query string. ArchiveBox builds both forms with `build_snapshot_files_url`.

```text
?header=collapsed#?files=1&browse_mode=split&browse_path=citationgraph%2F&browse_path=papersdl%2F&browse_filter=works&browse_focus=citationgraph%2Fworks.json&previewer=citations&previewer_paper=0&previewer_filter=Daher
```

| Parameter | Meaning |
| --- | --- |
| `browse_mode` | `grid`, `list`, `split` or `preview` (full preview). |
| `browse_path` | Repeat at the snapshot root to select saved files. A trailing slash includes that directory’s contents. |
| `browse_selection` | A named file browser selection, such as `gallery`. Explicit paths narrow that selection. |
| `browse_filter` | Text in the file browser’s filter field. |
| `browse_sort`, `browse_type` | Comma-separated columns, with `-` for descending order, and the grid’s file type group. |
| `browse_zip` | Git repository layout, `repository-tree` or `repository-card`. |
| `browse_focus` | Filename relative to the open directory, or snapshot-relative path in a selection. |
| `previewer` | Name of a matching renderer. |
| `previewer_*` | Parameters for the active renderer, such as `previewer_lineno=96&previewer_highlight=0` for Source or `previewer_paper=0&previewer_filter=Daher` for Citations. |

Read previewer options from `location.search`. To update a permalink, send `parent.postMessage({type: "archivebox-previewer-state", params: {filter: value}, replace: true}, "*")` from the selected frame. The browser prefixes each key with `previewer_` and removes keys set to `null`. Use `replace: true` for continuous changes such as typing.

<a id="snapshot-list-viewers"></a>

## 🎞️ Viewers

A viewer receives the authorized snapshots for the current search, smart folder, tag, domain or other filter. It can reuse thumbnail cards, full cards and previewers. Define the URL name and optional default [search query](https://archivebox.io/docs/dev/ArchiveBox-Query-Language.html) in `viewers.py`.

```python
VIEWERS = {"vidgrid": {"title": "Video Grid", "query": "filetype:video"}}
```

Each entry uses `templates/viewers/<name>.html` and the plugin’s `templates/icon.html`. The menu opens `?viewer=vidgrid`.

[Video Grid](https://archivebox.io/plugins/vidgrid/) starts with `filetype:video`. Its [template](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/vidgrid/templates/viewers/vidgrid.html) selects the largest saved video from each matching Snapshot.

```django
{% load core_tags static i18n %}
{% snapshot_files page filetype="video" order_by="-size" per_snapshot=1 as videos %}
```

![Video Grid showing public videos with synchronized playback, column and seek controls](screenshots/reference/viewer-vidgrid.jpg)

Viewer plugins can share templates, styles and saved outputs. For example, [Podcasts](https://archivebox.io/plugins/podcastlist/) declares `musiclist` in `required_plugins` and reuses the [Music](https://archivebox.io/plugins/musiclist/) player with playback speed controls. [PDFs](https://archivebox.io/plugins/pdfgrid/) uses the [Articles](https://archivebox.io/plugins/articlegrid/) layout with `filetype:paper` and first-page previews from `pdftoppm`.

The view name can differ from the plugin name. [Graph](https://archivebox.io/plugins/networkgraph/) uses `?viewer=graph` and declares `NETWORKGRAPH_BATCH_SIZE` in `networkgraph/config.json` to control how many Snapshots it reads per request.

## 🛠️ Django apps, URLs and models

```text
abx_plugins/plugins/
├── networkgraph/
│   ├── apps.py
│   ├── cards.py
│   ├── viewers.py
│   ├── urls.py
│   ├── views.py
│   ├── static/graph.mjs
│   ├── templates/networkgraph/index.html
│   └── templates/admin_archive_results_cards.html
├── storage/
│   ├── urls.py
│   ├── views.py
│   ├── worker.py
│   ├── templates/index.html
│   └── templates/admin_environment_cards.html
└── twocaptcha/
    ├── apps.py
    ├── config.json
    └── app/
        ├── __init__.py
        ├── fixtures.py
        └── migrations/0001_default_rules.py
```

ArchiveBox loads `app.py` or `app/__init__.py` for application hooks. Standalone capture scripts run independently of Django. Keep application imports safe before Django finishes startup.

| File | What ArchiveBox loads |
| --- | --- |
| `apps.py` | Django discovers the plugin’s `AppConfig` and its models, migrations and `admin.py` through the app registry. |
| `urls.py` | Django `urlpatterns` at the collection root. Import handlers from `views.py` and use `settings.ARCHIVEBOX_HOST` for access to the collection. |
| `api.py` | `routers`, an iterable of `(prefix, router)` pairs for the v1 API. |
| `services.py` | `get_services(host, config)` for supervised collection processes. |
| `middleware.py` | Django middleware registered by the app in `AppConfig.ready()`. Scope response headers such as `Service-Worker-Allowed`, content security policy and cache directives to the plugin’s routes. |
| `limits.py` | `get_snapshot_admission` for scheduling constraints. |
| `downloads.py` | `completed_downloads(stderr)` for host and byte counts from a download log. |

[OpenCode](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/opencode/urls.py) registers agent endpoints in `urls.py` and exposes CLI commands through `get_cli_commands(host)` in `app.py`.

Use `host.authenticate(request)` and check access in the view before returning the page, data or assets.

| Admin page | Routes | Access |
| --- | --- | --- |
| [Graph](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/networkgraph/urls.py) | `/admin/graph/`, `data/`, `assets/` | Users with permission to view Snapshots |
| [Storage](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/storage/urls.py) | `/admin/storage/`, `data/`, `assets/` | Superusers |
| [Bandwidth](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/bandwidth/urls.py) | `/admin/bandwidth/`, `data/`, `assets/` | Superusers |

![Bandwidth by machine, plugin, network interface and site](https://archivebox.io/screenshots/bandwidth-desktop.png)

### Models and default Rules

Give each installed app a unique `label`. For an app rooted in `app/`, define Django models in `app/models.py` and include their [migrations](https://docs.djangoproject.com/en/6.0/topics/migrations/) in `app/migrations/`. Call `register_webhooks(model)` from `AppConfig.ready()` to register [Webhooks](https://archivebox.io/reference/webhooks/) for model changes.

[2Captcha](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/twocaptcha/app) defines `AppConfig` in `app/__init__.py` with the label `abx_twocaptcha`. It installs three [Rules](https://archivebox.io/docs/dev/Rules-Engine.html) on `CAPTURE_COMPLETED`.

1. `fixtures.py` defines `TAG_RULES` with stable IDs from `rule_id()`. Each Rule searches the capture output and adds `captcha`, `captcha-solved` or `captcha-failed`.
2. `0001_default_rules.py` depends on `api.0009_default_url_rules`. Its `RunPython` operation gets the historical model with `apps.get_model("api", "Rule")` and creates each missing Rule once. An existing ID or name takes precedence.
3. For later revisions, [`update_rule()`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/base/django.py) matches the original fields so local edits and deletions survive. Rolling back the initial migration removes only unused, unchanged defaults.

## 🔎 Commands and search providers

[Word2Vec](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/search_backend_word2vec/config.json) registers `similar:` in `search_operators` with an `icon` and `description`. Its `search_scope` command handles queries such as `similar:"radio astronomy"`.

Put executable commands in `commands/`. The filename stem is the command name, so `commands/import.py` provides `import`. For aliases with fixed arguments, `commands` in `config.json` maps each name to a plugin-relative executable and its arguments. [Sonic](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/search_backend_sonic/config.json) registers three commands.

```json
{
  "search_candidates": ["search.py", "search_candidates"],
  "search": ["search.py", "search"],
  "flush": ["search.py", "flush"]
}
```

`search` looks up indexed text. `flush` removes indexed entries. [`search_candidates`](https://github.com/ArchiveBox/abx-plugins#candidate-scoped-search) reads one JSON request containing Snapshot IDs and search terms from stdin. It returns matches by ID on stdout. An omitted ID means the result is unknown.

Sonic declares `x-runtimes: ["archivebox"]` and `x-auto-run: false`. ArchiveBox schedules indexing explicitly. Its [application module](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/search_backend_sonic/app.py) provides search functions and indexing jobs through `get_update_jobs(host)`. Its `services.py` registers `worker_sonic` through `get_services(host, config)`. `hidden: true` keeps Sonic out of the [plugin catalog](https://archivebox.io/plugins/).

[Plugin layouts](https://archivebox.io/plugins/resources/specification/) · [Runtime configuration](https://archivebox.io/plugins/resources/runtime-configuration/) · [Lifecycle and hooks](https://archivebox.io/plugins/resources/lifecycle-and-hooks/) · [Setting up Search](https://archivebox.io/docs/dev/Setting-up-Search.html)
