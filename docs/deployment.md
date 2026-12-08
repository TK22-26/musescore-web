# Deployment

These steps deploy one MuseScore Web instance for one person on an Ubuntu server (22.04 or 24.04). Any
Linux host with Docker Engine and Compose v2 works the same way.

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
| `MUSESCORE_IMAGE` | Leave unset to follow `latest`, or pin a digest (see [updating.md](updating.md)) |

`config/` and `scores/` must be owned by `PUID:PGID`. If `/scores` is mounted but not writable by that
user, the container stops at startup with an explicit error rather than letting you edit scores you
cannot save.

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

## Shared sessions

All logins share one desktop. Opening the page in a second browser takes the session over, and the
first browser is disconnected. Run one instance (separate directory, port and password) per person if
several people need MuseScore at the same time.
