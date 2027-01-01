# Security Overview

## Web UI Permissions

| Account | Access |
| --- | --- |
| Visitor | Public library and direct links to unlisted Snapshots |
| Guest | Visitor access and private Snapshots shared with them |
| Staff | Django admin and REST API within assigned permissions |
| Superuser | All records, accounts, Personas, machine settings and the AI agent |

**Public** appears in the library. **Unlisted** opens by link. **Private** requires access. Set `PERMISSIONS` for new Snapshots and `PUBLIC_INDEX` for anonymous browsing.

Public library | Setup | Add URLs
--- | --- | ---
[![Public library](screenshots/permissions/public-library-mobile.png)](screenshots/permissions/public-library-desktop.png) | [![Setup](screenshots/permissions/setup-mobile.png)](screenshots/permissions/setup-desktop.png) | [![Add URLs](screenshots/permissions/add-urls-mobile.png)](screenshots/permissions/add-urls-desktop.png)

[Sharing and Permissions](Sharing-and-Permissions) · **Admin → Admin Users** assigns View, Add, Edit and Delete per model. Staff with Add Crawl can save URLs using a public Persona.

User permissions | Snapshot list | Snapshot detail
--- | --- | ---
[![User permissions](screenshots/permissions/user-permissions.png)](screenshots/permissions/user-permissions.png) | [![Snapshot list](screenshots/permissions/snapshot-list-mobile.png)](screenshots/permissions/snapshot-list-desktop.png) | [![Snapshot detail](screenshots/permissions/snapshot-detail-mobile.png)](screenshots/permissions/snapshot-detail-desktop.png)

**Registration** starts users as guests. Set `REGISTRATION_MODE` to `open` or `approval`. Approve a pending user by checking **Active**. [Set up authentication](https://github.com/ArchiveBox/ArchiveBox/wiki/Setting-up-Authentication).

Login | Signup | Approval
--- | --- | ---
[![Login](screenshots/permissions/login-mobile.png)](screenshots/permissions/login-desktop.png) | [![Signup](screenshots/permissions/signup-mobile.png)](screenshots/permissions/signup-desktop.png) | [![Approval](screenshots/permissions/approval-mobile.png)](screenshots/permissions/approval-desktop.png)

**Invitations** · Select active guests with password login disabled in **Users → Create invitation links**. Send each guest their one-time link.

**Restricted API keys** use the permissions shared by the key and its staff owner. View reads owned Snapshots, Add submits URLs, Change controls capture status and Delete queues removal.

Invite user | Invitation | API key
--- | --- | ---
[![Invite user](screenshots/permissions/invite-user-mobile.png)](screenshots/permissions/invite-user-desktop.png) | [![Invitation](screenshots/permissions/invitation-mobile.png)](screenshots/permissions/invitation-desktop.png) | [![API key](screenshots/permissions/api-key-mobile.png)](screenshots/permissions/api-key-desktop.png)

**Sharing** · Click the permission icon to change visibility, transfer ownership or add a person. **Viewer** grants read access. **Editor** lets staff apply their Django permissions. Owners and superusers manage sharing.

In the sidebar, choose **… → Share**. Add a person, then **Copy link**. Private folders require sign-in. Folder access covers its Snapshots, Crawls and Scheduled Crawls. Parent folders pass access to their children. Choose **↗** beside a role to edit it in the parent folder. Close the popup to see the updated role. Saved searches show matches each person can view. Links to tags, domains, importers, Personas, Crawls and Scheduled Crawls use the recipient’s staff permissions. In **Crawl Jobs**, click the visibility icon and choose **Edit individual snapshot permissions** to list that crawl’s snapshots. Tag assignments follow Snapshot visibility.

Sidebar actions | Sidebar folder | Sidebar parent | Sidebar smart folder
--- | --- | --- | ---
[![Sidebar actions](screenshots/permissions/sidebar-actions-mobile.png)](screenshots/permissions/sidebar-actions-desktop.png) | [![Sidebar folder](screenshots/permissions/sidebar-folder-mobile.png)](screenshots/permissions/sidebar-folder-desktop.png) | [![Sidebar parent](screenshots/permissions/sidebar-parent-mobile.png)](screenshots/permissions/sidebar-parent-desktop.png) | [![Sidebar smart folder](screenshots/permissions/sidebar-smart-folder-mobile.png)](screenshots/permissions/sidebar-smart-folder-desktop.png)

Inherited access | Parent folder | After removing access
--- | --- | ---
[![Inherited access](screenshots/permissions/inherited-access-mobile.png)](screenshots/permissions/inherited-access-desktop.png) | [![Parent folder](screenshots/permissions/inherited-parent-mobile.png)](screenshots/permissions/inherited-parent-desktop.png) | [![After removing access](screenshots/permissions/inherited-return-mobile.png)](screenshots/permissions/inherited-return-desktop.png)

Sidebar tag | Sidebar domain | Sidebar importer
--- | --- | ---
[![Sidebar tag](screenshots/permissions/sidebar-tag-mobile.png)](screenshots/permissions/sidebar-tag-desktop.png) | [![Sidebar domain](screenshots/permissions/sidebar-domain-mobile.png)](screenshots/permissions/sidebar-domain-desktop.png) | [![Sidebar importer](screenshots/permissions/sidebar-importer-mobile.png)](screenshots/permissions/sidebar-importer-desktop.png)

Sidebar persona | Sidebar crawl | Sidebar scheduled crawl
--- | --- | ---
[![Sidebar persona](screenshots/permissions/sidebar-persona-mobile.png)](screenshots/permissions/sidebar-persona-desktop.png) | [![Sidebar crawl](screenshots/permissions/sidebar-crawl-mobile.png)](screenshots/permissions/sidebar-crawl-desktop.png) | [![Sidebar scheduled crawl](screenshots/permissions/sidebar-scheduled-crawl-mobile.png)](screenshots/permissions/sidebar-scheduled-crawl-desktop.png)

Snapshot sharing | Folder sharing | Crawl visibility | Guest library
--- | --- | --- | ---
[![Snapshot sharing](screenshots/permissions/snapshot-sharing-mobile.png)](screenshots/permissions/snapshot-sharing-desktop.png) | [![Folder sharing](screenshots/permissions/folder-sharing-mobile.png)](screenshots/permissions/folder-sharing-desktop.png) | [![Crawl visibility](screenshots/permissions/crawl-visibility-mobile.png)](screenshots/permissions/crawl-visibility-desktop.png) | [![Guest library](screenshots/permissions/guest-library-mobile.png)](screenshots/permissions/guest-library-desktop.png)

With SMTP configured, choose **Add person → Email…**. **Private** sends a one-time invitation to sign in or create a guest account. **Unlisted** and **Public** send the direct link. Folder emails preview up to three snapshots.

Email private | Email signup | Shared snapshot
--- | --- | ---
[![Email private](screenshots/permissions/email-private-mobile.png)](screenshots/permissions/email-private-desktop.png) | [![Email signup](screenshots/permissions/email-signup-mobile.png)](screenshots/permissions/email-signup-desktop.png) | [![Shared snapshot](screenshots/permissions/shared-snapshot-mobile.png)](screenshots/permissions/shared-snapshot-desktop.png)

Email unlisted | Link email | Invitation email
--- | --- | ---
[![Email unlisted](screenshots/permissions/email-unlisted-mobile.png)](screenshots/permissions/email-unlisted-desktop.png) | [![Link email](screenshots/permissions/link-email-mobile.png)](screenshots/permissions/link-email-desktop.png) | [![Invitation email](screenshots/permissions/invitation-email-mobile.png)](screenshots/permissions/invitation-email-desktop.png)

<br/>

## ArchiveBox Use-Cases

<br/>

<img src="https://imgur.zervice.io/K3dZcjG.png" width="50px" align="right"/>

#### Archiving Public Content Only ⭐️ `[Default, recommended for most people]`

This is the default (lax) mode, intended for archiving public (non-secret) URLs without authenticating the headless browser.  This is the mode used if you're archiving news articles, audio, video, etc. browser bookmarks to a folder published on your webserver. This allows you to access and link to content on `http://your.archive.com/archive...` after the originals go down.

The default mode should not be used for archiving entire browser history or authenticated private content like Google Docs, paywalled content, invite-only subreddits, private photo share urls, etc.

```bash
# (these are the defaults)
archivebox config --set ARCHIVEDOTORG_ENABLED=True   # see https://plugins.archivebox.io/#archivedotorg
archivebox persona create public
archivebox add --persona=public 'https://example.com'
```


<br/>

#### Archiving Content Behind Log-Ins 🚨 `[Advanced users only]`

ArchiveBox is able to archive content that requires authentication or cookies, but it comes with some caveats. Create dedicated logins for archiving to access paywalled content, private forums, LAN-only content, etc. then share them with ArchiveBox via Chrome profile + cookies.txt file.

```bash
archivebox config --set ARCHIVEDOTORG_ENABLED=False
archivebox persona create --import=chrome personal
archivebox add --persona=personal 'https://members.example.com/'
```

To get started, import a dedicated browser profile into a [persona](https://github.com/ArchiveBox/ArchiveBox/wiki/Chromium-Install#setting-up-a-chromium-user-profile). A persona keeps its Chrome profile and `cookies.txt` together and applies the same identity consistently across extractors.

➡️ For full instructions on setting up a Chromium user profile see here: https://github.com/ArchiveBox/ArchiveBox/wiki/Chromium-Install#setting-up-a-chromium-user-profile

If you're importing private links or authenticated content, you probably don't want to share your archive folder publicly on a webserver, so don't follow the [Publishing Your Archive](https://github.com/ArchiveBox/ArchiveBox/wiki/Publishing-Your-Archive) instructions unless you are only serving it on a trusted LAN or have some sort of authentication in front of it.  Make sure to point ArchiveBox to an output folder with conservative permissions, as it may contain archived content with secret session tokens or pieces of your user data.  You may also wish to encrypt the archive using an encrypted disk image or filesystem like ZFS as it will contain all requests and response data, including session keys, user data, usernames, etc.

#### ⚠️ Things to watch out for: ⚠️

- any cookies / secret state present in a Chrome user profile or `cookies.txt` file may be reflected in server responses and saved in the Snapshot output (e.g. in [`headers`](https://plugins.archivebox.io/#headers) extractor output) — visible in cleartext to anyone viewing the Snapshot. **Don't use your personal Chrome profile for archiving** or people viewing your archive can then authenticate as you.
- any secret tokens embedded in URLs (e.g. secret invite links, Google Doc URLs, etc.) will be visible on `archive.org` as the URLs are not filtered when saving to it. Disable submitting to Archive.org entirely with [`ARCHIVEDOTORG_ENABLED=False`](https://plugins.archivebox.io/#archivedotorg).
- the domain portion in archived URLs is sent to a favicon service in order to retrieve an icon more reliably than a janky internal implementation would be able to (if leaking domains is a concern, you can change the [`FAVICON_PROVIDER`](https://plugins.archivebox.io/#favicon) or disable favicon fetching entirely with [`FAVICON_ENABLED=False`](https://plugins.archivebox.io/#favicon)).
- [viewing malicious archived JS could allow an attacker to access your other archive items + the admin interface](https://github.com/ArchiveBox/ArchiveBox/issues/239) — use the default [`SERVER_SECURITY_MODE=auto`](https://github.com/ArchiveBox/ArchiveBox/wiki/Configuration#server_security_mode) (`*.localhost` uses isolated snapshot subdomains and other hosts use one domain with archived scripts disabled), or disable risky extractors entirely with [`WGET_ENABLED=False`](https://plugins.archivebox.io/#wget) and [`DOM_ENABLED=False`](https://plugins.archivebox.io/#dom). Plugins that need their own trusted viewer can opt in with an explicit `full.html` preview template; ArchiveBox applies the no-JS policy to all other raw archived HTML without maintaining a plugin whitelist.

<br/>
<img src="https://imgur.zervice.io/Jszo4h2.png" width="400px"/>

*An example of a session cookie reflected in `headers.json` visible in the archive.*

<img src="https://imgur.zervice.io/DfyQUDV.png" width="50px" align="right"/>
<br/>

---

<br/>

### Publishing

> [!CAUTION]
> Re-hosting untrusted archived content on the same origin as an authenticated application can compromise that application.

Make sure you understand the dangers of [hosting untrusted HTML/JS/CSS](https://developer.mozilla.org/en-US/docs/Web/Security/Same-origin_policy). The default `SERVER_SECURITY_MODE=auto` uses isolated subdomains with the full preview on `*.localhost`, and a single domain with archived scripts disabled on ordinary public or LAN hostnames. Choose `safe-subdomains-fullreplay` only when wildcard DNS and TLS are configured; it separates admin, web, and API control-plane origins from snapshot content and gives each Snapshot its own snapshot subdomain.

Do not serve ArchiveBox from a shared subdirectory such as `myapps.example.com/archivebox/`; it cannot provide the required origin isolation.

Published archives automatically include a `robots.txt` `Disallow: /` to block search engines from indexing them. You may still wish to publish your contact info in the index footer though using [`FOOTER_INFO`](https://github.com/ArchiveBox/ArchiveBox/wiki/Configuration#footer_info) so that you can respond to any DMCA and copyright takedown notices if you accidentally rehost copyrighted content.

⚠️ Make sure to read all the warnings [above](https://github.com/ArchiveBox/ArchiveBox/wiki/Security-Overview#%EF%B8%8F-things-to-watch-out-for-%EF%B8%8F) about the dangers of exposing Chrome profile data, cookies, secret tokens in URLs, and the risks of viewing archived JS on a shared origin before publishing your archive.

More info:
- https://github.com/ArchiveBox/ArchiveBox/wiki/Publishing-Your-Archive
- https://github.com/ArchiveBox/ArchiveBox/wiki/Publishing-Your-Archive#security-concerns
- https://github.com/ArchiveBox/ArchiveBox/wiki/Publishing-Your-Archive#copyright-concerns
- https://en.wikipedia.org/wiki/Cross-site_request_forgery
- https://github.com/ArchiveBox/ArchiveBox/issues/239

<br/>

---

<br/>

## Run ArchiveBox as an unprivileged user

<img src="https://imgur.zervice.io/yDqJc4I.jpg" width="150px" align="right"/>

> [!NOTE]
> Use `docker compose run --rm archivebox ...` for normal one-shot CLI commands. `docker compose exec archivebox ...` is also supported against a running container; if it starts as root, ArchiveBox drops to the dedicated `archivebox` account before operating on the collection.

ArchiveBox drops privileges to the collection owner when it starts as root and can do so safely, including in the official Docker image. Do not bypass that boundary or force runtime dependencies to stay privileged:
 - Browser sandboxing cannot provide its normal protection when the browser itself runs as root
 - All dependencies will be run as root, if any of them have a vulnerability that's exploited by sites you're archiving you're opening yourself up to full system compromise
 - ArchiveBox does lots of HTML parsing, filesystem access, and shell command execution.  A bug in any one of those subsystems could potentially lead to deleted/damaged data on your hard drive, or full system compromise unless restricted to a user that only has permissions to access the directories needed
 - Do you really trust a project created by a Github user called `@pirate` 😉? Why give a random program off the internet root access to your entire system? (I don't have malicious intent, I'm just saying in principle you should not be running random Github projects as root)

**ArchiveBox creates and drops privileges to a dedicated `archivebox` account when run as root on Linux. Existing non-root users can run it directly:**
```bash
mkdir -p ~/archivebox/data
cd ~/archivebox/data
archivebox init
archivebox install
```

<img src="https://imgur.zervice.io/ca1he6I.png" width="40px" align="right"/>

<br/>

---

<br/>

## Output Folder

### Database

The ArchiveBox database is an unencrypted, uncompressed SQLite3 `index.sqlite3` file on disk, and such does not require an authenticated admin SQL login to access (like PostgreSQL/MySQL would). Make sure to protect your database file adequately as anyone who can read it can read your entire collection contents. Passwords for the admin users are stored as salted and PBKDF2 hashed strings in the `auth_user` table.

More info:
- https://github.com/ArchiveBox/ArchiveBox/wiki/Usage#disk-layout
- https://github.com/ArchiveBox/ArchiveBox/wiki/Troubleshooting#database
- https://github.com/ArchiveBox/ArchiveBox/wiki/Usage#sql-shell-usage
- https://github.com/ArchiveBox/ArchiveBox/wiki/Setting-up-Authentication#username--password-the-default

### Filesystem

How much are you planning to archive? Only a few bookmarked articles, or thousands of pages of browsing history a day? If it's only 1-50 pages a day, you can probably use a normal folder on your hard drive, but at higher volume you may want a compressed/deduplicated/encrypted filesystem like ZFS. Other distributed/networked/checksummed filesystems reported to work include SMB, NFS, Ceph, Unraid, and BTRFS. The database and config must remain on a local filesystem with reliable FSYNC. Current Snapshot directories are sharded under `archive/users/<user>/snapshots/<date>/<domain>/<uuid>/`, avoiding the old single-directory scaling limit.

#### Purging entries

`archivebox remove` interprets its arguments as a search query. To purge a literal URL, preview with `archivebox list -f exact "$URL"`. Use the same `--user=USERNAME` on both commands if you need account scoping. The local default is unrestricted `system`.

`archivebox remove --yes -f exact "$URL"` deletes matching Snapshot rows and schedules their Snapshot directories for cleanup through the normal state-machine path. The legacy `--delete` flag is accepted only for CLI compatibility and does not change that behavior. Original imports and operational history may still appear in `sources/`, `logs/`, or an external search backend; remove those separately if your goal is to erase every trace of a URL.

#### Permissions

Consider what permissioning to apply to your archive folder carefully. Limit access to the fewest possible users by checking folder ownership and setting [`OUTPUT_PERMISSIONS`](https://github.com/ArchiveBox/ArchiveBox/wiki/Configuration#output_permissions) accordingly. Generally the `index.sqlite3` file, `archive/` folder, and `ArchiveBox.conf` file must all be owned and writable by the `archivebox` user or a dedicated non-root user.

When running with Docker, the entrypoint uses explicit [`PUID`/`PGID`](https://github.com/ArchiveBox/ArchiveBox/wiki/Troubleshooting#docker-permissions-issues) values when supplied, otherwise the existing non-root owner of the mounted data directory or the image's `archivebox` user.

More info:
- https://github.com/ArchiveBox/ArchiveBox/wiki/Usage#disk-layout
- https://github.com/ArchiveBox/ArchiveBox#output-formats
- https://github.com/ArchiveBox/ArchiveBox/wiki/Troubleshooting#database
- https://github.com/ArchiveBox/ArchiveBox/wiki/Troubleshooting#filesystem-doesnt-support-fsync-eg-network-mounts
- https://github.com/ArchiveBox/ArchiveBox#storage-requirements
