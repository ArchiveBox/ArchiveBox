# syntax=docker/dockerfile:1.7

# Multistage ArchiveBox Dockerfile that consumes the abx-dl runtime image.
# WHY: abx-dl owns Python, Node, Chromium, and extraction dependencies so the
# standalone downloader stays independent of ArchiveBox's server features.
# ArchiveBox-only dependencies (server plugins, supervisor, Django) belong in
# the layers added by this Dockerfile, never in the shared abx-dl base image.
# REQUIRED INSTALLATION CONTRACT — do not work around failures:
# 1. IMAGE CONSTRUCTION: preinstall ALL plugins supported by runtime="archivebox"
#    and ALL their required_binaries, regardless of default enabled state.
#    Inherit the complete downloader dependencies from the tested abx-dl image;
#    install every remaining ArchiveBox-only dependency in this image's layers,
#    including optional server plugins. Never put server dependencies in abx-dl.
#    Use the normal plugin dependency pipeline: install command -> config.json
#    required_binaries -> abxpkg. Never add manual apt/pip/npm installs to hide
#    failures in that pipeline. OS/interpreter bootstrap is a separate concern,
#    not a second hand-maintained list of plugin dependencies.
# 2. FINISHED IMAGE: archivebox install and the full plugin installation check
#    must discover everything already present and be NO-OPS offline as UID 911.
#    No downloads, package installs, sudo, or root repair may be needed to enable
#    ANY plugin or start a new crawl. Never run verification as root or manually
#    preinstall packages before it. If the inherited image lacks a downloader
#    dependency, fix/release abx-dl and consume that tested image; do not patch
#    over the missing base dependency here or repair deployed containers by SSH.
# 3. NON-CONTAINER CI: exercise real runtime auto-installation through the same
#    CLI/required_binaries/abxpkg path users invoke. GitHub's runner has
#    passwordless sudo; abxpkg must escalate automatically when needed. Never
#    manually preinstall dependencies or wrap the tested command in sudo to make
#    a failure disappear. This is distinct from the finished-image no-op test.
# 4. SIZE: the complete compressed image budget is 1100 MiB. Preserve ALL
#    user-facing functionality. Only mechanical/internal
#    optimizations are allowed. Never remove dependencies, disable features or
#    plugins, weaken assertions, or skip checks to meet a size limit. If the
#    complete image exceeds the configured limit, LET CI FAIL and explicitly
#    ask the maintainer what to do. Do not raise the limit unilaterally.
# Build abx-dl first, then point this file at it:
#   docker buildx build ../abx-dl -f ../abx-dl/Dockerfile \
#       --build-context abxbus=../abxbus \
#       --build-context abxpkg=../abxpkg \
#       --build-context abx-plugins=../abx-plugins \
#       -t archivebox/abx-dl:dev
#   docker buildx build . -f Dockerfile \
#       --build-arg ABX_DL_IMAGE=archivebox/abx-dl:dev \
#       -t archivebox:multistage

ARG ABX_DL_IMAGE=archivebox/abx-dl:main

# Build the same server as the Sonic plugin's standalone image. Its native
# ID listing and pre-1.10 index reader are required on every architecture.
FROM rust:1-slim-bookworm AS sonic
RUN apt-get update && apt-get install -y --no-install-recommends clang git make g++ && rustup component add rustfmt
WORKDIR /src
ADD --checksum=sha256:9cf63d9500286aeb77739e0ba441f0aeaf8fbaf8697fe93b2a7c4488285adc7f https://codeload.github.com/valeriansaliou/sonic/tar.gz/refs/tags/v1.10.2 /tmp/sonic.tar.gz
RUN tar -xzf /tmp/sonic.tar.gz --strip-components=1
# Drop this patch when upstream ships LISTO (valeriansaliou/sonic#445).
ADD --checksum=sha256:048d419331919c967c23ee00f76ece6caebfd9f0f6237714c7e17bc769a43a38 https://github.com/pirate/sonic/commit/8745fa32c81c6160257c1ab6e673df83fa0b3847.patch /tmp/listo.patch
RUN git apply --include='core/*' --include='server/*' /tmp/listo.patch
ADD --checksum=sha256:cf47658ed6d38c971b3614ef1fbae23b04b8b276cd101a9ae4e8d9a406e50167 https://raw.githubusercontent.com/ArchiveBox/abx-plugins/ff845bb6dbe3f96aafcf2d6c6f4840b95f60ebad/abx_plugins/plugins/search_backend_sonic/hub/iid.patch /tmp/iid.patch
RUN git apply /tmp/iid.patch
RUN cargo build --locked --release -p sonic-server --bin sonic && install -s target/release/sonic /usr/local/bin/sonic

FROM ${ABX_DL_IMAGE} AS archivebox-runtime-base

ARG TARGETPLATFORM
ARG TARGETOS
ARG TARGETARCH
ARG TARGETVARIANT

ENV TZ=UTC \
    LANGUAGE=en_US:en \
    LC_ALL=C.UTF-8 \
    LANG=C.UTF-8 \
    DEBIAN_FRONTEND=noninteractive \
    APT_KEY_DONT_WARN_ON_DANGEROUS_USAGE=1 \
    PYTHONIOENCODING=UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_COMPILE=1 \
    PIP_ONLY_BINARY=aiohttp \
    npm_config_loglevel=error

# abx-dl supplies Node and its NODE_VERSION; keep that inherited value so
# the final runtime check detects drift from the base image's major version.
ENV PYTHON_VERSION=3.13

ENV ARCHIVEBOX_USER=archivebox \
    DEFAULT_ARCHIVEBOX_UID=911 \
    DEFAULT_ARCHIVEBOX_GID=911 \
    IN_DOCKER=True

ENV CODE_DIR=/app \
    ABX_RUNTIME=archivebox \
    BIND_ADDR=0.0.0.0:5797 \
    DATA_DIR=/data \
    CONFIG_DIR=/opt/archivebox \
    ABXPKG_LIB_DIR=/opt/archivebox/lib \
    PLAYWRIGHT_BROWSERS_PATH=/opt/archivebox/lib/playwright/cache \
    PERSONAS_DIR=/data/personas \
    CHROME_HEADLESS=true \
    CHROME_SANDBOX=false \
    CHROME_ISOLATION=crawl \
    CHROME_ARGS_EXTRA='["--disable-features=Translate,OptimizationGuideModelDownloading,MediaRouter"]'

ENV TMP_DIR=/tmp/archivebox \
    PIP_VENV_PYTHON=/venv/bin/python3 \
    GOOGLE_API_KEY=no \
    GOOGLE_DEFAULT_CLIENT_ID=no \
    GOOGLE_DEFAULT_CLIENT_SECRET=no

ENV HOME=/home/archivebox \
    XDG_CONFIG_HOME=/home/archivebox/.config \
    XDG_CACHE_HOME=/opt/archivebox/lib/cache

ENV UV_COMPILE_BYTECODE=false \
    UV_PYTHON_PREFERENCE=managed \
    UV_PYTHON_INSTALL_DIR=/opt/uv/python \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/venv \
    VIRTUAL_ENV=/venv \
    PATH="/venv/bin:/opt/node/bin:$PATH"

SHELL ["/bin/bash", "-o", "pipefail", "-o", "errexit", "-o", "errtrace", "-o", "nounset", "-c"]
WORKDIR "$CODE_DIR"

RUN cp /VERSION.txt /ABX-DL-VERSION.txt \
    && (echo "[i] Docker build for ArchiveBox multistage starting..." \
    && echo "PLATFORM=${TARGETPLATFORM} ARCH=$(uname -m) (${TARGETARCH} ${TARGETVARIANT})" \
    && echo "BUILD_START_TIME=$(date +"%Y-%m-%d %H:%M:%S %s") TZ=${TZ} LANG=${LANG}" \
    && uname -a \
    && sed -n '1,7p' /etc/os-release \
    && setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups abxpkg load --binproviders=env node \
    && setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups abxpkg load --binproviders=env uv \
    ) | tee -a /VERSION.txt

FROM archivebox-runtime-base AS archivebox-dependencies

# Every prepared release changes the root version in pyproject.toml and uv.lock.
# Export the locked dependencies separately so an unchanged dependency set has
# identical bytes and can reuse its installed layer across those releases.
# pylock preserves the locked artifact URLs, hashes, extras and platform markers.
RUN --mount=type=bind,source=pyproject.toml,target=/app/pyproject.toml \
    --mount=type=bind,source=uv.lock,target=/app/uv.lock \
    /usr/bin/uv export --project /app --locked --no-cache --no-sources \
        --no-dev --extra ldap --extra saml --extra storage --no-emit-project --no-emit-workspace \
        --no-emit-package python-ldap --no-emit-package abxbus --no-emit-package abxpkg \
        --no-emit-package abx-plugins --no-emit-package abx-dl \
        --format pylock.toml --no-header --no-annotate \
        --output-file /tmp/pylock.toml >/dev/null

# Export the source hash separately so an ArchiveBox version bump alone
# doesn't invalidate the native build or the server dependency layer.
RUN --mount=type=bind,source=uv.lock,target=/app/uv.lock <<'EOF'
uv run --no-project python - > /tmp/ldap.txt <<'PY'
import tomllib
from pathlib import Path

packages = tomllib.loads(Path("uv.lock").read_text())["package"]
sdist = next(pkg["sdist"] for pkg in packages if pkg["name"] == "python-ldap")
print(f"python-ldap @ {sdist['url']} --hash={sdist['hash']}")
PY
EOF

# python-ldap ships as source. Installing its headers can upgrade libc and
# duplicate the base image's system libraries even after purging the compiler.
# Build just the locked extension here and keep those changes out of the runtime.
FROM archivebox-runtime-base AS archivebox-ldap
RUN --mount=type=bind,source=archivebox/ldap/build-dependencies.json,target=/tmp/ldap.json \
    abxpkg env --install --binproviders=env,apt --overrides='{"apt":{"install_args":["build-essential"]}}' cc \
    && abxpkg env --install --deps-from=/tmp/ldap.json:required_binaries
RUN --mount=type=bind,from=archivebox-dependencies,source=/tmp/ldap.txt,target=/tmp/ldap.txt \
    uv pip install --target /tmp/ldap --no-deps --require-hashes -r /tmp/ldap.txt \
    && strip --strip-unneeded /tmp/ldap/_ldap*.so

FROM archivebox-runtime-base AS archivebox-builder
COPY --from=archivebox-ldap /tmp/ldap/ /venv/lib/python${PYTHON_VERSION}/site-packages/

WORKDIR "$CODE_DIR"
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked,id=apt-$TARGETARCH$TARGETVARIANT \
    --mount=type=cache,target=/opt/archivebox/lib/cache/uv,sharing=locked,id=uv-$TARGETARCH$TARGETVARIANT \
    --mount=type=bind,from=archivebox-dependencies,source=/tmp/pylock.toml,target=/tmp/pylock.toml \
    <<'EOF'
echo "[+] UV Installing ArchiveBox dependencies from pyproject.toml..."
# Keep downloads outside image layers while reusing wheels for the exact
# artifact hashes in pylock.toml when another dependency changes.
rm -f /etc/apt/apt.conf.d/docker-clean
apt-get update -qq
apt-get install -qq -y --no-install-recommends x11-utils libldap2
# Extend abx-dl's existing venv instead of clearing it. Clearing and later
# copying a complete replacement over the base duplicates every venv byte in
# the final overlay history even when most packages are unchanged.
# Do not rewrite inherited native libraries merely to strip them again.
/usr/bin/find /venv/lib/python3.*/site-packages -type f -name '*.so' -print > /tmp/archivebox-inherited-libraries

# Export already checked lock freshness and selected all transitive dependencies.
# Install those exact URLs without resolving a second graph or removing packages
# inherited from abx-dl (the previous sync used --inexact for the same reason).
/usr/bin/uv pip install \
    --python /venv/bin/python \
    --no-deps \
    --require-hashes \
    --requirements /tmp/pylock.toml
# Sync may replace inherited dependencies (e.g. pydantic/rich-click), removing
# their bytecode. Runtime writes are disabled, so missing caches would make
# every hook compile them again. Compile only missing entries: compileall's
# timestamp fast path rewrites even valid checked-hash caches, copying the
# entire inherited venv into this OCI layer for no runtime benefit.
/usr/bin/uv run --no-project --no-sync python - <<'PY'
import importlib.util
from pathlib import Path
import py_compile
import sysconfig

for source in Path(sysconfig.get_path("purelib")).rglob("*.py"):
    cache = Path(importlib.util.cache_from_source(str(source)))
    if not cache.is_file():
        py_compile.compile(str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
PY
builder_abxpkg_lib_dir=/tmp/archivebox-builder-abxpkg
ABXPKG_NO_CACHE=True abxpkg env --install --binproviders=env,apt --lib="$builder_abxpkg_lib_dir" --overrides='{"apt":{"install_args":["binutils"]}}' strip >/dev/null
/usr/bin/find /venv/lib/python3.*/site-packages -type f -name '*.so' -print0 > /tmp/archivebox-native-libraries
while IFS= read -r -d '' native_library; do
    if grep -Fxq "$native_library" /tmp/archivebox-inherited-libraries; then
        continue
    fi
    magic=''
    if IFS= read -r -N 4 magic < "$native_library" && [[ "$magic" == $'\x7fELF' ]]; then
        "$builder_abxpkg_lib_dir/env/bin/strip" --strip-unneeded "$native_library" || exit $?
    fi
done < /tmp/archivebox-native-libraries
rm -f /tmp/archivebox-native-libraries /tmp/archivebox-inherited-libraries
rm -f /venv/bin/uv /venv/bin/uvx
abxpkg run --binproviders=env --lib="$builder_abxpkg_lib_dir" apt-get purge -y binutils
abxpkg run --binproviders=env --lib="$builder_abxpkg_lib_dir" apt-get autoremove -y
rm -rf "$builder_abxpkg_lib_dir"
rm -rf /venv/lib/python3.*/site-packages/pip* \
    /venv/lib/python3.*/site-packages/wheel* \
    /venv/bin/pip /venv/bin/pip3 /venv/bin/pip3.* /venv/bin/wheel
rm -rf /var/lib/apt/lists/*
EOF

# Build from an ephemeral source mount; the installed wheel already contains
# the package and static assets. Keeping /app/archivebox duplicates them.
# Compile only ArchiveBox's installed package. Touching all of /venv here would
# copy every inherited abx-dl file into a new layer merely to change its mtime.
# Fingerprint the installed static tree with default settings in an empty directory.
# Keep the commit argument out of dependency layers: ARG values participate in
# every following RUN cache key, even when the shell does not reference them.
ARG ARCHIVEBOX_COMMIT_HASH=""
RUN --mount=type=bind,source=.,target=/app,rw \
    echo "[*] Installing ArchiveBox Python source code from $CODE_DIR..." \
    && COMMIT_HASH="$( \
        if [[ "$ARCHIVEBOX_COMMIT_HASH" =~ ^[0-9a-fA-F]{40}$ ]]; then \
            echo "$ARCHIVEBOX_COMMIT_HASH"; \
        elif [[ -f "$CODE_DIR/.git/HEAD" ]]; then \
            HEAD_REF="$(cat "$CODE_DIR/.git/HEAD")"; \
            if [[ "$HEAD_REF" =~ ^[0-9a-fA-F]{40}$ ]]; then \
                echo "$HEAD_REF"; \
            elif [[ "$HEAD_REF" == ref:\ * ]]; then \
                REF_PATH="${HEAD_REF#ref: }"; \
                cat "$CODE_DIR/.git/$REF_PATH" 2>/dev/null || awk -v ref="$REF_PATH" '$2 == ref {print $1}' "$CODE_DIR/.git/packed-refs" 2>/dev/null || true; \
            fi; \
        fi)" \
    && if [[ "$COMMIT_HASH" =~ ^[0-9a-fA-F]{40}$ ]]; then echo "COMMIT_HASH=$COMMIT_HASH" | tee -a /VERSION.txt; fi \
    && /usr/bin/uv pip install --no-cache --no-deps "$CODE_DIR" \
    && rm -f /venv/bin/uv /venv/bin/uvx \
    && cd / \
    && ARCHIVEBOX_PY_DIR="$(/venv/bin/python -c 'import pathlib, archivebox; print(pathlib.Path(archivebox.__file__).parent)')" \
    && /venv/bin/python -m compileall --invalidation-mode checked-hash -q "$ARCHIVEBOX_PY_DIR" \
    && test -f "$(/venv/bin/python -c 'import archivebox; print(archivebox.__cached__)')" \
    && (asset_build_dir="$(mktemp -d)" && trap 'rm -rf "$asset_build_dir"' EXIT \
        && chown "$DEFAULT_ARCHIVEBOX_UID:$DEFAULT_ARCHIVEBOX_GID" "$asset_build_dir" && cd "$asset_build_dir" \
        && DJANGO_SETTINGS_MODULE=archivebox.core.settings /venv/bin/python -m archivebox.core.static_asset_build static.json \
        && install -m 0644 snapshot-list.css snapshot-list.js "$ARCHIVEBOX_PY_DIR/templates/static/" \
        && install -m 0644 static.json "$ARCHIVEBOX_PY_DIR/STATIC_CACHE_KEY.json") \
    && /usr/bin/uv pip show archivebox | tee -a /VERSION.txt

COPY --chown=root:root --chmod=755 bin "$CODE_DIR/bin/"

# The builder installs and purges stripping tools in one layer, so its final
# filesystem is already runtime-clean. Preserve that ancestry: starting again
# from archivebox-runtime-base and COPYing /venv would bake a second full venv
# over the inherited one instead of recording only ArchiveBox's package delta.
FROM archivebox-builder

LABEL name="archivebox" \
    maintainer="Nick Sweeting <dockerfile@archivebox.io>" \
    description="All-in-one self-hosted internet archiving solution" \
    homepage="https://github.com/ArchiveBox/ArchiveBox" \
    documentation="https://github.com/ArchiveBox/ArchiveBox/wiki/Docker" \
    org.opencontainers.image.title="ArchiveBox" \
    org.opencontainers.image.vendor="ArchiveBox" \
    org.opencontainers.image.description="All-in-one self-hosted internet archiving solution" \
    org.opencontainers.image.source="https://github.com/ArchiveBox/ArchiveBox" \
    com.docker.image.source.entrypoint="Dockerfile"

COPY --from=sonic /usr/local/bin/sonic /usr/local/bin/sonic
COPY --chown=root:root --chmod=755 "etc/sonic.cfg" /etc/sonic.cfg

# The builder invokes abxpkg as root for temporary ELF stripping, which can
# rewrite derived state ownership. Restore UID 911 before resolving binaries
# as the runtime user; the old copy-based final stage hid this dependency.
RUN --mount=type=cache,target=/opt/archivebox/lib/cache,sharing=locked,mode=1777,id=archivebox-runtime-config-$TARGETARCH \
    echo "[*] Setting up $ARCHIVEBOX_USER user uid=${DEFAULT_ARCHIVEBOX_UID}..." \
    && printf 'export PATH="/venv/bin:/opt/node/bin:$PATH"\n' > /etc/profile.d/archivebox-path.sh \
    && ln -sf /venv/bin/archivebox /usr/local/bin/archivebox \
    && ln -sf /venv/bin/daphne /usr/local/bin/daphne \
    && ln -sf /venv/bin/uvicorn /usr/local/bin/uvicorn \
    && ln -sf /venv/bin/supervisord /usr/local/bin/supervisord \
    && ln -sf /venv/bin/supervisorctl /usr/local/bin/supervisorctl \
    && getent group "$ARCHIVEBOX_USER" >/dev/null || groupadd --system "$ARCHIVEBOX_USER" \
    && id -u "$ARCHIVEBOX_USER" >/dev/null 2>&1 || useradd --system --create-home --gid "$ARCHIVEBOX_USER" --groups audio,video "$ARCHIVEBOX_USER" \
    && usermod --append --groups audio,video "$ARCHIVEBOX_USER" \
    && [[ "$(id -u "$ARCHIVEBOX_USER")" == "$DEFAULT_ARCHIVEBOX_UID" ]] || usermod -u "$DEFAULT_ARCHIVEBOX_UID" "$ARCHIVEBOX_USER" \
    && [[ "$(id -g "$ARCHIVEBOX_USER")" == "$DEFAULT_ARCHIVEBOX_GID" ]] || groupmod -g "$DEFAULT_ARCHIVEBOX_GID" "$ARCHIVEBOX_USER" \
    && install -d -o "$DEFAULT_ARCHIVEBOX_UID" -g "$DEFAULT_ARCHIVEBOX_GID" "$DATA_DIR" "$TMP_DIR" "$CONFIG_DIR" "$ABXPKG_LIB_DIR" "$XDG_CACHE_HOME" "$PLAYWRIGHT_BROWSERS_PATH" \
    && install -d -o "$DEFAULT_ARCHIVEBOX_UID" -g "$DEFAULT_ARCHIVEBOX_GID" "/home/$ARCHIVEBOX_USER" \
    && chown "$DEFAULT_ARCHIVEBOX_UID:$DEFAULT_ARCHIVEBOX_GID" "$DATA_DIR" "$TMP_DIR" \
    && find "$ABXPKG_LIB_DIR" \( ! -user "$DEFAULT_ARCHIVEBOX_UID" -o ! -group "$DEFAULT_ARCHIVEBOX_GID" \) -exec chown -h "$DEFAULT_ARCHIVEBOX_UID:$DEFAULT_ARCHIVEBOX_GID" {} + \
    && UV_NO_CACHE=true setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups abxpkg load --binproviders=env sonic | tee -a /VERSION.txt \
    && echo -e "\nARCHIVEBOX_USER=$ARCHIVEBOX_USER ARCHIVEBOX_UID=$(id -u "$ARCHIVEBOX_USER") ARCHIVEBOX_GID=$(id -g "$ARCHIVEBOX_USER")" | tee -a /VERSION.txt \
    && echo -e "TMP_DIR=$TMP_DIR\nABXPKG_LIB_DIR=$ABXPKG_LIB_DIR\nPLAYWRIGHT_BROWSERS_PATH=$PLAYWRIGHT_BROWSERS_PATH\n" | tee -a /VERSION.txt

# Install the complete ArchiveBox catalog, including disabled server plugins.
# Explicit plugin names make installation independent of enabled defaults.
# Build as root so declared apt dependencies can be installed, then hand all
# new provider state back to the runtime user before the offline checks.
RUN --mount=type=cache,target=/var/tmp/abxpkg-cache,sharing=locked,mode=1777,id=archivebox-server-plugins-$TARGETARCH \
    chown -R "$DEFAULT_ARCHIVEBOX_UID:$DEFAULT_ARCHIVEBOX_GID" /var/tmp/abxpkg-cache \
    && chmod 1777 /var/tmp/abxpkg-cache \
    && export ABX_DOCKER_PLUGINS="$(/venv/bin/python3 -c 'from abx_dl.catalog import PluginCatalog; print(" ".join(PluginCatalog.discover(runtime="archivebox")))')" \
    && env TIMEOUT=600 ABXPKG_TMP_CACHE_DIR=/var/tmp/abxpkg-cache XDG_CACHE_HOME=/var/tmp/abxpkg-cache \
        abx-dl install $ABX_DOCKER_PLUGINS \
    && find "$CONFIG_DIR" "$HOME" \( ! -user "$DEFAULT_ARCHIVEBOX_UID" -o ! -group "$DEFAULT_ARCHIVEBOX_GID" \) -exec chown -h "$DEFAULT_ARCHIVEBOX_UID:$DEFAULT_ARCHIVEBOX_GID" {} + \
    && UV_NO_CACHE=true /usr/bin/uv run --no-project python -c 'from abx_plugins.plugins.opencode.image import prune_incompatible_image_files; prune_incompatible_image_files()' \
    # Provider stores live under ABXPKG_LIB_DIR, regardless of XDG_CACHE_HOME.
    # Retaining its download copies made image size depend on whether the build
    # preserved hardlinks to installed files. Remove the store in this layer;
    # installed files retain their contents, and the offline check below proves
    # the complete catalog still works without the disposable package payloads.
    # Remove all disposable downloads in the layer that created them. Cleaning
    # these in a later RUN leaves their bytes in the published image history.
    # npm subprocesses also cache downloaded archives under root's home.
    && rm -rf /root/.npm "$ABXPKG_LIB_DIR/cache/pnpm" "$ABXPKG_LIB_DIR/cache/uv" \
        /var/cache/apt/* /var/lib/apt/lists/*
RUN --network=none export ABX_DOCKER_PLUGINS="$(/venv/bin/python3 -c 'from abx_dl.catalog import PluginCatalog; print(" ".join(PluginCatalog.discover(runtime="archivebox")))')" \
    && setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups \
    bash -c 'uv run --no-project python -c "from abx_plugins.plugins.opencode.image import verify_installed; verify_installed()" && TIMEOUT=600 abx-dl install $ABX_DOCKER_PLUGINS'

WORKDIR "$DATA_DIR"
RUN echo "[+] Initializing image collection..." \
    # Base image packages can generate their own IDs during installation.
    && rm -f /etc/machine-id /var/lib/dbus/machine-id \
    && find "$DATA_DIR" -mindepth 1 -maxdepth 1 -exec rm -rf {} + \
    && HOME="$TMP_DIR" archivebox init \
    && (chown "$DEFAULT_ARCHIVEBOX_UID:$DEFAULT_ARCHIVEBOX_GID" \
        "$DATA_DIR" "$DATA_DIR"/.archivebox_id "$DATA_DIR"/ArchiveBox.conf "$DATA_DIR"/index.sqlite3 \
        "$DATA_DIR"/logs "$DATA_DIR"/logs/* "$DATA_DIR"/sources \
        "$DATA_DIR"/archive "$DATA_DIR"/archive/users "$DATA_DIR"/personas \
        "$DATA_DIR"/tmp "$DATA_DIR"/tmp/* \
        "$CONFIG_DIR" "$CONFIG_DIR"/config.env "$CONFIG_DIR"/derived.env \
        "$TMP_DIR" "$ABXPKG_LIB_DIR" "$XDG_CACHE_HOME" "$PLAYWRIGHT_BROWSERS_PATH" \
        2>/dev/null || true) \
    && find "$TMP_DIR" -mindepth 1 -maxdepth 1 -exec rm -rf {} +

RUN chmod +x "$CODE_DIR"/bin/*.sh \
    && chmod g+w "$TMP_DIR" "$ABXPKG_LIB_DIR" "$PLAYWRIGHT_BROWSERS_PATH"

RUN for forbidden_bin in gcc g++ make; do ! abxpkg load --binproviders=env "$forbidden_bin" >/dev/null 2>&1 || (echo "Unexpected build tool in runtime: $forbidden_bin" >&2 && exit 1); done \
    && test -f "$(/venv/bin/python -c 'import pydantic; print(pydantic.__cached__)')" \
    && test -f "$(/venv/bin/python -c 'import rich_click; print(rich_click.__cached__)')" \
    && test -f "$(/venv/bin/python -c 'import platformdirs; print(platformdirs.__cached__)')" \
    && stat -c "%U:%G %a %n" "$CONFIG_DIR" "$ABXPKG_LIB_DIR" "$PLAYWRIGHT_BROWSERS_PATH" \
    && setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups test -w "$CONFIG_DIR" \
    && setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups test -w "$ABXPKG_LIB_DIR" \
    && setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups archivebox install \
    # ArchiveBox's root catalog install adds build-user request projections
    # after the inherited abx-dl image has cleaned its own. Keep the runtime
    # user's warmed plans and binary provenance, not the root execution plans.
    && setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups \
        /venv/bin/python3 -c 'import os; from pathlib import Path; from abxpkg.config import load_derived_cache, save_derived_cache; path = Path(os.environ["ABXPKG_LIB_DIR"]) / "env/derived.env"; records = load_derived_cache(path); [record.update(request_exec_projections={key: projection for key, projection in record["request_exec_projections"].items() if projection["validation"]["euid"] == os.geteuid()}) for record in records.values() if "request_exec_projections" in record]; save_derived_cache(path, records)' \
    && setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups archivebox version 2>&1 | tee -a /VERSION.txt \
    && rm -rf /root/.cache /var/cache/apt/* /var/lib/apt/lists/*

# Django can start without the LDAP backend when an import fails. Verify the
# enabled backend offline as the runtime user after removing build dependencies.
RUN --network=none setpriv --reuid="$ARCHIVEBOX_USER" --regid="$ARCHIVEBOX_USER" --init-groups \
    env LDAP_ENABLED=True LDAP_SERVER_URI=ldap://ldap-test.localhost:389 \
        LDAP_BIND_DN=cn=admin,dc=example,dc=com LDAP_BIND_PASSWORD=test LDAP_USER_BASE=ou=users,dc=example,dc=com \
    archivebox manage shell -c 'from django.contrib.auth import get_backends; from django_auth_ldap.backend import LDAPBackend; assert isinstance(get_backends()[0], LDAPBackend)'

# ArchiveBox-only plugins must reuse abx-dl's Node, including after installation
# as the runtime user. Symlink projections do not contain a second executable.
RUN --network=none node_files="$(find /opt /usr /venv /home /root -type f -name node -executable -print)" \
    && printf '%s\n' "$node_files" \
    && test "$node_files" = /opt/node/bin/node \
    && test "$(node -p 'process.versions.node.split(".")[0]')" = "${NODE_VERSION%%.*}" \
    && test "$(readlink -f "$ABXPKG_LIB_DIR/env/bin/node")" = /opt/node/bin/node

RUN test ! -s /etc/machine-id && test ! -s /var/lib/dbus/machine-id \
    && (echo -e "\n\n[√] Finished ArchiveBox multistage Docker build successfully." \
    && echo -e "PLATFORM=${TARGETPLATFORM} ARCH=$(uname -m) (${TARGETARCH} ${TARGETVARIANT})" \
    && echo -e "BUILD_END_TIME=$(date +"%Y-%m-%d %H:%M:%S %s")\n\n" \
    ) | tee -a /VERSION.txt

WORKDIR "$DATA_DIR"
VOLUME "$DATA_DIR"
# Keep disposable runtime files off both the installed toolchain and /data.
ENV HOME=${TMP_DIR}/home \
    XDG_CONFIG_HOME=${TMP_DIR}/home/.config \
    XDG_CACHE_HOME=${TMP_DIR}/cache
EXPOSE 5797

# Check promptly while starting so Compose and deployment observers can see a
# ready server immediately, then return to the normal low-overhead interval.
HEALTHCHECK --interval=30s --start-period=30s --start-interval=1s --timeout=20s --retries=15 \
    CMD ["uv", "run", "--no-project", "--no-cache", "python", "/app/bin/docker_healthcheck.py"]

ENTRYPOINT ["dumb-init", "--", "/app/bin/docker_entrypoint.sh"]
CMD ["archivebox", "server", "--init"]
