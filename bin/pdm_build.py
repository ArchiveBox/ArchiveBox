from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import tomllib
from importlib.metadata import distributions
from pathlib import Path

from pdm.backend.hooks import Context


def _current_commit(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None

    commit_hash = result.stdout.strip()
    return commit_hash if re.fullmatch(r"[0-9a-f]{40}", commit_hash) else None


def _bundle_django_packages(context: Context) -> None:
    # PyPI rejects direct URLs. uv builds the wheel from this sdist, so both
    # artifacts use the same files while editable installs keep the GitHub URLs.
    dependencies = context.config.metadata["dependencies"]
    urls = {dep for dep in dependencies if dep.startswith("django-") and " @ https://github.com/ArchiveBox/" in dep}
    if not urls:
        return

    with (context.root / "uv.lock").open("rb") as lock:
        hashes = {pkg["source"]["url"]: pkg["sdist"]["hash"] for pkg in tomllib.load(lock)["package"] if "url" in pkg["source"]}
    bundled = {dep.split(" @ ")[0] for dep in urls}
    requirements = [f"{dep} --hash={hashes[dep.split(' @ ')[1]]}" for dep in sorted(urls)]
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            ["uv", "pip", "install", "--no-deps", "--require-hashes", "--target", tmp, "-r", "-"],
            input="\n".join(requirements),
            text=True,
            check=True,
        )
        # Only the import packages belong in ArchiveBox's wheel. Preserve their
        # licenses and runtime requirements without installing nested dist-info.
        dependencies[:] = [dep for dep in dependencies if dep not in urls]
        for dist in sorted(distributions(path=[tmp]), key=lambda d: d.name):
            package = dist.name.replace("-", "_")
            target = context.ensure_build_dir() / package
            shutil.copytree(Path(tmp) / package, target)
            shutil.copyfile(next(Path(tmp).glob(f"{package}-*.dist-info/licenses/LICENSE")), target / "LICENSE")
            context.config.data["tool"]["pdm"]["build"]["includes"].append(f"{package}/")
            # Siblings may declare older URLs or version ranges. Requiring
            # them again would install a second copy over the bundled code.
            for dep in dist.requires or []:
                name = re.split(r"[^a-zA-Z0-9_.-]", dep, maxsplit=1)[0].lower().replace("_", "-")
                if name not in bundled and dep not in dependencies:
                    dependencies.append(dep)


def pdm_build_update_files(context: Context, files: dict[str, Path]) -> None:
    if context.target == "sdist":
        _bundle_django_packages(context)

    commit_hash = _current_commit(context.root)
    if not commit_hash:
        return

    dst = context.ensure_build_dir() / "archivebox" / "COMMIT_SHA"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(f"{commit_hash}\n", encoding="utf-8")
    files["archivebox/COMMIT_SHA"] = dst
