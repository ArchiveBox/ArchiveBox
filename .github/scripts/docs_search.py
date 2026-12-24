"""Publish only the default manual in the Read the Docs sitemap."""

import json
import os
import re
from html import escape
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen


def publish(directory, version):
    # The default follows stable releases. "latest" builds main, which can be
    # ahead of the published package. Branches, PRs and RCs never need an API call.
    current = False
    if re.fullmatch(r"v\d+\.\d+\.\d+", version):
        with urlopen("https://app.readthedocs.org/api/v3/projects/archivebox/", timeout=15) as response:
            current = version == json.load(response)["default_version"]

    urls = []
    for path in sorted(directory.rglob("*.html")):
        relative = path.relative_to(directory).as_posix()
        if relative.startswith(("_static/", "_downloads/")):
            continue
        # Keep version-specific instructions reachable by bookmark. Do not
        # redirect a reader following an old release's installation instructions.
        tag = '<meta name="robots" content="noindex">'
        if current and relative not in {"README.html", "genindex.html", "search.html", "py-modindex.html"}:
            if path.name == "index.html":
                relative = relative.removesuffix("index.html")
            url = f"https://docs.archivebox.io/{version}/{quote(relative)}"
            urls.append(url)
            tag = f'<link rel="canonical" href="{escape(url)}">'
        html = path.read_text()
        if "</head>" not in html:
            raise ValueError(f"Missing HTML head in {path}")
        path.write_text(html.replace("</head>", f"{tag}\n</head>", 1))

    # Read the Docs serves the default version's file at /sitemap.xml.
    if current:
        if not urls:
            raise ValueError("No published documentation found")
        entries = "".join(f"  <url><loc>{escape(url)}</loc></url>\n" for url in urls)
        (directory / "sitemap.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + entries
            + "</urlset>\n",
        )


if __name__ == "__main__":
    publish(Path(os.environ["READTHEDOCS_OUTPUT"]) / "html", os.environ["READTHEDOCS_VERSION"])
