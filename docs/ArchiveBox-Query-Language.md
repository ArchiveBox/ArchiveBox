# ArchiveBox Query Language

In **Library → Search snapshots**, enter `site:*.nasa.gov title:Webb permissions:public` to find public Snapshots from NASA with “Webb” in the title.

![NASA articles about the Webb telescope](screenshots/reference/search-results.png)

## 🔎 Search within a collection

Select a Folder, Tag or Domain in the sidebar to search within it. Start typing `domain:nasa` to see matching hosts. Use the arrow keys to edit a filter, **Esc** to close suggestions and **Enter** to search.

![Domain suggestions for NASA](screenshots/reference/search-suggestions.png)

Plain text searches the domain, URL, title, metadata and indexed page content. Results appear as they match. Click a column heading to sort them. Double quotes keep a phrase together, e.g. `"South Pole Telescope"`. Lowercase text matches either case. An uppercase letter makes that term case-sensitive. Domain names ignore case.

## AND, OR and NOT

Find public Snapshots with “astronomy” or “telescope” in the title and exclude pages tagged `blocked`.

`permissions:public (title:astronomy OR title:telescope) ~tag:blocked`

![Astronomy papers, Stellarium and NASA’s Webb telescope in one search](screenshots/reference/search-group.png)

| Operator | Example | Matches |
| --- | --- | --- |
| AND | `solar energy` or `solar AND energy` | Both terms |
| OR | `solar OR wind` | Either term |
| NOT | `~tag:blocked` | Excludes a match |
| Group | `~(status:queued OR status:started)` | Excludes either state |

Use uppercase `AND` and `OR`. ArchiveBox evaluates `~` first, then `AND`, then `OR`. Parentheses change the order.

Compare the effect of moving the parentheses.

```text
site:*.nasa.gov (title:Webb OR title:Hubble)
├── NASA pages with Webb in the title
└── NASA pages with Hubble in the title

site:*.nasa.gov title:Webb OR title:Hubble
├── NASA pages with Webb in the title
└── Pages from any site with Hubble in the title
```

To exclude both titles, use `site:*.nasa.gov ~(title:Webb OR title:Hubble)`. To find the literal phrase “Webb OR Hubble”, use `title:"Webb OR Hubble"`.

## Search operators

| Example | What it finds |
| --- | --- |
| `domain:nasa.gov,esa.int` | Either substring in the hostname or its port. `site:*.nasa.gov` matches the exact domain and its subdomains. |
| `url:/press-release/` | Text anywhere in the original URL |
| `title:"space station"` | A phrase in the page title |
| `meta:"James Webb"` | Text in saved metadata |
| `folder:"Media Types / News"` | A Folder or Smart Folder by name or path |
| `tags:astronomy,infrared` | Both tag names. Use `tag:astronomy OR tag:infrared` for either. |
| `owner:alice` | Text in the owner’s username |
| [`permissions:public`](https://archivebox.io/docs/dev/Sharing-and-Permissions/) | Visibility (`public`, `unlisted` or `private`) |
| `status:queued` | Snapshot state |
| `after:2026-01-01 before:2026-04-01` | Bookmarks from January through March, inclusive (UTC) |
| `bookmarked:2026-03` | A whole year, month or day (UTC) |
| [`plugins:screenshot,singlefile`](https://archivebox.io/docs/dev/ArchiveBox-Plugin-Specification/) | Both plugins succeeded |
| `filetype:pdf,png` | Either saved file extension |
| `linksto:arxiv.org` | Pages linking to a URL containing `arxiv.org` |
| `linkedfrom:news.ycombinator.com` | Pages linked from a matching URL |

`site:`, `tag:`, `plugin:` and `linkedto:` are aliases for `domain:`, `tags:`, `plugins:` and `linksto:`. Tag and plugin names match substrings. Quote values containing spaces or commas. `after:` includes the start date and `before:` excludes the end date.

`deep:` runs a plain text search. With the Word2Vec search plugin enabled, `similar:"radio astronomy"` finds related pages by meaning.

## 📎 Find saved files

To compare a page’s appearance with its saved HTML, search for `domain:nasa.gov plugins:screenshot,singlefile permissions:public`. Open a result and switch between **Screenshot** and **SingleFile**.

![NASA Science, SpaceX Crew Dragon and the NASA Technical Reports Server with both outputs](screenshots/reference/search-plugins.png)

A comma between plugin names requires both to succeed. A comma between file types matches either format. For a Snapshot with both formats, use `filetype:pdf filetype:png`.

| Search | Matching files |
| --- | --- |
| `filetype:pdf` | Any PDF, including a page printed to PDF |
| `filetype:paper` | A downloaded PDF from a successful capture, excluding generated printouts |
| `filetype:article` | Extracted HTML with at least 500 bytes of article text |
| `filetype:video` | Video by MIME type or filename extension |
| `filetype:audio` | Audio by MIME type or filename extension |
| `filetype:podcast` | An episode identified by the `podcast_archiver` plugin, source URL, title or filename |
| `filetype:music` | Music saved by yt-dlp, over 150,000 bytes per audio file |

**Snapshot view → Video Grid** starts with `filetype:video`. Add `permissions:public` to see [public videos in Video Grid](https://archivebox.io/docs/dev/ArchiveBox-Plugin-Specification/#viewers). The **PDFs** view starts with `filetype:paper`.

## 🔗 Follow links

```text
news.ycombinator.com  ──────→  arxiv.org
page containing the link       linked page
```

- `domain:news.ycombinator.com linksto:arxiv.org` finds saved Hacker News pages that link to arXiv.
- `domain:arxiv.org linkedfrom:news.ycombinator.com` finds the saved arXiv pages at the other end.
- `linksto:arxiv.org ~domain:arxiv.org` finds references from other sites.

## 📁 Advanced filters

In Snapshot admin, type a field followed by `__` to see its comparisons. Use `field__comparison:value` or `field__comparison=value`.

| Example | What it finds |
| --- | --- |
| `url_count__gt:1` | URLs captured more than once |
| `output_size__gte:"100 MB"` | Snapshots of at least 100 MB |
| `created_at__past_days:7` | Snapshots created in the last week |
| `archiveresult__ytdlp__succeeded__output_size__gt:60MB` | Successful yt-dlp results over 60 MB |

- **Text** — `exact`, `not_exact`, `icontains`, `not_contains`, `istartswith`, `iendswith`, `regex`, `iregex`
- **Numbers and dates** — `gt`, `gte`, `lt`, `lte`, `past_days`
- **Lists and metadata** — `in`, `not_in`, `isnull`, `present`, `has_key`
- **Folders** — `in_folder`, `not_in_folder`, `in_children`

In the public index, use advanced filters on `title`, `url`, `bookmarked_at`, `created_at`, `status`, `permissions`, `tags__name`, `domain` and `output_size`.

## 📂 Save a Smart Folder

1. Select **New smart folder** in the sidebar. Enter a name and a location under **Move to**.
2. Under **Search**, enter `site:*.nasa.gov (title:Webb OR title:Hubble)`.
3. Under **Advanced rules**, add `created_at__past_days:30`. **Matching snapshots** shows pages that match both the search and the rule.
4. Click **Save folder**. The folder follows the last 30 days automatically.

Use metadata filters for Smart Folders and [Rules](https://archivebox.io/docs/dev/Rules-Engine/). Search within a folder to narrow the results by page text, saved files or links.

## ⌨️ CLI and REST API

The CLI uses this language by default in `archivebox list`, `search`, `snapshot list`, `update` and `remove`. Quote the full query to preserve spaces and parentheses. Preview matches with `list` before using the same expression with `update` or `remove`.

```bash
archivebox list 'site:*.nasa.gov (title:Webb OR title:Hubble)'
```

Use `--user=USERNAME` for a local account’s scope. Omitting it gives unrestricted `system` access. For literal URLs use `-f exact`. See [CLI filters](https://archivebox.io/docs/dev/Usage/#filter-snapshots) for all matching modes.

The [REST API](https://archivebox.io/reference/rest-api/) accepts the same expression in two forms. Both use the authenticated account’s permissions.

| Endpoint | How to send the expression |
| --- | --- |
| `POST /api/v1/cli/search`, `/api/v1/cli/update`, `/api/v1/cli/remove` | Send JSON such as `{"filter_patterns":["site:*.nasa.gov (title:Webb OR title:Hubble)"]}`. The default `filter_type` is `query`. |
| `GET /api/v1/core/snapshots` | Pass the expression in `search` with `search_mode=query`. |

For the GET request, `--data-urlencode` preserves the spaces, parentheses and wildcard.

```bash
curl --get 'http://api.archivebox.localhost:5797/api/v1/core/snapshots' \
    -H "X-ArchiveBox-API-Key: $ARCHIVEBOX_API_KEY" \
    --data-urlencode 'search_mode=query' \
    --data-urlencode 'search=site:*.nasa.gov (title:Webb OR title:Hubble)'
```

[Setting up Search](https://archivebox.io/docs/dev/Setting-up-Search/) · [Search configuration](https://archivebox.io/docs/dev/Configuration/#search-backend-engine)
