#!/usr/bin/env bash
set -euo pipefail

# This runs only on ephemeral, trusted hosted Linux x64 jobs, after the shared
# archivebox-proxy action has configured APT. Leave its trust/route in place.
: "${APT_CONFIG:?archivebox-proxy APT configuration is required}"
: "${https_proxy:?archivebox-proxy HTTPS route is required}"
# shellcheck source=/dev/null
source /etc/os-release
[[ "${ID:-}" == ubuntu && "${VERSION_CODENAME:-}" =~ ^[a-z]+$ ]]
suite="$VERSION_CODENAME"
keyring=/usr/share/keyrings/ubuntu-archive-keyring.gpg
test -r "$keyring"

declare -A available
read_indexes() {
  local indexes release component index
  available=()
  indexes="$(apt-get indextargets --format "\$(RELEASE)|\$(COMPONENT)|\$(FILENAME)" \
    'Created-By: Packages' 'Origin: Ubuntu')"
  while IFS='|' read -r release component index; do
    if [[ -n "$release" && -n "$component" && -s "$index" ]]; then
      available["$release/$component"]=1
    fi
  done <<<"$indexes"
}

have_base_indexes() {
  local release component
  for release in "$suite" "$suite-updates" "$suite-security"; do
    for component in main universe; do
      [[ "${available[$release/$component]:-}" ]] || return 1
    done
  done
}

read_indexes
if have_base_indexes; then
  exit 0
fi

apt=(apt-get)
root=()
if (( EUID != 0 )); then
  root=(sudo -n)
  apt=(sudo -n "--preserve-env=APT_CONFIG,http_proxy,https_proxy,no_proxy" apt-get)
fi
update_source() {
  "${apt[@]}" -o "Dir::Etc::sourcelist=$1" -o Dir::Etc::sourceparts=- \
    -o APT::Get::List-Cleanup=0 -o Acquire::Languages=none \
    -o APT::Update::Error-Mode=any update
}

# A cold but normally configured runner only needs its real stock indexes.
# Scope the update to that file if it defines all necessary binary targets and
# contains only recognised Ubuntu routes; don't fetch unrelated vendor feeds.
stock=/etc/apt/sources.list.d/ubuntu.sources
stock_is_complete() {
  [[ -r "$stock" ]] || return 1
  local targets entry release component site
  local -A configured=()
  targets="$(apt-get indextargets --no-release-info \
    --format "\$(SOURCESENTRY)|\$(RELEASE)|\$(COMPONENT)|\$(SITE)" \
    'Created-By: Packages')" || return 1
  while IFS='|' read -r entry release component site; do
    [[ "$entry" == "$stock:"* ]] || continue
    case "$site" in
      http://archive.ubuntu.com/ubuntu|https://archive.ubuntu.com/ubuntu|\
      http://security.ubuntu.com/ubuntu|https://security.ubuntu.com/ubuntu) ;;
      mirror+file:/etc/apt/apt-mirrors.txt)
        grep -E '^https://archive\.ubuntu\.com/ubuntu/?([[:space:]]|$)' \
          /etc/apt/apt-mirrors.txt >/dev/null || return 1
        ;;
      *) return 1 ;;
    esac
    configured["$release/$component"]=1
  done <<<"$targets"
  for release in "$suite" "$suite-updates" "$suite-security"; do
    for component in main universe; do
      [[ "${configured[$release/$component]:-}" ]] || return 1
    done
  done
}
if stock_is_complete; then
  update_source "$stock"
else
  # Keep missing official targets active for later, unscoped AptProvider
  # installs. Mirror-file URIs keep our existing distro Signed-By separate
  # from a pre-existing custom Signed-By for the same HTTPS URI and suite.
  sources=/etc/apt/sources.list.d/archivebox-ci-ubuntu.sources
  if [[ ! -e "$sources" ]]; then
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    for mirror in archive security; do
      printf 'https://%s.ubuntu.com/ubuntu/\n' "$mirror" >"$tmp/$mirror"
      "${root[@]}" install -m 0644 "$tmp/$mirror" "/etc/apt/archivebox-ci-ubuntu-$mirror.mirrors"
    done
    for release in "$suite" "$suite-updates" "$suite-backports" "$suite-security"; do
      components=()
      for component in main restricted universe multiverse; do
        [[ "${available[$release/$component]:-}" ]] || components+=("$component")
      done
      (( ${#components[@]} )) || continue
      mirror=archive
      [[ "$release" != "$suite-security" ]] || mirror=security
      cat <<SOURCES
Types: deb
URIs: mirror+file:/etc/apt/archivebox-ci-ubuntu-$mirror.mirrors
Suites: $release
Components: ${components[*]}
Signed-By: $keyring

SOURCES
    done >"$tmp/ubuntu.sources"
    "${root[@]}" install -m 0644 "$tmp/ubuntu.sources" "$sources"
  fi
  update_source "$sources"
fi

read_indexes
have_base_indexes
# Preserve the existing cold-image Chrome prerequisite installation. Other
# native packages still install normally in the plugin hooks/tests.
if [[ "${1:-false}" == true ]]; then
  "${apt[@]}" install -y --no-install-recommends \
    fonts-wqy-zenhei fonts-dejavu-core fonts-noto-color-emoji
fi
