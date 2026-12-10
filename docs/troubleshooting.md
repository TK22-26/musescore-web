# Troubleshooting

Start with the container log. Every startup step is logged, and a failed step names the problem:

```bash
docker compose logs --tail 200 musescore
```

## The container stops right after starting

- **`/scores is not mounted`**: the container was started without a scores directory, so saved scores
  would be lost when it is recreated. Start it with the published `compose.yaml`, which mounts `./scores`,
  or add `-v /path/to/scores:/scores` to `docker run`.
- **`/scores is mounted but not writable by uid …`**: the host directory is owned by someone other than
  `PUID:PGID`. Fix it with `sudo chown -R "$(id -u):$(id -g)" scores`, or set `PUID`/`PGID` in `.env` to
  the directory's owner.
- **`Set MUSESCORE_PASSWORD in .env`** from `docker compose`: `.env` is missing or the password is empty.
- **`config/ssl holds only one of cert.pem and cert.key`**: a certificate was half replaced. Put both
  files of your certificate there, or remove both to get a new self-signed one.
- **`… is not supported`** naming `EXIT_ON_APP_CLOSE`, `SELKIES_ENABLE_SHARING`, `CUSTOM_PORT`,
  `CUSTOM_HTTPS_PORT`, `SUBFOLDER` or `SELKIES_SUBFOLDER`: a base-image setting that per-tab MuseScore
  instances cannot honour. Remove it from the environment, as the message says.

## The browser cannot connect

- Is the container running and initialised? `docker compose ps`, then look for `[ls.io-init] done.` in the
  log.
- By default the port is bound to the server's loopback address only. Connect through the SSH tunnel
  (`ssh -N -L 3001:127.0.0.1:3001 user@server`) and open `https://localhost:3001`, or publish it on your
  local network ([deployment.md](deployment.md#on-your-local-network)). Plain `http://` to port 3001 does
  not work.
- **From another device on your network**: the address you open must be the one `MUSESCORE_BIND` names,
  with `https://` and the port. `docker compose port musescore 3001` shows where the deployment is
  published.
- **The container does not start, and Docker reports `cannot assign requested address`**: the server no
  longer has the address `MUSESCORE_BIND` names (a new DHCP lease, for example). Set its current address
  and run `docker compose up -d`, and give the server a fixed address.
- A certificate warning is expected with the self-signed certificate. Verify the fingerprint as described in
  [deployment.md](deployment.md#certificate).
- A repeated login prompt means the username or password is wrong. Both come from `.env`. Recreate the
  container after changing them: `docker compose up -d --force-recreate`.
- **The page loads, but the stream never starts, and the log shows `Rejected WebSocket upgrade from
  disallowed Origin`**: your reverse proxy sends its own `Host` header. Set `MUSESCORE_ORIGIN` in `.env` to
  the exact address you open (for example `https://music.example.com`) and recreate the container, or
  make the proxy forward the original `Host`.

## Tabs

- **A new tab shows a list of running MuseScore instances:** the deployment runs as many as
  `MUSESCORE_MAX_INSTANCES` allows. **Close** one you no longer need, **Reconnect** to one, or raise the
  limit in `.env` (see [Tabs and instances](deployment.md#tabs-and-instances) for the memory it needs).
- **"There is not enough memory for another MuseScore":** the container's memory limit leaves less
  than `MUSESCORE_INSTANCE_MEMORY_MB` free. Close an instance, or give the container more memory.
- **"This MuseScore was opened in another tab or device":** the same MuseScore was reconnected
  elsewhere. Choose **Reconnect here** to take it back, or **Open a new MuseScore**.
- **"This MuseScore has ended":** its tab was closed for longer than `MUSESCORE_DETACHED_GRACE`, it was
  closed from the instance list, or the container restarted. The page says which. Saved scores are in
  `/scores` as always; a new score that was never saved is in `scores/Recovered/`, and the page names
  the file.
- **"This score is also open in another tab":** two MuseScore instances have the same file open.
  MuseScore does not lock files, so the last save wins: close it in one tab.
- Every MuseScore's messages are in the container log, each line marked `[msw` and the first eight
  characters of its instance (the part after `/s/` in the tab's address).

## The page loads but stays black or MuseScore does not appear

- Wait for the first start: MuseScore initialises its settings and fonts, which can take up to a minute.
- If MuseScore was closed, right-click the empty desktop and choose **MuseScore Studio** (or **Relaunch**).
- Check that the shared-memory size from `compose.yaml` (`shm_size: 1gb`) was not removed.
- Look for MuseScore errors: `docker compose logs musescore | grep -i -E 'mscore|qt|error'`.

## No sound

- Turn on audio in the Selkies sidebar. Browsers start audio only after a click on the page.
- Check that MuseScore holds a playback stream on its session's sound server. MuseScore plays through
  ALSA, and the image routes ALSA to the PulseAudio server that Selkies streams. Each tab's MuseScore has
  its own: set `id` to the part after `/s/` in the tab's address.

  ```bash
  id=0123456789abcdef0123456789abcdef
  docker compose exec -u abc -e HOME=/config -e "XDG_RUNTIME_DIR=/run/musescore-web/instances/${id}/xdg" \
    musescore pactl list sink-inputs | grep -E 'application.name|Corked|Mute'
  ```

  Expect `application.name = "ALSA plug-in [mscore4portable]"` with `Mute: no`. If there is no such
  stream, check that **Preferences → I/O** in MuseScore still uses ALSA.
- Check that the browser tab is not muted, and that the right output device is selected in the sidebar.

## MIDI keyboard

The control at the bottom of the page shows the MIDI state; point at it for details.

- **No control at all.** The browser has no Web MIDI (Safari, and every browser on iOS). Use Chrome, Edge
  or Firefox.
- **MIDI blocked.** You, or the browser, refused MIDI access for this site. Allow MIDI in the browser's
  site settings for the address (the padlock or site information icon next to it), then press the control.
- **MIDI: no keyboard found.** Plug the keyboard in and press the control: Firefox only notices a
  keyboard plugged in after the page loaded when you do.
- **MIDI: not connected.** This tab is in the background or another device took its MuseScore over; it
  sends MIDI again when it is in front and owns its MuseScore. Every tab of a browser receives the
  keyboard, so only the one in front plays into its MuseScore.
- **Connected, but no notes appear.** Notes are entered only in note input mode (**N**). In MuseScore,
  **Preferences → Audio & MIDI** should name **Browser MIDI** as the MIDI input device, and MuseScore's
  **Toggle MIDI input** command must not have turned MIDI input off.

The container log has the instance's sequencer lines, marked `[seqd]`: when MuseScore connected to
Browser MIDI, each page that connected, and how many messages it sent. A line saying seqd refused a
message, or that an ioctl "is not implemented by seqd", is a bug: please report it with that line.

## Links and sign-in

- MuseScore cannot open web pages itself: there is no browser in the container. When it opens a link,
  a window titled **Open in your browser** shows it. Choose **Copy link** (or press Alt+C) and paste it
  into your own browser. The clipboard is shared with your browser through the Selkies sidebar.
- **Signing in to MuseScore.com:** start the sign-in in MuseScore, copy the link into your browser and
  sign in there. Your browser then fails to load a page on `127.0.0.1`; that is expected, because the
  address points into the container. Copy that page's full address from the address bar, paste it into
  the MuseScore window, and choose **Finish sign-in**.
- **"This address belongs to another sign-in attempt"**: you pasted the result of an earlier attempt.
  Start the sign-in again in MuseScore and use the new link.
- **"MuseScore is no longer waiting for this sign-in"**: MuseScore stopped listening, for example because
  it was restarted or the attempt timed out. Start the sign-in again.

## Files

- MuseScore's Open and Save dialogs start in `/scores`, which is `./scores` on the host.
- Uploads from the sidebar Files panel land in `/scores`. Click a file in the panel to download it.
- Files written on the host appear in MuseScore after you reopen the folder in the file dialog.

## Settings got into a bad state

Settings live in `config/.config/MuseScore/`. Stop the container, move that directory aside, and start
again. The image writes fresh defaults: the `/scores` default folder, MuseScore's own update check
turned off (the container cannot install AppImage updates; see [updating.md](updating.md)), a
512-frame audio buffer for less playback delay, and an autosave every 2 minutes. To get a clean session
without touching scores, move the whole `config/` directory aside instead; a new certificate is created.

These defaults are written only when no settings exist yet, so an existing deployment keeps its own. To
apply them by hand, set **Preferences → Audio & MIDI → Buffer size** to 512, under **Preferences →
General → Automatic update check** clear **Check to see if a new version of MuseScore Studio is
available**, and under **Preferences → General → Auto-save** set every 2 minutes.

## Reporting a problem

Open an issue in this repository. Include the image tag or digest (`docker compose images`), the relevant
part of the log, and your browser. Remove passwords and personal file names first.
