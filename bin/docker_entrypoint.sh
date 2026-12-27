#!/bin/bash

# This Docker ENTRYPOINT script is called by `docker run archivebox ...` or `docker compose run archivebox ...`.
# It takes a CMD as $* shell arguments and runs it following these setup steps:

# - Set the archivebox user to match the existing /data owner when possible
#     1. use explicit PUID/PGID overrides when provided
#     2. otherwise use the first non-root owner detected from collection files
#     3. fall back to the image's default archivebox uid/gid when /data is root-owned
# - Create a new /data dir if necessary and set the correct ownership on it
# - Create a new /browsers dir if necessary and set the correct ownership on it
# - Check whether we're running inside QEMU emulation and show a warning if so.
# - Check that enough free space is available on / and /data
# - Drop down to archivebox user permissions and execute passed CMD command.

# Bash Environment Setup
# http://redsymbol.net/articles/unofficial-bash-strict-mode/
# https://www.gnu.org/software/bash/manual/html_node/The-Set-Builtin.html
shopt -s nullglob
set -o errexit
set -o errtrace
set -o pipefail
# Prevent crashed browser/subprocess core dumps from filling snapshot folders.
ulimit -c 0 >/dev/null 2>&1 || true

# Load global invariants (set by Dockerfile during image build time, not intended to be customized by users at runtime)
export DATA_DIR="${DATA_DIR:-/data}"
export CONFIG_DIR="${CONFIG_DIR:-/opt/archivebox}"
export TMP_DIR="${TMP_DIR:-/tmp/archivebox}"
export ABXPKG_LIB_DIR="${ABXPKG_LIB_DIR:-/opt/archivebox/lib}"
export ARCHIVEBOX_USER="${ARCHIVEBOX_USER:-archivebox}"
export PERSONAS_DIR="${PERSONAS_DIR:-$DATA_DIR/personas}"
export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$ABXPKG_LIB_DIR/playwright/cache}"
# Docker expands ENV at build time. Relocate its defaults with TMP_DIR,
# while keeping explicit home and XDG mounts intact.
if [[ "${HOME:-}" == /tmp/archivebox/home ]]; then HOME="$TMP_DIR/home"; fi
if [[ "${XDG_CONFIG_HOME:-}" == /tmp/archivebox/home/.config ]]; then XDG_CONFIG_HOME="$HOME/.config"; fi
if [[ "${XDG_CACHE_HOME:-}" == /tmp/archivebox/cache ]]; then XDG_CACHE_HOME="$TMP_DIR/cache"; fi
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-$TMP_DIR/cache}"
export ABXBUS_CACHE_DIR="${ABXBUS_CACHE_DIR:-$XDG_CACHE_HOME/abxbus}"
# docker exec bypasses this entrypoint. A root uv invocation can populate
# XDG_CACHE_HOME/uv during startup, leaving files the server cannot open.
export UV_CACHE_DIR="${UV_CACHE_DIR:-$TMP_DIR/uv}"

# Global default uid/gid used when /data is empty or root-owned. PUID/PGID may
# override the detected values for mounts with fixed server-side identities.
export DEFAULT_ARCHIVEBOX_UID="${DEFAULT_ARCHIVEBOX_UID:-911}"
export DEFAULT_ARCHIVEBOX_GID="${DEFAULT_ARCHIVEBOX_GID:-911}"

detect_data_owner() {
    local path uid gid
    for path in "$DATA_DIR/ArchiveBox.conf" "$DATA_DIR/index.sqlite3" "$DATA_DIR/logs" "$DATA_DIR/archive" "$DATA_DIR"; do
        if [[ -e "$path" ]]; then
            uid="$(stat -c '%u' "$path" 2>/dev/null || echo "$DEFAULT_ARCHIVEBOX_UID")"
            gid="$(stat -c '%g' "$path" 2>/dev/null || echo "$DEFAULT_ARCHIVEBOX_GID")"
            if [[ "$uid" != "0" ]]; then
                echo "$uid:$gid"
                return
            fi
        fi
    done
    echo "$DEFAULT_ARCHIVEBOX_UID:$DEFAULT_ARCHIVEBOX_GID"
}

export DETECTED_OWNER="$(detect_data_owner)"
export DETECTED_UID="${DETECTED_OWNER%%:*}"
export DETECTED_GID="${DETECTED_OWNER##*:}"
export TARGET_UID="${PUID:-$DETECTED_UID}"
export TARGET_GID="${PGID:-$DETECTED_GID}"

if [[ ! "$TARGET_UID" =~ ^[0-9]+$ || ! "$TARGET_GID" =~ ^[0-9]+$ ]]; then
    echo -e "\n[X] Error: PUID and PGID must be numeric when set (got PUID=${PUID:-unset} PGID=${PGID:-unset})." > /dev/stderr
    exit 3
fi

# The entrypoint needs root for mount preparation, but ArchiveBox and Chrome
# must always run as a non-root user. Ignore PUID=0 injected by rootless
# runtimes/providers and retain the detected/default non-root UID instead.
# GID 0 remains valid for group-writable mounts.
if [[ "$TARGET_UID" == "0" ]]; then
    export TARGET_UID="$DETECTED_UID"
fi

if (( EUID == 0 )); then
    # Root is only used for startup permission repair. ArchiveBox/Chrome run as
    # the existing collection owner, or as the image default user for root-owned
    # /data, so application code never needs to know about Docker uid mapping.
    # Even a no-op groupmod can call fchown on /etc and die under @chown.
    # Only rewrite account files when the mount requires a different ID.
    [[ "$(id -g "$ARCHIVEBOX_USER")" == "$TARGET_GID" ]] || groupmod -o -g "$TARGET_GID" "$ARCHIVEBOX_USER" > /dev/null 2>&1 || {
        echo -e "\n[X] Error: Failed to set $ARCHIVEBOX_USER group to gid=$TARGET_GID." > /dev/stderr
        exit 3
    }
    [[ "$(id -u "$ARCHIVEBOX_USER"):$(id -g "$ARCHIVEBOX_USER")" == "$TARGET_UID:$TARGET_GID" ]] || usermod -o -u "$TARGET_UID" -g "$TARGET_GID" "$ARCHIVEBOX_USER" > /dev/null 2>&1 || {
        echo -e "\n[X] Error: Failed to set $ARCHIVEBOX_USER user to uid=$TARGET_UID gid=$TARGET_GID." > /dev/stderr
        exit 3
    }

    export TARGET_UID="$(id -u "$ARCHIVEBOX_USER")"
    export TARGET_GID="$(id -g "$ARCHIVEBOX_USER")"

    # --init-groups discards Docker's group_add, including the host's render
    # group. Keep explicitly supplied groups without inheriting root's GID.
    runtime_groups="$(id -G "$ARCHIVEBOX_USER")"
    for gid in "${GROUPS[@]}"; do
        if [[ "$gid" != 0 ]]; then runtime_groups+=" $gid"; fi
    done
    as_archivebox=(setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --groups="${runtime_groups// /,}")
else
    export TARGET_UID="$(id -u)"
    export TARGET_GID="$(id -g)"
fi

run_as_archivebox() {
    if (( EUID == 0 )); then
        "${as_archivebox[@]}" "$@"
    else
        "$@"
    fi
}

# Check if user attempted to run it in the root of their home folder or hard drive (common mistake)
if [[ -d "$DATA_DIR/Documents" || -d "$DATA_DIR/.config" || -d "$DATA_DIR/usr" || -f "$DATA_DIR/.bashrc" || -f "$DATA_DIR/.zshrc" ]]; then
    echo -e "\n[X] ERROR: ArchiveBox was run from inside a home folder"
    echo -e "      Make sure you are inside an existing collection directory or a new empty directory and try again"
    exit 3
fi

chown_if_needed() {
    local path="$1"
    [[ -e "$path" ]] || return 0
    (( EUID == 0 )) || return 0
    [[ "$(stat -c '%u:%g' "$path" 2>/dev/null || true)" == "$TARGET_UID:$TARGET_GID" ]] && return 0
    chown -h "$TARGET_UID:$TARGET_GID" "$path" 2>/dev/null || true
}

chmod_if_possible() {
    local path="$1"
    [[ -e "$path" ]] || return 0
    chmod u+rwX,g+rwX "$path" 2>/dev/null || true
}

path_is_writable() {
    local path="$1"
    [[ -d "$path" ]] \
        && run_as_archivebox test -w "$path" 2>/dev/null \
        && run_as_archivebox test -x "$path" 2>/dev/null
}

# A normal boot has many writable paths from the image or a previous run.
# Check each batch under the final user and supplementary groups in one
# process. On failure, the callers use the existing per-path repair and probes.
paths_are_accessible() {
    [[ $# -gt 1 ]] || return 0
    BASH_ENV= run_as_archivebox /bin/bash -c '
        mode="$1"
        shift
        for path in "$@"; do
            if [[ "$mode" == dir ]]; then
                [[ -d "$path" && -w "$path" && -x "$path" ]] || exit 1
            else
                [[ -r "$path" && -w "$path" ]] || exit 1
            fi
        done
    ' bash "$@" 2>/dev/null
}

ensure_dir() {
    local path="$1"

    # Functional access is authoritative for NFS/CIFS/FUSE and Docker Desktop:
    # they may report synthetic ownership or reject chown while writes work.
    path_is_writable "$path" && return 0

    # Create missing paths as the eventual application user first. This is the
    # only reliable path on root-squashed mounts where container root is mapped
    # to an unprivileged identity but the configured PUID can write.
    if [[ ! -e "$path" ]] && run_as_archivebox mkdir -p "$path" 2>/dev/null; then
        path_is_writable "$path" && return 0
    fi

    # Fall back to bounded, shallow root repair. Never walk the collection or
    # archive tree during startup.
    mkdir -p "$path" 2>/dev/null || true
    chown_if_needed "$path"
    chmod_if_possible "$path"
    [[ "${2:-}" == optional ]] || path_is_writable "$path" || permission_error "$path"
}

ensure_file_owner() {
    local path="$1"
    [[ -e "$path" ]] || return 0
    run_as_archivebox test -r "$path" 2>/dev/null \
        && run_as_archivebox test -w "$path" 2>/dev/null \
        && return 0
    chown_if_needed "$path"
    chmod_if_possible "$path"
    [[ "${2:-}" == optional ]] || {
        run_as_archivebox test -r "$path" 2>/dev/null && run_as_archivebox test -w "$path" 2>/dev/null
    } || permission_error "$path"
}

ensure_runtime_tmp_tree() {
    if [[ ! -e "$TMP_DIR" ]]; then
        ensure_dir "$TMP_DIR"
        return
    fi
    path_is_writable "$TMP_DIR" && return 0
    if (( EUID == 0 )); then
        chown -R "$TARGET_UID:$TARGET_GID" "$TMP_DIR" 2>/dev/null || true
    fi
    chmod_if_possible "$TMP_DIR"
    path_is_writable "$TMP_DIR" || permission_error "$TMP_DIR"
}

ensure_small_runtime_tree() {
    local path="$1"
    if [[ ! -e "$path" ]]; then
        ensure_dir "$path"
        return
    fi
    path_is_writable "$path" && return 0
    if (( EUID == 0 )); then
        chown -R "$TARGET_UID:$TARGET_GID" "$path" 2>/dev/null || true
    fi
    chmod -R u+rwX,g+rwX "$path" 2>/dev/null || true
    [[ "${2:-}" == optional ]] || path_is_writable "$path" || permission_error "$path"
}

permission_error() {
    local path="$1"
    echo -e "\n[X] Error: archivebox user (uid=$TARGET_UID gid=$TARGET_GID) cannot write to $path." > /dev/stderr
    echo -e "    Current owner is $(stat -c '%u:%g' "$path" 2>/dev/null || echo 'unknown')." > /dev/stderr
    echo -e "    The entrypoint tried non-root creation first, then bounded root ownership/mode repair." > /dev/stderr
    echo -e "    The mount is read-only or its server-side identity/ACL does not allow uid=$TARGET_UID gid=$TARGET_GID." > /dev/stderr
    exit 3
}

# Create and repair only the small set of required paths. Functional checks run
# as the final non-root identity first, so writable NFS/CIFS/FUSE mounts never
# receive repeated chown attempts. Never recursively walk /data/archive here.
# Collection temp paths are separate from the configured runtime TMP_DIR.
collection_dirs=(
    "$DATA_DIR" "$DATA_DIR/logs" "$DATA_DIR/tmp"
    "$DATA_DIR/sources" "$DATA_DIR/archive" "$DATA_DIR/archive/users"
    "$PERSONAS_DIR" "$PERSONAS_DIR/Default" "$PERSONAS_DIR/Default/chrome_profile"
)
if [[ -e "$DATA_DIR/users" ]]; then
    collection_dirs+=("$DATA_DIR/users")
fi
if ! paths_are_accessible dir "${collection_dirs[@]}"; then
    for dir in "${collection_dirs[@]}"; do
        ensure_dir "$dir"
    done
fi
ensure_file_owner "$DATA_DIR/index.sqlite3"
# SQLite may have committed pages in journals left by the previous UID, including
# files inherited from the image. Preserve those files and change only their owner.
# The migration lock now lives next to SQLite and survives PUID changes.
# Preserve its inode so an existing lock continues to protect this database.
for journal_file in "$DATA_DIR/index.sqlite3"{-wal,-shm,-journal} "$DATA_DIR/migrate.lock"; do
    [[ -e "$journal_file" || -L "$journal_file" ]] || continue
    if [[ -L "$journal_file" || ! -f "$journal_file" ]]; then
        printf '[X] Error: SQLite journal or migration lock must be a regular file: %s\n' "$journal_file" >&2
        exit 3
    fi
    if ! paths_are_accessible file "$journal_file"; then
        # chown_if_needed uses chown -h. Do not chmod journal paths because
        # chmod follows a link if the file is replaced during startup.
        chown_if_needed "$journal_file"
        paths_are_accessible file "$journal_file" || permission_error "$journal_file"
    fi
done
ensure_file_owner "$DATA_DIR/ArchiveBox.conf"
ensure_file_owner "$DATA_DIR/logs/errors.log"
ensure_dir "$CONFIG_DIR" optional
ensure_file_owner "$CONFIG_DIR/config.env" optional
ensure_file_owner "$CONFIG_DIR/derived.env" optional

assert_writable_dir() {
    local path="$1"
    local probe
    probe="$(run_as_archivebox mktemp "$path/.permissions_test.XXXXXX" 2>/dev/null)" || permission_error "$path"
    run_as_archivebox rm -f "$probe" 2>/dev/null || permission_error "$path"
}

assert_writable_dir "$DATA_DIR/logs"
assert_writable_dir "$DATA_DIR/archive"
assert_writable_dir "$PERSONAS_DIR/Default/chrome_profile"

# Preserve an explicit DISPLAY (including an empty value to disable X11).
# Only probe the implicit noVNC default: a missing probe or unavailable server
# must not silently discard the user's display configuration.
if [[ -z "${DISPLAY+x}" ]]; then
    export DISPLAY="novnc:0.0"
    if ! xdpyinfo > /dev/null 2>&1; then
        unset DISPLAY
    fi
fi

# Active browser processes do not survive container restarts, but their lock
# files can. Chromium keeps these at the user-data root; only inspect the
# known root of each persona, never walk its potentially large profile tree.
for persona_profile in "$PERSONAS_DIR"/*/chrome_profile; do
    [[ -d "$persona_profile" ]] || continue
    for lock_name in SingletonLock SingletonSocket SingletonCookie DevToolsActivePort .launch.lock .target.lock; do
        rm -f "$persona_profile/$lock_name" 2>/dev/null || true
    done
done
find /tmp "$TMP_DIR" -maxdepth 1 -type d -name "archivebox-chrome-profile.*" -mmin +30 -exec rm -rf {} + >/dev/null 2>&1 || true
    

ensure_dir "${HOME:-/home/$ARCHIVEBOX_USER}"
# A nested read-only browser-profile mount can create this parent as root.
# Plugin installers need to create sibling config directories as archivebox.
ensure_dir "${XDG_CONFIG_HOME:-/home/$ARCHIVEBOX_USER/.config}"
ensure_dir "$XDG_CACHE_HOME"
ensure_small_runtime_tree "$ABXBUS_CACHE_DIR"
ensure_small_runtime_tree "$ABXBUS_CACHE_DIR/semaphores"
ensure_small_runtime_tree "$UV_CACHE_DIR"
# Installed tools need only be readable. Still repair writable package
# directories on UID changes, and let actual installs report write errors.
ensure_dir "$PLAYWRIGHT_BROWSERS_PATH" optional
ensure_runtime_tmp_tree
ensure_dir "$ABXPKG_LIB_DIR" optional
ensure_dir "$ABXPKG_LIB_DIR/env" optional
ensure_dir "$ABXPKG_LIB_DIR/env/bin" optional
# Use the plans baked by archivebox install. An unconditional scratch root
# hides them from abxpkg even on a normal writable Docker filesystem.
if [[ -z "${ABXPKG_ENV_ROOT:-}" ]] && ! paths_are_accessible dir "$ABXPKG_LIB_DIR/env" "$ABXPKG_LIB_DIR/env/bin"; then
    export ABXPKG_ENV_ROOT="$TMP_DIR/env"
fi
# abxpkg writes small derived.env projections per provider and package. Repair
# only those directories and files; package/cache contents can be large.
for provider_dir in "$ABXPKG_LIB_DIR"/*; do
    [[ -d "$provider_dir" ]] || continue
    ensure_dir "$provider_dir" optional
    ensure_file_owner "$provider_dir/derived.env" optional
    # New package installs need to create siblings, not just update existing
    # package directories. This parent retains the image UID after PUID remaps.
    [[ ! -d "$provider_dir/packages" ]] || ensure_dir "$provider_dir/packages" optional
    package_dirs=()
    package_files=()
    for package_dir in "$provider_dir"/packages/*; do
        [[ -d "$package_dir" ]] || continue
        package_dirs+=("$package_dir")
        if [[ -e "$package_dir/derived.env" ]]; then
            package_files+=("$package_dir/derived.env")
        fi
    done
    if ! paths_are_accessible dir "${package_dirs[@]}" || ! paths_are_accessible file "${package_files[@]}"; then
        for package_dir in "${package_dirs[@]}"; do
            ensure_dir "$package_dir" optional
            ensure_file_owner "$package_dir/derived.env" optional
        done
    fi
done
# Chromium persists compiled declarativeNetRequest rules under each unpacked
# extension's _metadata directory. Repair this bounded provider tree when the
# container maps the archivebox account to a different bind-mount UID/GID.
chromewebstore_extensions_dir="$ABXPKG_LIB_DIR/chromewebstore/extensions"
if [[ -d "$chromewebstore_extensions_dir" \
    && "$(stat -c '%u:%g' "$chromewebstore_extensions_dir" 2>/dev/null || true)" != "$TARGET_UID:$TARGET_GID" ]]; then
    ensure_small_runtime_tree "$chromewebstore_extensions_dir" optional
fi
run_as_archivebox touch "$ABXBUS_CACHE_DIR/semaphores/.permissions_test_safe_to_delete" 2>/dev/null || permission_error "$ABXBUS_CACHE_DIR/semaphores"
rm -f "$ABXBUS_CACHE_DIR/semaphores/.permissions_test_safe_to_delete"
run_as_archivebox touch "$UV_CACHE_DIR/.permissions_test_safe_to_delete" 2>/dev/null || permission_error "$UV_CACHE_DIR"
rm -f "$UV_CACHE_DIR/.permissions_test_safe_to_delete"

# (this check is written in blood in 2023, QEMU silently breaks things in ways that are not obvious)
export IN_QEMU="$(pmap 1 | grep qemu >/dev/null && echo 'True' || echo 'False')"
if [[ "$IN_QEMU" == "True" ]]; then
    echo -e "\n[!] Warning: Running $(uname -m) docker image using QEMU emulation, some things will break!" > /dev/stderr
    echo -e "    chromium (screenshot, pdf, dom), singlefile, and any dependencies that rely on inotify will not run in QEMU." > /dev/stderr
    echo -e "    See here for more info: https://github.com/microsoft/playwright/issues/17395#issuecomment-1250830493\n" > /dev/stderr
fi

# check disk space free on /, /data, and /data/archive, warn on <500Mb free, error on <100Mb free
export ROOT_USAGE="$(df --output=pcent,avail / | tail -n 1 | xargs)"
export ROOT_USED_PCT="${ROOT_USAGE%%%*}"
export ROOT_AVAIL_KB="$(echo "$ROOT_USAGE" | awk '{print $2}')"
if [[ "$ROOT_AVAIL_KB" -lt 100000 ]]; then
    echo -e "\n[!] Warning: Docker root filesystem is completely out of space! (${ROOT_USED_PCT}% used on /)" > /dev/stderr
    echo -e "    you need to free up at least 100Mb in your Docker VM to continue:" > /dev/stderr
    echo -e "    \$ docker system prune\n" > /dev/stderr
    df -kh / > /dev/stderr
    exit 3
elif [[ "$ROOT_USED_PCT" -ge 99 ]] || [[ "$ROOT_AVAIL_KB" -lt 500000 ]]; then
    echo -e "\n[!] Warning: Docker root filesystem is running out of space! (${ROOT_USED_PCT}% used on /)" > /dev/stderr
    echo -e "    you may need to free up space in your Docker VM soon:" > /dev/stderr
    echo -e "    \$ docker system prune\n" > /dev/stderr
    df -kh / > /dev/stderr
fi

export DATA_USAGE="$(df --output=pcent,avail "$DATA_DIR" | tail -n 1 | xargs)"
export DATA_USED_PCT="${DATA_USAGE%%%*}"
export DATA_AVAIL_KB="$(echo "$DATA_USAGE" | awk '{print $2}')"
if [[ "$DATA_AVAIL_KB" -lt 100000 ]]; then
    echo -e "\n[!] Warning: Docker data volume is completely out of space! (${DATA_USED_PCT}% used on $DATA_DIR)" > /dev/stderr
    echo -e "    you need to free up at least 100Mb on the drive holding your data directory" > /dev/stderr
    echo -e "    \$ ncdu -x data\n" > /dev/stderr
    df -kh "$DATA_DIR" > /dev/stderr
    sleep 5
elif [[ "$DATA_USED_PCT" -ge 99 ]] || [[ "$ROOT_AVAIL_KB" -lt 500000 ]]; then
    echo -e "\n[!] Warning: Docker data volume is running out of space! (${DATA_USED_PCT}% used on $DATA_DIR)" > /dev/stderr
    echo -e "    you may need to free up space on the drive holding your data directory soon" > /dev/stderr
    echo -e "    \$ ncdu -x data\n" > /dev/stderr
    df -kh "$DATA_DIR" > /dev/stderr
else
    # data/ has space available, but check data/archive separately, because it might be on a network mount or external drive
    if [[ -d "$DATA_DIR/archive" ]]; then
        export ARCHIVE_USAGE="$(df --output=pcent,avail "$DATA_DIR/archive" | tail -n 1 | xargs)"
        export ARCHIVE_USED_PCT="${ARCHIVE_USAGE%%%*}"
        export ARCHIVE_AVAIL_KB="$(echo "$ARCHIVE_USAGE" | awk '{print $2}')"
        if [[ "$ARCHIVE_AVAIL_KB" -lt 100000 ]]; then
            echo -e "\n[!] Warning: data/archive folder is completely out of space! (${ARCHIVE_USED_PCT}% used on $DATA_DIR/archive)" > /dev/stderr
            echo -e "    you need to free up at least 100Mb on the drive holding your data/archive directory" > /dev/stderr
            echo -e "    \$ ncdu -x data/archive\n" > /dev/stderr
            df -kh "$DATA_DIR/archive" > /dev/stderr
            sleep 5
        elif [[ "$ARCHIVE_USED_PCT" -ge 99 ]] || [[ "$ROOT_AVAIL_KB" -lt 500000 ]]; then
            echo -e "\n[!] Warning: data/archive folder is running out of space! (${ARCHIVE_USED_PCT}% used on $DATA_DIR/archive)" > /dev/stderr
            echo -e "    you may need to free up space on the drive holding your data/archive directory soon" > /dev/stderr
            echo -e "    \$ ncdu -x data/archive\n" > /dev/stderr
            df -kh "$DATA_DIR/archive" > /dev/stderr
        fi
    fi
fi

# ArchiveBox uses its working directory as the collection root.
cd "$DATA_DIR"
export ARCHIVEBOX_BIN_PATH="$(command -v archivebox)"

# Drop permissions to run commands as the archivebox user
if [[ "$1" == /* || "$1" == "bash" || "$1" == "sh" || "$1" == "echo" || "$1" == "cat" || "$1" == "whoami" || "$1" == "archivebox" ]]; then
    # handle "docker run archivebox /bin/somecommand --with=some args" by passing args directly to bash -c
    # e.g. "docker run archivebox archivebox init:
    #      "docker run archivebox /venv/bin/ipython3"
    #      "docker run archivebox /bin/bash -c '...'"
    #      "docker run archivebox cat /VERSION.txt"
    if (( EUID == 0 )); then
        exec "${as_archivebox[@]}" /bin/bash -c "exec $(printf ' %q' "$@")"
    else
        exec /bin/bash -c "exec $(printf ' %q' "$@")"
    fi
    # printf requotes shell parameters properly https://stackoverflow.com/a/39463371/2156113
    # setpriv spawns an ephemeral bash process owned by archivebox user (bash wrapper is needed to load env vars, PATH, and setup terminal TTY)
    # outermost exec hands over current process ID to inner bash process, inner exec hands over inner bash PID to user's command
else
    # handle "docker run archivebox add some subcommand --with=args abc" by calling archivebox to run as args as CLI subcommand
    # e.g. "docker run archivebox help"
    #      "docker run archivebox add --depth=1 https://example.com"
    #      "docker run archivebox manage createsupseruser"
    #      "docker run archivebox server 0.0.0.0:5797"
    if (( EUID == 0 )); then
        exec "${as_archivebox[@]}" "$ARCHIVEBOX_BIN_PATH" "$@"
    else
        exec "$ARCHIVEBOX_BIN_PATH" "$@"
    fi
fi
