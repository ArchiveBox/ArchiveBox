#!/usr/bin/env bash
set -euo pipefail

work=${1:?Pass a build directory}
directory=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
distro="$work/live-distro"
image="$work/live-image"
runtime="$work/live-runtime"
mkdir -p "$distro" "$runtime"

# This disk matches the Unkernel SDK pinned by the launcher.
base=debian-3287d779063081d0.erofs
curl -fsSL https://github.com/pithings/unkernel/releases/download/v0.3.0-261202-b033dc7/debian.erofs -o "$distro/$base"
printf '3287d779063081d036e1e616ef0b41c601736ad46ad778ad048644a26eaa7450  %s\n' "$distro/$base" | sha256sum -c
"$directory/build-image.sh" "$distro" "$image"
chmod 755 "$image"

version=$(jq -er .version "$image/version.json")
digest=${ARCHIVEBOX_DEV_DIGEST:?Expected a promoted dev digest}
artifact="$version-${digest:7:12}"
cp -a "$directory/runtime/." "$runtime/"
mkdir -p "$runtime/artifacts/$artifact"
size=$(wc -c < "$image/archivebox.erofs")
jq -n --arg version "$artifact" --argjson imageSize "$size" '{version:$version,imageSize:$imageSize,ranges:[]}' > "$runtime/startup-ranges.json"

# Profile the real first login through the same runtime and service worker as Live.
docker build --file "$directory/Dockerfile.runtime" --tag archivebox-live-profile "$directory"
origin=http://127.0.0.1:8131
container=$(docker run -d --rm -e ARCHIVEBOX_ORIGIN="$origin" -p 127.0.0.1:8131:8080 \
	-v "$runtime:/srv/runtime:ro" -v "$image:/srv/runtime/artifacts/$artifact:ro" archivebox-live-profile)
trap 'docker logs "$container"; docker stop "$container" >/dev/null' EXIT
npm ci --prefix "$directory"
"$directory/node_modules/.bin/playwright" install --with-deps chromium
node "$directory/profile-startup.mjs" "$origin/runtime/" "$image"
# Ship the tested worker with the disk so the updater also selects its Unkernel SDK.
install -m 644 "$directory/runtime/"{kernel.js,http.js,relay.js,setup.sh} "$image/"
