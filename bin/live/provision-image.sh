#!/usr/bin/env bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

# Install packages in the arm64 build container while preserving Unkernel's init and users.
apt-get update
apt-get install -y --no-install-recommends ca-certificates chromium curl ethtool fonts-liberation ripgrep
apt-get clean
rm -rf /var/lib/apt/lists/*

source /opt/archivebox/env.sh
mkdir -p "$UV_INSTALL_DIR"
curl -fsSL https://astral.sh/uv/install.sh | sh

# ArchiveBox 0.9.77 pins pnpm 10.19.0. Install its arm64 executable before the plugin installer runs.
curl -fsSL https://github.com/pnpm/pnpm/releases/download/v10.19.0/pnpm-linux-arm64 -o "$PNPM_BINARY"
printf '%s  %s\n' e5f28a9894b8ca58d063cfa8e5fbb34ee732729a6f1b267c487185df9868f32c "$PNPM_BINARY" | sha256sum -c
chmod 755 "$PNPM_BINARY"

# ArchiveBox records binary installs in a collection. Use a temporary one so the image
# contains the packages without shipping an account, collection ID, or Django secret.
install -d -o user -g user /tmp/archivebox-build
chown -R user:user /opt/archivebox
cd /tmp/archivebox-build
sudo -Hu user bash -ec '
	source /opt/archivebox/env.sh
	export UV_NO_CACHE=1 SEARCH_BACKEND_ENGINE=ripgrep SEARCH_BACKEND_SONIC_ENABLED=False
	uv tool install --compile-bytecode --python 3.13 "archivebox==0.9.77"
	archivebox init
	archivebox install chrome singlefile
'
test -x "$ABXPKG_LIB_DIR/pnpm/packages/chrome/node_modules/.bin/browsers"
test -s "$ABXPKG_LIB_DIR/chromewebstore/extensions/singlefile.extension.json"
cd /
rm -rf /tmp/archivebox-build /home/user/.cache /home/user/.npm
