#!/usr/bin/env bash
set -euo pipefail

root=${1:?Pass the ArchiveBox Live directory}
registry=ghcr.io/archivebox/archivebox
runtime="$root/runtime"
artifacts="$root/artifacts"
exec 9>"$root/.image-update.lock"
flock -n 9 || exit 0

dev_digest() {
	docker buildx imagetools inspect "$registry:dev" --raw |
		jq -er '.manifests[] | select(.platform.os == "linux" and .platform.architecture == "arm64") | .digest'
}

digest=$(dev_digest)
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
source="archivebox/archivebox:dev@$digest"
current=$(jq -er .version "$runtime/startup-ranges.json")
# The first CI bundle replaces a manually built image even at the same app version.
if [[ "$current" == *"-${digest:7:12}" && -r "$artifacts/$current/version.json" ]] &&
	jq -e --arg source "$source" '.image == $source' "$artifacts/$current/version.json" >/dev/null; then
	exit 0
fi

bundle="$registry:live-${digest#sha256:}"
# It can take a few minutes for CI to publish the guest after promoting :dev.
if ! metadata=$(docker buildx imagetools inspect "$bundle" --raw 2>&1); then
	if [[ "$metadata" == *"not found"* ]]; then
		echo "Waiting for CI to publish the ArchiveBox Live image for $digest"
		exit 0
	fi
	echo "$metadata" >&2
	exit 1
fi

stage=$(mktemp -d "$root/.image-update.XXXXXX")
container=
cleanup() {
	if [[ -n "$container" ]]; then
		docker rm "$container" >/dev/null
		docker image rm "$bundle" >/dev/null
	fi
	rm -rf -- "$stage"
}
trap cleanup EXIT
# Pulling and unpacking the bundle temporarily keeps several copies of the disk.
available=$(df -B1 --output=avail "$root" | tail -n 1)
if (( available < 5 * 1024 ** 3 )); then
	echo 'Insufficient free space to stage the ArchiveBox Live image' >&2
	exit 1
fi
docker pull "$bundle"
container=$(docker create "$bundle" /bin/true)
docker cp "$container:/guest" "$stage/guest"

guest="$stage/guest"
jq -e --arg source "$source" '.image == $source' "$guest/version.json" >/dev/null
version=$(jq -er .version "$guest/version.json")
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(rc[0-9]+)?$ ]]
artifact="$version-${digest:7:12}"
plan="$guest/startup-ranges.json"
size=$(wc -c < "$guest/archivebox.erofs")
test -s "$guest/archivebox-index.sqlite3.gz"
jq -e --arg version "$artifact" --argjson imageSize "$size" \
	'.version == $version and .imageSize == $imageSize and (.ranges | length > 0)' "$plan" >/dev/null
if [[ -f "$guest/setup.sh" ]]; then
	install -m 644 "$guest/setup.sh" "$stage/setup.sh"
fi
if [[ -f "$guest/kernel.js" ]]; then
	# Earlier bundles contain only the guest setup. A bundled worker needs its matching HTTP helper.
	install -m 644 "$guest/http.js" "$guest/kernel.js" "$stage/"
fi
if [[ -f "$guest/relay.js" ]]; then
	# Publish the Android transport with its worker so image updates cannot
	# leave a new worker importing an older relay protocol.
	install -m 644 "$guest/relay.js" "$stage/"
fi

# The download may have overlapped another promotion. Never activate an old digest.
[[ "$(dev_digest)" == "$digest" ]] || exit 0
if [[ ! -e "$artifacts/$artifact" ]]; then
	chmod 755 "$guest"
	mv "$guest" "$artifacts/$artifact"
	plan="$artifacts/$artifact/startup-ranges.json"
fi
install -m 644 "$plan" "$stage/startup-ranges.json"
sed -E "s|live\.js\?v=[^\"]+|live.js?v=$artifact|" "$runtime/index.html" > "$stage/index.html"
chmod 644 "$stage/index.html"
# Publish immutable files before making fresh launcher loads select them.
if [[ -f "$stage/setup.sh" ]]; then
	mv -f "$stage/setup.sh" "$runtime/setup.sh"
fi
if [[ -f "$stage/kernel.js" ]]; then
	mv -f "$stage/http.js" "$runtime/http.js"
	if [[ -f "$stage/relay.js" ]]; then
		mv -f "$stage/relay.js" "$runtime/relay.js"
	fi
	mv -f "$stage/kernel.js" "$runtime/kernel.js"
fi
mv -f "$stage/startup-ranges.json" "$runtime/startup-ranges.json"
mv -f "$stage/index.html" "$runtime/index.html"
echo "ArchiveBox Live now uses $source"
