"""Export choices shared by CLI option parsing and the web views before Django starts."""

RECORD_FORMATS = {"jsonl": "application/x-ndjson", "json": "application/json", "csv": "text/csv", "tsv": "text/tab-separated-values"}
METADATA_FORMATS = {"rss": "application/rss+xml", "csv": RECORD_FORMATS["csv"], "jsonl": RECORD_FORMATS["jsonl"], "txt": "text/plain"}
ARCHIVE_FILES = {"html_zip": "site.zip", "wacz": "site.wacz"}
ARCHIVE_FORMATS = (*ARCHIVE_FILES, "html")
# HTML on disk requires a server destination. The URL text list is
# available directly but has no entry in the download menu.
EXPORT_FORMATS = (*(key for key in METADATA_FORMATS if key != "txt"), *ARCHIVE_FILES)
MAX_ARCHIVE_BYTES = 4 * 1024**3
SNAPSHOT_LIST_CHUNK_SIZE = 500
