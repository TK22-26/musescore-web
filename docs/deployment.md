# Deployment

These steps deploy one MuseScore Web instance for one person on an Ubuntu server (22.04 or 24.04). Any
64-bit x86 (amd64) or ARM (arm64) Linux host with Docker Engine and Compose v2 works the same way: Docker
pulls the image for your server's platform.

## Host sizing

These are estimates, not vendor requirements. For one user, start with 4 CPU cores, 8 GB RAM and 20–30 GB
of free disk for images, configuration and scores. Allow more for large orchestral scores. No GPU is
needed: the session renders and encodes on the CPU.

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
| `MUSESCORE_PORT` | Port on `127.0.0.1` for this instance, `3001` unless another instance uses it |
| `MUSESCORE_ORIGIN` | Leave empty, unless a reverse proxy rewrites the `Host` header (see [step 4](#4-connect)) |
| `MUSESCORE_IMAGE` | Leave unset to follow `latest`, or pin a digest (see [updating.md](updating.md)) |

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

The container publishes HTTPS on `127.0.0.1:3001` only. From your own computer:

```bash
ssh -N -L 3001:127.0.0.1:3001 user@your-server
```

Open **https://localhost:3001**, accept the certificate (see below), and log in. MuseScore starts
automatically. Turn on audio in the Selkies sidebar to hear playback.

For regular remote use, prefer a VPN (WireGuard, Tailscale) and keep the loopback binding. Then either
SSH-forward over the VPN or put an authenticated reverse proxy on the server. The Selkies
[reverse-proxy guide](https://docs.linuxserver.io/selkies/user-guide/reverse-proxy/) covers the WebSocket
settings. Do not change the port binding to `0.0.0.0` on an internet-facing host.

Pages may open the streaming WebSocket only from the address the request arrived at. That covers SSH
tunnels and proxies that forward the `Host` header. A proxy that sends its own `Host` (for example
`127.0.0.1:3001`) needs `MUSESCORE_ORIGIN` set to the exact address users open, such as
`https://music.example.com`; otherwise the page loads but the stream is refused with HTTP 403.

## Certificate

On first start Selkies creates a self-signed certificate in `config/ssl/cert.pem`. To check that your
browser is talking to your container, compare the fingerprint the browser shows with:

```bash
openssl x509 -in config/ssl/cert.pem -noout -fingerprint -sha256
```

To use your own certificate, replace `config/ssl/cert.pem` and `config/ssl/cert.key`, keeping the same
names. Selkies reloads them.

## Storage

| Host path | Container path | Contents |
| --- | --- | --- |
| `./scores` | `/scores` | Your scores. MuseScore's default folder, and the upload/download folder of the sidebar file panel |
| `./config` | `/config` | Home directory: MuseScore settings (`.config/MuseScore/`), plugins, palettes, certificate, session settings |

Back up both directories while the container is stopped, or at least after saving your work:

```bash
docker compose stop
tar -C /srv/musescore -czf "musescore-backup-$(date +%F).tar.gz" config scores
docker compose start
```

To restore, stop the container, replace `config/` and `scores/` with the backup copies, keep the
ownership `PUID:PGID`, and start it again.

## Several devices

Every page opened with the login controls the same MuseScore side by side: a laptop and a tablet, or two
tabs, can both edit, and none takes the session over. The display keeps the size of the page that opened
it first while that page is in use. The Selkies sidebar has no sharing links: only the login opens the
session.

## Several people

One instance is one person's MuseScore: everyone with its login sees and changes the same scores. Give
each person their own instance, each in its own directory with its own `.env`, port and password:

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

Start each one from its own directory with `docker compose up -d`. Compose names each instance after its
directory, so the directory names must differ. Each instance gets its own container, network and data.
The update check below runs per directory.

To give each person their own address, point one subdomain per person (`alice.music.example.com`) at
their port through your reverse proxy. Put single sign-on (for example oauth2-proxy or Authelia) in
front if you want one login system rather than one password per instance. The Selkies login stays on as
a second layer. Each instance uses about as much memory and CPU as a single deployment, so size the host
for the number of people working at the same time (see [Host sizing](#host-sizing)).
