# Docker Compose

This runs the notifier on an always-on Linux machine, such as a small VPS, so it
keeps checking while your own computer is off. One container runs the existing
app (poll loop and dashboard) and a virtual screen for the login browser. You
reach both through a browser, including on a phone.

What it does not do:

- It cannot renew an mObywatel session by itself. When the session expires you
  get a push (if alerts are on) and log in again through the login screen viewer.
  Monitoring is paused until then.
- Automatic reservation works the same as outside the container and is
  controlled by the same Settings toggles. Its Chromium runs on the virtual
  screen, so you can watch it, and finish the payment, in the login screen
  viewer. **Open browser** opens a logged-in browser there regardless of the
  `auto_open_browser` toggle.
- Profil Zaufany automatic login needs a secure keyring and a paired Google
  Messages profile, which the image does not provide, so only mObywatel is
  offered. Never put
  passwords or one-time codes in environment variables or Compose files.

Requirements: Docker Engine 28 or newer with the Compose plugin (`docker compose`).
Older engines let other machines on the same local network reach ports published
on `127.0.0.1`, and the dashboard has no login of its own. The host needs a
security policy that lets Chromium create its sandbox namespaces (see
[Troubleshooting](#troubleshooting)). Run one container per Info-Kierowca account.

## Unattended login with Profil Zaufany and an iPhone (optional)

The site ends every session after about an hour. With mObywatel each renewal
needs your tap, so the container stops searching while you sleep. Profil
Zaufany can log in by itself: the container types the password and reads the
SMS code. The desktop app reads that code from Google Messages Web, which needs
an Android phone; here an iPhone **Shortcuts** automation forwards the SMS to
the dashboard instead.

1. Generate the webhook token and add it, with your Profil Zaufany login, to
   `.env`:

   ```sh
   echo "INFO_KIEROWCA_SMS_WEBHOOK_TOKEN=$(openssl rand -hex 24)" >> .env
   echo "INFO_KIEROWCA_PZ_USERNAME=your-login" >> .env
   chmod 600 .env
   ```

2. Store the password as a Docker secret the container user (uid 10001) can
   read, then type it in yourself:

   ```sh
   mkdir -p secrets && install -m 0400 -o 10001 -g 10001 /dev/null secrets/pz_password
   nano secrets/pz_password   # the password only, one line
   ```

3. Start with the overlay that mounts it:

   ```sh
   docker compose -f compose.yaml -f compose.pz.yaml up -d --build
   ```

   The container now logs in with Profil Zaufany: `login_method` and
   `pz_username` come from the environment, whatever Settings shows.

4. On the iPhone, in **Shortcuts → Automation → New → Message**: *Message
   Contains* `Kod:`, then **Run Immediately**. Add one action, **Get
   Contents of URL**: URL `https://<VPN_HOST>/pz-sms/<token>`, method
   `POST`, request body **File** = *Shortcut Input*. The SMS goes as plain
   text; a JSON body `{"text": ...}` or an `Authorization: Bearer <token>`
   header with plain `/pz-sms` work too. The phone must reach the dashboard
   over the VPN at night too (Tailscale: turn on VPN On Demand).

`POST /pz-sms/<token>` exists only while the token is set and accepts only the
PZePUAP format (`dd.mm.yyyy godz. hh:mm:ss ... Kod: 12345678`); the code and
its timestamp are kept in the state volume until the login uses them, and
neither is logged. Check it with a test message: lock the phone, send yourself
an SMS in that format, and `docker compose logs notifier | grep pz_sms`
should show `pz_sms_received` (a later login ignores it as stale).

## Telegram notifications (optional)

Some hosts cannot open HTTPS to ntfy.sh. Every push (slot alerts, the
mObywatel login reminder, the reservation result) can also go to Telegram:

1. Create a bot with @BotFather and copy its token.
2. Send your bot `/start`, then get your numeric user id (for example from
   @userinfobot).
3. Put both in `.env` next to `compose.yaml`, then `docker compose up -d`:

   ```sh
   INFO_KIEROWCA_TELEGRAM_BOT_TOKEN=123456:ABC...
   INFO_KIEROWCA_TELEGRAM_CHAT_ID=123456789
   ```

The mObywatel login reminder has an **Open mObywatel** button to the
dashboard's `/mobywatel` page (see below). ntfy keeps working
alongside when its topic is set. The token stays out of `config.json` and the
Settings page; keep `.env` private (`chmod 600 .env`).

## Wake-up alarm (optional)

An ntfy push cannot ring a phone that is on silent or in Sleep focus, and a
reservation made at night has to be paid within minutes. When automatic
booking creates a reservation, the "pay by HH:MM" push can also go to
[Pushover](https://pushover.net) as an **emergency** alarm, which sounds
through silent mode and repeats every 30 seconds until you acknowledge it
(for at most an hour). A found slot or a failed attempt does not ring.

1. Install Pushover on the phone, sign up, and allow **Critical Alerts** in
   its settings (this is what sounds through silent mode and Focus).
2. On pushover.net, copy your user key and create an application for its
   API token.
3. Add both to `.env` and restart:

   ```sh
   INFO_KIEROWCA_PUSHOVER_TOKEN=...
   INFO_KIEROWCA_PUSHOVER_USER=...
   ```

4. Settings → Alerts → **Send test alarm** checks it: the test alarm stops
   on Acknowledge, or by itself after 5 minutes.

The keys stay out of `config.json` and the Settings page and are sent only to
api.pushover.net.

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

If your phone reaches the dashboard over a VPN (a name in
`INFO_KIEROWCA_ALLOWED_HOSTS`, served over https; set `INFO_KIEROWCA_DASHBOARD_URL`
if the address differs), the app sends a login reminder with **Settings → relogin
phone alerts** on. Tap it: the dashboard's `/mobywatel` page opens the mObywatel
app on the waiting login, and you confirm it there. No viewer and no scanning
needed. The phone must be on the VPN when you tap.

The push only links to your own dashboard; the login code itself never travels
through ntfy or Telegram. A notification that opens mObywatel directly did not
come from this app, so don't confirm it. A code is valid for five minutes; the
app fetches a fresh one when it expires and reminds you quietly, up to six codes
(half an hour) per login. After that, use **Settings → Get new session now**.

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

With **Select the slot automatically** on, the container keeps a booking
browser waiting on the reservation form, with the centre and the PKK profile
already filled in. A found slot is booked from there instead of from a fresh
browser, which saves most of the time spent before the site is asked for the
slot. It takes the new session after every check without reloading, and fills
the form again every 10 minutes. It asks the site for exam dates only when a
slot is found, so it does not use up searches. After a booking attempt it
leaves the page as it is for 5 minutes, then waits on the form again (a
reservation stays payable from `/cases` on the phone). Don't open
info-kierowca.pl in a second tab of that browser: the site then logs every
tab out. To turn it off, set
`"booking_standby": false` in `config.json`. On the desktop it is off unless
you set that key to `true`, because it would keep a Chrome window open.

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
