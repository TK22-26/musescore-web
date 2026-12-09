# Deployment

These steps deploy MuseScore Web on an Ubuntu server (22.04 or 24.04). Any 64-bit x86 (amd64) or ARM
(arm64) Linux host with Docker Engine and Compose v2 works the same way: Docker pulls the image for your
server's platform. One deployment serves everyone who has its login, with a MuseScore of its own for every
browser tab (see [Tabs and instances](#tabs-and-instances)).

## Host sizing

These are estimates, not vendor requirements. Memory grows with the number of MuseScore instances
(open tabs) the deployment allows: plan about 1.5 GB for each, plus 1 GB for the rest of the container.
With the default limit of 4 that is 7 GB; start with 4 CPU cores, 8 GB RAM and 20–30 GB of free disk for
images, configuration and scores. Allow more for large orchestral scores. No GPU is needed: each session
renders and encodes on the CPU. MuseScore draws with Qt's software renderer, which repaints only what
changed; the default OpenGL would run on a CPU rasteriser and repaint the whole window for every frame of
the playback cursor, which in the release tests took five to ten times the CPU.

## 1. Install Docker

Follow Docker's [official Ubuntu instructions](https://docs.docker.com/engine/install/ubuntu/) for Docker
Engine and the Compose plugin, then check:

```bash
docker version
docker compose version
```

## 2. Create the deployment directory

```bash
sudo mkdir -p /srv/musescore && sudo chown "$USER": /srv/musescore
cd /srv/musescore
curl -fsSLO https://raw.githubusercontent.com/TK22-26/musescore-web/main/compose.yaml
curl -fsSL https://raw.githubusercontent.com/TK22-26/musescore-web/main/.env.example -o .env
chmod 600 .env
mkdir -p config scores
```

Edit `.env`:

| Variable | Set to |
| --- | --- |
| `PUID`, `PGID` | Output of `id -u` and `id -g` for the user that should own `config/` and `scores/` |
| `TZ` | Your time zone, e.g. `Europe/Berlin` |
| `MUSESCORE_USER` | Login name for the web page |
| `MUSESCORE_PASSWORD` | A long, unique password, e.g. from `openssl rand -base64 24` |
| `MUSESCORE_BIND` | `127.0.0.1`: this host only. To open MuseScore to the devices on your local network, the server's address there (see [On your local network](#on-your-local-network)) |
| `MUSESCORE_PORT` | Port for this deployment, `3001` unless another deployment on the host uses it |
| `MUSESCORE_ORIGIN` | Leave empty, unless a reverse proxy rewrites the `Host` header (see [step 4](#4-connect)) |
| `MUSESCORE_IMAGE` | Leave unset to follow `latest`, or pin a digest (see [updating.md](updating.md)) |
| `MUSESCORE_MAX_INSTANCES` and the other instance settings | Leave as they are to start with; see [Tabs and instances](#tabs-and-instances) |

`config/` and `scores/` must be owned by `PUID:PGID`. The container refuses to start, with an explicit
error, if `/scores` is not mounted (scores saved inside the container would be lost when it is
recreated) or is not writable by that user.

## 3. Start

```bash
docker compose config --quiet    # fails if MUSESCORE_PASSWORD is unset
docker compose pull
docker compose up -d
docker compose logs -f           # wait for "[ls.io-init] done.", then Ctrl+C
```

## 4. Connect

By default the container publishes HTTPS on `127.0.0.1:3001` only. From your own computer:

```bash
ssh -N -L 3001:127.0.0.1:3001 user@your-server
```

Open **https://localhost:3001**, accept the certificate (see below), and log in. The page opens its own
MuseScore. Turn on audio in the Selkies sidebar to hear playback.

For regular remote use, prefer a VPN (WireGuard, Tailscale) and keep the loopback binding. Then either
SSH-forward over the VPN or put an authenticated reverse proxy on the server. The Selkies
[reverse-proxy guide](https://docs.linuxserver.io/selkies/user-guide/reverse-proxy/) covers the WebSocket
settings.

Pages may open the streaming WebSocket, and start or close a MuseScore, only from the address the
request arrived at. That covers SSH tunnels and proxies that forward the `Host` header. A proxy that sends
its own `Host` (for example `127.0.0.1:3001`) needs `MUSESCORE_ORIGIN` set to the exact address users
open, such as `https://music.example.com` (several are separated by commas; `*` is refused); otherwise the page loads but the stream is refused with
HTTP 403. Serve the deployment at the root of its address: a path prefix (`SUBFOLDER`) is not supported.

### On your local network

To use MuseScore from the other computers, tablets and phones on your network, publish it on the
server's address there. Find it with `hostname -I` (for example `192.168.1.20`), set it in `.env`:

```bash
MUSESCORE_BIND=192.168.1.20
```

and run `docker compose up -d`. Then open **https://192.168.1.20:3001** on any device of the network
and log in. Nothing else changes: pages served from that address pass the same-origin checks without
`MUSESCORE_ORIGIN`.

- The first visit from each device shows a certificate warning, because the container's own
  certificate is self-signed. Compare the fingerprint ([Certificate](#certificate)) and continue. To
  have no warning at all, give the container a certificate your devices trust.
- Name the server's network address rather than `0.0.0.0`. `0.0.0.0` publishes the port on every
  interface of the host, a public one included, and host firewalls do not stop it: Docker forwards
  published ports before ufw's or firewalld's rules see the traffic
  ([Docker and ufw](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw)).
- The password is the only thing between the network and every score: everyone on the network who
  has it can open MuseScore. Use a long, unique one.
- If the server's address changes (a DHCP lease), the deployment no longer starts with the old one:
  give the server a fixed address, or a DHCP reservation on your router.

## Certificate

On first start the container creates a self-signed certificate (ECDSA P-256, valid for 10 years) in
`config/ssl/cert.pem`, with its key in `config/ssl/cert.key`. To check that your browser is talking to
your container, compare the fingerprint the browser shows with:

```bash
openssl x509 -in config/ssl/cert.pem -noout -fingerprint -sha256
```

The generated certificate names `localhost` and `127.0.0.1`. For use on a local network without a
warning, use a certificate that names the address or host name your devices open (as a subject
alternative name, such as `IP:192.168.1.20` or `DNS:music.home.arpa`), issued by a certificate authority
those devices trust, such as one you run for your network.

To use your own certificate, replace both files, keeping the same names, readable by `PUID`. The
container checks them every 30 seconds and switches to the new pair without dropping open sessions. A
pair that does not load is not used: the log says why, and the previous certificate stays in service. If
only one of the two files exists at start, the container refuses to start rather than replace it.

## Storage

| Host path | Container path | Contents |
| --- | --- | --- |
| `./scores` | `/scores` | Your scores. MuseScore's default folder, and the upload/download folder of the sidebar file panel |
| `./config` | `/config` | Home directory: MuseScore settings (`.config/MuseScore/`), plugins, palettes, certificate, and each running MuseScore's own data (`.local/state/musescore-web/`) |

Back up both directories while the container is stopped, or at least after saving your work:

```bash
docker compose stop
tar -C /srv/musescore -czf "musescore-backup-$(date +%F).tar.gz" config scores
docker compose start
```

To restore, stop the container, replace `config/` and `scores/` with the backup copies, keep the
ownership `PUID:PGID`, and start it again.

## Tabs and instances

Every browser tab that opens the address gets a MuseScore of its own: its own windows, playback, undo
history and open scores. All of them share `/scores` and MuseScore's settings:

- **Preferences** are shared as they are saved: a MuseScore started afterwards uses them.
- **Workspaces and palettes, shortcuts, recent files and the MuseScore.com sign-in** are kept when a
  MuseScore ends, for the ones started after it. When two tabs changed the same one, the MuseScore that
  ends last wins.

Because every tab starts MuseScore anew, a new deployment starts with MuseScore's first-launch setup
marked as done and its welcome dialog turned off, so that a tab opens on MuseScore itself. The theme and
the other choices of the first-launch setup are in **Edit → Preferences**. After an update to a newer
MuseScore, its welcome dialog appears in tabs again until you turn it off in the dialog.

| Situation | What happens |
| --- | --- |
| New tab | Gets a MuseScore of its own. The spare instance kept ready makes this immediate; without one, the page shows a short wait while MuseScore starts |
| Reload | The tab keeps its MuseScore and reconnects to it |
| Duplicated tab | Gets a new MuseScore; the original tab keeps its own |
| Tab closed | Its MuseScore keeps running for `MUSESCORE_DETACHED_GRACE` (30 minutes), then is closed. Until then **Reconnect** on `/msw/instances` brings it back, in any browser |
| Another device | Open `/msw/instances` and choose **Reconnect**: the MuseScore moves to the new page, and the old page says it was opened elsewhere, with **Reconnect here** to take it back |
| The same score in two tabs | Both tabs show a warning naming the score. MuseScore does not lock files: save in one tab and reopen it in the other, or the last save wins |
| Limit reached | A new tab shows the running instances, with **Reconnect** and **Close**, instead of starting another |

| Variable | Default | Meaning |
| --- | --- | --- |
| `MUSESCORE_MAX_INSTANCES` | `4` | How many MuseScore instances may run at once, the spare included |
| `MUSESCORE_SPARE_INSTANCES` | `1` | How many are started ahead, so that a new tab opens at once. `0` starts each one on demand and saves memory while nobody works |
| `MUSESCORE_DETACHED_GRACE` | `30m` | How long a MuseScore whose tab was closed keeps running (`s`, `m` or `h`) |
| `MUSESCORE_INSTANCE_MEMORY_MB` | `1536` | When the container has a memory limit, a new MuseScore starts only while this much of it is free |

A MuseScore is closed the way its own **Quit** closes it, so it saves its session and settings; a score
with unsaved changes keeps its autosave (every 2 minutes) for MuseScore's recovery prompt. A new score
that was never saved is copied to `scores/Recovered/` when its MuseScore ends, named after the time and
the instance, so closing a tab cannot lose it. This also happens at the next start after the container
was killed.

Stopping the container closes every MuseScore first. The published `compose.yaml` gives that 45 seconds
(`stop_grace_period`); keep it if you use your own compose file.

## Separate deployments

Everyone with a deployment's login can open and change every score in it. For people who must not see
each other's scores, give each their own deployment, in its own directory with its own `.env`, port and
password:

```bash
for person in alice bob; do
  sudo mkdir -p "/srv/musescore-${person}" && sudo chown "$USER": "/srv/musescore-${person}"
  cd "/srv/musescore-${person}"
  curl -fsSLO https://raw.githubusercontent.com/TK22-26/musescore-web/main/compose.yaml
  curl -fsSL https://raw.githubusercontent.com/TK22-26/musescore-web/main/.env.example -o .env
  chmod 600 .env
  mkdir -p config scores
done
# Edit each .env: its own MUSESCORE_PASSWORD and MUSESCORE_PORT (3001, 3002, ...).
```

Start each one from its own directory with `docker compose up -d`. Compose names each deployment after
its directory, so the directory names must differ. Each gets its own container, network and data. The
update check in [updating.md](updating.md) runs per directory.

To give each person their own address, point one subdomain per person (`alice.music.example.com`) at
their port through your reverse proxy. Put single sign-on (for example oauth2-proxy or Authelia) in front
if you want one login system rather than one password per deployment. The deployment's own login stays on
as a second layer. Size the host for the instances all deployments allow together (see
[Host sizing](#host-sizing)).
