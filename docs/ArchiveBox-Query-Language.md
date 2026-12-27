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
| [`permissions:public`](https://archivebox.io/docs/dev/Sharing-and-Permissions.html) | Visibility (`public`, `unlisted` or `private`) |
| `status:queued` | Snapshot state |
| `after:2026-01-01 before:2026-04-01` | Bookmarks from January through March, inclusive (UTC) |
| `bookmarked:2026-03` | A whole year, month or day (UTC) |
| [`plugins:screenshot,singlefile`](https://archivebox.io/docs/dev/ArchiveBox-Plugin-Specification.html) | Both plugins succeeded |
| `filetype:pdf,png` | Either saved file extension. Try `filetype:video` or `filetype:article` for a group of formats. |
| `linksto:arxiv.org` | Pages linking to a URL containing `arxiv.org` |
| `linkedfrom:news.ycombinator.com` | Pages linked from a matching URL |

`site:`, `tag:`, `plugin:` and `linkedto:` are aliases for `domain:`, `tags:`, `plugins:` and `linksto:`. Tag and plugin names match substrings. Quote values containing spaces or commas. `after:` includes the start date and `before:` excludes the end date.

`deep:` runs a plain text search. With the Word2Vec search plugin enabled, `similar:"radio astronomy"` finds related pages by meaning.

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

Use the same query in the public index, Snapshot admin, REST API, `archivebox list` and `archivebox search`. Reuse metadata filters in Smart Folders and [Rules](https://archivebox.io/docs/dev/Rules-Engine.html). In the CLI, quote the full query to preserve spaces and parentheses.

```bash
archivebox list 'site:*.nasa.gov (title:Webb OR title:Hubble)'
```

[Setting up Search](https://archivebox.io/docs/dev/Setting-up-Search.html) · [Search configuration](https://archivebox.io/docs/dev/Configuration.html#search-backend-engine)
