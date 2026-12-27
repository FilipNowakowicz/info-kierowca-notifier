# Container, release build, systemd, state files and known gotchas

Notes for people and agents changing this code. `CLAUDE.md` has the rules that always apply; these are the details and the reasons.

## Files

- `Dockerfile`, `compose.yaml`, `docker/` — the container for always-on servers (`docs/DOCKER.md`):
  the same app plus Xvfb, x11vnc and noVNC for the mObywatel login. `paths.SERVICE_MODE`
  (`INFO_KIEROWCA_SERVICE=1`, set by the image) turns off what can't work there: Profil Zaufany,
  Quit, `systemd-run`. Automatic booking does run there (maintainer sign-off 2026-12-15, #130):
  its Chromium is headed on the Xvfb screen the noVNC viewer shows, and it follows the same
  `auto_open_browser`/`auto_select_slot`/`auto_confirm_reschedule` toggles; only the manual
  Open browser button ignores `auto_open_browser` in the container. Profil Zaufany comes back
  only when `auth.container_pz.enabled()`: the username and `INFO_KIEROWCA_SMS_WEBHOOK_TOKEN` in
  the environment and the password in a Docker secret (`compose.pz.yaml`). The SMS code then
  arrives at `POST /pz-sms/<token>` from a phone automation (`auth/sms_webhook.py`) instead of
  Google Messages Web, which needs Android; that path skips the Origin/Content-Type POST checks
  (a phone is not a browser) but still needs an allowed Host and the token.
  `docker/entrypoint.sh` deletes leftover PID lock files
  (Xvfb, relogin, Chromium) on start: a hard kill skips its cleanup, PIDs repeat in the next
  container, and Xvfb then refused to start on every restart. The `docker` CI job covers that.
- `pyinstaller.spec` — builds `src/info_kierowca_notifier/app.py` into the single-file, no-console release binary; used by
  `.github/workflows/release.yml` (matrix over Windows/macOS/Linux, triggered on `v*` tags) and
  identical for manual local builds (`pyinstaller pyinstaller.spec`). PyInstaller is a build-time
  only dependency — doesn't change the "zero *runtime* dependencies" claim in the README.
- `systemd/*.service`, `systemd/*.timer` — source of truth for the systemd user units. These get
  copied to `~/.config/systemd/user/` — **edit the repo copy and re-`cp` + `daemon-reload`**, the
  deployed copy is not symlinked back to the repo.

## Runtime state (not in the repo)

- `~/.config/info-kierowca-notifier/config.json`, `session.json` — real config + live session
  cookies (chmod 600). Example templates are `config.example.json` / `session.example.json` in
  the repo.
- `~/.local/state/info-kierowca-notifier/notifier.log` — rotating log (2MB x3 backups).
- `~/.local/state/info-kierowca-notifier/status.json` — current status + history, what the
  dashboard reads and serves at `GET /status.json`.
- `~/.local/state/info-kierowca-notifier/reschedule.log` — plain append-only log of
  `booking/reschedule.py`'s own `print()`s when auto-triggered, including every fail-closed
  abstention reason from the slot/summary matching; chmod 0600 like every other state file (it
  inherited the umask until 2026-08-11). Written as UTF-8: `booking.launch` passes `--utf8-output` and
  `reservation.main()` calls `console.configure_output()` (shared with `auth/session.py`), since a
  redirected stream otherwise takes the locale code page and a CP1251 Windows machine crashed the
  helper on the first Polish WORD name or label (#111). `notifier.log` is UTF-8 for the same reason. `reschedule-diagnostics/` (0700) holds the per-transaction
  sanitised traces, and `reschedule-confirm-cooldown` is the 15-minute repeat-confirm gate.
- `~/.local/state/info-kierowca-notifier/auto-refresh.log` — plain append-only log of
  `src/info_kierowca_notifier/auth/session.py`'s own `print()`s when auto-triggered (see `login.md`); check this first when a relogin gets stuck partway through the login click-through.

## systemd units (Linux)

- `info-kierowca-notifier.timer` / `.service` — fires the poller every ~7 min (one oneshot search per tick, under the ~10/hour limit; it ignores `poll_interval_seconds`).
- `info-kierowca-dashboard.service` — long-running dashboard server on port 8787.

Useful commands:
```
systemctl --user status info-kierowca-notifier.timer
systemctl --user list-timers info-kierowca-notifier.timer   # check NEXT/Trigger is a real time, not n/a
journalctl --user -u info-kierowca-notifier.service -n 20 --no-pager
journalctl --user -u info-kierowca-dashboard.service -n 20 --no-pager
curl -s http://127.0.0.1:8787/status.json
```

### Known gotcha: timer looks "active" but never fires

`info-kierowca-notifier.timer` combines `OnActiveSec=10s` + `OnBootSec=1min` +
`OnUnitActiveSec=7min`. `OnActiveSec=10s` was added to fix a real incident: starting the timer well
after boot left `OnBootSec` already-elapsed (skipped) and `OnUnitActiveSec` without a reference
point (service had never run), so `systemctl --user start` reported `active` while `Trigger` stayed
`n/a` forever — it silently never fired. Don't remove `OnActiveSec`. After any `start`/`restart`,
verify with `systemctl --user list-timers info-kierowca-notifier.timer` that `NEXT` is a real
timestamp, not `-`/`n/a`.

### Known gotcha: auto-relogin (`auth.session`) needs a real GUI session

Triggered automatically by `src/info_kierowca_notifier/notifier.py` on `auth_expired` via `systemd-run --user`
(`trigger_auto_refresh()`), specifically so the launched Chrome + cookie-watcher survives after the
triggering oneshot `info-kierowca-notifier.service` run exits — a plain child process would
otherwise die with it under systemd's default `KillMode=control-group`. `systemd-run --user` still
needs `DISPLAY`/`WAYLAND_DISPLAY` imported into the systemd user manager (normal on a machine
you're desktop-logged-into; not there on a headless box or before first login) — if Chrome never
appears, check `journalctl --user -u info-kierowca-auto-refresh -n 20 --no-pager`. Set
`auto_refresh_chrome: false` in `config.json` to disable and fall back to manual relogin.

The gov.pl → "Aplikacja mObywatel" click-through is text-based (`AUTO_CLICK_TARGETS` in
`src/info_kierowca_notifier/auth/session.py`) — if info-kierowca.pl or gov.pl ever change that UI's copy or the login
click-path, the script will just sit on whatever screen it landed on without erring; it's still
safe to click through by hand while it waits (it never times out — see `DEFAULT_TIMEOUT`), but the
target list will need updating to restore full automation.

`wait_for_cookies()` bails out (and `main()`'s `finally` releases `AUTO_REFRESH_LOCK`) the moment
its own `chrome_proc.poll()` shows the launched Chrome has exited — confirmed live 2026-07-18: a
Chrome that had crashed hours earlier (visible only as a `<defunct>` zombie in `ps`, no window on
screen) left its wrapper spinning forever against a dead debug port, since a permanently-closed
connection was caught by the same `except Exception: pass` meant to tolerate Chrome being
mid-navigation — so the lock silently blocked every later `trigger_auto_refresh()` call with
nothing for the user to notice or close. This only covers a **crashed** Chrome. A genuinely
still-open QR window remains protected: both automatic and manual retries return "already_running"
instead of closing a login someone may be completing.

That forgotten-window case is a real reported bug, not a hypothetical: `AUTO_REFRESH_LOCK` has no
timeout (the script waits indefinitely for a QR scan) and the process is detached, so it outlives
an `src/info_kierowca_notifier/app.py` restart — one observed live held the lock for ~10 hours, silently no-opping every later
`trigger_auto_refresh()` call including the next launch, with nothing to indicate why. That is why
both automatic and deliberate retries preserve a live QR-login process. A manual `force=True`
only bypasses persisted automatic-failure backoff; it does not SIGTERM the lock holder. Dead or
malformed lock files are removed before launching a new process, avoiding a replacement Chrome
fighting over the same `--user-data-dir` as an active process.

### Known gotcha: a sandboxed app instance silently hands your curls to the real instance

`HOME=/tmp/fake-home python -m info_kierowca_notifier` looks isolated but isn't, for a second reason beyond the
`systemd-run` one below: `already_running()` probes `127.0.0.1:8787` *before* binding, and if
anything answers there — your own normal `src/info_kierowca_notifier/app.py`, left running from earlier — the sandboxed
process just opens a browser tab and exits. Its `HOME` override then applies to nothing, and every
subsequent `curl http://127.0.0.1:8787/...` in the test talks to the **real** instance against the
**real** config/session/status. Confirmed live 2026-07-18: a test run's `POST /pause` +
`POST /shutdown` paused and then killed the developer's actual running app, while the sandbox's own
state directory was never even created. Tell: the sandbox `HOME`'s
`.local/state/info-kierowca-notifier/` doesn't exist, the redirected app log is empty, and
`status.json` comes back with history predating the test. Check the port is free first
(`ss -ltn | grep 8787`), or run the sandboxed instance on another port.

### Known gotcha: dashboard port-in-use crash loop

`src/info_kierowca_notifier/web/server.py` binds `127.0.0.1:8787`. If a stale process (e.g. one started manually outside
systemd, or a previous crashed instance) is still holding the port,
`info-kierowca-dashboard.service` fails fast with `OSError: Address already in use`, retries a few
times, then systemd gives up (`start-limit-hit`). Find/kill whatever holds the port, then
`systemctl --user reset-failed info-kierowca-dashboard.service` before starting again — a plain
`start` after `start-limit-hit` is a no-op.

### Known gotcha: testing the app/auto-refresh in a sandbox on a machine with real units installed

`trigger_auto_refresh()` prefers `systemd-run --user` specifically so the Chrome+QR process
survives the triggering process exiting. That hand-off runs under the systemd user manager's own
environment, **not** the environment of the process that called `systemd-run` — so a sandboxed
`HOME` override (e.g. `HOME=/tmp/fake-home python -m info_kierowca_notifier`) does *not* propagate into the launched
`src/info_kierowca_notifier/auth/session.py`, which falls back to the real `~/.config`/`~/.local/state` paths
regardless. Confirmed live: a sandboxed `src/info_kierowca_notifier/app.py` test run's QR scan ended up refreshing the real
production `session.json`, not the sandboxed one — harmless (same account, just a fresh session),
but surprising if you're not expecting it. To test the auto-refresh trigger itself in real
isolation, set `auto_refresh_chrome: false` in the sandboxed `config.json` first.
