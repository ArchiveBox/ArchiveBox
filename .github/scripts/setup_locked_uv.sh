#!/usr/bin/env bash
set -Eeuo pipefail

test "$RUNNER_OS/$RUNNER_ARCH" = Linux/X64
# The lock already records a hashed wheel for this matrix. Resolving the same
# version via the release manifest adds network work before any test can run.
python - <<'PYTHON' > "$RUNNER_TEMP/ci-uv-requirements.txt"
import tomllib
from urllib.parse import urlsplit

with open("uv.lock", "rb") as lock:
    uv = next(pkg for pkg in tomllib.load(lock)["package"] if pkg["name"] == "uv")
wheel, = [
    wheel for wheel in uv["wheels"]
    if "-manylinux" in urlsplit(wheel["url"]).path and urlsplit(wheel["url"]).path.endswith("_x86_64.whl")
]
print(f'uv @ {wheel["url"]} --hash={wheel["hash"]}')
PYTHON
python -m pip install --disable-pip-version-check --no-index --no-deps --ignore-installed --require-hashes \
  --prefix "$RUNNER_TEMP/ci-uv" --requirement "$RUNNER_TEMP/ci-uv-requirements.txt"

uv_bin="$RUNNER_TEMP/ci-uv/bin"
"$uv_bin/uv" --version
"$uv_bin/uvx" --version
echo "$uv_bin" >> "$GITHUB_PATH"
