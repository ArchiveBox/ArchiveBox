"""Collection commands contributed by installed plugins."""

import rich_click as click

from archivebox.plugins.discovery import plugin_modules


@click.group()
def main():
    """Run a plugin's collection commands."""


for name, module in plugin_modules("cli"):
    main.add_command(module.cli, name=name)
