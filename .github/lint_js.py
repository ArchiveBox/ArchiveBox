"""Lint tracked scripts, including the JavaScript inside Django templates."""

import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def inline_scripts(source: str) -> str:
    # Preserve line numbers so diagnostics point back to the template. JSON
    # data and scripts supplied entirely by a template variable are not JS source.
    lines = ""
    for match in re.finditer(r"<script\b([^>]*)>(.*?)</script\s*>", source, re.I | re.S):
        attrs, body = match.groups()
        if "json" in attrs.lower() or not body.strip() or re.fullmatch(r"\s*{{[^{}]*}}\s*", body):
            continue
        lines += "\n" * (source.count("\n", 0, match.start(2)) - lines.count("\n")) + body + ";"
    return lines


with TemporaryDirectory(dir=".") as tmp:
    # These fragments run in their caller's scope, including lexical
    # variables defined before and after the include.
    fragments = {
        path.relative_to(root).as_posix(): path
        for root in (Path("archivebox/templates"), Path("archivebox/core/templates"))
        for path in [*root.rglob("*.js.html"), *root.glob("includes/search_stream.js")]
    }
    scripts = []
    paths = subprocess.check_output(["git", "ls-files", "-z"], text=True).split("\0")
    for name in paths:
        path = Path(name)
        if "/tests/fixtures/" in name or not path.is_file():
            continue
        if path in fragments.values() or name in {
            "archivebox/templates/static/jquery.min.js",
            "archivebox/templates/static/jquery-3.7.1.slim.min.js",
            "archivebox/templates/static/select2.min.js",
            "archivebox/core/templates/static/marked.umd.min.js",
        }:
            continue
        if re.search(r"\.[cm]?[jt]sx?$", name):
            scripts.append(name)
            continue
        if path.suffix != ".html":
            continue
        page = path.read_text()
        for include in ("static/preview_mode.html", "static/highlight.html"):
            if '{% include "' + include + '" %}' in page:
                page = page.replace('{% include "' + include + '" %}', (Path("archivebox/core/templates") / include).read_text())
        source = inline_scripts(page)
        for include, fragment in fragments.items():
            if include in source:
                source = source.replace('{% include "' + include + '" %}', fragment.read_text())
        if source:
            # Django's context is only available at render time. Keep the
            # surrounding JS expressions and block bodies visible to Oxlint.
            source = re.sub(r"{#.*?#}", "", source)
            source = re.sub(r"{{.*?}}", "__value", source)
            source = re.sub(r"{% if [^%]+%}([^{}\n]*?){% else %}([^{}\n]*?){% endif %}", r"(globalThis ? \1 : \2)", source)
            source = re.sub(r"{%.*?%}", "", source)
            target = Path(tmp, name + ".js")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
            scripts.append(str(target))

    raise SystemExit(
        subprocess.call(
            [
                "abxpkg",
                "--install",
                "--binproviders=env,pnpm",
                "--min-version=1.98.0",
                '--overrides={"pnpm":{"install_args":["oxlint@1.98.0"],"postinstall_scripts":true}}',
                "run",
                "oxlint",
                "--config",
                ".github/oxlintrc.json",
                "--deny-warnings",
                *scripts,
            ],
        ),
    )
