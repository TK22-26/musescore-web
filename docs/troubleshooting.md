# Troubleshooting

Start with the container log. Every startup step is logged, and a failed step names the problem:

```bash
docker compose logs --tail 200 musescore
```

## The container stops right after starting

- **`/scores is mounted but not writable by uid …`**: the host directory is owned by someone other than
  `PUID:PGID`. Fix it with `sudo chown -R "$(id -u):$(id -g)" scores`, or set `PUID`/`PGID` in `.env` to
  the directory's owner.
- **`Set MUSESCORE_PASSWORD in .env`** from `docker compose`: `.env` is missing or the password is empty.

## The browser cannot connect

- Is the container running and initialised? `docker compose ps`, then look for `[ls.io-init] done.` in the
  log.
- The port is bound to the server's loopback address only. Connect through the SSH tunnel
  (`ssh -N -L 3001:127.0.0.1:3001 user@server`) and open `https://localhost:3001`. Plain `http://` to port
  3001 does not work.
- A certificate warning is expected with the self-signed certificate. Verify the fingerprint as described in
  [deployment.md](deployment.md#certificate).
- A repeated login prompt means the username or password is wrong. Both come from `.env`. Recreate the
  container after changing them: `docker compose up -d --force-recreate`.

## The page loads but stays black or MuseScore does not appear

- Wait for the first start: MuseScore initialises its settings and fonts, which can take up to a minute.
- If MuseScore was closed, right-click the empty desktop and choose **MuseScore Studio** (or **Relaunch**).
- Check that the shared-memory size from `compose.yaml` (`shm_size: 1gb`) was not removed.
- Look for MuseScore errors: `docker compose logs musescore | grep -i -E 'mscore|qt|error'`.

## No sound

- Turn on audio in the Selkies sidebar. Browsers start audio only after a click on the page.
- Check that MuseScore holds a playback stream on the session's sound server. MuseScore plays through
  ALSA, and the image routes ALSA to the PulseAudio server that Selkies streams:

  ```bash
  docker compose exec -u abc -e HOME=/config -e XDG_RUNTIME_DIR=/config/.XDG musescore \
    pactl list sink-inputs | grep -E 'application.name|Corked|Mute'
  ```

  Expect `application.name = "ALSA plug-in [mscore4portable]"` with `Mute: no`. If there is no such
  stream, check that **Preferences → I/O** in MuseScore still uses ALSA.
- Check that the browser tab is not muted, and that the right output device is selected in the sidebar.

## Files

- MuseScore's Open and Save dialogs start in `/scores`, which is `./scores` on the host.
- Uploads from the sidebar Files panel land in `/scores`. Click a file in the panel to download it.
- Files written on the host appear in MuseScore after you reopen the folder in the file dialog.

## Settings got into a bad state

Settings live in `config/.config/MuseScore/`. Stop the container, move that directory aside, and start
again. The image writes fresh defaults, including the `/scores` default folder. To get a clean session
without touching scores, move the whole `config/` directory aside instead; a new certificate is created.

## Reporting a problem

Open an issue in this repository. Include the image tag or digest (`docker compose images`), the relevant
part of the log, and your browser. Remove passwords and personal file names first.
