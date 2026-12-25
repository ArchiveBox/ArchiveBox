"""Assemble and verify this repository's static Pages site (standard library only)."""

import argparse
import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from html import escape, unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from marquee import render as render_marquee

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def replace_block(text, name, content):
    start, end = f"<!-- ARCHIVEBOX:{name} -->", f"<!-- /ARCHIVEBOX:{name} -->"
    pattern = re.escape(start) + r".*?" + re.escape(end)
    if re.search(pattern, text, re.DOTALL):
        return re.sub(
            pattern,
            lambda _: f"{start}\n{content}\n{end}",
            text,
            count=1,
            flags=re.DOTALL,
        )
    if text.count(start) != 1:
        raise ValueError(f"Expected one {name} placeholder")
    return text.replace(start, f"{start}\n{content}\n{end}", 1)


def render_metadata(text):
    """Keep product copy in native templates; render one consistent SEO block."""
    page = Page()
    page.feed(text)
    title = unescape(re.search(r"<title>(.*?)</title>", text, re.DOTALL)[1])
    meta = page.metadata
    description = meta.get("description", meta.get("og:description", ""))
    image = meta.get("og:image", meta.get("twitter:image", ""))
    if not description or not image or not page.canonical:
        raise ValueError("Each page needs a description, social image and canonical")
    values = {
        "description": description,
        "robots": "index,follow,max-image-preview:large",
        "theme-color": "#9b2854",
        "og:type": "website",
        "og:site_name": meta.get("og:site_name", "ArchiveBox"),
        "og:locale": meta.get("og:locale", "en_US"),
        "og:url": page.canonical,
        "og:title": title,
        "og:description": description,
        "og:image": image,
        "og:image:type": meta.get("og:image:type", "image/png"),
        "og:image:width": meta.get("og:image:width", "1200"),
        "og:image:height": meta.get("og:image:height", "630"),
        "og:image:alt": meta.get("og:image:alt", title),
        "twitter:card": "summary_large_image",
        "twitter:site": "@ArchiveBoxApp",
        "twitter:title": title,
        "twitter:description": description,
        "twitter:image": image,
        "twitter:image:alt": meta.get("og:image:alt", title),
    }

    def strip_managed_tag(match):
        tag = Page()
        tag.feed(match[0])
        if tag.canonicals or any(key in values for key in tag.metadata):
            return ""
        # System fonts are shared across sites, without a network font dependency.
        if "fonts.googleapis.com" in match[0] or "fonts.gstatic.com" in match[0]:
            return ""
        return match[0]

    text = re.sub(r"<(?:meta|link)\b[^>]*>", strip_managed_tag, text)
    text = re.sub(r"<title>.*?</title>", "", text, flags=re.DOTALL)
    tags = [
        f"<title>{escape(title)}</title>",
        f'<link rel="canonical" href="{escape(page.canonical, quote=True)}">',
    ]
    for key, value in values.items():
        attr = "property" if key.startswith("og:") else "name"
        tags.append(f'<meta {attr}="{key}" content="{escape(value, quote=True)}">')
    if "<!-- ARCHIVEBOX:METADATA -->" not in text:
        text = text.replace("</head>", "<!-- ARCHIVEBOX:METADATA -->\n</head>", 1)
    return replace_block(text, "METADATA", "\n".join(tags))


# A feature figure is a single image linking to that same gallery capture.
# Never remove surrounding copy/captions, marquee markup, or arbitrary images.
FEATURE_SHOT = re.compile(r'<figure class="card-shot">\s*<a href="(?P<href>[^"]+)">\s*<img\b(?P<image>[^>]+)>\s*</a>\s*</figure>')


def unavailable_gallery_paths(output, baseurl):
    manifest_path = output / "screenshots" / "build.json"
    if not manifest_path.is_file():
        return set()
    manifest = json.loads(manifest_path.read_text())
    base = "/" + baseurl.strip("/") if baseurl.strip("/") else ""
    return {
        f"{prefix}/screenshots/{filename}"
        for outcome in manifest.get("optional_recipe_captures", {}).values()
        if outcome["status"] == "unavailable"
        for view in outcome["views"]
        for profile in ("desktop", "tablet", "mobile")
        if (filename := f"{view}-{profile}.png") not in manifest["files"]
        for prefix in ("", base)
    }


def omit_unavailable_feature_shots(text, unavailable):
    def feature_shot(match):
        source = re.search(r'\ssrc="([^"]+)"', match["image"])
        if source is None:
            return match[0]
        link, image = (urlsplit(unescape(value)) for value in (match["href"], source[1]))
        if not (link.netloc or link.scheme or image.netloc or image.scheme) and link.path == image.path and image.path in unavailable:
            return ""
        return match[0]

    return FEATURE_SHOT.sub(feature_shot, text)


def render_homepage_metadata(output, config):
    # Each app has its own canonical URL. A common publisher ID connects them
    # without merging the apps or their translations into the main homepage.
    base = config["url"]
    organization = {
        "@type": "Organization",
        "@id": "https://archivebox.io/#organization",
        "name": "ArchiveBox",
        "url": "https://archivebox.io/",
        "logo": "https://archivebox.io/assets/icon.png",
        "sameAs": ["https://github.com/ArchiveBox", "https://x.com/ArchiveBoxApp", "https://www.linkedin.com/company/archivebox/"],
    }
    publisher = {"@id": organization["@id"]}
    website = {"@type": "WebSite", "@id": base + "#website", "url": base, "name": "ArchiveBox", "publisher": publisher}
    for path in (output / "index.html", *sorted(output.glob("??/index.html"))):
        text = path.read_text()
        # Keep the search and social titles in sync with the existing translation.
        title = "ArchiveBox — " + re.search(r'<p class="eyebrow">([^<]+)</p>', text)[1]
        text = text.replace("<title>ArchiveBox</title>", f"<title>{title}</title>")
        text = re.sub(r'((?:property="og:title"|name="twitter:title") content=")ArchiveBox"', rf'\g<1>{title}"', text)
        text = re.sub(r'content="ArchiveBox" (property="og:title"|name="twitter:title")', rf'content="{title}" \1', text)
        page = Page()
        page.feed(text)
        name = re.split(r" [·|] ", page.metadata["og:title"])[0]
        product = {"@type": "SoftwareApplication", "name": name}
        # Preserve any software-specific fields from the source, and replace
        # Jekyll's generic website block with the local page's metadata.
        for block in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', text, re.DOTALL):
            data = json.loads(block[1])
            if data.get("@graph", [{}])[0].get("@id") == organization["@id"]:
                data = data["@graph"][-1]
            if data.get("@type") == "SoftwareApplication":
                data.pop("@context", None)
                product.update(data)
            elif data.get("@type") != "WebSite":
                continue
            text = text.replace(block[0], "", 1)
        product.update(
            {
                "@id": base + "#application",
                "publisher": publisher,
                "url": page.canonical,
                "inLanguage": "en" if path.parent == output else path.parent.name,
                "description": page.metadata["description"],
            },
        )
        graph = {"@context": "https://schema.org", "@graph": [organization, website, product]}
        payload = json.dumps(graph, ensure_ascii=False).replace("<", "\\u003c")
        path.write_text(text.replace("</head>", f'<script type="application/ld+json">{payload}</script>\n</head>', 1))

        # The sections briefly had standalone URLs. Keep those bookmarks in
        # their original language, including deep links to individual install tabs.
        for section in ("features", "use-cases", "install", "configuration", "inputs-and-outputs", "layout-security", "background"):
            redirect = path.parent / section / "index.html"
            redirect.parent.mkdir(exist_ok=True)
            redirect.write_text(
                '<!doctype html><meta charset="utf-8">\n'
                f'<link rel="canonical" href="{escape(page.canonical)}">\n'
                f'<script>location.replace("../" + location.search + (location.hash || "#{section}"))</script>\n'
                f'<noscript><meta http-equiv="refresh" content="0;url=../#{section}"></noscript>\n'
                f'<a href="../#{section}">ArchiveBox</a>\n',
            )


def render(output, source=None, baseurl=""):
    config = json.loads((HERE / "site.json").read_text())
    output = output.resolve()
    if source:
        source = source.resolve()
        if output == source or output in source.parents or source in output.parents:
            raise ValueError("Build output must be separate from the source directory")
        if output == ROOT or output in ROOT.parents:
            raise ValueError("Build output must not replace a repository")
        if output.exists():
            shutil.rmtree(output)
        shutil.copytree(source, output)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    assets = output / "site-base"
    assets.mkdir(parents=True, exist_ok=True)
    has_marquee = render_marquee(output, baseurl, config.get("marquee_featured", []))
    common_assets = ["chrome.css", "chrome.js"] + (["marquee.css", "marquee.js"] if has_marquee else [])
    for name in common_assets:
        shutil.copyfile(HERE / "base" / name, assets / name)
    unavailable = unavailable_gallery_paths(output, baseurl)
    if unavailable:
        for homepage in (output / "index.html", *sorted(output.glob("*/index.html"))):
            text = homepage.read_text()
            filtered = omit_unavailable_feature_shots(text, unavailable)
            if filtered != text:
                homepage.write_text(filtered)
    for name in config["pages"]:
        page = output / name
        text = render_metadata(page.read_text())
        base = "../" * (len(Path(name).parts) - 1) or "./"
        header = (HERE / "base/header.html").read_text().replace("__SITE_NAME__", escape(config["name"]))
        header = header.replace("__SITE_NAV__", (HERE / "nav.html").read_text().strip())
        text = replace_block(text, "HEADER", header)
        for kind in ["FOOTER-START", "FOOTER-END"]:
            text = replace_block(text, kind, (HERE / "base" / f"{kind.lower()}.html").read_text().strip())
        text = text.replace("__SITE_BASE__", base).replace("__SITE_REVISION__", revision)
        resources = f'<link rel="stylesheet" href="{base}site-base/chrome.css?v={revision}">\n<script src="{base}site-base/chrome.js?v={revision}" defer></script>'
        if has_marquee and name == "index.html":
            resources += f'\n<link rel="stylesheet" href="{base}site-base/marquee.css?v={revision}">\n<script src="{base}site-base/marquee.js?v={revision}" defer></script>'
        if "<!-- ARCHIVEBOX:ASSETS -->" not in text:
            text = text.replace("</head>", "<!-- ARCHIVEBOX:ASSETS -->\n</head>", 1)
        text = replace_block(text, "ASSETS", resources)
        page.write_text(text)
    render_homepage_metadata(output, config)
    # Site build provenance is independent of all original screenshot manifests.
    provenance_path = output / "build.json"
    provenance = json.loads(provenance_path.read_text()) if provenance_path.exists() else {}
    provenance.update(
        revision=revision,
        generatedAt=datetime.now(UTC).isoformat(),
        site=config["url"],
    )
    provenance_path.write_text(json.dumps(provenance, indent=2) + "\n")
    (output / ".nojekyll").touch()
    verify(output, baseurl)
    print(f"Assembled {len(config['pages'])} pages at {output} from {revision}")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.metadata = {}
        self.canonical = ""
        self.resources = []
        self.headers = self.footers = self.canonicals = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            for key in ["name", "property"]:
                if attrs.get(key):
                    self.metadata[attrs[key]] = attrs.get("content", "")
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonical = attrs["href"]
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        classes = attrs.get("class", "").split()
        self.headers += "abx-header" in classes
        self.footers += "abx-footer" in classes
        self.canonicals += tag == "link" and attrs.get("rel") == "canonical"
        if tag in ["img", "script"] and attrs.get("src"):
            self.resources.append(attrs["src"])
        if tag == "link" and attrs.get("rel") in [
            "stylesheet",
            "icon",
            "apple-touch-icon",
        ]:
            self.resources.append(attrs["href"])


def verify(output, baseurl=""):
    config = json.loads((HERE / "site.json").read_text())
    output = output.resolve()
    prefix = "/" + baseurl.strip("/") if baseurl.strip("/") else ""
    for name in config["pages"]:
        path = output / name
        text = path.read_text()
        page = Page()
        page.feed(text)
        if (page.headers, page.footers, page.canonicals) != (1, 1, 1):
            raise ValueError(f"{name}: expected exactly one shared header, footer and canonical")
        if "__SITE_" in text:
            raise ValueError(f"{name}: unresolved site placeholder")
        for resource in page.resources:
            url = urlsplit(resource)
            if url.scheme or url.netloc or not url.path:
                continue
            resource_path = unquote(url.path)
            if prefix and resource_path.startswith(prefix + "/"):
                resource_path = resource_path[len(prefix) :]
            local = (output / resource_path.lstrip("/") if resource_path.startswith("/") else path.parent / resource_path).resolve()
            if not local.is_relative_to(output) or not local.is_file():
                raise ValueError(f"{name}: missing local resource {resource}")
        for asset in ["chrome.css", "chrome.js"]:
            if (output / "site-base" / asset).read_bytes() != (HERE / "base" / asset).read_bytes():
                raise ValueError(f"{name}: stale common asset {asset}")
    print(f"Verified shared layout and local resources for {len(config['pages'])} pages")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["render", "verify"])
    parser.add_argument("output", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--baseurl", default="")
    args = parser.parse_args()
    if args.command == "render":
        render(args.output, args.source, args.baseurl)
    else:
        verify(args.output, args.baseurl)
