"""Point Read the Docs mirrors at the corresponding pages on archivebox.io."""

import json
import os
import re
from html import escape
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen
from xml.etree import ElementTree


def publish(directory, version):
    # The main site builds dev and the current stable release. Branch previews
    # follow dev, while tagged manuals keep the stable version's URL structure.
    target = "dev"
    published = None
    if re.fullmatch(r"v\d+\.\d+\.\d+", version):
        with urlopen("https://app.readthedocs.org/api/v3/projects/archivebox/", timeout=15) as response:
            target = json.load(response)["default_version"]
        if version != target:
            # Older releases include modules that have since been removed.
            # Check the published paths once instead of linking to missing pages.
            with urlopen("https://archivebox.io/sitemap.xml", timeout=15) as response:
                published = {loc.text for loc in ElementTree.parse(response).iterfind(".//{*}loc")}

    urls = []
    for path in sorted(directory.rglob("*.html")):
        relative = path.relative_to(directory).as_posix()
        if relative.startswith(("_static/", "_downloads/")):
            continue
        if path.name == "index.html":
            relative = relative.removesuffix("index.html")
        if published is not None:
            # Early manuals built from the repo root, one level above docs/.
            relative = relative.removeprefix("docs/")
        url = f"https://archivebox.io/docs/{target}/{quote(relative)}"
        if published is not None and url not in published:
            url = f"https://archivebox.io/docs/dev/{quote(relative)}"
            if url not in published and relative.startswith("apidocs/"):
                url = f"https://archivebox.io/docs/{target}/apidocs/"
            if url not in published:
                raise ValueError(f"No published manual page for {relative}")

        tags = f'<link rel="canonical" href="{escape(url)}">'
        if version != target or relative in {"README.html", "genindex.html", "search.html", "py-modindex.html"}:
            tags += '\n<meta name="robots" content="noindex">'
        else:
            urls.append(url)

        head, end, body = path.read_text().partition("</head>")
        if not end:
            raise ValueError(f"Missing HTML head in {path}")
        # A Sphinx theme or a repeated post-build may already supply a canonical.
        # Only change head metadata, leaving examples in the manual untouched.
        head = re.sub(r"""<link\b[^>]*\srel=["']canonical["'][^>]*>\n?""", "", head, flags=re.I)
        head = head.replace('<meta name="robots" content="noindex">\n', "")
        path.write_text(f"{head}{tags}\n{end}{body}")

    # Read the Docs serves the default version's file at /sitemap.xml.
    if version == target and version != "dev":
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
