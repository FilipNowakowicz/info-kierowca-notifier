# Docker Compose

This runs the notifier on an always-on Linux machine, such as a small VPS, so it
keeps checking while your own computer is off. One container runs the existing
app (poll loop and dashboard) and a virtual screen for the login browser. You
reach both through a browser, including on a phone.

What it does not do:

- It cannot renew an mObywatel session by itself. When the session expires you
  get a push (if alerts are on) and log in again through the login screen viewer.
  Monitoring is paused until then.
- Automatic reservation is off in the container. The Settings toggles for it are
  hidden, and existing `auto_open_browser`, `auto_select_slot` and
  `auto_confirm_reschedule` values are ignored. **Open browser** still opens a logged-in browser on the login screen.
- Profil Zaufany automatic login needs a secure keyring and a paired Google
  Messages profile, which the image does not provide, so only mObywatel is
  offered. Never put
  passwords or one-time codes in environment variables or Compose files.

Requirements: Docker Engine 28 or newer with the Compose plugin (`docker compose`).
Older engines let other machines on the same local network reach ports published
on `127.0.0.1`, and the dashboard has no login of its own. The host needs a
security policy that lets Chromium create its sandbox namespaces (see
[Troubleshooting](#troubleshooting)). Run one container per Info-Kierowca account.

## Start

```sh
git clone https://github.com/FilipNowakowicz/info-kierowca-notifier.git
cd info-kierowca-notifier
docker compose up -d --build --wait
docker compose ps
```

Both ports are published on the host's loopback interface only:

| URL on the host | What |
| --- | --- |
| `http://127.0.0.1:8787/` | Dashboard, setup and Settings |
| `http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale` | Login screen viewer |

The viewer asks for a password, generated on first start and kept in the
configuration volume:

```sh
docker compose exec notifier cat /home/notifier/.config/info-kierowca-notifier/vnc-password
```

## First login and renewal

1. Open the dashboard and choose **Log in with mObywatel**.
2. Open the viewer. The app has opened the official login page there.
3. Complete the login with the mObywatel app. The app saves the session as soon
   as the login finishes, and the dashboard moves on to setup.
4. Finish setup, turn on alerts and send a test push.

When a session expires later, open the viewer again; the app starts a new login
there by itself. **Settings → Get new session now** starts one by hand.

With an ntfy topic set and **Settings → relogin phone alerts** on, the app also
sends each mObywatel login code to your phone. Tap the notification to open the
mObywatel app on that login and confirm it; no viewer and no scanning needed.
The QR image is attached for scanning from another screen. A code is valid for
five minutes; the app fetches and sends a fresh one when it expires, up to six
codes (half an hour) per login. After that, use **Settings → Get new session
now**.

Without the push, you need to be able to scan the QR code shown in the viewer. With one phone that
usually means showing the viewer on a second screen. If the login page offers a
numeric code instead of, or next to, the QR code, the mObywatel app can take that
code, so a single phone may be enough. This depends on the government login page.

## Private access

The dashboard and viewer must never be reachable from the internet. Both expose
a logged-in government session. Use one of these:

**SSH tunnel.** From a computer:

```sh
ssh -N -L 127.0.0.1:8787:127.0.0.1:8787 -L 127.0.0.1:6080:127.0.0.1:6080 user@server
```

Then use the URLs above. On a phone, an SSH app with port forwarding works the
same way while it stays open.

**VPN or private reverse proxy.** First limit who can reach the server: the
dashboard has no login, and by default every member of a tailnet can open what
you serve on it. With Tailscale, set an access policy that allows only you, and
use Serve, never Funnel. Then, on the host:

```sh
sudo tailscale serve --bg http://127.0.0.1:8787
sudo tailscale serve --bg --https=6443 http://127.0.0.1:6080
```

The dashboard only accepts requests addressed to `127.0.0.1` or `localhost`.
To use another name, list it in `INFO_KIEROWCA_ALLOWED_HOSTS`, for example in a
`.env` file next to `compose.yaml`:

```sh
INFO_KIEROWCA_ALLOWED_HOSTS=server.example-tailnet.ts.net
```

Then run `docker compose up -d --wait`. Entries are comma-separated and written exactly as the browser sends
them: `name` or `name:port`, with no scheme and no wildcards. The setting is empty
by default. It does not change where anything listens. The proxy must forward WebSockets for the viewer.

## Operation

```sh
docker compose logs --tail=80 notifier                 # container output
docker compose exec notifier tail -n 60 /home/notifier/.local/state/info-kierowca-notifier/notifier.log
docker compose exec notifier tail -n 60 /home/notifier/.local/state/info-kierowca-notifier/auto-refresh.log
docker compose restart                                 # restart
docker compose down                                    # stop and remove the container, keep data
```

To update the app, Chromium and the system packages:

```sh
git pull
docker compose build --pull --no-cache
docker compose up -d --wait
```

Do this regularly, even when the app has no new release. A plain
`up --build` reuses the cached package layer, so the browser you log in with
would stay at the version from the first build.

The container restarts after a crash and after the Docker service restarts,
unless you stopped it yourself. The health check reads the local status only. It
never contacts info-kierowca.pl, and it stays green while the session is expired.
Polling and rate limits are the same as in the desktop app.

Data lives in two named volumes. `config` holds `config.json`, `session.json`
and the viewer password. `state` holds status, logs, the pause flag and the
browser profile. Both survive `docker compose down`. `docker compose down
--volumes` deletes them. Treat backups as credentials.

## Troubleshooting

- **Chromium does not start, or the log mentions the sandbox.** The browser
  sandbox needs user namespaces, which Docker's default seccomp profile only
  allows with `CAP_SYS_ADMIN`. `docker/seccomp.json` is that default profile,
  [moby/profiles `seccomp/v0.3.0`](https://github.com/moby/profiles/blob/seccomp/v0.3.0/seccomp/default.json)
  (Apache-2.0, `docker/seccomp.LICENSE`), with seven rules added at the top of
  `syscalls` (each with a `"comment"` naming Chromium): `clone` with only
  user/PID/network namespace flags, `unshare(CLONE_NEWUSER)` and `chroot`. To
  update it, take a newer default profile and re-add those seven rules. Do not
  use `--no-sandbox`, `seccomp=unconfined` or `privileged`. Fix the host policy
  instead, and check it with:

  ```sh
  docker compose exec notifier sh -c 'timeout 30 chromium --headless=new --user-data-dir=/tmp/sandbox-check --dump-dom about:blank >/dev/null && echo SANDBOX_OK; rm -rf /tmp/sandbox-check'
  ```
- **403 "This app only accepts requests addressed to..."** The browser used a
  name that is not in `INFO_KIEROWCA_ALLOWED_HOSTS`.
- **"Another notifier already uses this configuration or state volume."** A second
  container was started on the same volume. Stop it.
- **Port already in use.** Something on the host already listens on 8787 or
  6080, for example the desktop app. Stop it first.
