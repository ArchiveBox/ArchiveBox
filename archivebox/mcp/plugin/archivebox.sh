#!/bin/sh
set -eu

# GUI clients filter the shell environment. Keep connections and an optional
# local collection link outside the plugin cache so updates preserve them.
config="$HOME/.config/archivebox/mcp"
export PATH="$config:$PATH:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin"
data_dir=${ARCHIVEBOX_DATA_DIR:-"$config/data"}

# ArchiveBox binds the collection at import time. Never default to the chat's
# working directory, or enable local Python execution for remote-only users.
if [ -z "${ARCHIVEBOX_DATA_DIR:-}" ] && [ ! -L "$data_dir" ] && [ ! -e "$data_dir" ]; then
    mkdir -p "$config"
    cd "$config"
    exec "${ARCHIVEBOX_BINARY:-archivebox}" mcp --remote
fi
case "$data_dir" in
    /*) ;;
    *) echo "Set ARCHIVEBOX_DATA_DIR to an absolute path." >&2; exit 1 ;;
esac
if [ ! -d "$data_dir/archive" ] || { [ ! -f "$data_dir/ArchiveBox.conf" ] && [ ! -f "$data_dir/index.sqlite3" ]; }; then
    echo "Select an initialized ArchiveBox collection with ARCHIVEBOX_DATA_DIR: $data_dir" >&2
    exit 1
fi
cd "$data_dir"
exec "${ARCHIVEBOX_BINARY:-archivebox}" mcp
