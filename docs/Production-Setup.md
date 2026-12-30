# Production Setup

ArchiveBox saves web pages so you can search and replay them after the originals change or disappear. Start with one server, SQLite and local disk. Add services as you need them.

| I want to… | Start here |
| --- | --- |
| Run my first archive | [![](images/production/docker.png) Docker Compose](#docker-compose) · [![](images/production/ubuntu.png) Ubuntu Server](#ubuntu-server) · [![](images/production/truenas.png) TrueNAS](#truenas) |
| Reach it privately | [![](images/production/tailscale.png) Tailscale](#cluster-networking-tailscale) |
| Publish it on my domain | [![](images/production/cloudflare.png) Cloudflare Argo Tunnels](#ingress-cloudflare-argo-tunnels) |
| Choose who can sign in | [🔑 Local accounts, SSO and LDAP](#auth-self-hosted) |
| Store snapshots | [![](images/production/openzfs.png) Local disk](#local-storage-zfs) · [![](images/production/backblaze.png) Backblaze B2](#cloud-storage-backblaze-b2) |
| Set up a PostgreSQL Cluster | [![](images/production/postgres.png) PostgreSQL · ![](images/production/patroni.png) Patroni · ![](images/production/etcd.png) etcd](#database-postgresql--patroni--etcd) |
| Search the text of saved pages | [🔍 Sonic](#search-sonic) |
| Cache repeated requests | [⚡ archivebox-proxy](#cache-archivebox-proxy) |
| Share services across archives | [📦 ArchiveBox Hub](#archivebox-hub) |
| Monitor uptime | [![](images/production/gatus.png) Gatus](#monitoring-gatus) |
| Get page change alerts in chat | [💬 Chat Bot](#notifications-chat-bot) |

## Docker Compose

A single container can serve the library, capture pages and index their text. When you add hosts, Compose profiles let you choose which jobs each one handles.

- [Start one server](https://github.com/ArchiveBox/production-archivebox#quickstart) · [Docker guide](Docker)
- [Choose profiles for 1–4 hosts](https://github.com/ArchiveBox/production-archivebox#archivebox-docker-deployments) · [Set up the checkout](https://github.com/ArchiveBox/production-archivebox#initial-setup) · [Edit .env](https://github.com/ArchiveBox/production-archivebox/blob/main/.env.example)

![](screenshots/production/cluster.jpg)

## OS: Ubuntu Server or TrueNAS

### Ubuntu Server

Choose Ubuntu for a fresh machine or a cloud VM. You can run the same Compose files on both.

- [Install Ubuntu Server](https://ubuntu.com/server/docs/installation/) · [Install Docker Engine and Compose](https://docs.docker.com/engine/install/ubuntu/)

### TrueNAS

Choose TrueNAS when your archive belongs on an existing storage pool. A Custom App lets you keep the collection on a dataset across container upgrades.

- [TrueNAS Custom Apps](https://www.truenas.com/docs/scale/scaletutorials/apps/installcustomapp/) · [ZFS settings](#local-storage-zfs)

<details>
<summary>TrueNAS Custom App override</summary>

Save the override beside the checkout. Set `CITATIONS_DIR` to the parent of the two graph plugins or remove their mounts.

```bash
cat > ../docker-compose.truenas.yml <<'YAML'
# Keep this file beside the checkout on a writable pool. Use the same .env
# for each Custom App's include.env_file and the parent Compose project.
# In include.path use absolute paths. Set COMPOSE_PROJECT_NAME=ix-archivebox
# and HUB_ROOT to the checkout so Hub can mount the same paths on the host.
# archivebox: docker-compose.cluster.yml, docker-compose.hub.yml, this file,
# then docker-compose.nvidia.yml or docker-compose.mesa.yml for GPU hosts.
# Lime adds docker-compose.chatbot.yml, Lemon docker-compose.sonic-shared-with-lan.yml.
# archivebox-etcd: docker-compose.etcd.yml
# archivebox-postgres: docker-compose.postgres.yml
x-dns: &dns
  dns: [1.1.1.1, 1.0.0.1]
services:
  # The build bridge cannot reach the LAN resolver. The UI owns ports 80 and 443.
  hub:
    build: {network: host}
  nginx:
    ports: !reset []
  archivebox:
    <<: *dns
    pull_policy: missing
    # Bare keys resolve against the app directory instead of the included .env.
    environment:
      BASE_URL: ${BASE_URL:?}
      PUID: ${PUID:?}
      ALLOWED_HOSTS: ${ALLOWED_HOSTS:?}
      CSRF_TRUSTED_ORIGINS: ${CSRF_TRUSTED_ORIGINS:?}
      ARCHIVEBOX_MACHINE_ID: ${ARCHIVEBOX_MACHINE_ID:?}
      ARCHIVEBOX_DATABASE_ENGINE: ${ARCHIVEBOX_DATABASE_ENGINE:?}
      ARCHIVEBOX_DATABASE_HOST: ${ARCHIVEBOX_DATABASE_HOST:?}
      ARCHIVEBOX_DATABASE_PORT: ${ARCHIVEBOX_DATABASE_PORT:?}
      ARCHIVEBOX_DATABASE_USER: ${ARCHIVEBOX_DATABASE_USER:?}
      ARCHIVEBOX_DATABASE_NAME: ${ARCHIVEBOX_DATABASE_NAME:?}
      ARCHIVEBOX_DATABASE_PASSWORD: ${ARCHIVEBOX_DATABASE_PASSWORD:?}
    volumes:
      - ${CITATIONS_DIR:?}/networkgraph:/data/custom_plugins/networkgraph:ro
      - ${CITATIONS_DIR:?}/citationgraph:/data/custom_plugins/citationgraph:ro
    labels:
      com.centurylinklabs.watchtower.lifecycle.post-update: >-
        timeout 90 sh -c 'until curl -fsS --max-time 3 -H "Host: ${ARCHIVEBOX_ADMIN_HOST}"
        http://127.0.0.1:5797/health/ | grep -q OK; do sleep 1; done'
  archivebox-argo:
    <<: *dns
    labels:
      com.centurylinklabs.watchtower.scope: "${COMPOSE_PROJECT_NAME}"
      com.centurylinklabs.watchtower.depends-on: "${COMPOSE_PROJECT_NAME}-archivebox-1"
      com.centurylinklabs.watchtower.no-pull: "true"
  watchtower:
    <<: *dns
    command: --enable-lifecycle-hooks --scope ${COMPOSE_PROJECT_NAME} --cleanup --interval 90 --stop-timeout 90s
YAML
```

</details>

---

## Cluster Networking: Tailscale

Tailscale gives your devices private addresses that work across home and cloud networks. Use them to reach your archive remotely and to keep database traffic off public ports.

- [Connect ArchiveBox](Tailscale) · [Install Tailscale on Linux](https://tailscale.com/kb/1031/install-linux) · [Control access](https://tailscale.com/kb/1018/acls)

![](screenshots/tailscale/electron-servers.png)

## Ingress: Cloudflare Argo Tunnels

A tunnel lets visitors reach your domain without opening inbound ports on your router. Wildcard DNS gives saved pages separate hostnames so their scripts run apart from the admin site.

- [HTTPS and wildcard DNS](Ingress-HTTPS-and-DNS) · [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/) · [Get cert.pem](https://dash.cloudflare.com/argotunnel)
- [Share one tunnel across hosts](https://github.com/ArchiveBox/production-archivebox#archivebox-docker-deployments) · [Connector configuration](https://github.com/ArchiveBox/production-archivebox/blob/main/docker-compose.cluster.yml)
- Turn off Cloudflare content rewrites, script injection and image optimization to preserve the archived bytes during replay.

## Auth: Self-Hosted

Own your login system so you can still open your archive if an outside account disappears. Start with local accounts. For a team, use your existing identity provider or directory.

- [Local accounts](Setting-up-Authentication) · [Sharing and permissions](Sharing-and-Permissions) · [django-allauth providers](https://docs.allauth.org/en/latest/socialaccount/providers/)
- Single sign-on (SSO) · [OpenID Connect](Setting-up-Authentication#oidc-setup-with-keycloak) · [SAML](Setting-up-Authentication#saml-setup-with-keycloak) · [LDAP](Setting-up-Authentication#ldap-authentication)

![](screenshots/production/setup-allauth.jpg)

<a name="zfs"></a>

## Local Storage: ZFS

A single page can produce hundreds of small files. ZFS compresses them as you write and lets you take a snapshot of the whole collection before an upgrade.

[Storage setup](https://github.com/ArchiveBox/ArchiveBox/wiki/Setting-up-Storage#zfs) · [ArchiveBox ZFS fork](https://github.com/ArchiveBox/zfs) · [Write benchmarks](https://github.com/ArchiveBox/zfs/tree/benchmarks) · [OpenZFS tuning](https://openzfs.github.io/openzfs-docs/Performance%20and%20Tuning/Module%20Parameters.html)

| Setting | Why we use it |
| --- | --- |
| `compression=zstd-3` | Shrink HTML and text while keeping compression work modest. |
| `atime=off` | Skip timestamp writes when replaying pages. |
| `xattr=sa` · `dnodesize=auto` | Store attributes with metadata to save reads. |
| `zfs_arc_max=4294967296` | Leave RAM for Chrome with a 4 GiB cache on a 16 GiB host. |

```bash
# TrueNAS 27, per NVMe device
sudo zpool set scheduler=on POOL VDEV

# Give repeated SQLite reads more space in the ZFS buffer cache.
echo 3 | sudo tee /sys/module/zfs/parameters/dbuf_cache_shift
```

## Cloud Storage: Backblaze B2

The database holds the catalog. The screenshots, PDFs and page files need storage too. A shared B2 bucket lets multiple servers replay the same captures through the S3 API.

- [Connect storage](Setting-up-Storage) · [Backblaze B2 S3 API](https://www.backblaze.com/docs/cloud-storage-s3-compatible-api) · [Storage settings](https://github.com/ArchiveBox/production-archivebox/blob/main/.env.example)

![](screenshots/production/setup-storage.jpg)

## Database: PostgreSQL + Patroni + etcd

SQLite keeps a single server simple. When several servers save pages at once, they need a shared catalog and a way to agree on which database accepts writes.

- **[PostgreSQL](https://github.com/postgres/postgres)** accepts writes over the network and streams changes to replicas. We use [Timescale’s PostgreSQL 17 image](https://github.com/timescale/timescaledb-docker-ha) with Patroni included.
- **[Patroni](https://github.com/patroni/patroni)** promotes an eligible replica automatically so recovery can start before an operator intervenes.
- **[etcd](https://github.com/etcd-io/etcd)** stores Patroni’s leader lock. [Two of three voters](https://etcd.io/docs/v3.6/faq/) can still agree after losing one host. Two voters would need both hosts online.

![](images/production/postgresql.png)

- [PostgreSQL clients](https://www.postgresql.org/docs/current/libpq-connect.html) try the configured hosts directly. `target_session_attrs=read-write` selects the writable one.
- [Optional switchover](https://github.com/ArchiveBox/production-archivebox/blob/main/postgresql-standby.sh) returns writes to a preferred replica after five minutes of stable replication and a check for zero lag.
- [Cluster setup](https://github.com/ArchiveBox/production-archivebox#archivebox-docker-deployments) · [PostgreSQL and Patroni](https://github.com/ArchiveBox/production-archivebox/blob/main/docker-compose.postgres.yml) · [etcd](https://github.com/ArchiveBox/production-archivebox/blob/main/docker-compose.etcd.yml)

## Search: Sonic

When you remember a phrase but forget the URL, Sonic finds it in the saved page text. The built-in index saves you from scanning every file on each search.

- [Search backends](Setting-up-Search) · [Query operators](ArchiveBox-Query-Language) · [Sonic](https://github.com/valeriansaliou/sonic)

![](screenshots/reference/search-suggestions.png)

## Cache: archivebox-proxy

Use [archivebox-proxy](https://github.com/ArchiveBox/archivebox-proxy) to reuse responses when crawls hit the same site repeatedly. You can also send browsing traffic through it to feed pages into ArchiveBox.

[![](https://github.com/ArchiveBox/archivebox-proxy/releases/download/v0.1.0/overview.png)](https://github.com/ArchiveBox/archivebox-proxy)

## ArchiveBox Hub

Several archives can share a proxy, a status dashboard or a TLSNotary verifier. Run those services once on a Hub and keep each collection on its own server.

- [Hub setup](https://github.com/ArchiveBox/production-archivebox#archivebox-hub) · [Choose plugins](https://github.com/ArchiveBox/production-archivebox#services) · [Hub Compose](https://github.com/ArchiveBox/production-archivebox/blob/main/docker-compose.hub.yml)

[![](https://raw.githubusercontent.com/ArchiveBox/production-archivebox/main/hub/assets/overview.svg)](https://github.com/ArchiveBox/production-archivebox#archivebox-hub)

## Monitoring: Gatus

A running container can still be unreachable from the internet. Gatus checks public endpoints so you can spot interruptions and see how long they lasted.

- [Live status](https://status.archivebox.io/) · [Deployments](https://status.archivebox.io/deployment.html) · [Hub checks](https://github.com/ArchiveBox/production-archivebox#-gatus) · [Gatus](https://github.com/TwiN/gatus)

![](screenshots/production/gatus.jpg)

## Notifications: Chat Bot

Send page changes to the chat your team already uses so nobody has to keep checking the archive.

- [Change detection](Change-Detection) · [Connect chat apps](https://github.com/ArchiveBox/archivebox-chat-bot#connect-your-chat-apps) · [Private access](Change-Detection#cloudflare-choose-the-shortest-connection)
