# Production Setup

[Production profiles](https://github.com/ArchiveBox/production-archivebox#archivebox-docker-deployments) · [.env.example](https://github.com/ArchiveBox/production-archivebox/blob/main/.env.example) · [ArchiveBox](https://github.com/ArchiveBox/production-archivebox/blob/main/docker-compose.cluster.yml) · [Hub](https://github.com/ArchiveBox/production-archivebox/blob/main/docker-compose.hub.yml) · [PostgreSQL](https://github.com/ArchiveBox/production-archivebox/blob/main/docker-compose.postgres.yml) · [etcd](https://github.com/ArchiveBox/production-archivebox/blob/main/docker-compose.etcd.yml)

## docker-compose

```bash
# Personal install
mkdir -p ~/archivebox
cd ~/archivebox
```

```bash
# Root, shared server or Docker host
mkdir -p /opt/archivebox
cd /opt/archivebox
```

```bash
# New install, from the chosen directory
git clone https://github.com/ArchiveBox/production-archivebox .
mkdir -p data etc/cloudflared
install -m 600 .env.example .env
```

Edit [`.env`](https://github.com/ArchiveBox/production-archivebox/blob/main/.env.example) on each host. Choose one `COMPOSE_PROFILES` line, replace the sample hostnames and addresses, and fill in credentials for the selected services.

[Cloudflare Tunnel](#domain-and-dns) · [Shared storage](#storage-setup) · [Chat Bot](#notifications-and-private-access)

## Start and verify

For a **new PostgreSQL cluster** only, use the member names and Tailscale addresses from `.env`. Keep TCP 2379, 2380, 8008 and 15432 private.

```bash
# Issue one certificate per member on a trusted machine. Keep ca.key offline.
umask 077
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout ca.key -out ca.crt -days 3650 -subj /CN=ArchiveBox
for member in lime=100.100.230.102 lemon=100.103.77.18 cabbage=100.66.141.33; do
    name=${member%=*}
    ip=${member#*=}
    mkdir -p "$name/tls"
    cp ca.crt "$name/tls/"
    openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout "$name/tls/node.key" -out "$name/node.csr" -subj "/CN=$name"
    openssl x509 -req -in "$name/node.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -days 3650 -extfile <(echo "subjectAltName=IP:$ip,IP:127.0.0.1") -out "$name/tls/node.crt"
done
```

```bash
# Copy each member's tls/ directory to that host before starting etcd.
sudo install -d -m 700 -o 1000 -g 1000 ./postgres
sudo chown -R 1000:1000 ./tls
docker compose up -d etcd

# Start all voters first so Patroni can elect a leader.
# Start PostgreSQL on the preferred leader, then on the replicas.
docker compose up -d --wait postgres
docker compose exec postgres patronictl -c /etc/patroni.yml list
```

```bash
# Once on the leader. Enter ARCHIVEBOX_DATABASE_PASSWORD at the prompt.
docker compose exec postgres createuser --pwprompt archivebox
docker compose exec postgres createdb --owner=archivebox archivebox
```

**All installations**

```bash
docker compose config --services
docker compose up -d --build --wait
docker compose ps
```

Open `https://admin.example.org/admin/` to create the first admin.

## Domain and DNS

```bash
# Once per collection. Download https://dash.cloudflare.com/argotunnel to etc/cloudflared/cert.pem.
export TUNNEL_ORIGIN_CERT="$PWD/etc/cloudflared/cert.pem"
cloudflared tunnel create --credentials-file ./etc/cloudflared/tunnel.json archivebox
# A wildcard covers admin, web, api and the separate snap-* replay hosts.
cloudflared tunnel route dns archivebox '*.example.org'
```

```bash
# On each primary and standby, install the same tunnel.json for cloudflared.
sudo install -o 65532 -g 65532 -m 600 /path/to/tunnel.json ./etc/cloudflared/tunnel.json
```

```dotenv
BASE_URL=https://example.org
ARCHIVEBOX_ADMIN_HOST=admin.example.org
ALLOWED_HOSTS=web.example.org,api.example.org
CSRF_TRUSTED_ORIGINS=https://example.org,https://.example.org
TUNNEL_ID=<UUID>
TUNNEL_PUBLIC_URL=https://admin.example.org
```

## Storage setup

[Local storage](Setting-up-Storage) · [S3 and Backblaze B2 settings](https://github.com/ArchiveBox/production-archivebox/blob/main/.env.example) · [Existing rclone mounts](Setting-up-Storage#existing-rclone-mounts)

<a name="zfs"></a>

[ZFS setup](Setting-up-Storage#zfs)

**TrueNAS Custom Apps** · Save the override outside the checkout. Set `CITATIONS_DIR` to the directory containing the two graph plugins or remove those two mounts.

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

```bash
# TrueNAS 27, per NVMe device
sudo zpool set scheduler=on POOL VDEV

# Optional for SQLite on compressed ZFS. A larger dbuf cache leaves less ARC for other data.
cat /sys/module/zfs/parameters/dbuf_cache_shift
echo 3 | sudo tee /sys/module/zfs/parameters/dbuf_cache_shift
```

## Cloudflare

### Zone settings that must stay off

Disable these features to keep Cloudflare from modifying archived pages during replay.

| Zone setting | Value |
| --- | --- |
| Email Address Obfuscation, Server-side Excludes | Off |
| Automatic HTTPS Rewrites, Replace insecure JavaScript libraries | Off |
| Speed Brain, Rocket Loader, Mirage, Polish, Auto Minify | Off |
| Web Analytics automatic setup | Off |

## Notifications and private access

```bash
# Set the console password at http://127.0.0.1:5798/ before exposing the bot.
docker compose --profile chatbot up -d
```

[Connect chat providers](https://github.com/ArchiveBox/archivebox-chat-bot#connect-your-chat-apps) · [Cloudflare Access for notifications](Change-Detection#cloudflare-choose-the-shortest-connection)

```bash
# Public webhooks only. Set CHATBOT_TUNNEL_HOSTNAME in .env.
# cloudflared needs to write its connector credentials in this directory.
sudo chown 65532:65532 etc/cloudflared etc/cloudflared/cert.pem
sudo chmod 600 etc/cloudflared/cert.pem
docker compose --profile chatbot-public up -d
```
