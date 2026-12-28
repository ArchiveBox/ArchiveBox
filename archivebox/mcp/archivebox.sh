#!/bin/sh
set -eu
umask 077

# Both desktops launch with a minimal PATH. Keep the runtime outside the
# marketplace cache so updates and concurrent clients can share it.
root=$(cd "$(dirname "$0")" && pwd)
config="$HOME/.config/archivebox/mcp"
data_dir=${ARCHIVEBOX_DATA_DIR:-"$config/data"}
mkdir -p "$config"
cd "$config"
# Read-only desktop mode excludes local tools, including the Python shell.
case "${ARCHIVEBOX_MCP_READ_ONLY:-}" in
    [Tt][Rr][Uu][Ee]|1) data_dir= ;;
esac
if [ -n "$data_dir" ] && { [ -n "${ARCHIVEBOX_DATA_DIR:-}" ] || [ -L "$data_dir" ] || [ -e "$data_dir" ]; }; then
    case "$data_dir" in
        /*) ;;
        *) echo "Set ARCHIVEBOX_DATA_DIR to an absolute path." >&2; exit 1 ;;
    esac
    if [ ! -d "$data_dir/archive" ] || { [ ! -f "$data_dir/ArchiveBox.conf" ] && [ ! -f "$data_dir/index.sqlite3" ]; }; then
        echo "Select an initialized ArchiveBox collection: $data_dir" >&2
        exit 1
    fi
    cd "$data_dir"
    # Explicit --local also makes older CLI builds without the key check
    # reject startup. Developers can select a checkout with ARCHIVEBOX_BINARY.
    if [ -n "${ARCHIVEBOX_BINARY:-}" ]; then exec "$ARCHIVEBOX_BINARY" mcp --local; fi
else
    data_dir=
fi

version=0.14.0
runtime="$config/runtime"
uv="$runtime/uv-$version"
if [ ! -x "$uv" ]; then
    case "$(uname -s)-$(uname -m)" in
        Darwin-arm64) target=aarch64-apple-darwin; digest=9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1 ;;
        Darwin-x86_64) target=x86_64-apple-darwin; digest=07fdb9ee2c47f75a690aa112499a47795d16f4d4c6003e1fb039d129a7f75f45 ;;
        Linux-aarch64) target=aarch64-unknown-linux-gnu; digest=8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef ;;
        Linux-x86_64) target=x86_64-unknown-linux-gnu; digest=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9 ;;
        *) echo 'Unsupported ArchiveBox desktop platform' >&2; exit 1 ;;
    esac
    # Verify the official release before unpacking. Publish only a complete
    # executable, even when ChatGPT and Claude start for the first time together.
    mkdir -p "$runtime"
    tmp=$(mktemp -d "$runtime/download.XXXXXXXX")
    trap 'rm -rf "$tmp"' EXIT
    curl -fsSL --proto '=https' "https://github.com/astral-sh/uv/releases/download/$version/uv-$target.tar.gz" -o "$tmp/uv.tar.gz"
    if command -v sha256sum >/dev/null; then checksum=sha256sum; else checksum='shasum -a 256'; fi
    printf '%s  %s\n' "$digest" "$tmp/uv.tar.gz" | $checksum -c - >&2
    tar -xzf "$tmp/uv.tar.gz" -C "$tmp" "uv-$target/uv"
    mv "$tmp/uv-$target/uv" "$uv"
    rm -rf "$tmp"
    trap - EXIT
fi

# Only local collections need the full application.
# Remote connections start directly from the MCP source shipped in the plugin.
export UV_PYTHON_INSTALL_DIR="$runtime/python" UV_CACHE_DIR="$runtime/cache"
export UV="$uv" UV_NO_CONFIG=1 UV_MANAGED_PYTHON=1 UV_PYTHON=3.13
if [ -n "$data_dir" ]; then
    exec "$uv" tool run --prerelease explicit --from 'archivebox @ https://github.com/ArchiveBox/ArchiveBox/archive/refs/heads/dev.tar.gz' archivebox mcp --local
fi
unset ARCHIVEBOX_API_KEY
exec "$uv" run --no-project --with click==8.5.1 --with requests==2.34.2 python -B "$root/server.py"
