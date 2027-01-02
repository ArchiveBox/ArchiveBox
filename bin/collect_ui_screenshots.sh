#!/usr/bin/env bash

set -o errexit
set -o errtrace
set -o nounset
set -o pipefail

# Every real runtime owner (including foreground archiving) must inherit the
# existing screenshot-only host-load setting when it restarts shared workers.
# Disk, memory, routing and security warnings remain enabled.
export UI_SCREENSHOT_HIDE_HIGH_LOAD_WARNING=1

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="$REPO_DIR/bin${PYTHONPATH:+:$PYTHONPATH}"
DATA_DIR="${UI_SCREENSHOT_DATA_DIR:-$REPO_DIR/data}"
OUTPUT_DIR="${UI_SCREENSHOT_OUTPUT_DIR:-$REPO_DIR/docs/screenshots}"
PUBLIC_OUTPUT_DIR="${UI_SCREENSHOT_PUBLIC_OUTPUT_DIR:-$REPO_DIR/publicsite/screenshots}"
REQUESTED_PORT="${UI_SCREENSHOT_PORT:-}"
EXAMPLE_URL="https://arstechnica.com/science/2017/04/watch-militarized-microbes-use-some-sophisticated-weapons-to-snare-prey/"
COLLAPSED_HEADER_URL="https://docs.archivebox.io/latest/"
MAX_VIEWS="${UI_SCREENSHOT_MAX_VIEWS:-0}"
# Select gallery coverage only; captures still run every configured plugin.
PLUGIN_VIEWS="${UI_SCREENSHOT_PLUGINS:-}"
MANIFEST_OUT="${UI_SCREENSHOT_MANIFEST_OUT:-}"
UNAVAILABLE_OUT="${UI_SCREENSHOT_UNAVAILABLE_OUT:-}"
if [[ -n "$UNAVAILABLE_OUT" && ( "$UNAVAILABLE_OUT" != /* || "$MANIFEST_OUT" != /* || "$MAX_VIEWS" != 0 ) ]]; then
    echo '[!] Availability reports require a complete lane and absolute output paths' >&2
    exit 1
fi
SPLIT_PUBLIC="${UI_SCREENSHOT_SPLIT_PUBLIC:-0}"
if [[ "$SPLIT_PUBLIC" == 1 && ( "$MANIFEST_OUT" != /* || -n "$PLUGIN_VIEWS" || "$MAX_VIEWS" != 0 ) ]]; then
    echo '[!] Split base capture must export its native manifest and retain all base views' >&2
    exit 1
fi
USERNAME="archivebox-screenshots-$$"
PASSWORD="archivebox-screenshots-$$"
SERVER_PID=""
SETUP_SERVER_PID=""
SITE_EXPORT_SERVER_PID=""
ARCHIVE_PID=""
CREATED_TEMP_USER=0
CREATE_API_TOKEN=0
SCREENSHOT_CHROME_BINARY=""
CAPTURE_ROOT="$(mktemp -d)"
MANIFEST_FILE="$CAPTURE_ROOT/manifest.jsonl"
: >"$MANIFEST_FILE"
if [[ -n "$UNAVAILABLE_OUT" ]]; then
    : >"$UNAVAILABLE_OUT"
fi
PERSONAS_DIR="$CAPTURE_ROOT/personas"
ACTIVE_PERSONA="Screenshots"
CAPTURE_PROFILES=$'desktop|1600|1000\ntablet|1024|1366\nmobile|390|844'

stop_background_runner() {
    (
        cd "$DATA_DIR"
        uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
            'from archivebox.workers.supervisord_util import supervisord; from django_supervisord_takeover.supervisord_util import stop_worker; supervisor=supervisord().get_existing_supervisord_process(quiet=True); supervisor is not None and stop_worker(supervisor, "worker_runner")'
    ) >/dev/null
}

cleanup() {
    local cleanup_status=$?
    trap - EXIT INT TERM
    # Capture every owned descendant before signaling any parent. Killing only
    # uv's immediate child first reparents Chrome/hooks while they still write.
    if uv run --no-sync --project "$REPO_DIR" python - "$$" \
        "$SITE_EXPORT_SERVER_PID" "$SETUP_SERVER_PID" "$ARCHIVE_PID" "$SERVER_PID" <<'PYSTOP'
import sys
import psutil
from django_supervisord_takeover.shutdown_util import kill_remaining_processes, wait_psutil_and_kill_children

owner_pid = int(sys.argv[1])
trees = []
for pid in filter(None, sys.argv[2:]):
    try:
        process = psutil.Process(int(pid))
        if process.ppid() != owner_pid:
            raise RuntimeError(f"Refusing to stop process {pid}: gallery no longer owns it")
        trees.append((process, process.children(recursive=True)))
    except psutil.NoSuchProcess:
        pass
for process, _children in trees:
    try:
        process.terminate()
    except psutil.NoSuchProcess:
        pass
for process, children in trees:
    try:
        wait_psutil_and_kill_children(process, children, timeout=5.0)
    except psutil.NoSuchProcess:
        kill_remaining_processes(children)
for process, children in trees:
    for owned in [process, *children]:
        try:
            if owned.is_running() and owned.status() != psutil.STATUS_ZOMBIE:
                raise RuntimeError(f"Gallery process {owned.pid} survived shutdown")
        except psutil.NoSuchProcess:
            pass
PYSTOP
    then
        for owned_pid in "$SITE_EXPORT_SERVER_PID" "$SETUP_SERVER_PID" "$ARCHIVE_PID" "$SERVER_PID"; do
            # Reap stopped shell children; their signal exit codes are expected.
            [[ -z "$owned_pid" ]] || wait "$owned_pid" 2>/dev/null || true
        done
    else
        if [[ "$cleanup_status" == 0 ]]; then
            cleanup_status=1
        fi
    fi

    # Keep bounded logs and whitelisted navigation metadata when a gallery fails.
    # Do not copy browser profiles, auth storage, screenshots, or response bodies.
    if [[ ( "$cleanup_status" != "0" || -s "$UNAVAILABLE_OUT" ) && -n "${SCREENSHOT_FAILURE_DIR:-}" && "$SCREENSHOT_FAILURE_DIR" == /* ]]; then
        local diagnostics_dir
        diagnostics_dir="$SCREENSHOT_FAILURE_DIR/$(basename "$CAPTURE_ROOT")"
        if (
            umask 077
            mkdir -p "$diagnostics_dir" || exit 1
            chmod 700 "$diagnostics_dir" || exit 1
            # Successful hook sidecars may have been removed even when an old
            # tab daemon hid a renderer failure. Export only fixed classifications
            # from persisted stderr, never raw database/log values or credentials.
            if [[ -f "$DATA_DIR/index.sqlite3" ]]; then
                if ! (
                    cd "$DATA_DIR"
                    UI_SCREENSHOT_GENERATOR="$REPO_DIR/bin/screenshot_gallery_helpers.py" \
                    UI_SCREENSHOT_DIAGNOSTICS_DIR="$diagnostics_dir" \
                    UI_SCREENSHOT_NAVIGATION_DIAGNOSTICS="$diagnostics_dir/navigation.json" \
                    UI_SCREENSHOT_RESPONSES_DIAGNOSTICS="$diagnostics_dir/responses-lifecycle.json" \
                    UI_SCREENSHOT_REFERENCE_SNAPSHOT_ID="${SNAPSHOT_ID:-}" \
                    UI_SCREENSHOT_DATA_DIR="$DATA_DIR" \
                        uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                        'import os, runpy; from pathlib import Path; generator = runpy.run_path(os.environ["UI_SCREENSHOT_GENERATOR"]); generator["write_navigation_diagnostics"](Path(os.environ["UI_SCREENSHOT_DATA_DIR"]), Path(os.environ["UI_SCREENSHOT_NAVIGATION_DIAGNOSTICS"])); generator["write_lifecycle_diagnostics"](Path(os.environ["UI_SCREENSHOT_DIAGNOSTICS_DIR"])); generator["write_responses_diagnostics"](os.environ["UI_SCREENSHOT_REFERENCE_SNAPSHOT_ID"], Path(os.environ["UI_SCREENSHOT_RESPONSES_DIAGNOSTICS"]))'
                ) >/dev/null 2>&1; then
                    echo '[!] Could not retain screenshot lifecycle diagnostics' >&2
                fi
            fi
            for diagnostic_log in \
                "$CAPTURE_ROOT"/*-supplementary-capture.log \
                "$CAPTURE_ROOT"/article-live-capture.log; do
                [[ -f "$diagnostic_log" && ! -L "$diagnostic_log" ]] || continue
                diagnostic_name="$(basename "$diagnostic_log")"
                if ! tail -c 1048576 "$diagnostic_log" >"$diagnostics_dir/$diagnostic_name"; then
                    echo "[!] Could not retain screenshot capture log $diagnostic_name" >&2
                fi
            done

            if [[ -d "$DATA_DIR/archive" ]]; then
                retained_hook_logs=0
                while IFS= read -r -d '' hook_stderr_log; do
                    if (( retained_hook_logs >= 24 )); then
                        break
                    fi
                    relative_log_path="${hook_stderr_log#"$DATA_DIR"/}"
                    destination_log="$diagnostics_dir/hooks/$relative_log_path"
                    mkdir -p "$(dirname "$destination_log")" || continue
                    if tail -c 1048576 "$hook_stderr_log" >"$destination_log"; then
                        retained_hook_logs=$((retained_hook_logs + 1))
                    else
                        echo "[!] Could not retain per-hook stderr log" >&2
                    fi
                done < <(find "$DATA_DIR/archive" -type f \
                    \( -path '*/chrome/*.stderr.log' \
                    -o -path '*/singlefile/*.stderr.log' \
                    -o -path '*/screenshot/*.stderr.log' \
                    -o -path '*/pdf/*.stderr.log' \
                    -o -path '*/archivewebpage/*.stderr.log' \) -print0)
            fi
        ); then
            :
        else
            echo "[!] Could not retain bounded screenshot diagnostics in $SCREENSHOT_FAILURE_DIR" >&2
        fi
    fi
    # Deleting the temporary user also removes its captures and process rows.
    # Retain failure evidence first, while those records still exist.
    if [[ "$CREATED_TEMP_USER" == "1" && -f "$DATA_DIR/index.sqlite3" ]]; then
        (
            cd "$DATA_DIR"
            UI_SCREENSHOT_USERNAME="$USERNAME" uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                'import os; from django.contrib.auth import get_user_model; get_user_model().objects.filter(username=os.environ["UI_SCREENSHOT_USERNAME"]).delete()'
        ) >/dev/null 2>&1 || true
    fi
    exit "$cleanup_status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -p "$(dirname "$DATA_DIR")" "$OUTPUT_DIR" "$PUBLIC_OUTPUT_DIR"
# Only a collection this invocation creates may use temporary Persona flags.
# Explicitly reused local collections keep the existing collection config path.
SCOPED_GALLERY_OPT_INS=0
if mkdir "$DATA_DIR" 2>/dev/null; then
    SCOPED_GALLERY_OPT_INS=1
else
    test -d "$DATA_DIR"
fi

PLUGIN_SCREENSHOT_PLAN="$CAPTURE_ROOT/plugin-screenshots.json"
uv run --no-cache --project "$REPO_DIR" "$REPO_DIR/bin/screenshot_gallery_helpers.py" plugin-plan >"$PLUGIN_SCREENSHOT_PLAN"
PLUGIN_ENABLED_CONFIG=()
enabled_config_lines="$(uv run --no-cache --project "$REPO_DIR" python -c \
    'import json,sys; plan=json.load(open(sys.argv[1])); enabled=plan["enabled"] if sys.argv[2] == "1" else sorted([*plan["enabled"], *plan["capture_opt_ins"]]); print("\n".join(f"{plugin.upper()}_ENABLED=True" for plugin in enabled))' \
    "$PLUGIN_SCREENSHOT_PLAN" "$SCOPED_GALLERY_OPT_INS")"
while IFS= read -r enabled_config; do
    [[ -z "$enabled_config" ]] || PLUGIN_ENABLED_CONFIG+=("$enabled_config")
done <<<"$enabled_config_lines"

# Only the disposable CI collection should inherit the plugin test settings.
# Keep per-job environment restrictions (especially paid services) authoritative.
if [[ "${CI:-}" == true && "$SCOPED_GALLERY_OPT_INS" == 1 ]]; then
    capture_env="$(uv run --no-sync --project "$REPO_DIR" python -c 'from abx_plugins import get_plugins_dir; print(get_plugins_dir().parent / "ci.env")')"
    if [[ -f "$capture_env" ]]; then
        while IFS= read -r setting; do
            key="${setting%%=*}"
            if [[ -z "${!key+x}" ]]; then PLUGIN_ENABLED_CONFIG+=("$setting"); fi
        done < "$capture_env"
    fi
fi

echo "[*] Initializing the ArchiveBox collection at $DATA_DIR"
(
    cd "$DATA_DIR"
    uv run --no-cache --project "$REPO_DIR" archivebox init --quick
    if [[ "${#PLUGIN_ENABLED_CONFIG[@]}" != "0" ]]; then
        uv run --no-cache --project "$REPO_DIR" archivebox config --set "${PLUGIN_ENABLED_CONFIG[@]}"
    fi
    # Install the gallery browser here. Full captures install their own enabled
    # plugin dependencies through the ordinary runner's preflight.
    uv run --no-cache --project "$REPO_DIR" archivebox install chrome
)

if [[ -z "$PLUGIN_VIEWS" || "$(uv run --no-cache --project "$REPO_DIR" python -c \
    'import json,sys; print(int(any(page["plugin"] in {"networkgraph", "bandwidth"} for page in json.load(open(sys.argv[1]))["app_pages"])))' \
    "$PLUGIN_SCREENSHOT_PLAN")" == 1 ]]; then
    (
        cd "$DATA_DIR"
        # These public pages link to each other, and Wget records the transferred bytes.
        uv run --no-cache --project "$REPO_DIR" archivebox add --depth=0 \
            --plugins=title,wget,parse_html_urls --tag=documentation \
            https://archivebox.io/ https://github.com/ArchiveBox/ArchiveBox \
            "$COLLAPSED_HEADER_URL" 'https://news.ycombinator.com/item?id=41860909'
    )
fi

run_gallery_add() {
    local plugin_names="$1" source_url="$2"
    shift 2
    cd "$DATA_DIR"
    exec uv run --no-cache --project "$REPO_DIR" "$REPO_DIR/bin/screenshot_gallery_helpers.py" \
        capture-add "$PLUGIN_SCREENSHOT_PLAN" "$plugin_names" "$source_url" "$@"
}

if [[ -z "$PLUGIN_VIEWS" ]]; then
SEED_STATE="$( (
    cd "$DATA_DIR"
    UI_SCREENSHOT_SOURCE_URL="$EXAMPLE_URL" uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
        'import os; from django.db.models import Count; from archivebox.core.models import Snapshot, ArchiveResult; from archivebox.crawls.models import CrawlSchedule; from archivebox.personas.models import Persona; from archivebox.api.models import APIToken; recent=list(Snapshot.objects.filter(status=Snapshot.StatusChoices.SEALED).order_by("-bookmarked_at").values_list("id", "status")[:100]); counts=dict(ArchiveResult.objects.filter(snapshot_id__in=[row[0] for row in recent], status="succeeded").values_list("snapshot_id").annotate(Count("id"))); screenshots=set(ArchiveResult.objects.filter(snapshot_id__in=[row[0] for row in recent], plugin="screenshot", status="succeeded").values_list("snapshot_id", flat=True)); useful=sum(counts.get(snapshot_id,0)>=8 and snapshot_id in screenshots for snapshot_id,status in recent)>=2; print(int(useful and Snapshot.objects.filter(url=os.environ["UI_SCREENSHOT_SOURCE_URL"],status=Snapshot.StatusChoices.SEALED).exists())); print(CrawlSchedule.objects.count()); print(Persona.objects.exclude(name="Default").count()); print(APIToken.objects.count())'
) | tail -4)"
HAS_USEFUL_SNAPSHOT="$(printf '%s\n' "$SEED_STATE" | sed -n '1p')"
HAS_SCHEDULE="$(printf '%s\n' "$SEED_STATE" | sed -n '2p')"
HAS_PERSONA="$(printf '%s\n' "$SEED_STATE" | sed -n '3p')"
HAS_API_TOKEN="$(printf '%s\n' "$SEED_STATE" | sed -n '4p')"

if [[ "$HAS_USEFUL_SNAPSHOT" == "0" ]]; then
    echo "[*] Archiving real reference sites so snapshot views have meaningful outputs"
    # The sealed reference supplies the plugin cards, not the live UI fixture.
    # Apply native-view opt-ins to that donor without enabling them on NASA.
    (run_gallery_add "" "$EXAMPLE_URL" --tag=documentation,reference)
    (
        cd "$DATA_DIR"
        uv run --no-cache --project "$REPO_DIR" archivebox add \
            --depth=0 \
            --overwrite \
            --tag=documentation,reference \
            https://science.nasa.gov/missions/hubble/hubble-sees-possible-runaway-black-hole-creating-a-trail-of-stars/
    )
fi

if [[ "$HAS_SCHEDULE" == "0" ]]; then
    echo "[*] Creating a real weekly documentation crawl schedule"
    (
        cd "$DATA_DIR"
        uv run --no-cache --project "$REPO_DIR" archivebox schedule --every=weekly --depth=0 --tag=documentation https://archivebox.io/feed.xml
    )
fi

if [[ "$HAS_PERSONA" == "0" ]]; then
    echo "[*] Creating a real browser persona for the populated Persona views"
    (
        cd "$DATA_DIR"
        uv run --no-cache --project "$REPO_DIR" archivebox persona create "Research Browser"
    )
fi

[[ "$HAS_API_TOKEN" == "0" ]] && CREATE_API_TOKEN=1
fi

ROUTE_CONFIG="$( (
    cd "$DATA_DIR"
    uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
        'from urllib.parse import urlparse; from archivebox.config.common import get_config; from archivebox.core.routes_util import get_admin_base_url, get_web_base_url; config = get_config(); admin = get_admin_base_url(config=config); web = get_web_base_url(config=config); admin_parsed = urlparse(admin); web_parsed = urlparse(web); print(admin); print(web); print(admin_parsed.port or (443 if admin_parsed.scheme == "https" else 80)); print(admin_parsed.hostname or ""); print(web_parsed.hostname or "")'
) | tail -5)"
ADMIN_BASE_URL="$(printf '%s\n' "$ROUTE_CONFIG" | sed -n '1p')"
PUBLIC_BASE_URL="$(printf '%s\n' "$ROUTE_CONFIG" | sed -n '2p')"
PORT="$(printf '%s\n' "$ROUTE_CONFIG" | sed -n '3p')"
ADMIN_HOST="$(printf '%s\n' "$ROUTE_CONFIG" | sed -n '4p')"
PUBLIC_HOST="$(printf '%s\n' "$ROUTE_CONFIG" | sed -n '5p')"
SCREENSHOT_HOST_RESOLVER_RULES="${SCREENSHOT_HOST_RESOLVER_RULES:-MAP $ADMIN_HOST 127.0.0.1,MAP $PUBLIC_HOST 127.0.0.1}"
export SCREENSHOT_HOST_RESOLVER_RULES

if [[ -n "$REQUESTED_PORT" && "$REQUESTED_PORT" != "$PORT" ]]; then
    echo "[!] UI_SCREENSHOT_PORT=$REQUESTED_PORT conflicts with the canonical admin origin $ADMIN_BASE_URL" >&2
    echo "[!] Update BASE_URL/BIND_ADDR together instead of capturing a login form on an origin that cannot submit it." >&2
    exit 1
fi

echo "[*] Creating a temporary screenshot admin"
(
    cd "$DATA_DIR"
    uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
        'from django.contrib.auth import get_user_model; get_user_model().objects.filter(username__startswith="archivebox-screenshots-").delete()'
    UI_SCREENSHOT_USERNAME="$USERNAME" UI_SCREENSHOT_PASSWORD="$PASSWORD" \
        uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
        'import os; from django.contrib.auth import get_user_model; get_user_model().objects.create_superuser(username=os.environ["UI_SCREENSHOT_USERNAME"], password=os.environ["UI_SCREENSHOT_PASSWORD"])'
)
CREATED_TEMP_USER=1

# Configure the optional UI before the server snapshots its startup config.
if [[ -z "$PLUGIN_VIEWS" ]]; then
(
    cd "$DATA_DIR"
    uv run --no-cache --project "$REPO_DIR" python -c \
        'from abx_plugins.plugins.opencode.archivebox.screenshots import configure; configure()'
)
fi

start_gallery_server() {
    # Neither another collection nor a surviving old worker is the new server.
    uv run --no-project python - "$PORT" <<'PYPORT'
import socket, sys
with socket.socket() as listener:
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", int(sys.argv[1])))
PYPORT
    echo "[*] Starting ArchiveBox on port $PORT"
    (
        cd "$DATA_DIR"
        # Use the real server command so the runner, worker, and log views describe
        # the same persistent runtime that an operator sees.
        exec uv run --no-cache --project "$REPO_DIR" archivebox server "127.0.0.1:$PORT"
    ) >>"$DATA_DIR/ui-screenshot-server.log" 2>&1 &
    SERVER_PID=$!

    local ready=0 _attempt
    for _attempt in $(seq 1 60); do
        if ! kill -0 "$SERVER_PID" 2>/dev/null; then
            echo "[!] ArchiveBox exited before becoming ready" >&2
            tail -100 "$DATA_DIR/ui-screenshot-server.log" >&2
            exit 1
        fi
        if curl --fail --silent --show-error --resolve "$ADMIN_HOST:$PORT:127.0.0.1" "$ADMIN_BASE_URL/admin/login/" >/dev/null; then
            ready=1
            break
        fi
        sleep 1
    done

    if [[ "$ready" != "1" ]]; then
        echo "[!] ArchiveBox did not become ready within 60 seconds" >&2
        tail -100 "$DATA_DIR/ui-screenshot-server.log" >&2
        exit 1
    fi

}
start_gallery_server

# The persistent collection can contain old runnable work unrelated to this
# gallery. Keep the real server stack, but stop its general queue consumer;
# the live-progress fixture below runs through its own real foreground runner.
stop_background_runner

ABXPKG_LIB_DIR="$(uv run --no-cache --project "$REPO_DIR" abx-dl config --get ABXPKG_LIB_DIR | sed 's/^[^=]*=//; s/^"//; s/"$//')"
if [[ -n "${CHROME_BINARY:-}" ]]; then
    SCREENSHOT_CHROME_BINARY="$CHROME_BINARY"
else
    SCREENSHOT_CHROME_BINARY="$(ABXPKG_LIB_DIR="$ABXPKG_LIB_DIR" uv run --no-cache --project "$REPO_DIR" python - <<'PY'
import json
import subprocess
from pathlib import Path
import abx_plugins

config = Path(abx_plugins.__file__).parent / "plugins/chrome/config.json"
resolved = json.loads(subprocess.check_output([
    "abxpkg", "env", "--install", "--json",
    f"--deps-from={config}:required_binaries", "browsers",
], text=True))
print(resolved["CHROME_BINARY"])
PY
    )"
fi
if [[ ! -x "$SCREENSHOT_CHROME_BINARY" ]]; then
    echo "[!] Screenshot Chromium was not found at $SCREENSHOT_CHROME_BINARY (set CHROME_BINARY to override)" >&2
    exit 1
fi

VIEWS=(
    "First-time setup wizard|setup-wizard://admin/|/admin/|archivebox/templates/core/setup_wizard.html|setup-wizard"
    "Login|$ADMIN_BASE_URL/admin/login/|/admin/login/|archivebox/templates/admin/login.html"
    "Public snapshot list|$PUBLIC_BASE_URL/public/|/public/|archivebox/core/views.py"
)

record_unavailable() {
    # Only a reported failure can be reconciled against published captures.
    [[ -n "$UNAVAILABLE_OUT" ]] || return 1
    uv run --no-project python "$REPO_DIR/bin/screenshot_gallery_helpers.py" unavailable \
        "$PLUGIN_SCREENSHOT_PLAN" "$UNAVAILABLE_OUT" "$@"
}

add_supplementary_template_capture() {
    local recipe_views="$CAPTURE_ROOT/recipe-views.txt"
    local missing="$CAPTURE_ROOT/recipe-unavailable.txt"
    local owners=() entry
    : >"$missing"
    # A failed add, discovery or validation must not end the next recipe.
    # Wait on a child so Bash keeps errexit inside the entire capture function
    # (an 'if function' silently disables it, including for nested commands).
    (
        VIEWS=()
        if [[ -n "$UNAVAILABLE_OUT" ]]; then
            export UI_SCREENSHOT_UNAVAILABLE_OUT="$missing"
            UNAVAILABLE_OUT="$missing"
        fi
        discover_supplementary_views "$@"
        printf '%s\n' ${VIEWS[@]+"${VIEWS[@]}"} >"$recipe_views"
    ) &
    if wait "$!"; then
        while IFS= read -r entry; do
            [[ -z "$entry" ]] || VIEWS+=("$entry")
        done <"$recipe_views"
        if [[ -s "$missing" ]]; then
            cat "$missing" >>"$UNAVAILABLE_OUT"
        fi
    else
        IFS=',' read -r -a owners <<<"$1"
        record_unavailable --source-url "$2" "${owners[@]}"
    fi
}

discover_supplementary_views() {
    local plugin_names="$1"
    local source_url="$2"
    # Recipes sharing a URL run together. Their combined names can exceed the
    # filesystem component limit; the first owner is enough to label diagnostics.
    local capture_name="${plugin_names%%,*}"
    local capture_log="$CAPTURE_ROOT/${capture_name}-supplementary-capture.log"
    local supplementary_plugins=()
    IFS=',' read -r -a supplementary_plugins <<<"$plugin_names"
    # Use normal capture defaults and dependencies, plus this recipe's owned
    # opt-ins. Never freeze a plugin list from screenshot selection.
    echo "[*] Capturing real $plugin_names source for template coverage"
    local capture_started=$SECONDS
    if ! (run_gallery_add "$plugin_names" "$source_url") >"$capture_log" 2>&1; then
        echo "[!] Supplementary $plugin_names capture failed" >&2
        # Preserve launch/navigation failures before the many downstream hooks;
        # truncating to the tail can leave only their missing-target errors.
        cat "$capture_log" >&2
        exit 1
    fi
    local timing_label=""
    if [[ "$plugin_names" =~ ^[a-z0-9_]+(,[a-z0-9_]+)*$ ]]; then
        timing_label="$plugin_names"
        printf '[gallery-timing] recipe=%s stage=archivebox_add elapsed_s=%d\n' "$timing_label" "$((SECONDS - capture_started))" >&2 || :
    fi
    stop_background_runner
    local discovery_started=$SECONDS

    local snapshot_record
    snapshot_record="$( (
        cd "$DATA_DIR"
        UI_SCREENSHOT_SOURCE_URL="$source_url" uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
            'import os; from urllib.parse import urlsplit; from archivebox.core.models import Snapshot; from archivebox.core.routes_util import build_snapshot_detail_url; snapshot=Snapshot.objects.filter(url=os.environ["UI_SCREENSHOT_SOURCE_URL"]).order_by("-bookmarked_at").first(); url=build_snapshot_detail_url(snapshot.archive_path_from_db) if snapshot else ""; print(f"{snapshot.id}\t{url}\t{urlsplit(url).path}" if snapshot else "")'
    ) | tail -1)"
    if [[ -z "$snapshot_record" ]]; then
        echo "[!] Supplementary $plugin_names capture did not create a snapshot" >&2
        cat "$capture_log" >&2
        exit 1
    fi

    local snapshot_id snapshot_view_url snapshot_view_path
    IFS=$'\t' read -r snapshot_id snapshot_view_url snapshot_view_path <<<"$snapshot_record"
    local discovery_report="$CAPTURE_ROOT/${capture_name}-output-discovery.json"
    # Files exposes the same output cards without starting the default web
    # snapshot. Large WACZs can stall Chrome before it discovers the recipe.
    NODE_PATH="$ABXPKG_LIB_DIR/pnpm/packages/chrome/node_modules" \
        CHROME_BINARY="$SCREENSHOT_CHROME_BINARY" \
        SCREENSHOT_USER_DATA_DIR="$PERSONAS_DIR/$ACTIVE_PERSONA/chrome_profile" \
        SCREENSHOT_SNAPSHOT_HEADER=collapsed \
        SCREENSHOT_WIDTH=1600 \
        SCREENSHOT_HEIGHT=1000 \
        node "$REPO_DIR/bin/screenshot_gallery_helpers.js" "$snapshot_view_url#all" "$CAPTURE_ROOT/${capture_name}-output-discovery.png" >"$discovery_report"

    uv run --no-sync --project "$REPO_DIR" "$REPO_DIR/bin/screenshot_gallery_helpers.py" validate "$discovery_report" "$snapshot_view_path"

    local supplementary_plugin output_plugin discovered_preview_url capture_mode preview_path
    for supplementary_plugin in "${supplementary_plugins[@]}"; do
        output_plugin="$(uv run --no-project python -c 'import json,sys; print(json.load(open(sys.argv[1]))["overrides"][sys.argv[2]].get("output_plugin", sys.argv[2]))' "$PLUGIN_SCREENSHOT_PLAN" "$supplementary_plugin")"
        discovered_preview_url="$(
            uv run --no-cache --project "$REPO_DIR" python - "$discovery_report" "$output_plugin" <<'PYOUTPUT'
import json, sys
from urllib.parse import parse_qs, urljoin, urlsplit

outputs = json.load(open(sys.argv[1]))["checks"]["snapshotOutputs"]
for output in outputs:
    if output["plugin"] == sys.argv[2]:
        url = output["previewUrl"]
        # Files opens at the snapshot root. Recipe paths are relative to
        # the plugin's manifest, even when its card opens in that viewer.
        if parse_qs(urlsplit(url).query).get("files") == ["1"] and output["outputPath"]:
            url = urljoin(url, output["outputPath"])
        print(url)
        break
PYOUTPUT
        )"
        preview_path="$output_plugin"
        if [[ -z "$discovered_preview_url" ]]; then
            preview_path="$(
                cd "$DATA_DIR"
                UI_SCREENSHOT_SNAPSHOT_ID="$snapshot_id" UI_SCREENSHOT_OUTPUT_PLUGIN="$output_plugin" \
                    uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                    'import os; from screenshot_gallery_helpers import file_browser_preview; print(file_browser_preview(os.environ["UI_SCREENSHOT_SNAPSHOT_ID"], os.environ["UI_SCREENSHOT_OUTPUT_PLUGIN"]))'
            )"
            [[ -z "$preview_path" ]] || discovered_preview_url="$snapshot_view_url#$preview_path"
        fi
        # A delegated output must follow the owner's native execution. A
        # successful no-op is also useful: pages may already be ad/modal-free.
        if [[ "$output_plugin" != "$supplementary_plugin" ]] && ! (
            cd "$DATA_DIR"
            UI_SCREENSHOT_SNAPSHOT_ID="$snapshot_id" UI_SCREENSHOT_OWNER="$supplementary_plugin" UI_SCREENSHOT_OUTPUT_PLUGIN="$output_plugin" \
                uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                    'import os; from screenshot_gallery_helpers import recipe_output_succeeded; raise SystemExit(not recipe_output_succeeded(os.environ["UI_SCREENSHOT_SNAPSHOT_ID"], os.environ["UI_SCREENSHOT_OWNER"], os.environ["UI_SCREENSHOT_OUTPUT_PLUGIN"]))'
        ); then
            discovered_preview_url=""
        fi
        if [[ -z "$discovered_preview_url" ]]; then
            echo "[!] The $supplementary_plugin snapshot did not expose its own verified output in the real snapshot UI" >&2
            # The provider may have run successfully while its chosen output
            # failed. Show hook states and timing without logging page data.
            awk -v owner="$supplementary_plugin" -v output="$output_plugin" '
                /^on_(Snapshot|CrawlSetup)__/ && ($2 == "failed" || index($1, "_" owner) || index($1, "_" output)) {
                    print $1, $2, $4
                }
            ' "$capture_log" >&2
            if [[ -n "$UNAVAILABLE_OUT" ]] && (
                cd "$DATA_DIR"
                UI_SCREENSHOT_PLAN="$PLUGIN_SCREENSHOT_PLAN" UI_SCREENSHOT_SNAPSHOT_ID="$snapshot_id" \
                    UI_SCREENSHOT_OWNER="$supplementary_plugin" UI_SCREENSHOT_SOURCE_URL="$source_url" \
                    uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                    'import json, os; from pathlib import Path; from screenshot_gallery_helpers import record_unavailable_recipe; plan=json.loads(Path(os.environ["UI_SCREENSHOT_PLAN"]).read_text()); raise SystemExit(not record_unavailable_recipe(plan, os.environ["UI_SCREENSHOT_SNAPSHOT_ID"], os.environ["UI_SCREENSHOT_OWNER"], os.environ["UI_SCREENSHOT_SOURCE_URL"], Path(os.environ["UI_SCREENSHOT_UNAVAILABLE_OUT"])))'
            ); then
                continue
            fi
            # A missing hook or a failed delegated preview may leave no
            # terminal owner row. Preserve siblings sharing this source URL.
            if [[ -n "$UNAVAILABLE_OUT" ]]; then
                record_unavailable --source-url "$source_url" "$supplementary_plugin"
                continue
            fi
            cat "$capture_log" >&2
            cat "$discovery_report" >&2
            exit 1
        fi

        capture_mode="$(uv run --no-cache --project "$REPO_DIR" python -c \
            'import json,sys; recipe=json.load(open(sys.argv[1]))["overrides"][sys.argv[2]]; text=recipe.get("wait_for_text", ""); mode="model:" if recipe.get("output_ready", {}).get("positive_attribute") == "data-rendered-triangles" else "wait-preview-text:"; print(mode + text if text else "")' \
            "$PLUGIN_SCREENSHOT_PLAN" "$supplementary_plugin")"
        recipe_url="$(uv run --no-cache --project "$REPO_DIR" python -c 'import json,sys; print(json.load(open(sys.argv[1]))["overrides"][sys.argv[2]]["url"])' "$PLUGIN_SCREENSHOT_PLAN" "$supplementary_plugin")"
        if [[ "$source_url" == "$recipe_url" ]]; then
            VIEWS+=("Snapshot View ($supplementary_plugin)|$snapshot_view_url#$preview_path|$snapshot_view_path|archivebox/templates/core/snapshot.html|$capture_mode")
        fi
        output_views="$(uv run --no-cache --project "$REPO_DIR" python - "$PLUGIN_SCREENSHOT_PLAN" "$supplementary_plugin" "$source_url" "$discovered_preview_url" <<'PYVIEWS'
import json, sys
from urllib.parse import urljoin, urlsplit
recipe = json.load(open(sys.argv[1]))["overrides"][sys.argv[2]]
for output in recipe.get("outputs", []):
    if output.get("url", recipe["url"]) != sys.argv[3]:
        continue
    url = urljoin(sys.argv[4], output["path"])
    ready = output.get("ready", recipe.get("output_ready", {}))
    mode = "wait-selector:" + ready["selector"] if ready.get("selector") else ""
    print("|".join((output["name"], url, urlsplit(url).path, "archivebox/misc/serve_static.py", mode)))
PYVIEWS
        )"
        while IFS= read -r output_view; do
            [[ -z "$output_view" ]] || VIEWS+=("$output_view")
        done <<<"$output_views"
    done
    local discovery_status=$?
    if [[ -n "$timing_label" ]]; then
        printf '[gallery-timing] recipe=%s stage=discovery_gate elapsed_s=%d\n' "$timing_label" "$((SECONDS - discovery_started))" >&2 || :
    fi
    return "$discovery_status"
}

if [[ -n "$PLUGIN_VIEWS" ]]; then
    VIEWS=()
    example_rows="$(uv run --no-cache --project "$REPO_DIR" python -c \
        'import json,sys; plan=json.load(open(sys.argv[1])); print("\n".join("|".join((",".join(example["plugins"]), example["url"])) for example in plan["examples"]))' \
        "$PLUGIN_SCREENSHOT_PLAN")"
    while IFS='|' read -r example_plugins example_url; do
        [[ -z "$example_plugins" ]] || add_supplementary_template_capture "$example_plugins" "$example_url"
    done <<<"$example_rows"
fi

importer_count="$(uv run --no-cache --project "$REPO_DIR" python -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["importer_views"]))' "$PLUGIN_SCREENSHOT_PLAN")"
if [[ "$importer_count" != "0" ]]; then
    (
        cd "$DATA_DIR"
        uv run --no-cache --project "$REPO_DIR" python - "$ADMIN_BASE_URL" "$PLUGIN_SCREENSHOT_PLAN" "$SCOPED_GALLERY_OPT_INS" <<'PYIMPORTERS'
import json, os, sys, traceback
from pathlib import Path
from screenshot_gallery_helpers import importer_view_names, prepare_importers, record_unavailable_views

plan = json.load(open(sys.argv[2]))
opt_ins = plan["capture_opt_ins"] if sys.argv[3] == "1" else None

for recipe in plan["importer_views"]:
    try:
        print("\n".join(prepare_importers(sys.argv[1], [recipe], capture_opt_ins=opt_ins)))
    except Exception:
        if not (report := os.environ.get("UI_SCREENSHOT_UNAVAILABLE_OUT")):
            raise
        traceback.print_exc()
        names = [recipe["settings_example"]["view"]] if "settings_example" in recipe else importer_view_names(recipe["name"])
        record_unavailable_views(plan, names, Path(report))
PYIMPORTERS
    ) >"$CAPTURE_ROOT/importer-views.txt"
    while IFS= read -r importer_view; do
        [[ -z "$importer_view" ]] || VIEWS+=("$importer_view")
    done <"$CAPTURE_ROOT/importer-views.txt"
fi

if [[ -n "$PLUGIN_VIEWS" ]]; then
    NODE_PATH="$ABXPKG_LIB_DIR/pnpm/packages/chrome/node_modules" \
        CHROME_BINARY="$SCREENSHOT_CHROME_BINARY" \
        SCREENSHOT_USER_DATA_DIR="$PERSONAS_DIR/$ACTIVE_PERSONA/chrome_profile" \
        SCREENSHOT_LOGIN_USERNAME="$USERNAME" SCREENSHOT_LOGIN_PASSWORD="$PASSWORD" \
        node "$REPO_DIR/bin/screenshot_gallery_helpers.js" "$ADMIN_BASE_URL/admin/login/" "$CAPTURE_ROOT/persona-login.png" >/dev/null
fi

config_views="$(uv run --no-cache --project "$REPO_DIR" python -c \
    'import json,sys; print("\n".join("|".join(view[key] for key in ("name", "path", "source", "mode")) for view in json.load(open(sys.argv[1]))["config_views"]))' \
    "$PLUGIN_SCREENSHOT_PLAN")"
while IFS='|' read -r config_name config_path config_source config_mode; do
    [[ -z "$config_path" ]] && continue
    # Server-scoped settings are edited on the current Machine, not on a crawl.
    if [[ "$config_mode" == machine-config:* ]]; then
        machine_id="$(cd "$DATA_DIR"; uv run --no-sync --project "$REPO_DIR" archivebox manage shell --no-imports -c 'from archivebox.machine.models import Machine; print(Machine.current().pk)')"
        config_path="/admin/machine/machine/$machine_id/change/"
        config_mode="plugin-config:${config_mode#machine-config:}"
    fi
    VIEWS+=("$config_name|$ADMIN_BASE_URL$config_path|$config_path|$config_source|$config_mode")
done <<<"$config_views"

capture_index=0
while [[ "$capture_index" -lt "${#VIEWS[@]}" ]]; do
    view="${VIEWS[$capture_index]}"
    IFS='|' read -r name url expected_path source capture_mode <<<"$view"
    capture_index=$((capture_index + 1))
    # A targeted gallery run can start with an empty collection. Seed only
    # the requested view, once for all three viewport sizes.
    if [[ "$source" == */templates/snapshot_list/*/index.html ]]; then
        (
            cd "$DATA_DIR"
            UI_SCREENSHOT_NAME="$name" PLUGIN_SCREENSHOT_PLAN="$PLUGIN_SCREENSHOT_PLAN" uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                'import os; from screenshot_gallery_helpers import prepare_snapshot_list_view; prepare_snapshot_list_view(os.environ["PLUGIN_SCREENSHOT_PLAN"], os.environ["UI_SCREENSHOT_NAME"])'
        ) || { record_unavailable "$name"; continue; }
    fi
    # A timegate redirects to a capture-specific path. Validate that exact
    # destination just as we do for the other saved snapshot views.
    if [[ "$expected_path" == /archive/https://* || "$expected_path" == /archive/http://* ]]; then
        expected_path="$(cd "$DATA_DIR" && UI_SCREENSHOT_PATH="$expected_path" uv run --no-sync --project "$REPO_DIR" archivebox manage shell --no-imports -c \
            'import os; from screenshot_gallery_helpers import prepare_snapshot_view; print(prepare_snapshot_view(os.environ["UI_SCREENSHOT_PATH"]))'
        )" || { record_unavailable "$name"; continue; }
        url="$PUBLIC_BASE_URL$expected_path"
    fi
    if [[ "$capture_mode" == "live-progress" ]]; then
        EXAMPLE_CAPTURE_STARTED_AT="$( (
            cd "$DATA_DIR"
            uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                'from django.utils import timezone; print(timezone.now().isoformat())'
        ) | tail -1)"
        # Capture a public page, just as a user would, for the live browser view.
        LIVE_SOURCE_URL="https://news.ycombinator.com/?gallery=live-progress"
        echo "[*] Starting a live Hacker News capture for the progress view"
        (run_gallery_add "" "$LIVE_SOURCE_URL") >"$CAPTURE_ROOT/article-live-capture.log" 2>&1 &
        ARCHIVE_PID=$!

        # Open the detail page once archiving starts, so its initial state and
        # the live monitor both show the capture in progress.
        LIVE_SNAPSHOT_VIEW_URL=""
        for _attempt in $(seq 1 120); do
            LIVE_SNAPSHOT_RECORD="$( (
                cd "$DATA_DIR"
                UI_SCREENSHOT_SOURCE_URL="$LIVE_SOURCE_URL" UI_SCREENSHOT_CAPTURE_STARTED_AT="$EXAMPLE_CAPTURE_STARTED_AT" uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                    'import os; from urllib.parse import urlsplit; from django.utils.dateparse import parse_datetime; from archivebox.core.models import Snapshot; from archivebox.core.routes_util import build_snapshot_detail_url; started_at=parse_datetime(os.environ["UI_SCREENSHOT_CAPTURE_STARTED_AT"]); snapshot=Snapshot.objects.filter(url=os.environ["UI_SCREENSHOT_SOURCE_URL"],bookmarked_at__gte=started_at,status="started").order_by("-bookmarked_at").first(); url=build_snapshot_detail_url(snapshot.archive_path_from_db) if snapshot else ""; print(f"{url}\t{urlsplit(url).path}\t{snapshot.id}" if snapshot else "")'
            ) | tail -1)"
            if [[ -n "$LIVE_SNAPSHOT_RECORD" ]]; then
                IFS=$'\t' read -r LIVE_SNAPSHOT_VIEW_URL LIVE_SNAPSHOT_VIEW_PATH LIVE_SNAPSHOT_ID <<<"$LIVE_SNAPSHOT_RECORD"
                break
            fi
            if ! kill -0 "$ARCHIVE_PID" 2>/dev/null; then
                echo "[!] Live progress fixture capture exited before an active snapshot could be opened" >&2
                tail -100 "$CAPTURE_ROOT/article-live-capture.log" >&2
                exit 1
            fi
            sleep 1
        done
        if [[ -z "$LIVE_SNAPSHOT_VIEW_URL" ]]; then
            echo "[!] Timed out waiting for the live progress fixture snapshot" >&2
            exit 1
        fi
        url="$LIVE_SNAPSHOT_VIEW_URL"
        expected_path="$LIVE_SNAPSHOT_VIEW_PATH"
    fi
    slug="$(printf '%s' "$name" | tr '[:upper:]' '[:lower:]' | tr -cs '[:alnum:]' '-' | sed 's/^-//; s/-$//')"
    echo "[*] $name: $url"
    snapshot_header=expanded
    [[ "$name" != "Snapshot View ("* ]] || snapshot_header=collapsed
    [[ "$capture_mode" != "snapshot-collapsed" ]] || snapshot_header=collapsed
    [[ "$capture_mode" != "snapshot-expanded" && "$url" != *"?files=1" ]] || snapshot_header=expanded
    wait_for_text=""
    [[ "$capture_mode" != wait-text:* ]] || wait_for_text="${capture_mode#wait-text:}"
    wait_for_selector=""
    [[ "$expected_path" != /admin/domains/ ]] || wait_for_selector="#result_list"
    [[ "$capture_mode" != wait-selector:* ]] || wait_for_selector="${capture_mode#wait-selector:}"
    export SCREENSHOT_WAIT_FOR_MODEL=""
    [[ "$capture_mode" != "model" ]] || export SCREENSHOT_WAIT_FOR_MODEL=1
    preview_wait_for_text=""
    [[ "$capture_mode" != wait-preview-text:* ]] || preview_wait_for_text="${capture_mode#wait-preview-text:}"
    if [[ "$capture_mode" == model:* ]]; then
        export SCREENSHOT_WAIT_FOR_MODEL=1
        preview_wait_for_text="${capture_mode#model:}"
    fi
    export SCREENSHOT_LIBRARY_MENU=""
    [[ "$capture_mode" != "view-export-menu" ]] || export SCREENSHOT_LIBRARY_MENU=view-export
    [[ "$capture_mode" != "folder-search" ]] || export SCREENSHOT_LIBRARY_MENU=search
    [[ "$capture_mode" != "smart-folder" ]] || export SCREENSHOT_LIBRARY_MENU=smart
    [[ "$capture_mode" != "folder-menu" ]] || export SCREENSHOT_LIBRARY_MENU=folder
    [[ "$capture_mode" != "import-menu" ]] || export SCREENSHOT_LIBRARY_MENU=import
    [[ "$capture_mode" != "export-notification" ]] || export SCREENSHOT_LIBRARY_MENU=export
    export SCREENSHOT_PREVIEW_URL=""
    [[ "$capture_mode" != wait-preview-url:* ]] || export SCREENSHOT_PREVIEW_URL="${capture_mode#wait-preview-url:}"
    config_selector=""
    [[ "$capture_mode" != wait-selector:* ]] || config_selector="$wait_for_selector"
    [[ "$name" != "Rule scripts" ]] || config_selector="#actions"
    [[ "$capture_mode" != "persona-state" ]] || config_selector=".persona-browser-state"
    config_click_selector=""
    config_after_click_selector=""
    [[ "$capture_mode" != "navbar-tools" ]] || config_click_selector=".library-tools > summary"
    [[ "$capture_mode" != "navbar-account" ]] || config_click_selector=".navbar-user-menu > summary"
    [[ "$capture_mode" != "navbar-tools" ]] || config_after_click_selector=".library-tools[open] .navbar-menu"
    [[ "$capture_mode" != "navbar-account" ]] || config_after_click_selector=".navbar-user-menu[open] .navbar-menu"
    config_required_in_frame=""
    [[ "$capture_mode" != "navbar-tools" ]] || config_required_in_frame="$config_after_click_selector"
    if [[ "$capture_mode" == plugin-config:* ]]; then
        config_selector="[data-plugin-name='${capture_mode#plugin-config:}']"
        config_click_selector="[role='tab'][data-plugin='${capture_mode#plugin-config:}']"
        config_after_click_selector="$config_selector:not([hidden])"
        config_required_in_frame="$config_after_click_selector .plugin-title-row"
        # Keep the Machine settings heading in view on narrow screens.
        [[ "$expected_path" != /admin/machine/machine/* ]] || config_selector="#plugin-settings"
    fi
    screenshot_user_data_dir="$PERSONAS_DIR/$ACTIVE_PERSONA/chrome_profile"
    [[ "$capture_mode" != "public" ]] || screenshot_user_data_dir="$CAPTURE_ROOT/public-browser-profile"
    # Commit one complete set together. A failed mobile render must not
    # overwrite the last verified desktop/tablet files or enter the manifest.
    view_root="$CAPTURE_ROOT/$(printf '%02d' "$capture_index")"
    view_manifest="$CAPTURE_ROOT/view.jsonl"
    : >"$view_manifest"
    view_timing_report=""
    while IFS='|' read -r profile _viewport_width _viewport_height; do
        filename="$slug-$profile.png"
        capture_dir="$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/$profile"
        timing_report_path="$view_timing_report"
        screenshot_path=""
        if [[ "$capture_mode" == "setup-wizard" ]]; then
            screenshot_path="$capture_dir/screenshot.png"
            if [[ "$profile" == "desktop" ]]; then
                SETUP_DATA_DIR="$CAPTURE_ROOT/setup-wizard-data"
                SETUP_PORT="$(uv run --no-cache --project "$REPO_DIR" python - <<'PY'
import socket

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    print(sock.getsockname()[1])
PY
)"
                # Auto mode isolates privileged routes on admin.BASE_URL. Waiting
                # for the real browser probes prevents publishing transient errors.
                SETUP_BASE_URL="http://admin.archivebox.localhost:$SETUP_PORT"
                SETUP_HOST_RESOLVER_RULES="MAP *.archivebox.localhost 127.0.0.1, MAP archivebox.localhost 127.0.0.1"
                mkdir -p "$SETUP_DATA_DIR" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/desktop" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/tablet" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/mobile"
                (
                    cd "$SETUP_DATA_DIR"
                    BASE_URL='' SERVER_SECURITY_MODE=auto uv run --no-cache --project "$REPO_DIR" archivebox init --quick
                    UI_SCREENSHOT_USERNAME="$USERNAME" UI_SCREENSHOT_PASSWORD="$PASSWORD" \
                        BASE_URL='' SERVER_SECURITY_MODE=auto uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                        'import os; from django.contrib.auth import get_user_model; get_user_model().objects.create_superuser(username=os.environ["UI_SCREENSHOT_USERNAME"], password=os.environ["UI_SCREENSHOT_PASSWORD"])'
                )
                (
                    cd "$SETUP_DATA_DIR"
                    BASE_URL='' SERVER_SECURITY_MODE=auto \
                        exec uv run --no-cache --project "$REPO_DIR" archivebox server "127.0.0.1:$SETUP_PORT"
                ) >"$SETUP_DATA_DIR/ui-screenshot-setup-wizard-server.log" 2>&1 &
                SETUP_SERVER_PID=$!
                setup_ready=0
                for _setup_attempt in $(seq 1 60); do
                    if ! kill -0 "$SETUP_SERVER_PID" 2>/dev/null; then
                        echo "[!] Setup-wizard ArchiveBox exited before becoming ready" >&2
                        tail -100 "$SETUP_DATA_DIR/ui-screenshot-setup-wizard-server.log" >&2
                        exit 1
                    fi
                    if curl --fail --silent --show-error --resolve "admin.archivebox.localhost:$SETUP_PORT:127.0.0.1" "$SETUP_BASE_URL/admin/login/" >/dev/null; then
                        setup_ready=1
                        break
                    fi
                    sleep 1
                done
                if [[ "$setup_ready" != "1" ]]; then
                    echo "[!] Setup-wizard ArchiveBox did not become ready within 60 seconds" >&2
                    tail -100 "$SETUP_DATA_DIR/ui-screenshot-setup-wizard-server.log" >&2
                    exit 1
                fi
                setup_variants="$(printf \
                    '[{"path":"%s","width":1600,"height":1000},{"path":"%s","width":1024,"height":1366},{"path":"%s","width":390,"height":844}]' \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/desktop/screenshot.png" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/tablet/screenshot.png" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/mobile/screenshot.png")"
                # Frame the overview. The Wayback checkbox lives inside the collapsed
                # Permissions section and scrolling to it hides the other setup steps.
                NODE_PATH="$ABXPKG_LIB_DIR/pnpm/packages/chrome/node_modules" \
                    CHROME_BINARY="$SCREENSHOT_CHROME_BINARY" \
                    SCREENSHOT_USER_DATA_DIR="$PERSONAS_DIR/setup-wizard/chrome_profile" \
                    SCREENSHOT_LOGIN_USERNAME="$USERNAME" \
                    SCREENSHOT_LOGIN_PASSWORD="$PASSWORD" \
                    SCREENSHOT_WIDTH=1600 \
                    SCREENSHOT_HEIGHT=1000 \
                    SCREENSHOT_VARIANTS_JSON="$setup_variants" \
                    SCREENSHOT_WAIT_SELECTOR="#archivebox-setup-wizard #archivebox-setup-validation.is-success" \
                    SCREENSHOT_REQUIRE_IN_FRAME_SELECTOR='#archivebox-setup-wizard [data-section="providers"] > summary' \
                    SCREENSHOT_HOST_RESOLVER_RULES="$SETUP_HOST_RESOLVER_RULES" \
                    node "$REPO_DIR/bin/screenshot_gallery_helpers.js" "$SETUP_BASE_URL/admin/login/?next=/admin/" "$screenshot_path" >"$capture_dir/report.json"
                url="$SETUP_BASE_URL/admin/"
                view_timing_report="$capture_dir/report.json"
                timing_report_path="$view_timing_report"
                kill "$SETUP_SERVER_PID" 2>/dev/null || true
                wait "$SETUP_SERVER_PID" 2>/dev/null || true
                SETUP_SERVER_PID=""
            fi
        elif [[ "$capture_mode" == "live-progress" ]]; then
            screenshot_path="$capture_dir/screenshot.png"
            if [[ "$profile" == "desktop" ]]; then
                mkdir -p \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/desktop" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/tablet" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/mobile"
                live_variants="$(printf \
                    '[{"path":"%s","width":1600,"height":1000},{"path":"%s","width":1024,"height":1366},{"path":"%s","width":390,"height":844}]' \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/desktop/screenshot.png" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/tablet/screenshot.png" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/mobile/screenshot.png")"
                NODE_PATH="$ABXPKG_LIB_DIR/pnpm/packages/chrome/node_modules" \
                    CHROME_BINARY="$SCREENSHOT_CHROME_BINARY" \
                    SCREENSHOT_USER_DATA_DIR="$PERSONAS_DIR/$ACTIVE_PERSONA/chrome_profile" \
                    SCREENSHOT_WIDTH=1600 \
                    SCREENSHOT_HEIGHT=1000 \
                    SCREENSHOT_VARIANTS_JSON="$live_variants" \
                    SCREENSHOT_REQUIRE_LIVE_PROGRESS=1 \
                    SCREENSHOT_SNAPSHOT_HEADER=expanded \
                    node "$REPO_DIR/bin/screenshot_gallery_helpers.js" "$url" "$screenshot_path" >"$capture_dir/report.json"
                view_timing_report="$capture_dir/report.json"
                timing_report_path="$view_timing_report"
            fi
        else
            screenshot_path="$capture_dir/screenshot.png"
            # Data-driven app pages such as Graph Explorer frame their content at startup.
            if [[ "$profile" == "desktop" || "$capture_mode" == wait-selector:* ]]; then
                mkdir -p \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/desktop" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/tablet" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/mobile"
                output_variants="$(printf \
                    '[{"path":"%s","width":1600,"height":1000},{"path":"%s","width":1024,"height":1366},{"path":"%s","width":390,"height":844}]' \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/desktop/screenshot.png" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/tablet/screenshot.png" \
                    "$CAPTURE_ROOT/$(printf '%02d' "$capture_index")/mobile/screenshot.png")"
                [[ "$capture_mode" != wait-selector:* ]] || output_variants="[]"
                NODE_PATH="$ABXPKG_LIB_DIR/pnpm/packages/chrome/node_modules" \
                    CHROME_BINARY="$SCREENSHOT_CHROME_BINARY" \
                    SCREENSHOT_USER_DATA_DIR="$screenshot_user_data_dir" \
                    SCREENSHOT_WIDTH="$_viewport_width" \
                    SCREENSHOT_HEIGHT="$_viewport_height" \
                    SCREENSHOT_VARIANTS_JSON="$output_variants" \
                    SCREENSHOT_APP_PLAN="$PLUGIN_SCREENSHOT_PLAN" SCREENSHOT_APP_VIEW="$name" \
                    SCREENSHOT_FULL_PAGE=0 \
                    SCREENSHOT_COLLAPSE_FILTERS=1 \
                    SCREENSHOT_CLICK_SELECTOR="$config_click_selector" \
                    SCREENSHOT_AFTER_CLICK_WAIT_SELECTOR="$config_after_click_selector" \
                    SCREENSHOT_SCROLL_SELECTOR="$config_selector" \
                    SCREENSHOT_REQUIRE_IN_FRAME_SELECTOR="$config_required_in_frame" \
                    SCREENSHOT_SNAPSHOT_HEADER="$snapshot_header" \
                    SCREENSHOT_WAIT_FOR_TEXT="$wait_for_text" \
                    SCREENSHOT_WAIT_SELECTOR="$wait_for_selector" \
                    SCREENSHOT_PREVIEW_WAIT_FOR_TEXT="$preview_wait_for_text" \
                    node "$REPO_DIR/bin/screenshot_gallery_helpers.js" "$url" "$screenshot_path" >"$capture_dir/report.json" \
                    || { record_unavailable "$name"; continue 2; }
                view_timing_report="$capture_dir/report.json"
                timing_report_path="$view_timing_report"
                uv run --no-cache --project "$REPO_DIR" "$REPO_DIR/bin/screenshot_gallery_helpers.py" validate \
                    "$capture_dir/report.json" "$expected_path" || { record_unavailable "$name"; continue 2; }
            fi
        fi
        if [[ -z "$screenshot_path" || ! -s "$screenshot_path" ]]; then
            echo "[!] Screenshot capture did not produce a $profile PNG for $url" >&2
            record_unavailable "$name"
            continue 2
        fi
        UI_SCREENSHOT_NAME="$name" UI_SCREENSHOT_URL="$url" UI_SCREENSHOT_SOURCE="$source" \
            UI_SCREENSHOT_FILENAME="$filename" UI_SCREENSHOT_PROFILE="$profile" \
            UI_SCREENSHOT_TIMING_REPORT="$timing_report_path" \
            uv run --no-cache --project "$REPO_DIR" "$REPO_DIR/bin/screenshot_gallery_helpers.py" append \
                "$view_manifest" "$screenshot_path" || { record_unavailable "$name"; continue 2; }
    done <<<"$CAPTURE_PROFILES"
    while IFS='|' read -r profile _viewport_width _viewport_height; do
        cp "$view_root/$profile/screenshot.png" "$OUTPUT_DIR/$slug-$profile.png"
        cp "$view_root/$profile/screenshot.png" "$PUBLIC_OUTPUT_DIR/$slug-$profile.png"
    done <<<"$CAPTURE_PROFILES"
    cat "$view_manifest" >>"$MANIFEST_FILE"

    # Capture the public views before login because the real admin-login hint
    # intentionally redirects authenticated personas away from /public/.
    if [[ "$name" == "Public snapshot list" ]]; then
        echo "[*] Logging in through the real $ACTIVE_PERSONA browser persona"
        NODE_PATH="$ABXPKG_LIB_DIR/pnpm/packages/chrome/node_modules" \
            CHROME_BINARY="$SCREENSHOT_CHROME_BINARY" \
            SCREENSHOT_USER_DATA_DIR="$PERSONAS_DIR/$ACTIVE_PERSONA/chrome_profile" \
            SCREENSHOT_LOGIN_USERNAME="$USERNAME" \
            SCREENSHOT_LOGIN_PASSWORD="$PASSWORD" \
            SCREENSHOT_WIDTH=1600 \
            SCREENSHOT_HEIGHT=1000 \
            SCREENSHOT_COLLAPSE_FILTERS=1 \
            node "$REPO_DIR/bin/screenshot_gallery_helpers.js" "$ADMIN_BASE_URL/admin/login/" "$CAPTURE_ROOT/persona-login.png" >/dev/null

        (
            cd "$DATA_DIR"
            UI_LIBRARY_ADMIN_URL="$ADMIN_BASE_URL" UI_LIBRARY_USERNAME="$USERNAME" UI_LIBRARY_PASSWORD="$PASSWORD" \
                UI_LIBRARY_WEBHOOK_IDS_FILE="$CAPTURE_ROOT/webhook-ids.json" \
                uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                'import json, os; from pathlib import Path; from screenshot_gallery_helpers import prepare_webhooks; ids=prepare_webhooks(os.environ["UI_LIBRARY_ADMIN_URL"], os.environ["UI_LIBRARY_USERNAME"], os.environ["UI_LIBRARY_PASSWORD"]); Path(os.environ["UI_LIBRARY_WEBHOOK_IDS_FILE"]).write_text(json.dumps(ids))'
        )
        echo "[*] Capturing Hacker News and current top stories with automatic tag and summary plugins"
        (
            cd "$DATA_DIR"
            OPENCODE_ENABLED=True UI_LIBRARY_ADMIN_URL="$ADMIN_BASE_URL" UI_LIBRARY_EVIDENCE_DIR="$CAPTURE_ROOT" \
                UI_SCREENSHOT_AI_MODEL="${UI_SCREENSHOT_AI_MODEL:-openai/gpt-5.4-mini}" \
                uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                'import os; from screenshot_gallery_helpers import prepare_library; prepare_library(os.environ["UI_LIBRARY_EVIDENCE_DIR"], model=os.environ["UI_SCREENSHOT_AI_MODEL"])'
        )
        while IFS= read -r ai_view; do
            [[ -z "$ai_view" ]] || VIEWS+=("$ai_view")
        done <"$CAPTURE_ROOT/ai-views.txt"
        UI_LIBRARY_CRAWL_ID="$(cat "$CAPTURE_ROOT/library-crawl-id.txt")"

        echo "[*] Populating empty configuration views through the real Django admin UI"
        # ReplayWeb.page uses service workers, so the exported files need an
        # actual HTTP localhost origin with byte ranges for larger recordings.
        mkdir -p "$CAPTURE_ROOT/site-exports"
        SITE_EXPORT_PORT="$(uv run --no-sync --project "$REPO_DIR" python -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
        (
            cd "$DATA_DIR"
            exec uv run --no-sync --project "$REPO_DIR" python "$REPO_DIR/bin/screenshot_gallery_helpers.py" serve-exports "$SITE_EXPORT_PORT" \
                --directory "$CAPTURE_ROOT/site-exports"
        ) >"$CAPTURE_ROOT/site-export-server.log" 2>&1 &
        SITE_EXPORT_SERVER_PID=$!
        for gallery_phase in prepare snapshot; do
            NODE_PATH="$ABXPKG_LIB_DIR/pnpm/packages/chrome/node_modules" \
                CHROME_BINARY="$SCREENSHOT_CHROME_BINARY" \
                SCREENSHOT_USER_DATA_DIR="$PERSONAS_DIR/$ACTIVE_PERSONA/chrome_profile" \
                UI_LIBRARY_CRAWL_ID="$UI_LIBRARY_CRAWL_ID" \
                UI_LIBRARY_PUBLIC_URL="$PUBLIC_BASE_URL" \
                UI_LIBRARY_DATA_DIR="$DATA_DIR" \
                UI_LIBRARY_VIEWS_FILE="$CAPTURE_ROOT/library-views.txt" \
                UI_SITE_EXPORT_BASE_URL="http://127.0.0.1:$SITE_EXPORT_PORT/" \
                CREATE_API_TOKEN="$CREATE_API_TOKEN" \
                node "$REPO_DIR/bin/screenshot_gallery_helpers.js" setup "$ADMIN_BASE_URL" "$USERNAME" "$gallery_phase"
            if [[ "$gallery_phase" == prepare ]]; then
                # The real UI has warmed process-local Domains metadata before
                # the foreground capture. Begin verification in a fresh serving
                # process, without altering the collection or retrying a page.
                kill -TERM "$SERVER_PID"
                for _stop_attempt in $(seq 1 60); do
                    if ! kill -0 "$SERVER_PID" 2>/dev/null; then break; fi
                    sleep 1
                done
                if kill -0 "$SERVER_PID" 2>/dev/null; then
                    echo "[!] Owned gallery server did not stop within 60 seconds" >&2
                    tail -100 "$DATA_DIR/ui-screenshot-server.log" >&2
                    exit 1
                fi
                stop_status=0
                wait "$SERVER_PID" || stop_status=$?
                if [[ "$stop_status" != 0 && "$stop_status" != 143 ]]; then
                    echo "[!] Owned gallery server stopped with unexpected status $stop_status" >&2
                    exit 1
                fi
                SERVER_PID=""
                start_gallery_server
                stop_background_runner
            fi
        done

        while IFS= read -r library_view; do
            [[ -z "$library_view" ]] || VIEWS+=("$library_view")
        done <"$CAPTURE_ROOT/library-views.txt"

        (
            cd "$DATA_DIR"
            UI_LIBRARY_ADMIN_URL="$ADMIN_BASE_URL" UI_LIBRARY_USERNAME="$USERNAME" UI_LIBRARY_PASSWORD="$PASSWORD" \
                UI_LIBRARY_WEBHOOK_VIEWS_FILE="$CAPTURE_ROOT/webhook-views.txt" UI_LIBRARY_WEBHOOK_IDS_FILE="$CAPTURE_ROOT/webhook-ids.json" \
                uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                'import json, os; from pathlib import Path; from screenshot_gallery_helpers import gallery_entries, verify_actions; base=os.environ["UI_LIBRARY_ADMIN_URL"]; ids=json.loads(Path(os.environ["UI_LIBRARY_WEBHOOK_IDS_FILE"]).read_text()); verify_actions(base, os.environ["UI_LIBRARY_USERNAME"], os.environ["UI_LIBRARY_PASSWORD"], ids); Path(os.environ["UI_LIBRARY_WEBHOOK_VIEWS_FILE"]).write_text("\n".join(gallery_entries(base, ids))+"\n")'
        )
        while IFS= read -r webhook_view; do
            [[ -z "$webhook_view" ]] || VIEWS+=("$webhook_view")
        done <"$CAPTURE_ROOT/webhook-views.txt"

        # Start this capture only when its three-viewport group is dequeued.
        # Earlier library/Rules screenshots may take longer than the capture.
        VIEWS+=(
            "Snapshot View (capture in progress)|||archivebox/templates/core/snapshot.html|live-progress"
        )

        RECORD_CONFIG="$( (
            cd "$DATA_DIR"
            UI_SCREENSHOT_SOURCE_URL="$EXAMPLE_URL" uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                'import os; from django.db.models import Count; from archivebox.core.models import Snapshot, ArchiveResult, Tag; from archivebox.crawls.models import Crawl, CrawlSchedule; from archivebox.personas.models import Persona; from archivebox.machine.models import Machine, NetworkInterface, Binary, Process; from archivebox.api.models import APIToken; from django.contrib.auth import get_user_model; from archivebox.core.routes_util import build_snapshot_detail_url, build_snapshot_files_url; from urllib.parse import urlsplit; recent=list(Snapshot.objects.filter(url=os.environ["UI_SCREENSHOT_SOURCE_URL"],status=Snapshot.StatusChoices.SEALED).order_by("-bookmarked_at").values_list("id", flat=True)[:1000]); counts=dict(ArchiveResult.objects.filter(snapshot_id__in=recent,status="succeeded").values_list("snapshot_id").annotate(Count("id"))); snapshot_id=str(max(recent,key=lambda item: counts.get(item,0))); snapshot=Snapshot.objects.get(id=snapshot_id); snapshot_url=build_snapshot_detail_url(snapshot.archive_path_from_db); snapshot_path=urlsplit(snapshot_url).path; snapshot_files_url=build_snapshot_files_url(snapshot_id); snapshot_files_path=urlsplit(snapshot_files_url).path; result=ArchiveResult.objects.filter(snapshot_id=snapshot_id,status="succeeded").order_by("-output_size").first() or ArchiveResult.objects.filter(snapshot_id=snapshot_id).first(); tag=snapshot.tags.first() or Tag.objects.first(); crawl=snapshot.crawl or Crawl.objects.order_by("-created_at").first(); schedule=CrawlSchedule.objects.order_by("-created_at").first(); persona=Persona.objects.exclude(name="Default").order_by("-created_at").first() or Persona.objects.first(); machine=Machine.objects.order_by("-modified_at").first(); interface=NetworkInterface.objects.order_by("-modified_at").first(); binary=Binary.objects.order_by("-modified_at").first(); process=Process.objects.order_by("-created_at").first(); token=APIToken.objects.order_by("-created_at").first(); user=get_user_model().objects.get(username="'"$USERNAME"'"); values={"SNAPSHOT_ID":snapshot_id,"SNAPSHOT_VIEW_URL":snapshot_url,"SNAPSHOT_VIEW_PATH":snapshot_path,"SNAPSHOT_FILES_URL":snapshot_files_url,"SNAPSHOT_FILES_PATH":snapshot_files_path,"ARCHIVERESULT_ID":str(result.id),"TAG_ID":str(tag.id),"USER_ID":str(user.id),"CRAWL_ID":str(crawl.id),"SCHEDULE_ID":str(schedule.id),"PERSONA_ID":str(persona.id),"MACHINE_ID":str(machine.id),"INTERFACE_ID":str(interface.id),"BINARY_ID":str(binary.id),"PROCESS_ID":str(process.id),"TOKEN_ID":str(token.id)}; [print(f"{key}={value}") for key,value in values.items()]'
        ) | tail -17)"
        eval "$RECORD_CONFIG"

        VIEWS+=(
            "Add URLs|$ADMIN_BASE_URL/add/|/add/|archivebox/core/views.py"
            "Admin dashboard|$ADMIN_BASE_URL/admin/|/admin/|archivebox/core/admin_site.py"
            "Server Management|$ADMIN_BASE_URL/admin/|/admin/|archivebox/templates/admin/index.html|wait-selector:.abx-admin-server"
            "Snapshots table|$ADMIN_BASE_URL/admin/core/snapshot/|/admin/core/snapshot/|archivebox/core/admin_snapshots.py"
            "Snapshots grid|$ADMIN_BASE_URL/admin/core/snapshot/grid/|/admin/core/snapshot/grid/|archivebox/templates/admin/snapshots_grid.html"
            "Snapshot admin detail|$ADMIN_BASE_URL/admin/core/snapshot/$SNAPSHOT_ID/change/|/admin/core/snapshot/$SNAPSHOT_ID/change/|archivebox/core/admin_snapshots.py"
            "Snapshot files|$SNAPSHOT_FILES_URL|$SNAPSHOT_FILES_PATH|archivebox/templates/core/static_index.html"
            "Archive results|$ADMIN_BASE_URL/admin/core/archiveresult/|/admin/core/archiveresult/|archivebox/core/admin_archiveresults.py"
            "Archive result detail|$ADMIN_BASE_URL/admin/core/archiveresult/$ARCHIVERESULT_ID/change/|/admin/core/archiveresult/$ARCHIVERESULT_ID/change/|archivebox/core/admin_archiveresults.py"
            "Tags|$ADMIN_BASE_URL/admin/core/tag/|/admin/core/tag/|archivebox/core/admin_tags.py"
            "Tag detail|$ADMIN_BASE_URL/admin/core/tag/$TAG_ID/change/|/admin/core/tag/$TAG_ID/change/|archivebox/core/admin_tags.py"
            "Users|$ADMIN_BASE_URL/admin/auth/user/|/admin/auth/user/|archivebox/core/admin_users.py"
            "User detail|$ADMIN_BASE_URL/admin/auth/user/$USER_ID/change/|/admin/auth/user/$USER_ID/change/|archivebox/core/admin_users.py"
            "Crawls|$ADMIN_BASE_URL/admin/crawls/crawl/|/admin/crawls/crawl/|archivebox/crawls/admin.py"
            "Crawl detail|$ADMIN_BASE_URL/admin/crawls/crawl/$CRAWL_ID/change/|/admin/crawls/crawl/$CRAWL_ID/change/|archivebox/crawls/admin.py"
            "Crawl schedules|$ADMIN_BASE_URL/admin/crawls/crawlschedule/|/admin/crawls/crawlschedule/|archivebox/crawls/admin.py"
            "Crawl schedule detail|$ADMIN_BASE_URL/admin/crawls/crawlschedule/$SCHEDULE_ID/change/|/admin/crawls/crawlschedule/$SCHEDULE_ID/change/|archivebox/crawls/admin.py"
            "Personas|$ADMIN_BASE_URL/admin/personas/persona/|/admin/personas/persona/|archivebox/personas/admin.py"
            "Persona detail|$ADMIN_BASE_URL/admin/personas/persona/$PERSONA_ID/change/|/admin/personas/persona/$PERSONA_ID/change/|archivebox/personas/admin.py"
            "Persona browser state|$ADMIN_BASE_URL/admin/personas/persona/$PERSONA_ID/change/|/admin/personas/persona/$PERSONA_ID/change/|archivebox/personas/state_forms.py|persona-state"
            "Machines|$ADMIN_BASE_URL/admin/machine/machine/|/admin/machine/machine/|archivebox/machine/admin.py"
            "Machine settings|$ADMIN_BASE_URL/admin/machine/machine/$MACHINE_ID/change/|/admin/machine/machine/$MACHINE_ID/change/|archivebox/machine/admin.py"
            "Network interfaces|$ADMIN_BASE_URL/admin/machine/networkinterface/|/admin/machine/networkinterface/|archivebox/machine/admin.py"
            "Network interface detail|$ADMIN_BASE_URL/admin/machine/networkinterface/$INTERFACE_ID/change/|/admin/machine/networkinterface/$INTERFACE_ID/change/|archivebox/machine/admin.py"
            "Binaries|$ADMIN_BASE_URL/admin/machine/binary/|/admin/machine/binary/|archivebox/machine/admin.py"
            "Binary detail|$ADMIN_BASE_URL/admin/machine/binary/$BINARY_ID/change/|/admin/machine/binary/$BINARY_ID/change/|archivebox/machine/admin.py"
            "Processes|$ADMIN_BASE_URL/admin/machine/process/|/admin/machine/process/|archivebox/machine/admin.py"
            "Process detail|$ADMIN_BASE_URL/admin/machine/process/$PROCESS_ID/change/|/admin/machine/process/$PROCESS_ID/change/|archivebox/machine/admin.py"
            "API tokens|$ADMIN_BASE_URL/admin/api/apitoken/|/admin/api/apitoken/|archivebox/api/admin.py"
            "API token detail|$ADMIN_BASE_URL/admin/api/apitoken/$TOKEN_ID/change/|/admin/api/apitoken/$TOKEN_ID/change/|archivebox/api/admin.py"
            "Environment|$ADMIN_BASE_URL/admin/environment/|/admin/environment/|archivebox/core/settings.py"
            "Configuration|$ADMIN_BASE_URL/admin/environment/config/|/admin/environment/config/|archivebox/core/views.py"
            "Configuration detail|$ADMIN_BASE_URL/admin/environment/config/BASE_URL/|/admin/environment/config/BASE_URL/|archivebox/core/views.py"
            "Dependencies|$ADMIN_BASE_URL/admin/environment/binaries/|/admin/environment/binaries/|archivebox/config/views.py"
            "Dependency detail|$ADMIN_BASE_URL/admin/environment/binaries/abxbus/|/admin/environment/binaries/abxbus/|archivebox/config/views.py"
            "Plugins|$ADMIN_BASE_URL/admin/environment/plugins/|/admin/environment/plugins/|archivebox/plugins/views.py"
            "Workers|$ADMIN_BASE_URL/admin/environment/workers/|/admin/environment/workers/|archivebox/config/views.py"
            "Worker detail|$ADMIN_BASE_URL/admin/environment/workers/supervisord/|/admin/environment/workers/supervisord/|archivebox/config/views.py"
            "Logs|$ADMIN_BASE_URL/admin/environment/logs/|/admin/environment/logs/|archivebox/config/views.py"
            "Log detail|$ADMIN_BASE_URL/admin/environment/logs/supervisord/|/admin/environment/logs/supervisord/|archivebox/config/views.py"
        )

    fi

    if [[ "$name" == "Snapshot View (capture in progress)" ]]; then
        if ! wait "$ARCHIVE_PID"; then
            echo "[!] Live progress fixture capture failed after the screenshot" >&2
            tail -100 "$CAPTURE_ROOT/article-live-capture.log" >&2
            exit 1
        fi
        ARCHIVE_PID=""
        stop_background_runner

        # Use the independently archived Ars reference for genuine plugin
        # outputs. Wait until the live fixture finishes to avoid contention.
        SNAPSHOT_DISCOVERY_REPORT="$CAPTURE_ROOT/snapshot-output-discovery.json"
        NODE_PATH="$ABXPKG_LIB_DIR/pnpm/packages/chrome/node_modules" \
            CHROME_BINARY="$SCREENSHOT_CHROME_BINARY" \
            SCREENSHOT_USER_DATA_DIR="$PERSONAS_DIR/$ACTIVE_PERSONA/chrome_profile" \
            SCREENSHOT_SNAPSHOT_HEADER=expanded \
            SCREENSHOT_WIDTH=1600 \
            SCREENSHOT_HEIGHT=1000 \
            node "$REPO_DIR/bin/screenshot_gallery_helpers.js" "$SNAPSHOT_VIEW_URL" "$CAPTURE_ROOT/snapshot-output-discovery.png" >"$SNAPSHOT_DISCOVERY_REPORT"
        # A native plugin can be absent while the snapshot itself is usable.
        SNAPSHOT_OUTPUT_PLUGINS="$(uv run --no-sync --project "$REPO_DIR" python - "$PLUGIN_SCREENSHOT_PLAN" "$SNAPSHOT_DISCOVERY_REPORT" "$MAX_VIEWS" "$PLUGIN_VIEWS" <<'PYOUTPUTS'
import json
import os, sys
from pathlib import Path
from urllib.parse import urlsplit
from screenshot_gallery_helpers import record_unavailable_views

plan = json.loads(Path(sys.argv[1]).read_text())
report = json.loads(Path(sys.argv[2]).read_text())
outputs = [output for output in report["checks"]["snapshotOutputs"] if output["plugin"] not in plan["overrides"]]
available = {output["plugin"] for output in outputs}
missing = sorted(
    name for name, plugin in plan["owned_views"].items()
    if name == f"Snapshot View ({plugin})" and plugin not in plan["overrides"] and plugin not in available
)
if missing and sys.argv[3] == "0" and not sys.argv[4]:
    if not (report := os.environ.get("UI_SCREENSHOT_UNAVAILABLE_OUT")):
        raise SystemExit(f"required UI screenshot coverage is missing: {', '.join(missing)}")
    record_unavailable_views(plan, missing, Path(report))
for output in outputs:
    mode = "wait-preview:microbial ballistics" if urlsplit(output["previewUrl"]).path.endswith(".wacz") else ""
    print(output["plugin"], output["outputPath"], mode, sep="\t")
PYOUTPUTS
        )"
        if [[ -z "$SNAPSHOT_OUTPUT_PLUGINS" ]]; then
            echo "[!] The Ars Technica snapshot detail page exposed no selectable outputs" >&2
            exit 1
        fi
        while IFS=$'\t' read -r plugin_name output_path output_capture_mode; do
            [[ -z "$plugin_name" ]] && continue
            VIEWS+=("Snapshot View ($plugin_name)|$SNAPSHOT_VIEW_URL#$output_path|$SNAPSHOT_VIEW_PATH|archivebox/templates/core/snapshot.html|$output_capture_mode")
        done <<<"$SNAPSHOT_OUTPUT_PLUGINS"
        # Report malformed partitioning as capture failure, never as an empty
        # process substitution and a best-effort gallery.
        supplementary_recipes="$CAPTURE_ROOT/supplementary-recipes.txt"
        uv run --no-sync --project "$REPO_DIR" python "$REPO_DIR/bin/screenshot_gallery_helpers.py" recipes \
            "$PLUGIN_SCREENSHOT_PLAN" "$SPLIT_PUBLIC" >"$supplementary_recipes"
        while IFS='|' read -r example_plugins example_url; do
            [[ -z "$example_plugins" ]] && continue
            add_supplementary_template_capture "$example_plugins" "$example_url"
        done <"$supplementary_recipes"

        # Use a page with no reserved ad space so the archive starts below the collapsed header.
        collapsed_view="$( (
            cd "$DATA_DIR"
            UI_SCREENSHOT_SOURCE_URL="$COLLAPSED_HEADER_URL" uv run --no-cache --project "$REPO_DIR" archivebox manage shell --no-imports -c \
                'import os; from urllib.parse import urlsplit; from archivebox.core.models import Snapshot; from archivebox.core.routes_util import build_snapshot_detail_url; snapshot = Snapshot.objects.filter(url=os.environ["UI_SCREENSHOT_SOURCE_URL"], status=Snapshot.StatusChoices.SEALED).latest("bookmarked_at"); url = build_snapshot_detail_url(snapshot.archive_path_from_db); print(f"{url}|{urlsplit(url).path}")'
        ) | tail -1)"
        VIEWS+=("Snapshot View (header collapsed)|$collapsed_view|archivebox/templates/core/snapshot.html|snapshot-collapsed")
    fi
    if [[ "$MAX_VIEWS" != "0" && "$capture_index" -ge "$MAX_VIEWS" ]]; then
        break
    fi
done

if [[ "$MAX_VIEWS" != 0 || -n "$PLUGIN_VIEWS" || "$SPLIT_PUBLIC" == 1 ]]; then
    export UI_SCREENSHOT_ALLOW_PARTIAL=1
fi
build_availability=()
if [[ -n "$UNAVAILABLE_OUT" ]]; then
    build_availability=(--unavailable "$UNAVAILABLE_OUT")
fi
uv run --no-cache --project "$REPO_DIR" "$REPO_DIR/bin/screenshot_gallery_helpers.py" build \
    "$MANIFEST_FILE" "$(dirname "$OUTPUT_DIR")/Screenshots.md" "$PUBLIC_OUTPUT_DIR/index.html" ${build_availability[@]+"${build_availability[@]}"}

if [[ -n "$MANIFEST_OUT" ]]; then
    cp "$MANIFEST_FILE" "$MANIFEST_OUT"
fi

echo "[+] Captured $capture_index views at desktop, tablet, and mobile sizes"
echo "[+] Documentation gallery: $(dirname "$OUTPUT_DIR")/Screenshots.md"
echo "[+] GitHub Pages gallery: $PUBLIC_OUTPUT_DIR/index.html"
