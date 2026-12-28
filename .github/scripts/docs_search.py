"""Point Read the Docs mirrors at the corresponding pages on archivebox.io."""

import json
import os
import re
import sys
from html import escape
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen
from xml.etree import ElementTree


def prepare(directory):
    # Immutable releases used a different spelling. Normalize the temporary
    # source tree before Sphinx builds the search index and object inventory.
    old = directory / "Setting-Up-Storage.md"
    if old.name not in {p.name for p in directory.iterdir()}:
        return
    old.rename(directory / "Setting-up-Storage.md")
    for path in [*directory.glob("*.md"), *directory.glob("*.rst")]:
        source = path.read_text()
        updated = source.replace("Setting-Up-Storage", "Setting-up-Storage").replace("# Setting Up ", "# Setting up ")
        updated = re.sub(
            r"https://docs\.archivebox\.io/(?:dev|page)/(apidocs/[\w./-]+)\.html",
            lambda match: "https://archivebox.io/docs/dev/" + match[1].removesuffix("/index") + "/",
            updated,
        )
        if source != updated:
            path.write_text(updated)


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
    for path in sorted(directory.rglob("index.html")):
        relative = path.relative_to(directory).as_posix().removesuffix("index.html")
        if relative.startswith(("_static/", "_downloads/")):
            continue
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
        if version != target or relative in {"README/", "genindex/", "search/", "py-modindex/"}:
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

        # Older Sphinx configs emitted bare HTML links relative to the manual
        # root. Only rewrite actual page links, never code samples or downloads.
        def local_link(match):
            page = directory / match[1]
            if not (page / "index.html").is_file():
                return match[0]
            return 'href="' + quote(os.path.relpath(page, path.parent)) + "/"

        body = re.sub(r'href="([\w.-]+)\.html(?=["#?])', local_link, body)
        path.write_text(f"{head}{tags}\n{end}{body}")

        # Keep bookmarks on their original release, including query and hash.
        if path.parent == directory:
            continue
        name = path.parent.name
        for alias in {name, name.replace("Setting-up-Storage", "Setting-Up-Storage")}:
            dest = quote(name) + "/"
            (path.parent.parent / (alias + ".html")).write_text(
                f"<!doctype html><html><head><title>{escape(name)}</title>{tags}"
                f'<script>location.replace("{dest}"+location.search+location.hash)</script>'
                f'<noscript><meta http-equiv="refresh" content="0;url={dest}"></noscript>'
                f'</head><body><a href="{dest}">{escape(name)}</a></body></html>',
            )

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
    if sys.argv[1:2] == ["--prepare"]:
        prepare(Path(sys.argv[2]))
    else:
        publish(Path(os.environ["READTHEDOCS_OUTPUT"]) / "html", os.environ["READTHEDOCS_VERSION"])
