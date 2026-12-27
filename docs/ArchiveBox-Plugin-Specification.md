# ArchiveBox Plugin Specification

ArchiveBox and `abx-dl` share the [Plugin Contract](https://github.com/ArchiveBox/abx-plugins#plugin-contract). Each plugin is a directory under [`abx_plugins/plugins/`](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins). Its directory name identifies the plugin in commands, dependencies and saved paths.

## 🧩 Plugin files

| File | Purpose |
| --- | --- |
| `config.json` | JSON Schema for settings, dependencies and outputs |
| `on_CrawlSetup__*` | Executable hooks that prepare shared resources for a Crawl |
| `on_Snapshot__*` | Executable hooks that run for each Snapshot |
| `templates/icon.html`, `card.html`, `full.html` | [Icon, preview and full viewer](https://archivebox.io/plugins/resources/templates/) |
| `app.py`, `presentation.py` | Optional [application and presentation modules](https://archivebox.io/plugins/resources/django-models/) |

Open a plugin in the [catalog](https://archivebox.io/plugins/) and click **config.json** to read its manifest. The [Title](https://archivebox.io/plugins/title/) hook saves `title.txt` and supplies the Snapshot title. [SocialList](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/sociallist) uses templates and Python modules to display posts and replies from existing Snapshots.

![Title’s Chrome dependency, Snapshot hook, templates and output declarations](screenshots/reference/plugin-manifest.png)

## ⚙️ Settings and dependencies

Each entry in `config.json` → `properties` defines a setting. For example, [yt-dlp](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/ytdlp/config.json) declares its download timeout in seconds.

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

## 🪝 Hook lifecycle

Hook filenames follow `on_<event>__<order>_<name>` followed by the script extension. The number sets the start order within that event.

1. [`on_CrawlSetup__90_chrome_launch.daemon.bg.js`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/chrome/on_CrawlSetup__90_chrome_launch.daemon.bg.js) starts the browser shared by the Crawl.
2. [`on_Snapshot__30_chrome_navigate.js`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/chrome/on_Snapshot__30_chrome_navigate.js) opens the URL and writes `chrome/navigation.json`.
3. [`on_Snapshot__31_ytdlp.finite.bg.py`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/ytdlp/on_Snapshot__31_ytdlp.finite.bg.py) downloads media and sidecar files while later hooks run.
4. [`on_Snapshot__99_index_sonic.py`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/search_backend_sonic/on_Snapshot__99_index_sonic.py) indexes saved text and metadata by Snapshot ID.

The runner waits for a foreground hook to exit. A `.bg.` hook signals readiness with its first line on stdout. `.finite.` marks a job that finishes on its own. `.daemon.` marks a service that runs until cleanup. Sonic sets `wait_for_background_cleanup: true` so it reads completed files.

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

## 🎞️ Snapshot list viewers

A plugin registers a view in the **Snapshot view** menu with `templates/snapshot_list/<name>/index.html`. The directory name sets the URL parameter (`?view=vidgrid`). `title.txt` supplies the menu label, `icon.svg` the icon and `query.txt` the default [search query](https://archivebox.io/docs/dev/ArchiveBox-Query-Language.html).

[Video Grid](https://archivebox.io/plugins/vidgrid/) starts with `filetype:video`. Its [template](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/vidgrid/templates/snapshot_list/vidgrid/index.html) selects the largest saved video from each matching Snapshot.

```django
{% load core_tags static i18n %}
{% snapshot_files page filetype="video" order_by="-size" per_snapshot=1 as videos %}
```

![Video Grid showing public videos with synchronized playback, column and seek controls](screenshots/reference/viewer-vidgrid.jpg)

Viewer plugins can share templates, styles and saved outputs. For example, [Podcasts](https://archivebox.io/plugins/podcastlist/) declares `musiclist` in `required_plugins` and reuses the [Music](https://archivebox.io/plugins/musiclist/) player with playback speed controls. [PDFs](https://archivebox.io/plugins/pdfgrid/) uses the [Articles](https://archivebox.io/plugins/articlegrid/) layout with `filetype:paper` and first-page previews from `pdftoppm`.

The view name can differ from the plugin name. [Graph](https://archivebox.io/plugins/networkgraph/) uses `?view=graph` and declares `NETWORKGRAPH_BATCH_SIZE` in `networkgraph/config.json` to control how many Snapshots it reads per request.

## 🔎 Commands and search providers

`commands` maps each command name to a plugin-relative executable and arguments. [Sonic](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/search_backend_sonic/config.json) registers three commands.

```json
{
  "search_candidates": ["search.py", "search_candidates"],
  "search": ["search.py", "search"],
  "flush": ["search.py", "flush"]
}
```

`search` looks up indexed text. `flush` removes indexed entries. [`search_candidates`](https://github.com/ArchiveBox/abx-plugins#candidate-scoped-search) reads one JSON request containing Snapshot IDs and search terms from stdin. It returns matches by ID on stdout. An omitted ID means the result is unknown.

Sonic declares `x-runtimes: ["archivebox"]` and `x-auto-run: false`. ArchiveBox schedules indexing explicitly. `app_module` registers its search functions and background service. `hidden: true` keeps Sonic out of the [plugin catalog](https://archivebox.io/plugins/).

[Plugin layouts](https://archivebox.io/plugins/resources/specification/) · [Runtime configuration](https://archivebox.io/plugins/resources/runtime-configuration/) · [Lifecycle and hooks](https://archivebox.io/plugins/resources/lifecycle-and-hooks/) · [Setting up Search](https://archivebox.io/docs/dev/Setting-up-Search.html)
