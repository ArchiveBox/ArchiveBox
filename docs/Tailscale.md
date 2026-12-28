# Tailscale

Use the same ArchiveBox library at home and on the go. With [Tailscale](https://tailscale.com/download), your devices can reach your server over a private network called a **tailnet**, even on cellular data.

## Access a private ArchiveBox server

Install Tailscale on the server and each device you want to use. Sign in to the same tailnet on all of them.

[![Download Tailscale](images/downloads/tailscale.svg)](https://tailscale.com/download) [![Tailscale for macOS](images/downloads/mac.svg)](https://tailscale.com/download/mac) [![Tailscale for Windows](images/downloads/windows.svg)](https://tailscale.com/download/windows) [![Tailscale for Linux](images/downloads/linux.svg)](https://tailscale.com/download/linux) [![Tailscale for iPhone and iPad](images/downloads/ios.svg)](https://tailscale.com/download/ios) [![Tailscale for Android](images/downloads/android.svg)](https://tailscale.com/download/android)

### Connecting from another device

1. On the device running ArchiveBox, open **Settings** and enable **Tailnet**. Keep **LAN** checked for direct access on your local network. If the server runs on a phone or tablet, keep ArchiveBox open.
2. Show the server’s **QR code**. It contains all enabled addresses and no API key.
3. On the other device, select **Scan QR code**. Sign in or enter the server’s API key.

| iPhone | Android |
| --- | --- |
| ![ArchiveBox Settings with Tailnet and LAN selected and Show QR code below](screenshots/tailscale/iphone-servers.png) | ![ArchiveBox Settings showing the QR code for all enabled addresses](screenshots/tailscale/android-qr.png) |

The server appears once, labeled with its shortest address. When you change networks, the app tries the other saved addresses and uses your key once it confirms the same collection. Each server has its own sign-in.

[Mac, iPhone and iPad](https://archivebox.io/apps/iOS/#get-started) · [Windows](https://archivebox.io/apps/Windows/#get-started) · [Android](https://archivebox.io/apps/Android/#get-started) · [ArchiveBox Desktop](https://archivebox.io/apps/Electron/#get-started)

For a browser or the [browser extension](https://archivebox.io/apps/Extension/#get-the-extension), open **Show addresses** and copy the Tailscale URL. For a standalone server, use its [MagicDNS name](https://tailscale.com/docs/features/magicdns) and port, such as `http://archivebox:5797`.

### 🔗 Share a machine with another Tailscale user

[Tailscale machine sharing](https://tailscale.com/docs/features/sharing) lets someone outside your tailnet connect to a single machine using their own Tailscale account.

Send them the invite and the server URL. For a shared machine, use the full [MagicDNS name](https://tailscale.com/docs/features/magicdns) (e.g. `http://archivebox.tail1234.ts.net:5797`) or its Tailscale IP. The short name only works within the same tailnet.

[![Tailscale invitation to share one machine](https://cdn.sanity.io/images/w77i7m8x/production/0da3071ec9c0f904a4d80f3a20fe3c9ab64bcaa6-2000x1340.png)](https://login.tailscale.com/admin/machines)

### 🔐 Private HTTPS with Tailscale Serve

[Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) gives ArchiveBox a private HTTPS URL (e.g. `https://archivebox.tail1234.ts.net`). Tailscale manages the certificate and forwards requests to `127.0.0.1:5797` on the Docker host.

With [ArchiveBox in Docker](https://archivebox.io/guide/docker/) running on its default port, run these commands on the Docker host.

```bash
sudo tailscale serve --bg http://127.0.0.1:5797
tailscale serve status
```

- The first run may require [HTTPS certificates](https://tailscale.com/docs/how-to/set-up-https-certificates) to be enabled for the tailnet. `tailscale serve` prints the authorization link.
- `tailscale serve status` prints the HTTPS URL. Use it for [`BASE_URL`](https://archivebox.io/docs/dev/Ingress-HTTPS-and-DNS/) so ArchiveBox permalinks work from other devices on the tailnet.

[![Enable HTTPS for Tailscale Serve](https://tailscale.com/_next/static/media/enable-serve.835c9b8e.png)](https://tailscale.com/docs/features/tailscale-serve)

## Route ArchiveBox downloads through an exit node

When you submit a URL, the website sees the IP address of the machine downloading the page. Some sites use that address to decide which edition of a page to serve or whether to allow access.

A [Tailscale exit node](https://tailscale.com/docs/features/exit-nodes/configure) lets ArchiveBox make those requests through another machine. For example, you can capture a regional edition of a site through a machine in that country while keeping the archive on your own server.

Run Tailscale in a [Docker sidecar](https://tailscale.com/docs/features/containers/docker/how-to/connect-docker-container) alongside ArchiveBox. With `network_mode: service:tailscale`, ArchiveBox shares the sidecar’s network interfaces. Selecting an exit node in the sidecar routes **all internet traffic from the ArchiveBox container** through it, including Chrome, wget and yt-dlp. The Docker host and other containers keep their existing routes.

![ArchiveBox shares the Tailscale container’s network and uses its exit node](screenshots/tailscale/docker.png)

### On the exit node (Linux)

1. [Install Tailscale on Linux](https://tailscale.com/docs/install/linux) and sign in. [Enable IP forwarding](https://tailscale.com/docs/features/exit-nodes/configure) so the machine can forward traffic for other devices. Run `sudo tailscale set --advertise-exit-node`.
2. A tailnet administrator approves the exit node in [Machines](https://login.tailscale.com/admin/machines) before other devices can route traffic through it.
3. `tailscale ip -4` gives you the exit node’s **Tailscale IP** for the Docker configuration. `curl -fsS https://api.ipify.org` gives you its **public IP** for comparison with the ArchiveBox container.

### On the ArchiveBox Docker host

In [`docker-compose.yml`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/docker-compose.yml), move the existing `ports` block from `archivebox` to `tailscale`. Put `network_mode: service:tailscale` in its place. This keeps the same host address and port for LAN clients.

```yaml
services:
    archivebox:
        network_mode: service:tailscale
        # Keep the existing image, volumes, environment and other settings.

    tailscale:
        image: tailscale/tailscale:latest
        hostname: archivebox
        restart: unless-stopped
        cap_add: [NET_ADMIN, NET_RAW]
        devices:
            - /dev/net/tun:/dev/net/tun
        environment:
            TS_STATE_DIR: /var/lib/tailscale
            TS_USERSPACE: "false"
            TS_AUTH_ONCE: "true"
        volumes:
            - ./tailscale:/var/lib/tailscale
        ports:
            - "${ARCHIVEBOX_PORT:-5797}:5797"
```

Stop ArchiveBox briefly to free the port for the sidecar. On first startup, use the sign-in URL in the logs to join the exit node’s tailnet. The `./tailscale` directory keeps the sidecar signed in across restarts.

```bash
docker compose config -q
docker compose stop archivebox
docker compose up -d tailscale
docker compose logs tailscale
```

Use the exit node’s Tailscale IP for outbound traffic. [`--exit-node-allow-lan-access=true`](https://tailscale.com/docs/features/exit-nodes/use) keeps local network routes available to the sidecar.

```bash
read -rp "Exit node Tailscale IP: " EXIT_NODE
docker compose exec tailscale tailscale set --exit-node="$EXIT_NODE" --exit-node-allow-lan-access=true
docker compose exec tailscale tailscale status
docker compose up -d archivebox
docker compose exec archivebox curl -fsS https://api.ipify.org
```

- Compare the public IP printed by `curl` with the one you got on the exit node. They should match.
- From a second device on the LAN, check that your usual ArchiveBox URL still works.

## Use archivebox-proxy over Tailscale

[`archivebox-proxy`](https://github.com/ArchiveBox/archivebox-proxy) can save the HTTP responses a browser or other application receives. If the page changes between your visit and the time ArchiveBox downloads it, the capture tools can reuse the responses from your visit.

The proxy can run on a different machine from the browser. Bind it to that machine’s Tailscale IP and use the same IP and port in any application that supports an HTTP proxy. [Tailscale access rules](https://tailscale.com/docs/features/access-control) control which devices can connect.

### Reusing downloads across captures

When you archive several articles from the same site, Chrome may request the same fonts, scripts and images for every article. With the proxy running alongside ArchiveBox, a cache hit saves a round trip through the exit node.

The [proxy’s Compose file](https://github.com/ArchiveBox/archivebox-proxy/blob/main/docker-compose.yml) runs ArchiveBox and the proxy together. On a Linux host already [using an exit node](https://tailscale.com/docs/features/exit-nodes/use), start both services and check which IP the proxy uses.

```bash
git clone https://github.com/ArchiveBox/archivebox-proxy.git
cd archivebox-proxy
docker compose up -d --build
docker compose exec proxy curl -fsS https://api.ipify.org
docker compose logs -f proxy
```

The IP should match the exit node’s public IP. Archive a page in [ArchiveBox](http://archivebox.localhost:8000/) and look for its requests in the proxy logs. The capture tools use `http://proxy:8082` inside Docker.

### How ArchiveBox uses the proxy in GitHub Actions

GitHub gives each hosted job a fresh runner. In [ArchiveBox CI](https://github.com/ArchiveBox/ArchiveBox/blob/dev/.github/workflows/test.yml), the runners join a tailnet and use the same download cache. A package downloaded by one job can serve the next job, even across repositories.

On a dedicated machine connected to Tailscale, start a [CI cache](https://github.com/ArchiveBox/archivebox-proxy#caching-ci-downloads) bound to its Tailscale address.

```bash
uv tool install archivebox-proxy
archivebox-proxy --http --bind "$(tailscale ip -4)" --port 8080 \
  --data ~/archivebox-ci --no-record --no-replay --cache-key-headers '*'
```

`--no-record` keeps CI downloads out of the archive. `--cache-key-headers '*'` separates cached responses when request headers differ, including requests made with different credentials.

- **Proxy address** — Set `ARCHIVEBOX_PROXY_TAILNET_URL` to the proxy’s Tailscale URL, e.g. `http://100.64.0.1:8080`. Allow the runner tag to reach TCP port `8080` on this machine.
- **HTTPS** — In another terminal, run `archivebox-proxy --data ~/archivebox-ci --export-ca`. Save the public certificate as `ARCHIVEBOX_PROXY_CA` so runners can verify HTTPS responses from the proxy.
- **Runner access** — Use [Tailscale’s GitHub Action](https://tailscale.com/docs/integrations/github/github-action) with [workload identity federation](https://tailscale.com/docs/features/workload-identity-federation). The job needs `contents: read` and `id-token: write`. Save the client ID, audience and tags as GitHub Actions variables matching the names below.

Run [Set up archivebox-proxy](https://github.com/ArchiveBox/monorepo/tree/main/.github/actions/setup-archivebox-proxy) before installing dependencies.

```yaml
- uses: ArchiveBox/monorepo/.github/actions/setup-archivebox-proxy@f91164d859e94809c97b1df8d0d45bac01fb89d3
  with:
    proxy: ${{ vars.ARCHIVEBOX_PROXY_TAILNET_URL }}
    ca: ${{ vars.ARCHIVEBOX_PROXY_CA }}
    tailscale-tags: ${{ vars.ARCHIVEBOX_PROXY_TAILSCALE_TAGS }}
    tailscale-client-id: ${{ vars.ARCHIVEBOX_PROXY_TAILSCALE_CLIENT_ID }}
    tailscale-audience: ${{ vars.ARCHIVEBOX_PROXY_TAILSCALE_AUDIENCE }}
```

![Dependencies served from the CI proxy cache](https://raw.githubusercontent.com/ArchiveBox/archivebox-proxy/main/assets/screenshots/ci-tui.png)

### Recording a browser session on another device

To archive pages as you browse on another device, use a dedicated browser profile. The [exit node](https://tailscale.com/docs/features/exit-nodes/use) handles internet routing. The profile’s HTTP proxy sends the pages you visit to ArchiveBox for recording.

On the exit node, run these commands from the [`archivebox-proxy` directory](https://github.com/ArchiveBox/archivebox-proxy). `PROXY_BIND` makes the recording proxy available at the machine’s Tailscale IP.

```bash
PROXY_MODE=http PROXY_BIND="$(tailscale ip -4)" docker compose up -d --build
docker compose exec -T proxy archivebox-proxy --export-ca > proxelar-ca.pem
```

On the browsing device, use that machine as the exit node. In the dedicated profile, use its Tailscale IP and port `8080` for [both HTTP and HTTPS](https://github.com/ArchiveBox/archivebox-proxy#configuring-an-https-client). Trust `proxelar-ca.pem` only in that profile. This lets the proxy read HTTPS traffic, including cookies.

Visit [NASA’s Astronomy Picture of the Day](https://apod.nasa.gov/apod/astropix.html). A new Snapshot should appear in the exit node’s ArchiveBox collection. Switch back to your usual browser profile to browse without recording.

[![Choosing an exit node in Tailscale on macOS](https://cdn.sanity.io/images/w77i7m8x/production/d00b915365a7cde0d236c655686d7442fc59218d-2600x1800.png)](https://tailscale.com/docs/features/exit-nodes/use)
