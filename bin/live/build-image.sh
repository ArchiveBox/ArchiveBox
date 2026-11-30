#!/usr/bin/env bash
set -euo pipefail

source_image=archivebox/archivebox:dev
base_image_dir=${1:?Pass the directory containing the Unkernel Debian EROFS image}
output=${2:?Pass the output directory}
build_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

# Unkernel needs its own Debian kernel image. Use the application release from
# the Docker tag's arm64 manifest, while preserving the guest's Unkernel init.
manifest=${ARCHIVEBOX_DEV_DIGEST:-}
if [[ -z "$manifest" ]]; then
	manifest=$(docker buildx imagetools inspect "$source_image" --raw | jq -er '.manifests[] | select(.platform.os == "linux" and .platform.architecture == "arm64") | .digest')
fi
[[ "$manifest" =~ ^sha256:[0-9a-f]{64}$ ]]
labels=$(docker buildx imagetools inspect "${source_image%:*}@$manifest" --format '{{json .Image.Config.Labels}}')
version=$(jq -er '."org.opencontainers.image.version"' <<< "$labels")
printf 'Building ArchiveBox %s from %s@%s\n' "$version" "$source_image" "$manifest"

docker buildx build --platform linux/arm64 --build-arg ARCHIVEBOX_VERSION="$version" \
	--build-context "distro=$base_image_dir" --output "type=local,dest=$output" "$build_dir"
jq -n --arg version "$version" --arg image "$source_image@$manifest" \
	'{version: $version, image: $image}' > "$output/version.json"
