# Updating and rollback

New images are published automatically, but your server only changes when you pull. A running session
is never replaced behind your back.

## Update

1. Save your work in every tab. Stopping the container closes each MuseScore and copies new scores that
   were never saved to `scores/Recovered/`, but a score you edited is only as current as its last
   autosave.
2. Back up `config/` and `scores/` (see [deployment.md](deployment.md#storage)). Do this especially
   before a new major or minor MuseScore version: older versions may not open files saved by newer ones.
3. Pull and recreate:

   ```bash
   cd /srv/musescore
   docker compose pull
   docker compose up -d
   docker image prune     # optional: remove superseded images
   ```

Do not use `docker compose down -v` or delete `config/` during routine updates.

If you keep a `compose.yaml` from before per-tab MuseScore instances, download the current one, or add
`stop_grace_period: 45s` to the `musescore` service. Docker otherwise stops the container after 10
seconds, before every MuseScore has closed; their new scores are still rescued at the next start.

## Get notified about updates (optional)

[`deploy/`](../deploy) contains a script and a systemd timer that check once a day whether the image
configured in `compose.yaml` has a newer digest in the registry. When it does, they log a message to the
journal. They never pull or restart anything. The timer is a template: enable one per deployment
directory, named after the directory's path.

```bash
sudo install -m 0755 deploy/musescore-web-check-update /usr/local/bin/
sudo install -m 0644 'deploy/musescore-web-check-update@.service' 'deploy/musescore-web-check-update@.timer' \
  /etc/systemd/system/
unit="musescore-web-check-update@$(systemd-escape --path /srv/musescore)"   # your deployment directory
sudo systemctl enable --now "${unit}.timer"
journalctl -u "${unit}.service"
```

## Pin an exact build

Every published build has an immutable tag `X.Y.Z-build.<run>.<attempt>` and a digest. To stay on one
build, set it in `.env`:

```dotenv
MUSESCORE_IMAGE=ghcr.io/tk22-26/musescore-web@sha256:<digest>
```

To find digests:

- `release-state.json` in this repository shows the digest currently tagged `latest`, and its git history
  lists every earlier one.
- Each successful run of the **release** workflow lists its digest in the run summary.
- `docker buildx imagetools inspect ghcr.io/tk22-26/musescore-web:4.7.8` shows a tag's current digest.

## Roll back

1. Save your work and stop: `docker compose stop`.
2. If the newer version already saved scores or settings, restore the backup you made before updating.
   An older MuseScore may not open files saved by a newer one.
3. Set `MUSESCORE_IMAGE` in `.env` to the previous digest or build tag, then:

   ```bash
   docker compose up -d --force-recreate
   ```

4. Remove the pin again when you are ready to follow `latest`.

## What happens upstream

- **New stable MuseScore release:** detected within about six hours, built, tested, published as `X.Y.Z`
  and then as `latest`.
- **Base image update** (Debian or Selkies security fixes): rebuilt and published under the same `X.Y.Z`,
  with a new build tag and digest.
- **Pre-releases** (alpha, beta, RC) are never published.
- **A build that fails any test** is not pushed. `latest` keeps pointing at the last good build, and the
  maintainer gets an issue.
