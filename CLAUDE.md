# info-kierowca-notifier

Slot checker for info-kierowca.pl (Polish driving exam booking). Polls the session-refresh endpoint
plus one search endpoint (multi- or single-center) on a timer; on a matching hit it can also open a
pre-authenticated browser on the site's `/reservation` wizard for the winning center. By default it
stops on the available-exams list; selecting the slot and creating the reservation are separate
opt-ins (see `src/info_kierowca_notifier/booking/reservation.py`). Runtime HTTPS
trust uses `truststore` (Python 3.10+) and `certifi`; source runs install these from
`pyproject.toml` with `uv sync`, while release binaries bundle both.

## Commands

```bash
uv run python -m info_kierowca_notifier                 # zero-setup entry point: loop thread + wizard/dashboard + auto-opens browser
uv run python -m info_kierowca_notifier.notifier --loop     # poller standalone, long-running (systemd oneshot omits --loop)
uv run python -m info_kierowca_notifier.notifier --interval 60   # fallback interval, only until config.json has poll_interval_seconds
uv run pyinstaller pyinstaller.spec  # build the single-file, no-console release binary
```

Run `uv run python -m unittest discover -s tests -v` and `uv run python -m pyflakes src tools tests` before
changes are published; the live-site and frozen-build checks (`docs/dev/web.md`) remain important for browser
automation. Regenerate the static snapshots with `tools/fetch_word_centers.py` / `tools/fetch_categories.py`.

## Repository layout

- `src/info_kierowca_notifier/` — installable application package. The package root owns the
  composed app, polling engine, paths, and the small TLS/ntfy helpers.
- `auth/`, `browser/`, `booking/`, and `web/` — domain modules. Keep dependencies pointed from
  app/orchestration toward these domains and from them toward shared browser/path infrastructure.
- `src/info_kierowca_notifier/data/` — JSON snapshots bundled as package resources and PyInstaller data.
- `tools/` — manually invoked maintenance and diagnostic utilities; these import the installed package.
- `tests/` — intentionally flat because the filenames already identify domains and flat discovery works
  consistently across supported Python versions.

## Where the notes are

Before changing a file in the left column, read the notes on the right. They hold the reasons, past
incidents and what was confirmed on the live site. A code comment that says "see CLAUDE.md" about one
of these files means its notes. Paths are under `src/info_kierowca_notifier/` unless they start elsewhere.

| Code | What it is | Notes |
| --- | --- | --- |
| `notifier.py`, `client.py`, `paths.py`, `telegram_transport.py` | Poll loop, search, rate limit, hit filters, urgency; HTTP; file locations; push copy | `docs/dev/poller.md` |
| `data/*.json`, `tools/fetch_*.py` | Exam centre and category snapshots, and how to refresh them | `docs/dev/poller.md` |
| `booking/reservation.py`, `booking/launch.py`, `booking/transaction.py` | **The live booking flow**: wizard, final click, gate file, standby browser | `docs/dev/booking.md` |
| `booking/reschedule.py` | Old `/cases` flow, no longer called, kept with its tests. Its matching and safety reasons still explain `reservation.py` | `docs/dev/booking-retired-reschedule.md` |
| `auth/`, `tools/pull_session_cookies.py` | Relogin through Chrome: mObywatel QR, Profil Zaufany, backoff, phone link | `docs/dev/login.md` |
| `auth/session.py` on Windows | Open bug: the login page opens and nothing is clicked. Hypotheses and which log lines to read | `docs/dev/login-windows-stall.md` |
| `browser/` | DevTools protocol, Chrome discovery and profiles, click matching | `docs/dev/browser.md` |
| `app.py` (setup, `/settings`, toolbar), `web/` | Entry point, wizard, dashboard, request guard, templates | `docs/dev/web.md` |
| `Dockerfile`, `compose*.yaml`, `docker/`, `systemd/`, `pyinstaller.spec` | Container (with its Profil Zaufany login and SMS webhook), systemd units, release build, state and log files, known gotchas | `docs/dev/operations.md` |

Every visible English string needs its Polish entry in `web/localization.py`; a missing one silently
falls back to English. Put new notes in the matching `docs/dev/` file, not here. Only a rule that every
session needs belongs in this file; keep it under 200 lines.

## Rules that protect a booking, a login or an account

Short forms; the linked file has the reason and the incident behind each one. Read it before
changing the code a rule is about.

Booking (`docs/dev/booking.md`):

- The final create click ("Zapisz i przejdź dalej" on step 4) goes only through
  `click_confirm_once()`, never a polling helper. A lost response means it may have fired: treat it
  as submitted, never click again. A failing probe never falls through to a click.
- Steps 2, 3 and 4 share that button label, so every "next" click before it uses `strict=True`: an
  exception means "outcome unknown" and the flow stops. A retried step-3 click could land on step 4.
- Before the create click, the summary must match date, time, exam type and centre, and
  `target_beats_current_slot()` must still hold. No match, an ambiguous match or a missing value
  means stop and leave it to the user. If a live run is refused, look at the page, don't loosen the rule.
- Only a strictly earlier **date** than `current_slot_date` is urgent (`is_urgent()`); another time
  on the same day is not. A stale `current_slot_date` can cause a second real booking.
- Only a 4xx other than 401 and 408 is a refusal, and not if the page reached step 5. Anything else
  without a 2xx or step 5 is unknown: the reservation may exist, so auto-confirm goes off until the
  user turns it back on in Settings.
- The gate file is what stops a repeat booking, not the config switch. Arm it before the browser
  helper starts; if it can't be written, don't confirm. Release it only on paths where nothing was
  submitted. Every path after the click must record a settled outcome. An unresolved or damaged gate
  blocks confirming whatever its age; an unknown outcome is cleared only by the user turning
  auto-confirm back on.
- Change the gate only through `_move_gate()`/`record_confirm_cooldown()`/`release_confirm_cooldown()`,
  and read-modify-write `config.json` only under `fileio.exclusive(CONFIG_FILE)`. A helper
  changes only its own key. Lock order: config, then gate.
- The 900 s confirm cooldown is a safety margin, not a setting.
- After the click, a failed log or diagnostic write must not skip the date update or the push.
- A created reservation can be cancelled by the portal seconds later: re-read its status before
  writing `current_slot_date`. A create does not cancel the old booking.
- Never a second portal tab: the portal logs every tab out. One booking Chrome on port 9555, and a
  standby that stops must close its Chrome, or every later hit gives up as `already_running`.
- The standby fills step 1 but submits it only on a hit: the submit counts as a search.
- `auto_select_slot` and `auto_confirm_reschedule` are off by default. Confirm without select does
  nothing (`build_config()` enforces it), and turning confirm on asks first. The manual Open browser
  button passes `auto_click=False` and must never start the booking flow.

Searching (`docs/dev/poller.md`):

- About 10 searches per hour; more has been reported to earn a ban of several hours. Keep the
  persisted search count, the `x-ratelimit-*`/429 handling and one poll loop: wake it with
  `wake_event`, don't start a second `run_check()`. The app binds its port before the poll thread
  starts, so a second copy never searches.

Login (`docs/dev/login.md`):

- Automatic Profil Zaufany logins stop after 3 failures in a row
  (`MAX_CONSECUTIVE_AUTOMATIC_FAILURES`), because the account is believed to lock at 5. Only a manual
  retry or a successful login resumes them. Keep the cap below that.
- Never start a second login while one holds the lock, and never kill the holder: someone may be
  scanning the QR code. `force=True` skips only the backoff. Only `restart_auto_refresh()`, on the
  user's request, replaces a login, by asking its owner to exit.
- Once the last login tile is reached, stop all auto-clicking, so the user can go back.
- Never put a mObywatel login code or a `mobywatel://` link in a push: anyone who knows the ntfy topic
  could forge one and log their own browser in as the user.

Private data and the local server (`docs/dev/web.md`, `docs/dev/browser.md`):

- Both HTTP servers keep the `web/guard.py` checks. 127.0.0.1 alone does not stop a web page the user
  has open. Every `fetch` POST sends `Content-Type: application/json`, also without a body. The only
  POST that skips the Origin and content-type checks is `/pz-sms/<token>`.
- Never log or push the create request's payload, cookies, tokens, PESEL or PKK numbers, or a path
  under `$HOME` in a push. Of the PKK profile, keep only the number and the category. The Telegram
  token is in its request URLs, so never log exception text from that module.
- Private files are created 0600 and directories with `fileio.make_private_dir()`. Every Chrome launch
  uses `ensure_private_profile_dir()` and `chrome_debugging_args()`.

Testing (`docs/dev/operations.md`):

- The maintainer has no access to the portal any more. Say what was not tested live, and never call a
  portal-facing change confirmed without a live run.
- The real config and session cookies are in `~/.config/info-kierowca-notifier/`, the state and logs in
  `~/.local/state/info-kierowca-notifier/`. Don't print, change or commit them.
- Setting `HOME` is not isolation. If something already answers on port 8787, your test instance exits
  and your `curl` pauses, resets or shuts down the **real** app. Check first with
  `ss -ltn | grep 8787`, and set `auto_refresh_chrome: false` in the sandbox `config.json`.
- Tests and `python -m` don't cover the frozen build's two hidden flags: try relogin and the
  slot-hit browser in a real build before a release.

## Constraints to respect when changing this code

- Polling/checking stays strictly read-only. The one deliberate exception is the booking assist,
  now `src/info_kierowca_notifier/booking/reservation.py` (see `docs/dev/booking.md`). Its ceiling, by
  explicit user sign-off on 2026-10-15: `auto_confirm_reschedule` may click the `/reservation`
  wizard's final "Zapisz i przejdź dalej" once, creating a new reservation; nothing past that
  click (confirmation, payment, cancelling the old booking) is automated. The paragraph below
  describes the same ceiling for the retired `reschedule.py` flow.
  Historically, `src/info_kierowca_notifier/booking/reschedule.py`'s reschedule assist. By explicit user request, the policy ceiling was
  raised to allow fuller automation in future. By default the build still stops
  at the date-range picker: it clicks only "Zmień termin" and "Zmień termin rezerwacji" and lands on
  the empty "Wybierz datę początkową dla nowego terminu" screen with nothing selected. Picking the
  new date is implemented too, but only as an experimental, default-off
  opt-in (`auto_select_slot`, toggleable in Settings → Automation — see below —
  or by hand in `config.json`; unverified against the live site — see
  `docs/dev/booking-retired-reschedule.md`); with it on, it also clicks "Przejdź do
  podsumowania" and lands on the "Potwierdź wybrany egzamin" summary modal.
  **`auto_confirm_reschedule`** — a second, separate flag, added by explicit user
  request after they screenshotted that exact modal (exam type/category/date-time/price, no
  separate payment step) — goes past it: it re-verifies the modal matches the intended slot, then
  clicks "Potwierdź i przejdź dalej", actually submitting the reservation change. That is the
  ceiling — no code here goes past that confirm click; whatever screen follows it
  has never been scouted and stays real clicks from the user. This matches what the README and
  `docs/ADVANCED.md` tell users. When you extend automation past that confirm click, move all three
  docs (here, README, ADVANCED) together, and get the same kind of explicit sign-off again first —
  past that point mistakes act on a real, already-paid exam booking, same as this step already does,
  so treat any further extension with at least this much caution.
- Don't lower `notifier.MIN_POLL_INTERVAL_SECONDS` (15s, itself already lowered once from 60s by
  explicit user request) further without being asked again; the interval is
  user-adjustable within `[MIN_POLL_INTERVAL_SECONDS, MAX_POLL_INTERVAL_SECONDS]`
  (`poll_interval_seconds`, see `src/info_kierowca_notifier/notifier.py`/`src/info_kierowca_notifier/app.py` in `docs/dev/poller.md` and `web.md`) but the floor itself is a hard-coded
  design choice to stay a good citizen of an undocumented API, not just a UI default.
- Session cookies / PKK number must never be sent anywhere except info-kierowca.pl itself.
