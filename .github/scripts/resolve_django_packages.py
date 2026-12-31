"""Refresh ArchiveBox's Django dependencies for one CI run."""

import re
import subprocess
import sys
import tomllib
from pathlib import Path

project = Path("pyproject.toml")
source = project.read_text()
config = tomllib.loads(source)
heads = dict(line.split() for line in Path(sys.argv[1]).read_text().splitlines())
upgrades = []
for requirement in config["project"]["dependencies"]:
    name = re.split(r"[^a-zA-Z0-9_.-]", requirement, maxsplit=1)[0]
    if not name.startswith("django-"):
        continue
    if name not in heads:
        if "github.com/ArchiveBox/" in requirement or name in config["tool"]["uv"]["exclude-newer-package"]:
            raise ValueError(f"No main branch found for {name}")
        continue
    # Keep the existing disconnect UI until the last-ping change is adopted.
    # A subsequent dependency update resumes normal main-branch tracking.
    if name == "django-live-progress" and "/9eccc93aaa0e" in requirement:
        continue
    # Only switch to the registry once we have verified ownership and declared
    # the package there. An unrelated PyPI upload can claim an unused name.
    if " @ " not in requirement:
        upgrades.extend(["--upgrade-package", name])
        print(f"{name} from PyPI")
        continue
    sha = heads[name]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError(f"Invalid revision for {name}")
    pin = f"{name} @ https://github.com/ArchiveBox/{name}/archive/{sha}.tar.gz"
    print(pin)
    # Replace the URL in any matching uv override as well as the direct requirement.
    source = source.replace(f'"{requirement}"', f'"{pin}"')

project.write_text(source)
subprocess.run(["uv", "lock", "--no-sources", "--python", sys.executable, *upgrades], check=True)
