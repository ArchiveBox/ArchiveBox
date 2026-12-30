# Production Setup

Use [production-archivebox](https://github.com/ArchiveBox/production-archivebox) to run ArchiveBox with public HTTPS and isolated snapshot replay through Cloudflare Tunnel.

## docker-compose

Use `~/archivebox` for a personal installation, with `~/archivebox/data` and `~/archivebox/etc/cloudflared`. For root, shared servers and Docker deployments, use `/opt/archivebox`, `/opt/archivebox/data` and `/opt/archivebox/etc/cloudflared`.

```bash
git clone https://github.com/ArchiveBox/production-archivebox ~/archivebox
cd ~/archivebox
```

For a shared or root installation, run these two commands instead.

```bash
git clone https://github.com/ArchiveBox/production-archivebox /opt/archivebox
cd /opt/archivebox
```

Run the remaining commands from the checkout on each host. Compose mounts `./data` at `/data` in the ArchiveBox container. For a new three-server installation, prepare the PostgreSQL cluster under **Start and verify** before starting ArchiveBox.

```bash
mkdir -p data etc/cloudflared
echo "COMPOSE_FILE=docker-compose.cluster.yml:docker-compose.postgres.yml:docker-compose.etcd.yml" >> .env
```

[Create a locally managed Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/create-local-tunnel/)
once from a machine with `cloudflared`. Replace `example.org` with a dedicated
domain. Save [cert.pem](https://dash.cloudflare.com/argotunnel) as `./etc/cloudflared/cert.pem` on the machine that manages DNS.

```bash
export TUNNEL_ORIGIN_CERT="$PWD/etc/cloudflared/cert.pem"
cloudflared tunnel create --credentials-file ./etc/cloudflared/tunnel.json archivebox
cloudflared tunnel route dns archivebox '*.example.org'
```

Copy the tunnel credential to each public server and set these values in `.env`, replacing `<UUID>` with the tunnel ID. Select `archivebox-argo` to publish ArchiveBox through the tunnel.

```bash
sudo install -o 65532 -g 65532 -m 600 /path/to/tunnel.json ./etc/cloudflared/tunnel.json
```

```properties
BASE_URL=https://example.org
COMPOSE_PROFILES=archivebox-argo
TUNNEL_ID=<UUID>
```

The default configuration stores the collection in `./data` and makes captures
public. **For a private collection**, set `PERMISSIONS: private` and
`PUBLIC_INDEX: "False"` before starting ArchiveBox. For remote storage, see [Storage setup](#storage-setup).

```yaml
services:
    archivebox:
        image: archivebox/archivebox:${ARCHIVEBOX_TAG:-dev}
        restart: unless-stopped
        stop_grace_period: 90s
        shm_size: 1gb
        ulimits:
            nofile:
                soft: 8192  # concurrent replay files, SQLite connections, and capture hooks
                hard: 524288
        labels:
            com.centurylinklabs.watchtower.scope: "${COMPOSE_PROJECT_NAME}"
        volumes:
            - ./data:/data
            - ./pg_service.conf:/etc/pg_service.conf:ro
        environment:
            BASE_URL: ${BASE_URL:-https://example.org}
            SERVER_SECURITY_MODE: safe-subdomains-fullreplay
            PERMISSIONS: ${PERMISSIONS:-public}
            PUBLIC_ADD_VIEW: "False"
            ARCHIVEBOX_MACHINE_ID:
            SECRET_KEY:
            ARCHIVEBOX_DATABASE_ENGINE:
            ARCHIVEBOX_DATABASE_HOST:
            ARCHIVEBOX_DATABASE_PORT:
            ARCHIVEBOX_DATABASE_NAME:
            ARCHIVEBOX_DATABASE_USER:
            ARCHIVEBOX_DATABASE_PASSWORD:
            # libpq tries the next host when this one is a standby.
            PGSERVICE: archivebox
            PGSERVICEFILE: /etc/pg_service.conf
            PGTARGETSESSIONATTRS: read-write
            PGSSLMODE:
            # Optional S3-compatible storage (including Backblaze B2). Leave
            # the provider unset to use the collection's saved connection.
            ARCHIVEBOX_STORAGE_PROVIDER:
            ARCHIVEBOX_STORAGE_BUCKET_NAME:
            ARCHIVEBOX_STORAGE_ENDPOINT_URL:
            ARCHIVEBOX_STORAGE_REGION_NAME:
            ARCHIVEBOX_STORAGE_LOCATION:
            ARCHIVEBOX_STORAGE_ACCESS_KEY:
            ARCHIVEBOX_STORAGE_SECRET_KEY:
            ARCHIVEBOX_STORAGE_UPLOAD:
            ARCHIVEBOX_STORAGE_CACHE_MAX_BYTES:

    # Opt in with COMPOSE_PROFILES=watchtower in .env. The socket grants control of Docker.
    watchtower:
        profiles: [watchtower]
        image: nickfedor/watchtower:1.23.2
        restart: unless-stopped
        # Limit updates to this project's ArchiveBox server, including on shared hosts.
        command: --scope ${COMPOSE_PROJECT_NAME} --cleanup --interval 90 --stop-timeout 90s
        labels:
            com.centurylinklabs.watchtower.scope: "${COMPOSE_PROJECT_NAME}"
            com.centurylinklabs.watchtower.enable: "false"
        volumes:
            - /var/run/docker.sock:/var/run/docker.sock

    archivebox-argo:
        profiles: [archivebox-argo]
        image: cloudflare/cloudflared
        depends_on:
            archivebox:
                condition: service_healthy
        # Each public server runs the same named tunnel to its own origin.
        command: >-
            tunnel --no-autoupdate --loglevel info --protocol http2 --url http://archivebox:5797
            run --credentials-file /etc/cloudflared/tunnel.json ${TUNNEL_ID:-}
        volumes:
            - ./etc/cloudflared/tunnel.json:/etc/cloudflared/tunnel.json:ro
        cpus: 1
        mem_limit: 256m
        restart: unless-stopped

    archivebox-chat-bot:
        profiles: [chatbot, chatbot-public]
        image: archivebox/archivebox-chat-bot:latest
        restart: unless-stopped
        # Set the console password locally before publishing a webhook endpoint.
        ports:
            - "127.0.0.1:5798:5798"
        volumes:
            - ./archivebox-chat-bot:/data

    archivebox-chat-bot-argo:
        profiles: [chatbot-public]
        image: cloudflare/cloudflared
        depends_on:
            archivebox-chat-bot:
                condition: service_healthy
        command: >-
            tunnel --output= --no-autoupdate --loglevel info --retries 15 --protocol http2
            --overwrite-dns --hostname chatbot.example.org --url http://archivebox-chat-bot:5798
            --name chatbot.example.org
        volumes:
            - ./etc/cloudflared:/etc/cloudflared
        restart: always

    # Run the postgres profile on three hosts with private, mutually reachable IPs.
    # Each member holds one vote. Only Patroni starts or promotes PostgreSQL.
    etcd:
        profiles: [postgres]
        image: registry.k8s.io/etcd:3.6.18-0
        restart: unless-stopped
        # etcd verifies the peer's source IP against its certificate. Docker
        # port forwarding can replace the source with the bridge gateway.
        network_mode: host
        entrypoint: [etcd]
        environment:
            ETCD_NAME: ${ARCHIVEBOX_MACHINE_ID:-node}
            ETCD_DATA_DIR: /etcd
            ETCD_INITIAL_CLUSTER: ${ETCD_INITIAL_CLUSTER:-}
            ETCD_LISTEN_CLIENT_URLS: https://${NODE_IP:-127.0.0.1}:2379
            ETCD_ADVERTISE_CLIENT_URLS: https://${NODE_IP:-127.0.0.1}:2379
            ETCD_LISTEN_PEER_URLS: https://${NODE_IP:-127.0.0.1}:2380
            ETCD_INITIAL_ADVERTISE_PEER_URLS: https://${NODE_IP:-127.0.0.1}:2380
            ETCD_TRUSTED_CA_FILE: /tls/ca.crt
            ETCD_CERT_FILE: /tls/node.crt
            ETCD_KEY_FILE: /tls/node.key
            ETCD_CLIENT_CERT_AUTH: "true"
            ETCD_PEER_TRUSTED_CA_FILE: /tls/ca.crt
            ETCD_PEER_CERT_FILE: /tls/node.crt
            ETCD_PEER_KEY_FILE: /tls/node.key
            ETCD_PEER_CLIENT_CERT_AUTH: "true"
            ETCD_HEARTBEAT_INTERVAL: "250"
            ETCD_ELECTION_TIMEOUT: "3000"
            ETCD_AUTO_COMPACTION_RETENTION: 1h
        volumes:
            - ${ETCD_DIR:-./etcd}:/etcd
            - ${TLS_DIR:-./tls}:/tls:ro

    postgres:
        profiles: [postgres]
        image: timescale/timescaledb-ha:pg17.12-ts2.32.3-oss-r645.1
        restart: unless-stopped
        stop_grace_period: 120s
        shm_size: 512m
        # Start Patroni directly so the image's standalone initdb never runs.
        entrypoint: [patroni, /etc/patroni.yml]
        env_file: ["${PATRONI_ENV:-./patroni.env}"]
        environment:
            PGPORT: "15432"
            PGHOST: /var/run/postgresql
            PATRONI_NAME: ${ARCHIVEBOX_MACHINE_ID:-node}
            PATRONI_ETCD3_HOSTS: ${ETCD_HOSTS:-127.0.0.1:2379}
            PATRONI_SUPERUSER_USERNAME: postgres
            PATRONI_REPLICATION_USERNAME: replicator
        configs:
            - source: patroni
              target: /etc/patroni.yml
            - source: postgresql
              target: /etc/postgresql.conf
        ports:
            - "${NODE_IP:-127.0.0.1}:8008:8008"
            - "${NODE_IP:-127.0.0.1}:15432:15432"
        volumes:
            - ${POSTGRES_DIR:-./postgres}:/pg
            - ${TLS_DIR:-./tls}:/tls:ro
        healthcheck:
            test: ["CMD", "curl", "-fsS", "--cert", "/tls/node.crt", "--key", "/tls/node.key", "--cacert", "/tls/ca.crt", "https://127.0.0.1:8008/health"]
            interval: 30s
            timeout: 5s
            retries: 5
            start_period: 60s

configs:
    postgresql:
        content: |
            shared_buffers = '384MB'
            maintenance_work_mem = '128MB'
            max_wal_size = '4GB'
            wal_compression = on
            hot_standby_feedback = on
            autovacuum_vacuum_scale_factor = 0.08
            autovacuum_analyze_scale_factor = 0.02
            log_lock_waits = on
    patroni:
        content: |
            scope: archivebox
            etcd3:
              protocol: https
              cacert: /tls/ca.crt
              cert: /tls/node.crt
              key: /tls/node.key
            restapi:
              listen: 0.0.0.0:8008
              connect_address: ${NODE_IP:-127.0.0.1}:8008
              certfile: /tls/node.crt
              keyfile: /tls/node.key
              cafile: /tls/ca.crt
              verify_client: required
            ctl:
              certfile: /tls/node.crt
              keyfile: /tls/node.key
              cacert: /tls/ca.crt
            tags:
              failover_priority: ${POSTGRESQL_PRIORITY:-1}
            bootstrap:
              initdb:
                - data-checksums
                - encoding: UTF8
                - locale: C.UTF-8
              dcs:
                ttl: 40
                loop_wait: 10
                retry_timeout: 10
                primary_start_timeout: 10
                check_timeline: true
                postgresql:
                  use_pg_rewind: true
                  parameters:
                    max_connections: 180
                    max_wal_senders: 12
                    max_replication_slots: 12
                    wal_log_hints: "on"
            postgresql:
              data_dir: /pg/data
              custom_conf: /etc/postgresql.conf
              listen: 0.0.0.0:15432
              connect_address: ${NODE_IP:-127.0.0.1}:15432
              use_unix_socket: true
              pgpass: /tmp/pgpass
              parameters:
                unix_socket_directories: /var/run/postgresql
                ssl: "on"
                ssl_cert_file: /tls/node.crt
                ssl_key_file: /tls/node.key
                password_encryption: scram-sha-256
                shared_preload_libraries: pg_stat_statements
              pg_hba:
                - local all all trust
                - hostssl replication replicator all scram-sha-256
                - hostssl all all all scram-sha-256
```

## Start and verify

```bash
docker compose up -d
docker compose ps
docker compose logs --tail=50 archivebox-argo
```

Open `https://admin.example.org/admin/` to complete setup and create your admin.
Check `https://web.example.org`, sign in on the admin hostname, and open a saved
capture. Confirm its raw HTML loads from a `snap-…` hostname with valid HTTPS.

ArchiveBox supports multiple servers for one collection. By default, each server runs
the web UI, admin, REST API, and crawler. Servers run separate crawls in
parallel. Once a server claims a crawl, it keeps all its URLs through retries,
pauses, and local runner restarts. Another server can resume unfinished work
when the owner's claim expires. Run `archivebox add` inside the server
container to capture locally, or use `archivebox add --bg` to let any server
claim the new crawl.

For a web UI and REST API only, use the [`--web-only` Compose example](https://github.com/ArchiveBox/production-archivebox/blob/main/docker-compose.cluster.yml#L67).

| Deployment | What to share |
| --- | --- |
| Two or more containers on one Docker host with SQLite | Mount the same local Docker volume at `/data` in every container. This shares `index.sqlite3`, `ArchiveBox.conf`, and captures. Keep SQLite on a local filesystem with working file locks. Never put it on NFS, SMB, or an object storage mount. |
| Multiple hosts with PostgreSQL and Backblaze B2 or S3 | Give each server its own local `/data`. Set `ARCHIVEBOX_DATABASE_ENGINE=postgresql` and point `ARCHIVEBOX_DATABASE_HOST`, `ARCHIVEBOX_DATABASE_PORT`, `ARCHIVEBOX_DATABASE_NAME`, `ARCHIVEBOX_DATABASE_USER`, and `ARCHIVEBOX_DATABASE_PASSWORD` at the same database. Use the same [storage settings](#storage-setup) on every host. |

For **automatic PostgreSQL leader election on three Linux hosts**, use the
`postgres` profile above. [Patroni](https://patroni.github.io/latest/replication_modes.html)
manages PostgreSQL 17 streaming replication. Each host has an etcd vote.
Two hosts can elect a new writer in about a minute. Replication is
asynchronous, so a sudden failure can lose writes still in transit.
A higher `POSTGRESQL_PRIORITY` favors a caught-up replica in an election.
A returning primary rejoins as a replica.

Use private addresses reachable from all three hosts and their containers.
Allow TCP 2379 and 2380 for etcd, 8008 for Patroni and 15432 for PostgreSQL
between hosts. Restrict these ports to the private network. Give each host
a separate data directory and TLS certificate. The following example uses
`node1`, `node2` and `node3`. Replace the addresses everywhere.

On a trusted machine, generate a private CA and credentials **once** with
Bash and OpenSSL. Keep the CA key offline. Copy only each host's own
`tls/` directory and the shared `patroni.env` to its deployment directory.

```bash
umask 077
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout ca.key -out ca.crt -days 3650 -subj /CN=ArchiveBox
for member in node1=10.0.0.1 node2=10.0.0.2 node3=10.0.0.3; do
    name=${member%=*}; ip=${member#*=}
    mkdir -p "$name/tls"
    cp ca.crt "$name/tls/"
    openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout "$name/tls/node.key" -out "$name/node.csr" -subj "/CN=$name"
    openssl x509 -req -in "$name/node.csr" -CA ca.crt -CAkey ca.key -CAcreateserial -days 3650 -extfile <(echo "subjectAltName=IP:$ip,IP:127.0.0.1") -out "$name/tls/node.crt"
done
echo "PATRONI_SUPERUSER_PASSWORD=$(openssl rand -hex 32)" > patroni.env
echo "PATRONI_REPLICATION_PASSWORD=$(openssl rand -hex 32)" >> patroni.env
```

On each host, add the following to `.env`. Set `ARCHIVEBOX_MACHINE_ID`,
`NODE_IP` and priority per host (for example 100, 90, 80). Use the same
random application password and secret key on all three. Set
`COMPOSE_PROFILES=postgres,watchtower` on a private node. Use the same
`BASE_URL` everywhere. For an existing deployment, preserve its secret key.

```properties
COMPOSE_PROFILES=postgres,watchtower,archivebox-argo
ARCHIVEBOX_MACHINE_ID=node1
NODE_IP=10.0.0.1
POSTGRESQL_PRIORITY=100
ETCD_INITIAL_CLUSTER=node1=https://10.0.0.1:2380,node2=https://10.0.0.2:2380,node3=https://10.0.0.3:2380
ETCD_HOSTS=10.0.0.1:2379,10.0.0.2:2379,10.0.0.3:2379
ARCHIVEBOX_DATABASE_ENGINE=postgresql
ARCHIVEBOX_DATABASE_HOST=10.0.0.1,10.0.0.2,10.0.0.3
ARCHIVEBOX_DATABASE_PORT=15432
ARCHIVEBOX_DATABASE_NAME=archivebox
ARCHIVEBOX_DATABASE_USER=archivebox
ARCHIVEBOX_DATABASE_PASSWORD=<application-password>
SECRET_KEY=<collection-secret>
PGSSLMODE=require
```

For a **new** cluster, run these commands on each host. Start all three
etcd members before starting the first PostgreSQL server. To adopt existing
data, follow [Patroni’s conversion procedure](https://patroni.github.io/latest/existing_data.html)
instead. Only one manager may start PostgreSQL on a given data directory.

```bash
chmod 600 .env patroni.env
sudo install -d -m 700 -o 1000 -g 1000 ./postgres
sudo chown -R 1000:1000 ./tls
docker compose up -d etcd
```

Start PostgreSQL first on the preferred primary, then on both peers.
Wait for one leader and two streaming replicas.

```bash
docker compose up -d postgres
docker compose exec postgres patronictl -c /etc/patroni.yml list
```

On the leader, create the application role and database once, entering
the application password from `.env`. Then run `docker compose up -d` on
every host. The shared host list and `PGTARGETSESSIONATTRS=read-write`
direct new connections to the writable server.

```bash
docker compose exec postgres createuser --pwprompt archivebox
docker compose exec postgres createdb --owner=archivebox archivebox
```

When servers start together, `archivebox init` serializes migrations using a
PostgreSQL advisory lock or a local file lock on SQLite. Use a direct
PostgreSQL connection or session pooling during migrations. To move from
SQLite to PostgreSQL, migrate the existing data separately. Changing the
database settings alone leaves the collection in SQLite.

Run the same ArchiveBox version with [multi-server support](https://github.com/ArchiveBox/ArchiveBox/commit/8edac3a2431a23c59a55cca1bca239725d6beff3)
on every server. Give each service a distinct, stable
`ARCHIVEBOX_MACHINE_ID` such as `lime` or `lemon`, including for CLI commands
run in that service. On SQLite, setting this on every container enables
coordination between runners. Keep temporary directories local to each node.

Use the same `BASE_URL`, `SECRET_KEY`, permissions, and capture defaults on
every server. Storage connections saved in the admin are shared through the database and
encrypted using `SECRET_KEY`. Keep this key stable across restarts and
back it up with the database. With uploads enabled, the storage worker
mirrors import originals from `sources/` and portable persona files
(`cookies.txt` and `auth.json`) through encrypted objects in the same bucket.
After an extension sync, each server refreshes its local persona files.
A crawl copies the current version into local temporary storage at startup
and keeps that version until it finishes. Each server writes new captures locally.
Wait for uploads to finish before checking replay on another host.

Route the public hostnames, including `snap-…`, through a load balancer
that preserves the original `Host` header. For Cloudflare Tunnel, run a
connector on each public server with the same tunnel ID and point it at
the local ArchiveBox service. Check the `X-ArchiveBox-Node` response header
in your browser's Network panel to identify the server that handled a
request. Verify that you can sign in through
one server and open the admin on another. Submit two separate crawls and
check that both servers can replay the results.

To save links from chats, enable [ArchiveBox Chat Bot](#notifications-and-private-access)
in the same Compose file. These related projects have their own deployments.

| Service | When to use it |
| --- | --- |
| [ArchiveBox Hub](https://github.com/ArchiveBox/archivebox-hub#initial-setup) | Share services such as TLSNotary, favicons, AI inference, and Sonic across multiple ArchiveBox servers. Deploy Hub once for the fleet. |
| [ArchiveBox Proxy](https://github.com/ArchiveBox/archivebox-proxy#installation) | Capture pages as you browse, cache downloads, and replay archived responses. Use the [Proxy Compose file](https://github.com/ArchiveBox/archivebox-proxy/blob/main/docker-compose.yml) for a server with recording enabled, or run the [Proxy plugin on Hub](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/proxy/hub). |
| [Gatus](https://github.com/ArchiveBox/production-archivebox/tree/main/status) | Monitor availability and response times for the web UI, admin, API, and other public services. |

## Domain and DNS

| Hostname | Purpose |
| --- | --- |
| `admin.example.org` | Setup, login, and administration |
| `web.example.org` | Public web UI |
| `api.example.org` | API |
| `snap-<id>.example.org` | Isolated JavaScript replay for one snapshot |

Check that your edge certificate covers `*.example.org`. If you choose
`BASE_URL=https://archive.example.org`, you need coverage for
`*.archive.example.org`. See [Cloudflare certificate coverage](https://developers.cloudflare.com/ssl/edge-certificates/universal-ssl/limitations/)
and follow the setup wizard’s DNS and TLS checks.

## Storage setup

Keep the `./data:/data` volume. For **Backblaze B2**, add these settings to
`.env` on each host before starting ArchiveBox. Use the bucket’s S3 endpoint,
the application key ID for `ARCHIVEBOX_STORAGE_ACCESS_KEY` and the application key for `ARCHIVEBOX_STORAGE_SECRET_KEY`.
Use the same bucket and folder on every host. Omit `ARCHIVEBOX_STORAGE_LOCATION` for the bucket root.

```properties
ARCHIVEBOX_STORAGE_PROVIDER=s3
ARCHIVEBOX_STORAGE_BUCKET_NAME=<bucket-name>
ARCHIVEBOX_STORAGE_ENDPOINT_URL=https://s3.us-west-004.backblazeb2.com
ARCHIVEBOX_STORAGE_LOCATION=archivebox
ARCHIVEBOX_STORAGE_ACCESS_KEY=<application-key-id>
ARCHIVEBOX_STORAGE_SECRET_KEY=<application-key>
ARCHIVEBOX_STORAGE_UPLOAD=true
```

ArchiveBox detects the B2 region from the endpoint. Set `ARCHIVEBOX_STORAGE_CACHE_MAX_BYTES`
to limit the local cache. Keep `.env` private and run `docker compose up -d archivebox`
on each host after edits. Setting `ARCHIVEBOX_STORAGE_PROVIDER` overrides the entire saved
connection on that host.

To configure storage through the admin instead, leave `ARCHIVEBOX_STORAGE_PROVIDER` unset.
As a superuser, open [Admin → Machine → Storage setup](Setting-up-Storage), choose a destination and click **Continue**. Enter the destination and credentials, then check the list time and upload and download speeds. Leave the local cache limit at `0` to keep all local copies.

![Choosing a storage provider in the Admin UI](screenshots/storage/storage-provider.png)

Enable **Automatic uploads**, click **Save connection** and run `docker compose restart archivebox` on each host. Capture a URL and check that the files appear in the destination. For an existing archive, [catalog or restore files](Setting-up-Storage) before removing any existing mounts.

For existing mounts, see the [rclone cache settings](https://github.com/ArchiveBox/ArchiveBox/wiki/Setting-up-Storage#existing-rclone-mounts) and [ArchiveBox/rclone mount instructions](https://github.com/ArchiveBox/rclone#mount).

<a name="zfs"></a>

See [Setting Up Storage](https://github.com/ArchiveBox/ArchiveBox/wiki/Setting-up-Storage#zfs) for ZFS pool creation, dataset compression and Linux ARC settings. The [OpenZFS fork](https://github.com/pirate/zfs) includes [write benchmarks](https://github.com/pirate/zfs/tree/benchmarks).

On TrueNAS, install ArchiveBox, etcd and PostgreSQL as separate Custom Apps. Keep the checkout and `.env` on a writable dataset. Save this override as `docker-compose.truenas.yml` outside the checkout. Configure each app through TrueNAS so updates can regenerate the files in `ix-apps`. The example uses Lime and Lemon's networking, Watchtower settings and two custom plugins under `CITATIONS_DIR`.

```yaml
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
```

On TrueNAS 27, let ZFS merge adjacent writes on each NVMe device with
`sudo zpool set scheduler=on POOL VDEV`.

If SQLite lives on compressed ZFS and switching folders is slow, check
`cache_target_bytes` in `/proc/spl/kstat/zfs/dbufstats` on the host. On one
server with a 3 GiB ARC limit and 128 KiB ZFS records, changing
[`dbuf_cache_shift`](https://openzfs.github.io/openzfs-docs/man/v2.2/4/zfs.4.html#dbuf_cache_shift)
from `5` to `3` let ZFS keep more decompressed blocks available for reuse.
Across eight smart folders, median time to load the ArchiveResults for 50 rows
fell from about 500 ms to 80–110 ms on repeat visits.

This host-wide setting raises the dbuf target from 1/32 to 1/8 of the current
ARC target, leaving less room for other cached data. It keeps the ARC limit
unchanged. Record the original value and compare the same folders under
similar capture load before keeping the change.

```bash
cat /sys/module/zfs/parameters/dbuf_cache_shift
echo 3 | sudo tee /sys/module/zfs/parameters/dbuf_cache_shift
```

On Linux hosts where ZFS loads before `systemd-tmpfiles-setup.service`,
add this line to `/etc/tmpfiles.d/archivebox-zfs.conf` to apply it at boot.

```text
w /sys/module/zfs/parameters/dbuf_cache_shift - - - - 3
```

To roll back, remove that line and repeat the `tee` command with the original value.

## Cloudflare

### Zone settings that must stay off

Disable these features for the zone to preserve the original content of
archived pages during replay.

| Setting | Why it must be off |
|---|---|
| Email Address Obfuscation (`email_obfuscation`) | Rewrites email addresses inside archived pages into `/cdn-cgi/l/email-protection` links. |
| Server-side Excludes (`server_side_exclude`) | Strips marked content from archived HTML. |
| Automatic HTTPS Rewrites (`automatic_https_rewrites`) | Rewrites `http://` links inside archived HTML. |
| Replace insecure JavaScript libraries (`replace_insecure_js`) | Rewrites `<script>` URLs inside archived HTML. |
| Speed Brain (`speed_brain`) | Adds a `Speculation-Rules` header that makes browsers prefetch links from archive and admin pages. |
| Rocket Loader, Mirage, Polish, Auto Minify | Rewrite scripts, images, or markup. |
| Web Analytics automatic setup (RUM `auto_install`) | Injects a `cloudflareinsights` beacon script into every page; the snapshot CSP blocks it, so it only adds errors. |

### Argo Smart Routing

Argo Smart Routing can reduce latency for uncached requests when Cloudflare
routes traffic through a distant location.

## Notifications and private access

[ArchiveBox Chat Bot](https://github.com/ArchiveBox/archivebox-chat-bot#connect-your-chat-apps)
saves links from Slack, Discord, Telegram, and other chats. Start it locally
to set the console password before making it public.

```bash
docker compose --profile chatbot up -d
```

Open the [Chatbot Admin Console](http://127.0.0.1:5798/) on the Docker host.
For a remote host, run `ssh -L 5798:127.0.0.1:5798 user@your-server` first.
Set the ArchiveBox server URL to `http://archivebox:5797`, enter your
ArchiveBox API key, and choose a chat provider.

If the provider needs a public webhook, install its Cloudflare account certificate
as `./etc/cloudflared/cert.pem` with the directory and file writable by UID 65532,
then start the bot’s own tunnel.
This sets the DNS record for `chatbot.example.org`.

```bash
docker compose --profile chatbot-public up -d
```

If you use Cloudflare Access, authorize unattended clients with a Service Auth
policy and service token. Keep the service token separate from `cert.pem`.
See the [Changedetection guide](Change-Detection#cloudflare-choose-the-shortest-connection)
for notification headers and tests.
