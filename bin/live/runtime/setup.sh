#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
	exec sudo -Hu user bash "$0" "$@"
fi

# The launcher only displays explicit startup messages from the guest.
printf 'ARCHIVEBOX_STARTUP Opening the collection…\n'
source /opt/archivebox/env.sh
mkdir -p "$HOME/archivebox"
cd "$HOME/archivebox"

# The browser reaches guest loopback over vsock. Keep captured scripts off the admin origin.
export BASE_URL=$1
shift
host=${BASE_URL#*://}
export ALLOWED_HOSTS=${host%:*} CSRF_TRUSTED_ORIGINS=$BASE_URL
export SERVER_SECURITY_MODE=safe-onedomain-nojsreplay
# A cold DevTools page probe in the emulated guest can take longer than on a native CPU.
export CHROME_PAGE_READY_TIMEOUT_MS=30000
previous_plugins=dom,headers,screenshot,singlefile,title
previous_plugins_with_wacz=archivewebpage,chrome_mhtml,defuddle,dom,headers,pdf,screenshot,singlefile,title
plugins=$previous_plugins
if [ -r /opt/archivebox/default-plugins ]; then
	read -r plugins </opt/archivebox/default-plugins
fi
image_version=$(cat /opt/archivebox/version 2>/dev/null || true)
if [ ! -f index.sqlite3 ]; then
	if [ ! -e ArchiveBox.conf ]; then
		printf '[ARCHIVING_CONFIG]\nPLUGINS = %s\n\n[SEARCH_BACKEND_CONFIG]\nSEARCH_BACKEND_ENGINE = ripgrep\n\n[PLUGINS]\nSEARCH_BACKEND_SONIC_ENABLED = False\n' \
			"$plugins" > ArchiveBox.conf
	fi
	# Install the migrated empty index atomically. An interrupted copy must still
	# boot as a fresh collection, and an existing index always wins.
	if [ -r /mnt/archivebox/index.sqlite3.gz ]; then
		printf 'ARCHIVEBOX_STARTUP Restoring the demo collection…\n'
		template=$(mktemp .index.sqlite3.XXXXXX)
		trap 'rm -f "$template"' EXIT
		if gzip -dc /mnt/archivebox/index.sqlite3.gz > "$template"; then
			mkdir -p archive sources logs users
			if ln -T "$template" index.sqlite3; then
				printf '%s\n' "$image_version" > .archivebox_version
			fi
		fi
		rm -f "$template"
		trap - EXIT
	fi
	if [ ! -f index.sqlite3 ]; then
		# Match the template's demo login when building a fresh collection in the guest.
		printf 'ARCHIVEBOX_STARTUP Creating the demo collection…\n'
		ADMIN_USERNAME=demo ADMIN_PASSWORD=demo exec archivebox server --init "$@" 127.0.0.1:5797
	fi
elif [ -f ArchiveBox.conf ]; then
	# Match the stock lists exactly so an image upgrade keeps custom selections.
	stock_list="^(PLUGINS[[:space:]]*=[[:space:]]*)(wget|$previous_plugins|$previous_plugins_with_wacz)[[:space:]]*\$"
	if grep -Eq "$stock_list" ArchiveBox.conf && ! grep -Eq "^PLUGINS[[:space:]]*=[[:space:]]*${plugins}[[:space:]]*\$" ArchiveBox.conf; then
		sed -Ei "s#$stock_list#\\1$plugins#" ArchiveBox.conf
	fi
fi

# Run ArchiveBox's migrations for an existing browser collection when its image changes.
if [ -n "$image_version" ] && [ "$(cat .archivebox_version 2>/dev/null || true)" != "$image_version" ]; then
	printf 'ARCHIVEBOX_STARTUP Migrating the collection…\n'
	archivebox init
	printf '%s\n' "$image_version" > .archivebox_version
fi

printf 'ARCHIVEBOX_STARTUP Loading ArchiveBox…\n'
exec archivebox server "$@" 127.0.0.1:5797
