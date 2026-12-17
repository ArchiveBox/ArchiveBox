#!/usr/bin/env python3

"""Search snapshots or backfill indexes with --reindex."""

__package__ = "archivebox.cli"
__command__ = "archivebox search"

from archivebox.cli.archivebox_list import main


if __name__ == "__main__":
    main()
