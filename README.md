# webex-status

A wall-display web app that mirrors one person's Webex presence onto a kiosk
tablet: a full-screen red **busy** overlay while they are on a call, in a
meeting, or presenting, and a crossfading photo slideshow the rest of the time.

## How it works

```
Webex API  <--(<=1 call / poll_ttl per process)--  Flask + TTL cache
                                                         |
                                  /api/status (JSON), /api/images (JSON)
                                                         |
                                   one long-lived browser page (no reloads)
                                   - polls status every ~4s
                                   - runs the slideshow client-side
```

Polling is **decoupled** from serving: the browser never reloads and Webex is
called at most once per `POLL_TTL_SECONDS` per worker, regardless of how many
tablets are open. Transient Webex failures ride out on the last known-good
status for `STALE_GRACE_SECONDS`; only after that does the display show a small
amber dot in the corner (the photos keep running so the wall still looks fine).

## Configuration

Copy `.env.example` and fill it in. A Webex **bot** token is required (bot
tokens do not expire); the bot must share a space with `PERSON` for presence to
be visible. Knobs: `POLL_TTL_SECONDS`, `HTTP_TIMEOUT_SECONDS`,
`STALE_GRACE_SECONDS`, `WEBEX_BASE_URL`.

## Local development

```
uv sync
cp .env.example .env   # then edit
uv run python app.py   # http://localhost:8080  (Flask dev server)
```

## Production: Podman + Quadlet on Fedora Server

Rootless, starts at boot, auto-restarts, health-checked.

```bash
# 1. Build the image (on the server, in a checkout of this repo)
podman build -t webex-status:latest -f Containerfile .

# 2. Photos (bind-mounted; add/remove later with no rebuild)
mkdir -p ~/webex-status/images
cp /path/to/your/photos/*.jpg ~/webex-status/images/

# 3. Store the bot token as a rootless Podman secret (not on disk in cleartext).
#    Type the token via stdin so it never lands in your shell history:
printf %s 'PASTE-BOT-TOKEN-HERE' | podman secret create webex_token -
podman secret ls          # confirm: NAME = webex_token

# 4. Set PERSON in the unit, then install it
$EDITOR deploy/webex-status.container        # edit:  Environment=PERSON=you@example.com
mkdir -p ~/.config/containers/systemd
cp deploy/webex-status.container ~/.config/containers/systemd/
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user start webex-status

# 5. Point the tablet's browser at  http://<server-ip>:8080
```

The `Secret=webex_token,type=env,target=WEBEX_TOKEN` line in the unit injects
the secret into the container as the `$WEBEX_TOKEN` env var only for the running
process — it is never written to the image, the unit file, or a bind mount.

**Rotating the token:** secrets are immutable, so replace and restart:

```bash
podman secret rm webex_token
printf %s 'NEW-BOT-TOKEN' | podman secret create webex_token -
systemctl --user restart webex-status
```

Update after a code change: `podman build -t webex-status:latest -f Containerfile .`
then `systemctl --user restart webex-status`. **Adding/removing photos needs no
rebuild or restart** — they are bind-mounted from `~/webex-status/images` and a
new shuffle is picked up within an hour (or on any browser refresh).

Logs: `journalctl --user -u webex-status -f`.
Health: `curl http://localhost:8080/healthz`.

## Managing the photos

Photos live in `~/webex-status/images` on the server, bind-mounted into the
container. Add or remove files there directly — **no rebuild or restart
needed**; a new shuffle is picked up within the hour (or on any browser
refresh). From another machine:

```bash
rsync -av --delete ~/Pictures/wall/ server:~/webex-status/images/
```

Supported extensions: `.jpg .jpeg .png .gif .webp`.

> Note: a cookie-free Amazon Photos shared-album sync was investigated and
> rejected — Amazon's current "group share" links require an authenticated,
> signed-in viewer, so there is no stable credential-free way to enumerate a
> shared album. A local directory (synced however you like) is the robust
> source.

## Security notes

- The bot token is a rootless Podman secret, decrypted only into the running
  container's environment — never in the image, unit file, or a bind mount.
  Rotate it (see above) if it has ever been exposed.
- The container runs as a non-root user with `NoNewPrivileges` and all
  capabilities dropped; the photo volume is mounted read-only.
- There is no auth on the HTTP endpoint — keep it on the trusted LAN only.
