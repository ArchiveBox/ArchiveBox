from __future__ import annotations

import json
import sqlite3
from json import decoder

from django_sqlite_backend.base import DatabaseWrapper as SQLiteDatabaseWrapper


def _search_regex(text, pattern, ignore_case):
    # SQLite progress handlers cannot interrupt Python's re.search inside
    # a single SQL function. Bound each match, including in immediate rules.
    import regex

    if text is None:
        return None
    return regex.search(pattern, text, regex.I if ignore_case else 0, timeout=0.1) is not None


def _has_saved_output(manifest):
    """Match the icon EXISTS query without parsing unneeded manifest entries.

    JSONField's database constraint already validates the complete JSON. Decode
    keys and skip only excluded values; an opening brace establishes object
    metadata for the first real file without decoding the rest of the document.
    """
    if manifest == "{}":
        return None  # Legacy results may instead have only an output_str path.
    if not manifest:
        return False
    index = 0
    while manifest[index] in " \t\r\n":
        index += 1
    if manifest[index] != "{":
        value = json.loads(manifest)
        return isinstance(value, list) and any(isinstance(item, dict) for item in value)
    index += 1
    decode = None
    while True:
        while manifest[index] in " \t\r\n,":
            index += 1
        if manifest[index] == "}":
            return False
        # A key is always a string, so read it directly. Only excluded entries
        # need a general JSON decoder to skip their values.
        key, index = getattr(decoder, "scanstring")(manifest, index + 1)
        while manifest[index] in " \t\r\n:":
            index += 1
        if manifest[index] == "{" and not key.lower().endswith((".pid", ".log", ".sh")):
            return True
        if decode is None:
            decode = json.JSONDecoder().raw_decode
        _value, index = decode(manifest, index)


def _saved_output_prefix(connection, rowid):
    # A responses manifest can occupy thousands of overflow pages. Read one
    # bounded prefix in the same SQLite read transaction as the outer query.
    # The JSON constraint guarantees a complete document, so a decisive first
    # key is sufficient even when its metadata extends beyond this prefix.
    try:
        with connection.blobopen("core_archiveresult", "output_files", rowid, readonly=True) as source:
            return _has_saved_output(source.read(1024).decode("utf-8"))
    except (IndexError, ValueError, sqlite3.Error):
        # A split key, UTF-8 character or long excluded entry is inconclusive.
        # NULL asks SQLite to evaluate the full predicate for that row.
        return None


class DatabaseWrapper(SQLiteDatabaseWrapper):
    def create_connection(self, conn_params):
        from archivebox.core.domain_grouping import domain_authority_from_key, domain_key_from_url, domain_label_from_key

        conn = super().create_connection(conn_params)
        conn.create_function("archivebox_domain_authority", 1, domain_authority_from_key, deterministic=True)
        conn.create_function("archivebox_domain_label", 1, domain_label_from_key, deterministic=True)
        conn.create_function("archivebox_reversed_domain", 1, domain_key_from_url, deterministic=True)
        conn.create_function("archivebox_search_regex", 3, _search_regex, deterministic=True)
        conn.create_function("archivebox_has_saved_output", 1, _has_saved_output, deterministic=True)
        conn.create_function("archivebox_saved_output_prefix", 1, lambda rowid: _saved_output_prefix(conn, rowid))
        return conn
