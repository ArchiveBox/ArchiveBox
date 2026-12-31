"""Pin this CI run to the main branches of ArchiveBox's Django dependencies."""

import re
import sys
import tomllib
from pathlib import Path

project = Path("pyproject.toml")
source = project.read_text()
config = tomllib.loads(source)
heads = dict(line.split() for line in Path(sys.argv[1]).read_text().splitlines())
pins = []
for requirement in config["project"]["dependencies"]:
    name = re.split(r"[ @>=]", requirement)[0]
    if not name.startswith("django-"):
        continue
    if name not in heads:
        if "github.com/ArchiveBox/" in requirement or name in config["tool"]["uv"]["exclude-newer-package"]:
            raise ValueError(f"No main branch found for {name}")
        continue
    sha = heads[name]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError(f"Invalid revision for {name}")
    pin = f"{name} @ https://github.com/ArchiveBox/{name}/archive/{sha}.tar.gz"
    print(pin)
    source = source.replace(f'"{requirement}"', f'"{pin}"')
    pins.append(pin)

# A sibling can declare an older direct URL (abxconfig does). Give uv
# one URL for each library throughout the entire dependency graph.
overrides = "\n".join(f'    "{pin}",' for pin in pins)
project.write_text(source.replace("[tool.uv]\n", f"[tool.uv]\noverride-dependencies = [\n{overrides}\n]\n"))
