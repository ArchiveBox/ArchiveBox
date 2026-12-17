#!/usr/bin/env bash
set -Eeuo pipefail

test "$RUNNER_OS/$RUNNER_ARCH" = Linux/X64
# The lock already records a hashed wheel for this matrix. Resolving the same
# version via the release manifest adds network work before any test can run.
requirement=$(python - <<'PYTHON'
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
)

# Lime and Lemon mount the verified wheel's binaries read-only. A new lock
# must take the original hash-checked install path until its wheel is staged.
digest=${requirement##*--hash=sha256:}
uv_bin="/opt/runner-cache/ci-uv/$digest"
if [[ ! $digest =~ ^[0-9a-f]{64}$ || ! -x "$uv_bin/uv" || ! -x "$uv_bin/uvx" ]]; then
  echo "$requirement" > "$RUNNER_TEMP/ci-uv-requirements.txt"
  python -m pip install --disable-pip-version-check --no-index --no-deps --ignore-installed --require-hashes \
    --prefix "$RUNNER_TEMP/ci-uv" --requirement "$RUNNER_TEMP/ci-uv-requirements.txt"
  uv_bin="$RUNNER_TEMP/ci-uv/bin"
fi
"$uv_bin/uv" --version
"$uv_bin/uvx" --version
echo "$uv_bin" >> "$GITHUB_PATH"
