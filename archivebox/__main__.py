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
    if args == ["version"]:
        from .config.version import read_version_report

        if report := read_version_report():
            sys.stdout.write(report)
            return

    from .cli import main as run_cli

    run_cli(args=args)


if __name__ == "__main__":
    main()
