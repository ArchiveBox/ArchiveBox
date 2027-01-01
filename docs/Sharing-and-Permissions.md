# Sharing and Permissions

## User accounts

| Account | Access | Trust |
| --- | --- | --- |
| **Visitor** (anonymous) | Browse the public index and open Public and Unlisted links. | Untrusted |
| **Guest** (non-staff) | Read-only access to the public library and private Snapshots and Folders shared with them. | Untrusted |
| **Staff** | Use Django admin and the REST API within their assigned permissions. | Trusted |
| **Admin** (Superuser) | Manage all records, users, Personas, machine configuration and the AI agent. | Trusted with root access |

Only give **Staff status** to people you trust with the server. For example, staff who can add URLs can send requests from your server to other machines on your network.

ArchiveBox assumes **Superusers** already have root access to the machine. Run ArchiveBox itself as an [unprivileged user](https://archivebox.io/docs/dev/Security-Overview/#run-archivebox-as-an-unprivileged-user).

## Local CLI access

Collection commands run as unrestricted `system` by default. Pass `--user=USERNAME` to apply an active account’s permissions to a command. A superuser still has unrestricted access. The CLI includes public and unlisted snapshots, private snapshots the account can access, and direct and inherited shares. A visible snapshot can be read-only.

For example, `archivebox list --user="$ARCHIVEBOX_USERNAME" 'tag:docs'` previews the account’s selection. Use the same option on subsequent commands. Writes skip visible rows without the required permission and report the count once on stderr. Hidden rows are excluded from that count.

Anyone with shell access to the collection can omit the flag. Use the authenticated Web UI or REST API when you need to enforce an account’s permissions.

## Staff permissions

In **Admin → Admin Users**, select a user and check **Staff status**. Under **User permissions**, select **View**, **Add**, **Edit** or **Delete** for each model. **All** selects or clears all four permissions for that model.

![User permissions for Crawl jobs and Scheduled crawls](screenshots/permissions/user-permissions.png)

- To archive URLs with a public Persona, grant **Crawl jobs → Add**.
- To edit Snapshots in a specific Folder, grant **Snapshots → Edit** (`core.change_snapshot`) and share the Folder with that user as an **Editor**.
- A restricted API key can perform only the actions allowed by both the key and its staff owner.

## Sharing a Snapshot

Click the permission icon next to a Snapshot in the Library.

| Visibility | Who can view it? |
| --- | --- |
| 🌐 **Public** | Anyone. The Snapshot appears in the public index. |
| 🔗 **Unlisted** | Anyone with the full URL. |
| 🔒 **Private** | The Owner, Superusers and anyone granted access directly or through a Folder. |

[`PUBLIC_INDEX=False`](https://archivebox.io/docs/dev/Configuration/#public-index-public-add-view) requires sign-in to browse the index. Public and Unlisted links open without signing in.

Public link | Private share
--- | ---
![Copy a public link to The top 10 MIT discoveries of 2026](screenshots/permissions/snapshot-sharing-public.png) | ![Add a Viewer to the MIT News Snapshot](screenshots/permissions/snapshot-sharing-private.png)

Choose **+ Add person**, select a user, choose a role and click **Save**.

- **Viewer** can read the Snapshot and its archived files.
- **Editor** can edit or delete the Snapshot with the corresponding staff permissions.
- **Owner** can manage sharing and transfer ownership with the **Edit** permission. Superusers can manage sharing for all Snapshots and Folders.

With SMTP configured, choose **+ Add person → Email…**. Private shares send a one-time invitation to sign in or create a Guest account. Public and Unlisted shares send the direct link.

## Folders and Smart Folders

In the sidebar, choose **… → Share**.

Parent Folder | Saved search
--- | ---
![Share Media Types and its child folders](screenshots/permissions/sidebar-parent.png) | ![Share the News Smart Folder](screenshots/permissions/sidebar-smart-folder.png)

**Folder** access applies to child Folders and the Snapshots stored in them. Staff can also access the Folder’s Crawls and Scheduled Crawls with the corresponding model permissions.

The strongest role applies. An **Editor** on a parent Folder keeps **Editor** access on a private child Folder even if you select **Viewer** on the child. Click **↗** beside the inherited role to change it on the parent.

**Smart Folders** share a saved search. Each person sees the matching Snapshots they can already view. Tag assignments follow Snapshot visibility. Sidebar links for Tags, Domains, Importers, Personas, Crawls and Scheduled Crawls use the recipient’s existing permissions.

## Crawls and Personas

[`PERMISSIONS`](https://archivebox.io/docs/dev/Configuration/#permissions) sets the default visibility for new Crawls. Snapshots inherit the Crawl’s visibility. Changing a Crawl’s visibility updates Snapshots that match its previous visibility. Choose **Edit individual snapshot permissions** to change specific Snapshots.

Logged-in captures can contain session cookies and API tokens that let viewers impersonate you. On **Save**, ArchiveBox checks the captured domains against the Persona’s cookies and asks you to confirm sharing affected Snapshots.

![Sharing warning on Save for four Snapshots captured with Socials Only and Default](screenshots/permissions/share-review.png)

**Re-Archive this content as an Anonymous user** starts a new Crawl with the original URLs, the **Anonymous** Persona, the `anonymized` Tag and the default permissions.
