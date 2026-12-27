# Ingress, HTTPS and DNS

Open **First-time server setup → Ingress** as an Admin. Choose where ArchiveBox runs, how browsers find it and which service handles HTTPS.

| Setting | What to enter |
| --- | --- |
| [`BIND_ADDR`](https://archivebox.io/docs/dev/Configuration.html#bind-addr) | The address and port ArchiveBox listens on. The default is `127.0.0.1:5797`. |
| [`BASE_URL`](https://archivebox.io/docs/dev/Configuration.html#base-url) | The address used for permalinks, including the scheme and any custom port, e.g. `https://archive.example.com`. Leave off `admin.` and `/admin/`. |
| [`SERVER_SECURITY_MODE`](https://archivebox.io/docs/dev/Configuration.html#server-security-mode) | Where the admin, API and saved pages open, and whether archived JavaScript runs. |

## 🧭 Choose an address

```text
Browser        https://admin.archive.example.com/admin/
   │
   ├── DNS     admin.archive.example.com → reverse proxy
   ├── HTTPS   certificate for *.archive.example.com
   ▼
Reverse proxy  Host: admin.archive.example.com
   │           X-Forwarded-Proto: https
   ▼
ArchiveBox     127.0.0.1:5797
```

- **Same machine** — Use `BIND_ADDR=127.0.0.1:5797` when the proxy and ArchiveBox share a host network.
- **Docker Compose** — Use `BIND_ADDR=0.0.0.0:5797` inside the container. A proxy on the same Compose network can connect to `http://archivebox:5797`. A proxy on the host can use a published port such as `127.0.0.1:5797:5797`.
- **LAN or VPN** — Bind to the server address reachable from the other devices. Set `BASE_URL` to the address they open in the browser.

## 💻 Localhost

Open `http://admin.archivebox.localhost:5797/admin/` on the machine running ArchiveBox. Choose **Localhost** for **Hosting Location**, **DNS mode** and **Ingress & TLS mode**. Leave **Server security mode** on `auto`.

![Localhost Base URL and automatic isolated replay in the setup wizard](screenshots/reference/ingress-settings.png)

The browser resolves `*.archivebox.localhost` locally. In **Live access preview**, check that the admin, API, public index and Snapshots open on separate hosts. Each ✅ means the browser reached that address.

![Six successful checks in Live access preview on archivebox.localhost](screenshots/reference/ingress-localhost.png)

### Live access preview

The wizard shows the URLs the browser will use. Check the green mark for connectivity and the text beside it for who can open each page.

| Check | Localhost example |
| --- | --- |
| Admin URL | `http://admin.archivebox.localhost:5797/admin/` |
| API URL | `http://api.archivebox.localhost:5797/api/v1/docs` |
| Public Index URL | `http://web.archivebox.localhost:5797/public/` |
| Snapshot URL | `http://snap-456789abcdef.archivebox.localhost:5797/` |
| SavePageNow URL | `http://web.archivebox.localhost:5797/web/https://example.com` |
| Last-save shortcut URL | `http://web.archivebox.localhost:5797/original/reddit.com/r/somesubpage` |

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

Point each DNS name at the proxy using A, AAAA or CNAME records. Route both names to the same ArchiveBox server.

Check **Live access preview**, click **Finish setup** and restart ArchiveBox after first saving an HTTPS `BASE_URL`.

### DNS and certificate coverage

```text
archive.example.com              BASE_URL
*.archive.example.com
├── admin.archive.example.com    Admin
├── api.archive.example.com      REST API
├── web.archive.example.com      Public index and permalinks
└── snap-….archive.example.com   One origin per Snapshot
```

The base name needs its own DNS record and certificate entry. The wildcard covers the role hosts and each new Snapshot host. Use [DNS-01](https://letsencrypt.org/docs/challenge-types/#dns-01-challenge) to issue one certificate for `archive.example.com` and `*.archive.example.com`.

For a live example, open the [public index](https://web.archivebox.io/public/), [API documentation](https://api.archivebox.io/api/v1/docs) and [admin sign-in](https://admin.archivebox.io/admin/). Each opens on its own hostname.

### Forward requests to ArchiveBox

For nginx on the same host, place this block inside the HTTPS server handling those names.

```nginx
location / {
    proxy_pass http://127.0.0.1:5797;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

`Host` preserves the hostname and port. `X-Forwarded-Proto` tells ArchiveBox the browser used HTTPS. An HTTPS `BASE_URL` enables secure session and CSRF cookies.

| Setting | Value |
| --- | --- |
| `ALLOWED_HOSTS` | Comma-separated hostnames, e.g. `archive.example.com` for a single domain. The default is `*`. |
| `CSRF_TRUSTED_ORIGINS` | Comma-separated origins including the scheme and any custom port. ArchiveBox adds the configured admin and API origins. |
| [`PUBLIC_INDEX`](https://archivebox.io/docs/dev/Configuration.html#public-index-public-add-view) | Allow visitors to browse public Snapshots without signing in. |
| [`PUBLIC_ADD_VIEW`](https://archivebox.io/docs/dev/Configuration.html#public-index-public-add-view) | Offer staff sign-in when a visitor opens the Add page. |
| [`PERMISSIONS`](https://archivebox.io/docs/dev/Configuration.html#permissions) | Default visibility of new captures. |

## 🔒 Server security mode

| `SERVER_SECURITY_MODE` | Replay and access |
| --- | --- |
| `auto` (default) | Isolated replay on `*.localhost`. One domain with archived scripts disabled on other hosts. |
| `safe-onedomain-nojsreplay` | Admin, API and Snapshots share one host. ArchiveBox blocks scripts in raw archived pages. Trusted viewers still run. |
| `safe-subdomains-fullreplay` | `admin.`, `api.` and `web.` each have their own host. Archived scripts run on a separate `snap-…` host for each Snapshot. |
| `unsafe-onedomain-noadmin` | Read-only public archive with full JavaScript replay on one host. Manage it from the CLI. |
| `danger-onedomain-fullreplay` | Trusted development content only. Archived scripts share the admin origin and can act with your session. |

For proxy sign-in, set [`REVERSE_PROXY_WHITELIST`](https://archivebox.io/docs/dev/Configuration.html#reverse-proxy-whitelist) to the trusted proxy’s IP and [`REVERSE_PROXY_USER_HEADER`](https://archivebox.io/docs/dev/Configuration.html#reverse-proxy-user-header) to the username header it sets (default `Remote-User`). Have the proxy overwrite that header after authentication.

## 🔍 Check the setup

| What you see | What to check |
| --- | --- |
| Admin loads, Snapshot host fails | Resolve the `snap-…` hostname shown in the wizard. Check wildcard DNS, certificate coverage and the proxy’s host rule. |
| Browser reports a certificate error on the base URL | Check that the certificate includes the base name alongside the wildcard. |
| Preview links use HTTP or the wrong port | Compare `BASE_URL` with the address bar. Check `Host` and `X-Forwarded-Proto` at the proxy. |
| Public index opens a login page | Check `PUBLIC_INDEX`. For an individual capture, check its [sharing settings](https://archivebox.io/docs/dev/Sharing-and-Permissions.html). |

[Production Setup](https://archivebox.io/docs/dev/Production-Setup.html#domain-and-dns) · [Setting up Authentication](https://archivebox.io/docs/dev/Setting-up-Authentication.html) · [Security Overview](https://archivebox.io/docs/dev/Security-Overview.html) · [Sharing and Permissions](https://archivebox.io/docs/dev/Sharing-and-Permissions.html)
