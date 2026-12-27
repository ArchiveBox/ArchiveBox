# Ingress, HTTPS and DNS

Open **First-time server setup → Ingress** as an Admin. Choose where ArchiveBox runs, how browsers find it and which service handles HTTPS.

| Setting | What to enter |
| --- | --- |
| [`BIND_ADDR`](https://archivebox.io/docs/dev/Configuration.html#bind-addr) | The address and port ArchiveBox listens on. The default is `127.0.0.1:5797`. |
| [`BASE_URL`](https://archivebox.io/docs/dev/Configuration.html#base-url) | The address used for permalinks, including the scheme and any custom port, e.g. `https://archive.example.com`. Leave off `admin.` and `/admin/`. |
| [`SERVER_SECURITY_MODE`](https://archivebox.io/docs/dev/Configuration.html#server-security-mode) | Where the admin, API and saved pages open, and whether archived JavaScript runs. |

## 💻 Localhost

Open `http://admin.archivebox.localhost:5797/admin/` on the machine running ArchiveBox. Choose **Localhost** for **Hosting Location**, **DNS mode** and **Ingress & TLS mode**. Leave **Server security mode** on `auto`.

![Localhost Base URL and automatic isolated replay in the setup wizard](screenshots/reference/ingress-settings.png)

The browser resolves `*.archivebox.localhost` locally. In **Live access preview**, check that the admin, API, public index and Snapshots open on separate hosts. Each ✅ means the browser reached that address.

![Six successful checks in Live access preview on archivebox.localhost](screenshots/reference/ingress-localhost.png)

## 🖥️ Private Server

For a NAS, LAN or VPN, open ArchiveBox at the address other devices use. Choose **Private Server** and **Single-domain DNS**. Point the hostname at the server’s private address.

Choose **Single-domain HTTPS certificate** for HTTPS or **No TLS, private networks only** for direct HTTP. In-browser WARC replay requires HTTPS or localhost.

This example uses direct HTTP on `127.0.0.1:5797` with one-domain replay. The three green checks confirm the browser address, hostname and HTTP routes.

![One-domain HTTP setup with successful Hosting Location, DNS and Ingress checks](screenshots/reference/ingress-single-domain.png)

## 🌐 Public Server

Set `BASE_URL=https://archive.example.com`. Choose **Public Server** and configure your reverse proxy to forward requests to ArchiveBox on port `5797`. Preserve the original `Host` and set `X-Forwarded-Proto: https`.

| Setup | One domain | Isolated subdomains |
| --- | --- | --- |
| DNS mode | **Single-domain DNS** | **Wildcard DNS** |
| DNS records | `archive.example.com` | `archive.example.com` and `*.archive.example.com` |
| Ingress & TLS mode | **Single-domain HTTPS certificate** | **Wildcard TLS** |
| Server security mode | `auto` | `safe-subdomains-fullreplay` |
| Open the wizard at | `https://archive.example.com/admin/` | `https://admin.archive.example.com/admin/` |

Point each DNS name at the proxy using A, AAAA or CNAME records. For wildcard TLS, issue one certificate covering both names using [DNS-01](https://letsencrypt.org/docs/challenge-types/#dns-01-challenge). Route both names to the same ArchiveBox server.

Check **Live access preview**, click **Finish setup** and restart ArchiveBox after first saving an HTTPS `BASE_URL`.

## 🔒 Server security mode

| `SERVER_SECURITY_MODE` | Replay and access |
| --- | --- |
| `auto` (default) | Isolated replay on `*.localhost`. One domain with archived scripts disabled on other hosts. |
| `safe-onedomain-nojsreplay` | Admin, API and Snapshots share one host. ArchiveBox blocks scripts in raw archived pages. Trusted viewers still run. |
| `safe-subdomains-fullreplay` | `admin.`, `api.` and `web.` each have their own host. Archived scripts run on a separate `snap-…` host for each Snapshot. |
| `unsafe-onedomain-noadmin` | Read-only public archive with full JavaScript replay on one host. Manage it from the CLI. |
| `danger-onedomain-fullreplay` | Trusted development content only. Archived scripts share the admin origin and can act with your session. |

For proxy sign-in, set [`REVERSE_PROXY_WHITELIST`](https://archivebox.io/docs/dev/Configuration.html#reverse-proxy-whitelist) to the trusted proxy’s IP and [`REVERSE_PROXY_USER_HEADER`](https://archivebox.io/docs/dev/Configuration.html#reverse-proxy-user-header) to the username header it sets (default `Remote-User`). Have the proxy overwrite that header after authentication.

[Production Setup](https://archivebox.io/docs/dev/Production-Setup.html#domain-and-dns) · [Setting up Authentication](https://archivebox.io/docs/dev/Setting-up-Authentication.html) · [Security Overview](https://archivebox.io/docs/dev/Security-Overview.html) · [Sharing and Permissions](https://archivebox.io/docs/dev/Sharing-and-Permissions.html)
