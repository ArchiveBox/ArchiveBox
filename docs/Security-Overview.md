# Security Overview

## Web UI Permissions

| Account | Library and replay | Add URLs | Administration |
| --- | --- | --- | --- |
| Visitor | Public index when `PUBLIC_INDEX=True`, public and unlisted links | `PUBLIC_ADD_VIEW=True` | None |
| Active user | Public Snapshots and unlisted links | `crawls.add_crawl` with a public Persona | None |
| Active user with `core.view_snapshot` | Also sees owned and shared Snapshots | `crawls.add_crawl` with a public Persona | None |
| Normal user (staff) | Public, owned and shared Snapshots, plus unlisted links | `crawls.add_crawl` with an available Persona | Assigned Django permissions |
| Administrator (superuser) | All Snapshots | All Personas and capture settings | Full collection access, Personas, Machine settings and the optional AI agent |

Set `PERMISSIONS` to choose the default for new Snapshots. Public Snapshots appear in the index. Unlisted Snapshots open by direct link. Private Snapshots are visible to authorized owners, recipients, group members, organization members and superusers.

Staff with `core.add_organization` create organizations in **Admin → Organizations**. Owners with the corresponding Django permissions add, edit and remove members inline.

Click the permission icon in the Snapshot or Folder list to set visibility. Owners and superusers can choose a staff user or organization in **Owner**.

| Organization records | Member permissions |
| --- | --- |
| Snapshots and Folders | View, add, edit and delete |
| Crawl jobs and Scheduled Crawls | View, add, edit and delete |
| Archive results | View, add, edit and delete within the parent Snapshot’s organization |
| Personas | View and select for capture |

Edit and Delete require View. Admin actions require the corresponding Django model permission. Removing a member revokes their organization grants. Transfers preserve creators, archived files, visibility and explicit shares.

Choose **Personal** or an organization in **Add URLs**. Scheduled Crawls and importers pass their organization to new Crawls. New Snapshots inherit the Crawl’s organization. Superusers manage Personas, importers and Rules. Selecting an organization on a Rule limits its matches to that organization.

Staff edit Snapshots in **Admin → Snapshots**. Django permissions control viewing, adding, editing and deleting records.

With `ALLAUTH_ENABLED=True`, enable SSO registration with `REGISTRATION_ENABLED=True`. Also set `ACCOUNT_SIGNUP_ENABLED=True` for password signup. New users start without grants. `REGISTRATION_MODE=open` activates them immediately. For `approval`, filter **Users** by **Active → No** and enable **Active** to approve each account.

Superusers can invite active users with **Staff status**, **Superuser status** and password authentication disabled. Select the accounts in **Users**, choose **Create invitation links** and send each member their one-time link.

Superusers grant read access under **Sharing** on a Snapshot. Recipients need `core.view_snapshot`. Removing a recipient or group membership revokes that grant.

Tag assignments follow Snapshot visibility. The sidebar counts only Snapshots you can open from the Library. Tags with the same name are shared across the collection.

Public Folders appear in the Library even when empty. Private Folders are visible to their owner, authorized organization members and superusers. A hidden parent hides its subtree. Each Snapshot keeps its own visibility.

Staff need View or Change on Crawls for the Crawls sidebar. Scheduled Crawls require View or Change on both Crawls and Scheduled Crawls. Superusers manage Importers, Personas and Machine settings.

In **API Keys**, select **Restricted** and assign Snapshot permissions. Each request requires the permission on both the key and its active owner. Restricted keys authorize only the Snapshot operations below on the owner’s Snapshots.

| Key permission | Snapshot API |
| --- | --- |
| View | List and read metadata |
| Add | Submit a URL and optional title with the public Anonymous Persona |
| Change | Pause, resume or cancel |
| Delete | Queue deletion of the Snapshot and files |

Browser sessions, exports and administrative endpoints require an unrestricted superuser key for API key access.

Assign permissions in **Admin → Users → User permissions**. [Set up authentication](https://github.com/ArchiveBox/ArchiveBox/wiki/Setting-up-Authentication).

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
- [viewing malicious archived JS could allow an attacker to access your other archive items + the admin interface](https://github.com/ArchiveBox/ArchiveBox/issues/239) — use the default [`SERVER_SECURITY_MODE=auto`](https://github.com/ArchiveBox/ArchiveBox/wiki/Configuration#server_security_mode) (`*.localhost` uses isolated replay subdomains and other hosts use one-domain/no-JS raw replay), or disable risky extractors entirely with [`WGET_ENABLED=False`](https://plugins.archivebox.io/#wget) and [`DOM_ENABLED=False`](https://plugins.archivebox.io/#dom). Plugins that need their own trusted viewer can opt in with an explicit `full.html` preview template; ArchiveBox applies the no-JS policy to all other raw archived HTML without maintaining a plugin whitelist.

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

Make sure you understand the dangers of [hosting untrusted HTML/JS/CSS](https://developer.mozilla.org/en-US/docs/Web/Security/Same-origin_policy). The default `SERVER_SECURITY_MODE=auto` uses isolated subdomains with full replay on `*.localhost`, and a one-domain no-JS replay policy on ordinary public or LAN hostnames. Choose `safe-subdomains-fullreplay` only when wildcard DNS and TLS are configured; it separates admin, web, and API control-plane origins from replay content and gives each Snapshot its own replay subdomain.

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

`archivebox remove --yes URL` deletes matching Snapshot rows and schedules their Snapshot directories for cleanup through the normal state-machine path. The legacy `--delete` flag is accepted only for CLI compatibility and does not change that behavior. Original imports and operational history may still appear in `sources/`, `logs/`, or an external search backend; remove those separately if your goal is to erase every trace of a URL.

#### Permissions

Consider what permissioning to apply to your archive folder carefully. Limit access to the fewest possible users by checking folder ownership and setting [`OUTPUT_PERMISSIONS`](https://github.com/ArchiveBox/ArchiveBox/wiki/Configuration#output_permissions) accordingly. Generally the `index.sqlite3` file, `archive/` folder, and `ArchiveBox.conf` file must all be owned and writable by the `archivebox` user or a dedicated non-root user.

When running with Docker, the entrypoint uses explicit [`PUID`/`PGID`](https://github.com/ArchiveBox/ArchiveBox/wiki/Troubleshooting#docker-permissions-issues) values when supplied, otherwise the existing non-root owner of the mounted data directory or the image's `archivebox` user.

More info:
- https://github.com/ArchiveBox/ArchiveBox/wiki/Usage#disk-layout
- https://github.com/ArchiveBox/ArchiveBox#output-formats
- https://github.com/ArchiveBox/ArchiveBox/wiki/Troubleshooting#database
- https://github.com/ArchiveBox/ArchiveBox/wiki/Troubleshooting#filesystem-doesnt-support-fsync-eg-network-mounts
- https://github.com/ArchiveBox/ArchiveBox#storage-requirements
