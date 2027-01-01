#!/usr/bin/env python3
"""This is the entrypoint for python -m archivebox ..."""

__package__ = "archivebox"

import archivebox  # noqa # make sure monkey patches are applied before anything else
import sys


ASCII_LOGO_MINI = r"""
     _             _     _           ____
    / \   _ __ ___| |__ (_)_   _____| __ )  _____  __
   / _ \ | '__/ __| '_ \| \ \ / / _ \  _ \ / _ \ \/ /
  / ___ \| | | (__| | | | |\ V /  __/ |_) | (_) >  <
 /_/   \_\_|  \___|_| |_|_| \_/ \___|____/ \___/_/\_\
"""


def main():
    # Keep privilege and encoding checks in archivebox.__init__ for every
    # invocation. Only load the command parser when we have work for it.
    args = sys.argv[1:]
    if args in (["--version"], ["-v"], ["version", "-q"], ["version", "--quiet"]):
        from .config.version import VERSION

        print(VERSION)
        return

    from .cli import main as run_cli

    # Importing cli consumes global flags such as --init before Click parses the subcommand.
    run_cli()


if __name__ == "__main__":
    main()
