# Setting up Search

## How to Search in ArchiveBox

See [ArchiveBox Query Language](https://archivebox.io/docs/dev/ArchiveBox-Query-Language/) for search operators, examples and advanced filters.

### Search from the CLI

`archivebox search 'site:python.org AND (url:json OR url:csv)'` uses the same syntax as the search box. The same query works with `list`, `snapshot list`, `update` and `remove` without `-f query`. Use `--user=USERNAME` to scope each command to an account. Local commands default to unrestricted `system`.

Use `-f exact` for a literal URL or `-f substring` for a fragment of a URL. The separate `--search` option selects a search mode such as `meta`, `url` or `contents` and overrides query parsing. See [CLI filters](https://archivebox.io/docs/dev/Usage/#filter-snapshots) for examples.

### Results, ranking and limits

Search streams confirmed matches. For text searches, a literal substring in the domain ranks first, followed by the URL, title, other matching metadata and finally indexed content. Content results use provider order or available scores. An explicit column sort takes precedence. Existing `deep:` queries use ordinary text search.

Sonic is enabled by default. An empty index, a timeout or a connection failure does not enable filesystem scanning. To use the Ripgrep fallback, disable Sonic and any other content index and enable the Ripgrep plugin. For example, set `SEARCH_BACKEND_SONIC_ENABLED=False`, `SEARCH_BACKEND_SQLITE_ENABLED=False` and `SEARCH_BACKEND_RIPGREP_ENABLED=True`. An enabled SQLite index also takes precedence over Ripgrep. The fallback verifies only unresolved candidates in the current scope, with a shared two-second scan budget, up to 96 files, 512 directory entries and 4 MiB total (512 KiB per file). These limits apply to connected searches too.

A missing index entry, unreadable file or exhausted budget can leave membership unknown, including under negation. Editing the query or leaving the page cancels the stream. REST search and metadata export responses carry `X-ArchiveBox-Search-Partial: 1` when coverage is incomplete. The CLI reports partial coverage on stderr. A partial search can display confirmed matches, but `update` and `remove` stop if the selection is incomplete. Use `-f exact` to select known URLs without consulting the content index.

Smart Folders accept database-backed search expressions and the Advanced rule builder. Their saved sort and limit apply to the combined membership. Persistent membership must be decidable from database rows because moves and webhooks use it during writes. Full-text, file and link searches are available in the ordinary search field. Copied export URLs replay the expression and filters against current, authorized rows.

## ArchiveBox Search Backends

ArchiveBox provides a number of "Search Backend Engines" to tune its performance & behavior for different use-cases.
```bash
# this setting controls which search backend ArchiveBox uses
archivebox config --set SEARCH_BACKEND_ENGINE=sonic

# to see information about the backend you are currently using, run:
archivebox version
archivebox config --get SEARCH_BACKEND_ENGINE
```

Search uses Sonic by default. SQLite FTS is also available. Both use the collection's full-text index. Ordinary text queries also match recorded output filenames in the database. Existing `deep:` queries use the same text search.

<a name="sonic"></a>

### `sonic` ⭐️ (the recommended upgrade path for most people)

[Sonic](https://github.com/valeriansaliou/sonic) is a fast, lightweight, rust-based alternative to super-heavy traditional search backends like Elasticsearch. It is capable of normalizing natural language search queries, fuzzy matching, and searching Unicode, without needing to maintain a duplicate document store index of all the searchable text.

Internally it functions as an index store, storing only the original IDs of the Snapshots with a super-compressed representation of the text. This allows it to scale to searching terabytes of archive data while maintaining an index only a fraction of that size.

*ArchiveBox has supported Sonic for years, and it is the most thoroughly tested and recommended backend for ArchiveBox large collections.*

ArchiveBox resolves and starts Sonic through the same `abxpkg` lifecycle on both Docker and bare-metal installations.

```bash
archivebox config --set SEARCH_BACKEND_ENGINE=sonic
archivebox install sonic
archivebox update --index-only
archivebox search 'some text to search'
```

![ArchiveBox indexing a batch of 12 snapshots with Sonic](screenshots/upgrading/update-index-only.gif)

Run the same commands as `docker compose run --rm archivebox ...` when using Docker Compose.

#### Check a missing content result

- Choose a word that appears in a saved document but not in its URL, title, or tags. Run `archivebox search --search=contents:sonic 'knownword'`. If Sonic is discovered and enabled, this checks the Sonic index without including database metadata matches. If ArchiveBox does not discover the Sonic plugin, the qualifier becomes plain `contents`. Check that `contents:sonic` appears in the search mode picker, then check the Sonic service connection if it is listed but the query reports unavailable content.
- `archivebox update --index-only` checks the selected sealed snapshots against the local Sonic index and adds missing documents. Run it on each node whose index needs repair.

*Fore more detailed instructions [see here](https://github.com/ArchiveBox/ArchiveBox/issues/956#issuecomment-1320587158)...*

#### Pros

- extremely fast, most queries complete in microseconds even with 100k+ snapshots
- maintains lightweight, compressed search index that is minuscule compared to original data
- all-in-one binary written in rust, available cross-platform and easy to deploy
- supports advanced full-text search features like normalization, stemming, etc.
- supports indexing and querying on a remote server (many ArchiveBox instances can share a single `sonic` instance)

#### Cons

- one extra dependency to install and background worker to keep running (Docker Compose makes this easy though)
- does not support searching binary files like PDFs, eBooks, compressed archives, etc.

<br/>

<a name="fts5"></a>

### `SQLite FTS5`

This is a [recently added](https://github.com/ArchiveBox/ArchiveBox/pull/1241) experimental option that uses a separate SQLite3 Database (similar to the one ArchiveBox already uses for Snapshot metadata) to provide full-text search.

```bash
archivebox config --set SEARCH_BACKEND_ENGINE=sqlite

# add existing data to index by running update:
archivebox update --index-only

# test it out using the archivebox Web UI or CLI:
archivebox search 'some text to search'
```

You can also inspect the separate FTS database directly:

```bash
sqlite3 ./search.sqlite3

> SELECT snapshot_id, url FROM search_index
      WHERE search_index MATCH 'some text to search';
```

```bash
# optional advanced tuning:
archivebox config --set FTS_SEPARATE_DATABASE=True
archivebox config --set FTS_TOKENIZERS="porter unicode61 remove_diacritics 2"
```

- https://www.sqlite.org/fts5.html
- https://github.com/ArchiveBox/ArchiveBox/pull/1241

#### Pros

- No additional dependencies needed to install, SQLite3 is already available and used by ArchiveBox
- No long-running background search worker process needed, 0 idle resource use
- Supports advanced full-text search features like boolean operators, stemming, phrases, etc.
- Comparable speed and efficiency to `sonic` for most use-cases (much faster than `ripgrep`/`ugrep`)
- Durability and portability, SQLite is widely used and supported by every major platform on earth

#### Cons

- Not as thoroughly-tested by ArchiveBox team as our `sonic` backend
- Maintains a (compressed, but still potentially large) duplicate copy of all searchable text in `search.sqlite3` db
- Does not support searching binary files PDFs, eBooks, compressed archives, etc.
- Search indexing and querying must be performed on same server as ArchiveBox data (we don't yet support sending FTS5 queries to a remote server)

<br/>

---

<br/>

### Further Reading

- https://github.com/ArchiveBox/ArchiveBox/blob/dev/docker-compose.yml#:~:text=SEARCH_BACKEND_ENGINE
- https://plugins.archivebox.io/#search_backend_sonic
- https://plugins.archivebox.io/#search_backend_sqlite

* [#22 Original Issue where full-text search functionality was proposed](https://github.com/ArchiveBox/ArchiveBox/issues/22)
* [#543 + #570 Original PR where full-text search functionality was implemented](https://github.com/ArchiveBox/ArchiveBox/pull/543)
* [#956 Documentation: Document how search works](https://github.com/ArchiveBox/ArchiveBox/issues/956#issuecomment-1320587158)
* [#654 Support: Search Backend only searching admin Snapshot fields instead of archive content](https://github.com/ArchiveBox/ArchiveBox/issues/654)
* [#1087 Support: Help setting up full text search](https://github.com/ArchiveBox/ArchiveBox/issues/1087) 
* [#1091 Support: Help switching to ripgrep-all](https://github.com/ArchiveBox/ArchiveBox/issues/1091)
* [#1318 Troubleshooting: Search times out on v0.7.2 installed on Synology using Portainer](https://github.com/ArchiveBox/ArchiveBox/issues/1318)
* [#1333 + #1316 Text Search and Filters don't work at the same time in the web UI](https://github.com/ArchiveBox/ArchiveBox/pull/1333)
* [#1320 Troubleshooting: Sonic backend Error: ENDED authentication_failed doesn't contain protocol(NUMBER)](https://github.com/ArchiveBox/ArchiveBox/pull/1320)

- [#1139 Feature Request: Add AI-assisted summarization, tagging, search, and more using LLMs / RAG](https://github.com/ArchiveBox/ArchiveBox/issues/1139)
- [#1358 Django Admin general improvements: tree view, better filters, better sorting, custom pages, etc.](https://github.com/ArchiveBox/ArchiveBox/issues/1358)
