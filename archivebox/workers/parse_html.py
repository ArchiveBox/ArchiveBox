"""Stream an early page through the installed hook without rewriting urls.jsonl."""

import sys
from pathlib import Path

from abx_plugins.plugins.base.utils import emit_snapshot_record


class Links(set[str]):
    # The hook normally sorts the complete set before emitting records.
    def add(self, url: str) -> None:
        if url not in self:
            super().add(url)
            emit_snapshot_record({"url": url})


if __name__ == "__main__":
    from abx_plugins.plugins.parse_html_urls.on_Snapshot__70_parse_html_urls import extract_urls_from_reader, resolve_root_url

    with Path(sys.argv[1]).open(encoding="utf-8", errors="replace") as source:
        extract_urls_from_reader(source, root_url=resolve_root_url(sys.argv[2]), urls_found=Links())
