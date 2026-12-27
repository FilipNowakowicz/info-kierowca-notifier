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
changes are published; the live-site and frozen-build checks below remain important for browser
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

## Files

- `src/info_kierowca_notifier/notifier.py` — the poller. Run standalone with `--loop`, or once per invocation (systemd
  oneshot service).
  HTTP/session-cookie mechanics live in `src/info_kierowca_notifier/client.py`; detached helper
  lifecycle lives in `auth/launch.py` and `booking/launch.py`.
  - Outcome vocabulary written to `status.json` via `update_status()`, and what
    `src/info_kierowca_notifier/web/server.py`'s frontend branches on: `slot_found`, `no_slot`, `auth_expired`,
    `network_error`, `unexpected`, `setup_incomplete`. `"outcome=unparseable"`/`"outcome=crash"`
    are `src/info_kierowca_notifier/notifier.py` log labels only, never actually written to `status.json` (an unparseable
    response is reported as `unexpected`; a crash in `loop()` leaves `status.json` on its prior
    outcome). `no_chromium_browser` is an unrelated return value from
    `trigger_auto_refresh()`/`trigger_open_browser()` (browser-launch probing) — not a
    `run_check()`/`status.json` outcome at all.
  - `network_error` (request never reached the server — `client.do_request` returns `status is None` on
    `URLError`) and `setup_incomplete` (no `config.json`; normal during first-run and right after
    Reset account, while the poll thread keeps ticking under the login screen) are both
    deliberately silent — no notification, no red state — so an outage or the login screen doesn't
    fire a critical popup every tick.
  - `is_urgent()` (what gates a phone push, the dashboard's red state, and `trigger_open_browser()`)
    compares a found slot's datetime against `config["current_slot_date"]` **exclusively**, by
    explicit user request: only a strictly earlier date counts, not a different time on the same
    date (see the function's own docstring for why, tied to `auto_confirm_reschedule` below). The
    dashboard/`status.json` history still list every hit found regardless — this only changes what
    counts as urgent enough to alert/act on.
  - The search endpoint (`MultipleCentersExams`) rejects any `organizationId` list whose length
    isn't exactly 5 (`400 Validation error: "Exactly 5 exam centers must be provided..."` —
    confirmed live 2026-07-18). `build_search_organization_ids()` pads `config["organization_ids"]`
    to 5 with random real ids from `word_centers.json`; results from centers outside the config are
    discarded afterward, so which fillers land doesn't matter. This makes 5 a hard ceiling, not
    just an API detail: `src/info_kierowca_notifier/app.py`'s center picker enforces `MAX_CENTERS = 5` (a JS literal) and
    `build_config()` rejects more server-side too, both against `notifier.SEARCH_ORG_ID_COUNT` —
    update all three if the API's count ever moves.
  - `client.fetch_pkk_profiles()`/`client.PKK_PROFILES_URL` (`GET /bknd/status/api/v1/pkk/get_profiles`, traced
    from the site's own `main-*.js` `pkkProfilesResource()`, confirmed live 2026-07-18) lets
    `src/info_kierowca_notifier/app.py`'s setup wizard prefill the PKK number and license category right after QR login
    instead of asking blind. Also returns `pesel`/`firstName`/`lastName`/`birthDate`, which are
    dropped — only `pkkNumber`/`categoryName` are kept, matching this project's minimal-footprint
    PII stance. Returns `[]` on any failure, so a fetch hiccup just falls back to manual entry.
  - Two search modes (`config["search_mode"]`, wizard toggle, added in v2.4): `multi` posts to
    `MultipleCentersExams` (the 5-id padding rule below) and `single` posts to `OneCenterExam` for
    exactly one center, which reaches much further ahead. `search_start_date` must be 2 days to 6
    months out **and** before `current_slot_date` (a later start could never find an earlier slot);
    there is no 31-day cap any more.
  - Poll interval is `config.json`'s `poll_interval_seconds` (set via `src/info_kierowca_notifier/app.py`'s Settings),
    re-read fresh every cycle by `configured_poll_interval()` and clamped to
    `[MIN_POLL_INTERVAL_SECONDS, MAX_POLL_INTERVAL_SECONDS]` = `[15, 1800]` — the 15s floor is a
    deliberate good-citizen limit, lowered from 60s by explicit user request. The default is 420s.
    `loop()`'s `interval` arg (from `--interval`/`src/info_kierowca_notifier/app.py`'s `INTERVAL`)
    is only the fallback for before `config.json` has a `poll_interval_seconds` yet. There is no
    jitter any more (removed in v2.4 for a predictable countdown).
  - **Search rate limit** (reported by users 2026-09, confirmed by the site's `x-ratelimit-*`
    headers): about 10 searches per hour, and going over has been reported to earn a multi-hour
    ban. `run_check()` therefore refuses to search once `successful_search_times` (persisted in
    `status.json`) holds `RATE_LIMIT_MAX_SEARCHES` within the last hour, and also holds off until
    `x-ratelimit-reset` after a 200 reporting `x-ratelimit-remaining: 0` — both set
    `rate_limit_until`, which `loop()` waits out as an absolute wall-clock deadline (it keeps
    elapsing while paused). A 429 is handled the same way, from `Retry-After`/`x-ratelimit-reset`.
  - Pause is still the `PAUSE_FILE` flag, but `loop()` now freezes the remaining countdown on
    Pause and resumes from it. While paused it waits on `wake_event` (set by the app's Resume) with
    a `PAUSE_RECHECK_SECONDS` timeout — the standalone `--loop` has no Resume handler, so an
    unbounded wait there would never notice the file being removed.
  - `run_check()`'s hit-building loop also filters on hour-of-day:
    `config["earliest_slot_hour"]`/`["latest_slot_hour"]` (wizard's dual-handle time slider, 0-24,
    upper bound exclusive against `dt.hour`) are checked alongside the existing `wanted_types`/
    `watch_ids`/`max_date` filters, so a slot outside the preferred window never becomes a hit at
    all — no push, no `trigger_open_browser()`, nothing in `status.json`'s history either. Both
    keys default to `0`/`24` (the full day) via `config.get(...)` when absent, so a config
    predating this feature filters nothing, same as always.
  - `loop()` writes the exact next-check time forward as `dash_status["next_check_at"]` (an
    absolute timestamp) before sleeping — this is what both dashboards' next-check countdown reads
    instead of re-deriving an estimate from the base interval.
  - `loop()` also takes a `wake_event` — `src/info_kierowca_notifier/app.py`'s `/setup` handler sets it right after saving a
    new `poll_interval_seconds` so the loop's current sleep (which could otherwise be up to the
    *old* interval long) is cut short immediately: the loop wakes, clears the event, re-checks, and
    recomputes `next_check_at` from the just-saved config. This replaced an earlier design where
    the `/setup` handler spawned a second, independent `run_check()` thread for the same "apply
    immediately" purpose — waking the one real loop thread instead removes the resulting race on
    `dash_status`/`status.json` between two threads checking concurrently.
- `src/info_kierowca_notifier/paths.py` — the single owner of every config/state file location (`CONFIG_FILE`, `SESSION_FILE`,
  `STATUS_FILE`, `PAUSE_FILE`, `AUTO_REFRESH_LOCK`, …). Imports nothing from the project so it can
  sit at the bottom of the import graph; `src/info_kierowca_notifier/notifier.py` re-exports the names it used to define, so
  `notifier.STATUS_FILE` and friends still resolve. These were previously re-spelled in six places
  across five modules — the promise that a frozen build and a `python -m info_kierowca_notifier` run share the same
  config/session/history holds only while every copy agrees, and a typo would have split state
  silently rather than failing loudly.
- `src/info_kierowca_notifier/web/server.py` — stdlib HTTP server, binds `127.0.0.1:8787`, serves `status.json` state.
  History entries carry only the fastest hit (`{"seen_at", "fastest"}`), not the whole hits list —
  the only field either dashboard renders, and a busy check returning dozens of hits would
  otherwise be rewritten every cycle and re-parsed by the page every 5s. Entries written before
  that narrowing still carry `hits`; the page reads `entry.fastest || fastestOf(entry.hits)`, so
  don't drop that fallback while anyone's `status.json` predates it. The next-check countdown reads
  `status.json`'s `next_check_at` directly (see `src/info_kierowca_notifier/notifier.py` above):
  `poll()` parses it into a page-level epoch-ms value, and `tickCountdown()` just diffs that against
  `Date.now()` every second — no client-side interval constant involved, so the display can't drift
  out of sync with a Settings-page interval change or a rate-limit wait.
  `#session-expiry`'s text comes from `status.json`'s `session_expires_estimate`, which
  `src/info_kierowca_notifier/notifier.py`'s `run_check()` only sets for `login_method: "mobywatel"`
  — that session ends in a manual QR rescan, so a countdown is a genuine heads-up; a Profil Zaufany
  session relogs itself in proactively (`should_proactively_relogin()`) with no action needed, so the
  same countdown there was just clutter, by explicit user request. The "get a new session now"
  button that used to sit next to this text (`#session-refresh-btn`, revealed only by the app
  module's `TOOLBAR_HTML`) moved into Settings instead (`#settings-relogin-btn`, next to "Pair
  Google Messages Web") — same `/relogin-now`+`/relogin-restart` flow, just not one click away on
  the main view for every visit, since forcing a fresh login is occasional-use rather than routine.
  Not gated by `login_method` — a stuck mObywatel session is exactly as real a reason to reach for
  it as a Profil Zaufany one.
- `src/info_kierowca_notifier/web/guard.py` — the loopback/same-origin checks both HTTP surfaces run
  before dispatching (`LocalRequestGuardMixin`, mixed into `web/server.py`'s `Handler` and
  `src/info_kierowca_notifier/app.py`'s `AppHandler`, each setting `guard_port`). Binding 127.0.0.1
  is not a boundary against a web page the user has open: every request must carry a loopback
  `Host` we recognise (`127.0.0.1`/`localhost`/`[::1]` + port — this is what stops DNS rebinding
  reading `/settings`' rendered config or `/status.json`'s history), and every POST must carry one
  of our own `Origin`s *when the header is present* (absent means a non-browser client such as curl
  or `already_running()`'s own probe; `null` is rejected) plus `Content-Type: application/json`.
  That content type is the CSRF fix specifically: it is not CORS-safelisted, so a cross-site POST
  needs a preflight this server never answers — which is also why every `fetch(..., {method:
  'POST'})` in `web/templates.py`, including the body-less ones, sends that header. Imports nothing
  from the project, so neither `app.py` nor `web/server.py` has to depend on the other for it.
  `INFO_KIEROWCA_ALLOWED_HOSTS` (empty by default; set by the Docker deployment in
  `docs/DOCKER.md`) adds exact extra `Host` names and their own http/https origins, nothing else.
  Where the server listens is separate: `app.BIND_HOST` is `0.0.0.0` only in the container's
  `SERVICE_MODE`, which `compose.yaml` publishes on the host's loopback.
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
- `tools/pull_session_cookies.py` — pulls session cookies from a running Chrome via remote-debugging
  port; writes them into `session.json`. Manual: you launch Chrome and log in first.
- `src/info_kierowca_notifier/auth/session.py` — launches Chrome (via `find_chrome()`: `CHROME_CANDIDATES` PATH names
  first, then `_chrome_from_macos_spotlight()`, then `CHROME_MAC_PATH`, then
  `_chrome_from_windows_registry()`, then `CHROME_WIN_PATHS`, then `EDGE_WIN_PATHS` last as the
  fallback for a Windows machine with no Chrome — preinstalled there, unlike Chrome). Both
  Windows-specific lookups exist because `CHROME_CANDIDATES`' names (`google-chrome` etc.) are a
  Linux/Mac PATH convention that a Windows Chrome install never registers under — without them,
  `find_chrome()` fell through to Edge on every Windows machine regardless of whether Chrome was
  actually installed (confirmed live 2026-07-21: Edge kept opening on a machine with Chrome
  present). `_chrome_from_windows_registry()` reads the standard "App Paths" registry key
  (`HKCU`/`HKLM` ...\App Paths\chrome.exe) — the same mechanism Windows itself uses to resolve a
  bare `chrome.exe` — and is checked before the hardcoded `CHROME_WIN_PATHS` guesses since it finds
  Chrome regardless of which drive/folder it was installed to; the fixed `%LOCALAPPDATA%`/Program
  Files paths stay only as a fallback for the rare install that skips that registry key.
  `_chrome_from_macos_spotlight()` is the same idea for macOS — `mdfind`'s bundle-identifier lookup
  finds Chrome regardless of install location (`/Applications`, `~/Applications`, or anywhere
  else), checked before the fixed `CHROME_MAC_PATH` guess (which only covers the common system-wide
  install) for the same reason the Windows registry lookup is checked before `CHROME_WIN_PATHS`.
  **UNVERIFIED as of 2026-07-22** — written without a live Mac to test on; `CHROME_MAC_PATH` stays
  as a fallback if it doesn't pan out. Launches into a dedicated throwaway
  profile at `info-kierowca.pl/login`, then auto-clicks through the gov.pl → "Aplikacja mObywatel"
  chooser via an injected DOM-mutation-observer (`AUTO_CLICK_TARGETS`/`AUTO_CLICK_OBSERVER_JS` —
  text-based, will break if the site's login UI text/labels change).

  **The non-Polish-language theory is ruled out.** A first fix pinned `authentication_chrome_args()`
  to `--lang=pl-PL`, on the theory that a non-Polish OS locale on Windows made Chrome's default UI
  language/`Accept-Language` render the login chain in some other language, silently breaking every
  hardcoded-Polish-text match from the first page — reported live on Windows 2026-08-11 as "Chrome
  opens to the login page and just sits there." That flag is still in place (harmless, and still
  worth keeping as insurance), but the reporter has since confirmed the Windows Chrome window shows
  the *exact same Polish text* as their working Linux machine, and the stall is still there — so the
  language theory is very likely wrong. This is useful negative information, not just a dead end: it
  rules out an entire class of "the DOM never rendered the expected text at all" explanations, and
  narrows the field to something that leaves the visible text correct but still stops the click chain
  cold right at the very first page. (Unrelated to the language theory but from the same fix:
  `chrome_debugging_args()` — shared with `booking/reschedule.py`'s own separately-built launch args
  — also passes `--remote-allow-origins=*`, the flag Chrome/Edge 111+ require for some CDP clients'
  websocket handshake to be accepted; `browser/cdp.py`'s handshake never sends an `Origin` header so
  this shouldn't have been required, but it's cheap insurance against a browser-version-dependent
  connection failure that only reproduces on whatever exact Chrome/Edge build is bundled on the
  reporting machine — still in place and still worth keeping regardless of the language theory being
  ruled out.)

  **Fresh ranked hypotheses (2026-08-11), reasoned from `find_chrome()`/`authentication_chrome_args()`,
  `browser/cdp.py`'s CDP mechanics, and `try_auto_click()`/`wait_for_cookies()`'s fallback poll — all
  UNVERIFIED, no live Windows machine available to reproduce on.** The key constraint shaping this
  ranking: `AUTO_CLICK_OBSERVER_JS` (the injected, persistent MutationObserver) and
  `try_auto_click()`'s Python-side fallback poll (a *fresh* `Runtime.evaluate` call on its own CDP
  connection, independent of the observer entirely — see `wait_for_cookies()`'s own docstring) are
  two structurally unrelated mechanisms. A cause that only explains one of them failing (a timing
  quirk in the injected script, a CDP-version quirk in how `Page.addScriptToEvaluateOnNewDocument`
  behaves) can't by itself explain a *total, indefinite* stall — the other mechanism should still
  catch it within ~0.5s. Only a cause that's true regardless of which side is asking (i.e. a real
  property of the DOM/page itself, or something breaking the CDP transport for both) explains what
  was reported. Ranked with that in mind:
  1. **DOM-state/responsive-layout collapse specific to Windows display scaling.** The fixed
     `--window-size=900,850` doesn't account for Windows per-monitor DPI scaling (a much more common
     default there than on the Linux/X11 setups this was tested on) the way it might on a
     scaling-aware compositor — if the resulting CSS viewport ends up small enough to trip a
     responsive/mobile layout on info-kierowca.pl or the gov.pl chooser, the target tiles could be
     legitimately `display:none`/`visibility:hidden` (which `__ikw_isVisible` correctly, and
     silently, excludes) rather than just visually smaller. Ranked first because it's the only class
     of explanation that's identical regardless of which side (observer or fallback poll) is asking —
     both read the same DOM.
  2. **The fallback poll's CDP calls are silently erroring on every cycle**, most plausibly Windows
     firewall/antivirus software intercepting the rapid repeated loopback WebSocket connect/
     disconnect cycles `try_auto_click()`'s `evaluate_in_target()` produces (a fresh `cdp_socket()`
     connection every 0.5s, indefinitely, for however long the QR wait lasts). `wait_for_cookies()`'s
     `except Exception: pass` around `fetch_cookies()` and `try_auto_click()`'s own catch (which does
     print `try_auto_click error: ...`, but only into `AUTO_REFRESH_LOG_FILE`, which nobody's
     necessarily checked line-by-line yet) mean this failure mode has been effectively invisible
     without inspecting that log closely — see the new diagnostics below for how the next report
     should make this distinguishable from hypothesis 1 immediately.
  3. **Windows foreground-window/focus-stealing prevention** leaving the launched Chrome window
     backgrounded or minimized (a real, Windows-specific OS behavior — a GUI window opened by a
     process that wasn't itself the foreground app often doesn't get focus automatically). Ranked
     below 1–2 because being unfocused-but-visible shouldn't alone stop `Runtime.evaluate`-based
     clicks (those run synchronously in the JS engine regardless of focus) — it would only fully
     explain the stall if the window were minimized enough that layout metrics themselves collapse
     (`offsetWidth`/`offsetHeight` going to 0), which folds back into hypothesis 1's territory rather
     than being a fully separate explanation.
  4. **Cookie-consent banner or other overlay** — investigated and assessed as **likely a dead end**
     for directly blocking the click: `__ikw_findAndClick`'s `.click()` is a programmatic DOM call,
     not a coordinate-based pointer click, so it bypasses hit-testing/occlusion entirely regardless of
     what visually covers the target. (Contrast `booking/reschedule.py`, which pre-sets a
     `CookieScriptConsent` cookie via `consent_cookie()` specifically so the banner never renders at
     all for *that* flow — `auth/session.py`'s login flow does not do this, but for a different
     reason: it's not needed for the click itself to work, only relevant if a banner somehow shifts
     layout in a way that feeds back into hypothesis 1.) Kept as a cheap diagnostic (see below) in
     case it correlates with something else, not because the overlay itself is expected to be the
     cause.
  5. **A different bundled Chrome/Edge build or version on Windows** with a CDP quirk specific to
     `Page.addScriptToEvaluateOnNewDocument`. Ranked low for the same structural reason as 3: this
     can't by itself explain the independent fallback poll also failing, since that doesn't depend on
     this CDP method at all.
  6. **Enterprise-managed/policy-restricted Chrome blocking automation flags outright.** Ranked lowest
     — the reporter's own description ("Chrome opens to info-kierowca.pl/login correctly") confirms
     the debug port, `Page.navigate`, and basic CDP control are all working; a policy that blocked
     automation would most likely have prevented that initial navigation too.
  7. **Cross-reference, not Windows-specific per se:** `browser/clicking.py`'s `__ikw_text()` has a
     known dead-regex bug in its whitespace-collapsing logic (`\\s+` inside a Python triple-quoted
     string not actually reaching the JS engine as `\s+` — separately identified and being fixed in
     that file). Different font rendering/text-wrapping on Windows could make an otherwise-latent bug
     manifest there specifically even though it isn't itself a Windows issue. Worth checking once that
     fix lands, but not ranked above 1–2 since it wouldn't explain a *total* stall on its own — a
     dead regex just means "some extra whitespace differences aren't collapsed," which mostly still
     matches via `indexOf`'s substring semantics rather than breaking every match.

  `try_auto_click()`/`wait_for_cookies()` already log a periodic heartbeat
  (`auto-click heartbeat: no target matched yet ...`) into `AUTO_REFRESH_LOG_FILE` whenever the JS
  ran but matched nothing, from an earlier fix — this closed a real diagnostic gap, since previously
  that case and a fully-broken CDP connection both produced total silence, indistinguishable from
  each other; that heartbeat's `reason`/`url`/`host` remains the first thing to check on a stuck run.

  **New diagnostics added (2026-08-11), not a guessed fix** — the goal is to make whichever hypothesis
  above is correct legible from `AUTO_REFRESH_LOG_FILE` alone on the next report, rather than needing
  another blind round-trip: `CLICK_LOGIC_JS`'s `__ikw_pageDiag()`/`__ikw_withPageDiag()` merge
  `viewport_width`/`viewport_height`/`device_pixel_ratio` (hypothesis 1/3) and
  `consent_overlay_present` (hypothesis 4) onto every diagnostics dict `__ikw_findAndClick()` returns
  — both `try_auto_click()`'s own successful-click print and `wait_for_cookies()`'s stuck heartbeat
  now include them. `AUTO_CLICK_OBSERVER_JS` also sets a `window.__ikw_diag.observer_injected` marker
  the instant it *executes* for the current document, surfaced the same way — this is a materially
  stronger signal than the raw `Page.addScriptToEvaluateOnNewDocument` CDP acknowledgment (which only
  confirms Chrome accepted the registration call, not that the script ever ran): `register_and_navigate()`
  (replacing a direct call to `cdp_client.inject_and_navigate()`, which discards that response) now
  captures and logs the registration identifier too, so a future report can tell apart "registration
  itself failed" from "registration succeeded but never fired for this document" from "it fired but
  found nothing" — three previously-indistinguishable failure modes now three different log lines.
  If a future report reproduces this, check `AUTO_REFRESH_LOG_FILE` for: whether "auto-click observer
  script registered: identifier=..." appears at all (rules hypothesis 5/6 in or out); whether
  `observer_injected=True` shows up on a later heartbeat (rules out "the script simply never executed");
  and the `viewport=`/`dpr=`/`consent_overlay=` values themselves against a known-good Linux run.

  No code behavior was changed based on any of the above (e.g. no `--force-device-scale-factor` was
  added) — per the same caution that made the `--lang=pl-PL` guess wrong the first time, this waits
  for the new diagnostics to actually point at one hypothesis before touching Chrome flags again.

  Separately, the observer's own back-navigation guard was found to have a real gap. The observer
  watches attribute
  changes as well as insertions (a tile revealed via a class/hidden toggle rather than a new node
  would otherwise only get clicked on the slower Python-side fallback poll), and disconnects itself
  the instant it clicks the final tile (a `sessionStorage` flag, `__ikw_findAndClick`, stops the
  fallback from re-clicking it too) — so backing out from the QR page to a different login method
  doesn't get auto-clicked straight back **as long as the back-navigation stays on the same origin
  where the flag got set.** That flag is deliberately origin-scoped (see `CLICKABLE_HELPERS_JS`'s own
  comment) — but the login chain genuinely crosses at least one real origin boundary
  (info-kierowca.pl → the gov.pl/login.gov.pl family), and the flag is only ever *set* on whichever
  origin the final tile happens to live on. Backing up far enough to reach an earlier, different-origin
  page in the chain used to hand the observer a brand-new document with no stop-flag in sight — since
  `Page.addScriptToEvaluateOnNewDocument` re-injects the observer into *every* new document regardless
  of origin — and it would auto-click forward all over again, undoing the user's own intentional back
  navigation. **Fixed (2026-08-11)**: rather than trying to make the in-page flag reach further (there
  is no single browser storage that legitimately spans multiple origins — that's what origin isolation
  is for), the fix is Python-side. `wait_for_cookies()` now keeps its own `reached_target` latch,
  set the moment it sees the final target has been reached — either by clicking it itself, or by
  `try_auto_click()` returning `reason == 'stopped'` (meaning the observer got there first, since that
  reason means `__ikw_stopped()` already saw the sessionStorage flag). Once set, the loop stops calling
  `try_auto_click()` at all for the rest of the run (closing the fallback poll's own exposure to the
  same gap — it shares `__ikw_findAndClick()`/`__ikw_stopped()` with the observer, so it was equally
  vulnerable, not a separate ignorant mechanism) *and* calls the new `remove_observer_script()`
  (`Page.removeScriptToEvaluateOnNewDocument`, using the identifier `register_and_navigate()` captured
  at registration time) so no future document — on any origin, reached by forward or backward
  navigation — gets the observer injected again at all. This closes the gap without needing the
  in-page flag to somehow reach further than one origin. Not yet extended to the `profil_zaufany`
  login path (`auth/providers.py`'s `ProfilZaufanyProvider`/`CDPProfilZaufanyBrowser`) — that's a
  different click-chooser mechanism entirely (`auth_providers.CLICK_FUNCTION`, not
  `AUTO_CLICK_OBSERVER_JS`) and out of scope for this change; worth auditing for the same class of
  issue separately. **`booking/reschedule.py`'s own click sequence was checked and assessed as
  structurally immune to this same issue**, not fixed here (that file is out of scope for this
  change): it registers no persistent observer via `Page.addScriptToEvaluateOnNewDocument` at all —
  `wait_and_click()`/`wait_and_click_enabled()`/`_poll_until_truthy()` are a bounded, linear,
  one-shot polling sequence (each step tries to click exactly one specific target for up to a fixed
  timeout, then moves on or gives up) run from a detached subprocess that simply exits once `main()`
  finishes — there is nothing left running to re-click anything once a user navigates back, whether
  that's during the run (bounded by each step's own ≤20s timeout) or after it's already exited.
  Text-matching only considers visible elements
  (`__ikw_isVisible`) and, among equal-length matches, prefers the deeper/more specific element
  (`querySelectorAll` document order would otherwise let a wrapping `<div>` win over its own label).
  Then waits **indefinitely** for you to scan the QR and captures cookies the moment they appear.
  Auto-triggered by `src/info_kierowca_notifier/notifier.py` on `auth_expired` (`auth.launch.trigger_auto_refresh()`); guarded by a lock
  file at `~/.local/state/info-kierowca-notifier/auto-refresh.lock` so it won't relaunch while
  one's already in flight. Disable via `auto_refresh_chrome: false` in `config.json`.
  `auth.launch.trigger_auto_refresh()` launches it with stdout/stderr going to `paths.AUTO_REFRESH_LOG_FILE`
  (append mode) rather than `DEVNULL` — same rationale, and same separate-plain-file-not-`LOG_FILE`
  reasoning, as `booking.launch.trigger_open_browser()`'s `RESCHEDULE_LOG_FILE` below: a detached, auto-triggered
  run's own `print()`s (which browser binary got picked, any exception inside `try_auto_click()`,
  which target it clicked) were previously unreachable. `main()` reconfigures stdout/stderr to
  line-buffered on startup so those lines actually land in the file promptly instead of sitting in
  a full buffer for however long the QR wait takes. The helper writes diagnostics through
  `auth.diagnostics.log()`, not bare `print()`: the launcher passes `--utf8-output` and `main()`
  reconfigures both streams with `errors="backslashreplace"`, because a Windows console code page
  such as CP1251 cannot encode Polish labels like "Zaloguj się" and the resulting
  `UnicodeEncodeError` used to kill the mObywatel login (#109). `notify_desktop()` (the local best-effort
  desktop toast alongside the ntfy phone push — same function name duplicated in `src/info_kierowca_notifier/notifier.py` as
  `notify()`, for the same circular-import reason as elsewhere in this project) used `notify-send`
  only, which is Linux-only and silently no-ops elsewhere; both now branch to `osascript` on macOS
  (`sys.platform == "darwin"`), quoting the summary/body via `json.dumps()` as safe AppleScript
  string literals rather than interpolating them raw. **UNVERIFIED as of 2026-07-22** — no live Mac
  to test on; worst case it silently no-ops there exactly as before.
  - **Consecutive-automatic-failure cap for Profil Zaufany (2026-08-12, by explicit user
    request).** Unlike mObywatel's QR scan, an automatic Profil Zaufany attempt submits a real
    saved password and, on a mismatched/expired SMS code, a real failed one-time-code attempt —
    retrying those unattended forever (the plain time-based `RetryBackoff` cooldown below caps out
    at once an hour, not never) risks tripping a temporary lockout on the identity provider's own
    side. `auth/relogin_backoff.py`'s `MAX_CONSECUTIVE_AUTOMATIC_FAILURES` (3, deliberately below
    the actual lockout believed to trip at 5) and `RetryBackoff.consecutive_failures()` back a hard
    stop in `auth.launch.trigger_auto_refresh()`: once an *automatic* Profil Zaufany attempt's
    consecutive failure count reaches that cap, the function returns `TRIGGER_MANUAL_REQUIRED`
    without even launching Chrome, instead of just delaying like the ordinary cooldown does — this
    persists (a plain hourly retry forever, not a one-time pause) until a deliberate manual retry
    succeeds (`force=True`, e.g. Settings → "Get new session now", which bypasses this gate
    entirely, same as it already bypassed the time-based cooldown) or `RetryBackoff.record_success()`
    clears the counter. mobywatel is never gated by this at all (checked by `login_method` in
    `trigger_auto_refresh()`) — a QR-scan timeout carries none of the account-lockout risk this
    exists for. The moment the threshold is first crossed, `auth.session._maybe_notify_relogin_paused()`
    fires one extra desktop+ntfy notification (on top of the per-failure one already sent) telling
    the user automatic retries are paused and to log in manually — it fires exactly once at the
    crossing since no further automatic attempt can run afterward to re-trigger it.
  - **Dashboard/status.json indicator for the same cap (2026-08-12, follow-up: the one-time push
    above is easy to miss, and there was previously no other way to discover automatic retries had
    stopped short of reading `relogin-backoff.json`/the journal by hand).** `auth.launch.automatic_relogin_paused(config)`
    is a side-effect-free re-check of the same condition `trigger_auto_refresh()` gates on
    (`login_method == "profil_zaufany"` and `RetryBackoff.consecutive_failures() >=
    MAX_CONSECUTIVE_AUTOMATIC_FAILURES`) — called fresh every tick by `src/info_kierowca_notifier/notifier.py`'s `run_check()`
    right after `config.json` loads, writing `dash_status["relogin_manual_required"]`. Deliberately
    *not* latched from `trigger_auto_refresh()`'s own `TRIGGER_MANUAL_REQUIRED` return value in one
    branch (e.g. only inside `_handle_auth_expired()`), which would go stale on any tick that takes a
    different path — a `network_error` tick, a `refresh_ok` tick, or a proactive-relogin tick that
    never calls `trigger_auto_refresh()` at all still needs the flag to read correctly; recomputing it
    unconditionally every tick from the persisted backoff file can't drift out of sync the way a
    once-set boolean could. `src/info_kierowca_notifier/web/server.py`'s dashboard JS branches on it only inside the existing
    `outcome === "auth_expired"` case: headline becomes "Session expired — manual retry required" and
    the detail line points at Settings → "Get new session now", instead of the generic (and, for this
    app's zero-setup flow, already slightly stale) "Log back in via browser and update session.json".
    Plain informative text, not a clickable link — this file is also served standalone, read-only, by
    `info-kierowca-dashboard.service` with no Settings modal behind it (see this file's own docstring
    notes above), so wiring a click handler here would silently do nothing on that path.
    `paths.empty_status()` carries the key (`False`) for schema consistency with `session_expires_estimate`/`paused`, though the JS treats a missing key as falsy regardless.
- `src/info_kierowca_notifier/auth/qr_push.py` — one-tap mObywatel relogin from the phone in the
  container (#126, contributed in #131/#132). A script registered on the login tab records
  `login.mobywatel.gov.pl`'s `api/login/auth/qr-code` token (the app uses XHR, confirmed live) into
  `paths.MOBYWATEL_CODE_FILE` (0600, deleted when the login ends). The push links to the
  dashboard's `GET /mobywatel` (`qr_push.mobywatel_page_url()`: `INFO_KIEROWCA_DASHBOARD_URL`, else
  https on the first `INFO_KIEROWCA_ALLOWED_HOSTS` name), which redirects to
  `mobywatel://app/institutions?qrCode=<token>` (the official page's own mobile link) while the
  code is younger than `QR_LIFETIME_SECONDS`, with `Cache-Control: no-store`. **The code itself
  never goes into a push** (maintainer decision 2026-12-15): an ntfy topic is readable and
  writable by anyone who knows its name, so a forged push carrying an attacker's code would train
  the user to log the attacker's browser in as themselves. A push with a `mobywatel://` link is
  therefore never a real one. `qr_push.enabled()` limits all of this to `SERVICE_MODE` with a
  dashboard URL; on the desktop the QR is on the user's own screen and nothing changes.
  `QrLoginPusher.tick()` runs from `wait_for_cookies()`'s `on_tick`, clicks "Odśwież kod QR" after
  the 5-minute expiry and sends a quiet reminder per fresh code, up to `MAX_PUSHED_CODES`. Gated by
  `phone_alerts_relogin`, not by `--no-phone-push` (it is the login itself, not an alert).
- `src/info_kierowca_notifier/telegram_transport.py` — optional Telegram copy of every push
  (#132: the contributor's VPS stalls the TLS handshake to ntfy.sh while HTTPS to
  api.telegram.org works). `ntfy_transport.push_ntfy()` sends Telegram first when
  `INFO_KIEROWCA_TELEGRAM_BOT_TOKEN`/`_CHAT_ID` are set (environment only, so the token is never
  in `config.json` or Settings) and counts the push delivered if either channel took it, so
  callers that retry failed pushes don't repeat one that arrived. Telegram buttons take only
  https links, which is why the login push uses `telegram_button` for the `/mobywatel` page. The
  token is in every request URL: outcomes and logs never carry exception text from this module.
- `src/info_kierowca_notifier/browser/cdp.py` — shared Chrome DevTools Protocol helpers used by `tools/pull_session_cookies.py`,
  `src/info_kierowca_notifier/auth/session.py`, and `src/info_kierowca_notifier/booking/reschedule.py` (cookie reads *and* writes via
  `Storage.getCookies`/`setCookies`, JS eval in the page, navigation, and registering a script to
  run on every future document via `Page.addScriptToEvaluateOnNewDocument`).
- `src/info_kierowca_notifier/browser/chrome.py` and `browser/clicking.py` — shared Chrome discovery/lifecycle and
  conservative click-safety primitives consumed by both auth and booking; neither module imports a domain flow.
  `chrome.py` owns `ensure_private_profile_dir()` (0700 profile dirs — they hold live session
  cookies) and `chrome_debugging_args()`; every launcher must go through both rather than
  hand-rolling flags. `CLICKABLE_HELPERS_JS` is a Python **raw** string, so its JS regexes take a
  single backslash: `__ikw_text()` carried `/\\s+/g` until 2026-08-11, which reaches the browser as
  "literal backslash followed by s" — a sequence page text never contains — so whitespace was never
  collapsed and every *exact* text match (`exact=true`, i.e. `SUMMARY_BUTTON_TEXT` and the
  highest-stakes `CONFIRM_SUMMARY_TEXT`) silently failed on any button whose label wrapped across
  lines. The sibling helpers (`\b`, `\d`) were always right; match them.
- `src/info_kierowca_notifier/booking/transaction.py` — fail-closed post-submit verification and
  privacy-safe diagnostics for the confirm path: scrapes `/cases` booking cards
  (`BOOKING_CARDS_JS`), classifies what changed (`classify_cards()`), and records a sanitised
  trace (`DiagnosticRecorder`, `os.open(..., 0o600)` + `O_EXCL`). Also the home of the shared
  exam-centre vocabulary (`CENTER_HELPERS_JS` for the browser side, `normalize_center()`/
  `centers_compatible()`/`center_conflict()`/`target_center()` for the Python side) that
  `reschedule.py` matches slots and summary modals with — keep the JS `__ikw_normCenter()` and the
  Python `normalize_center()` in step, since one reads the DOM and the other reads config/hit dicts.
  Two 2026-08-11 fixes here:
  - `classify_cards()` keyed VERIFIED_SUCCESS on `len(old_active) == 1 and len(current_active) == 1`,
    so anyone holding two active bookings (theory + practical is the ordinary case) could **never**
    verify a success even on a perfect match. `current_slot_date` then stayed stale, and a stale
    `current_slot_date` re-arms `notifier.is_urgent()` — so once the 900s cooldown expired, the next
    hit beating the *old* date could trigger another real confirm click, possibly for a slot worse
    than the one just booked. It now keys on the target card's own identity: exactly one matching
    card, that card not already active in the baseline, and the active-booking count not growing (a
    reschedule replaces, it doesn't add). VERIFIED_UNCHANGED generalises the same way. An empty
    baseline still verifies nothing.
  - `run_post_submit()` set `verification_target = None` on *any* exception, including the very
    first attempt — the likeliest moment for a destroyed execution context or socket timeout, right
    after `create_page_target()`/`navigate_target()`. One transient blip permanently disabled
    verification for the rest of the budget, reporting UNKNOWN for a reschedule that actually
    succeeded. Only `cdp.TargetNotFoundError`/`StaleTargetError` (a target genuinely gone) stop
    retrying now; transient errors cost one attempt and are recorded as `verification_attempt_failed`.
- `src/info_kierowca_notifier/booking/reservation.py` — **what `booking.launch` runs since v2.4.**
  The site replaced the `/cases` "Zmień termin" (change date) flow below with a `/reservation`
  wizard, so this module drives that instead: step 1 picks single-WORD mode, the winning hit's
  center and the PKK profile; step 2 lists that center's exams. With only `auto_open_browser` it
  stops there with the target date expanded. `auto_select_slot` (`--auto-select-slot`) selects the
  exact slot, passes the language step and stops on "Podsumowanie wstępnej rezerwacji", verified
  against date/time/type/center. `auto_confirm_reschedule` (`--confirm-reschedule`) then clicks
  step 4's "Zapisz i przejdź dalej" once via `click_confirm_once()`, which makes the portal itself
  POST `Reservations/create` — **a new reservation; the existing booking is not cancelled**, and
  the browser is left open for any confirmation/payment. When the create API answers 2xx or step 5
  appears (maintainer sign-off 2026-12-15, #130), the helper first re-reads
  `GET Reservations/{id}` for about 45s (`confirm_reservation_state()`): the portal was seen live
  cancelling a just-created reservation seconds later ("Brak miejsc na wybranym egzaminie"). If it
  is cancelled, it pushes that and leaves `current_slot_date` alone. Otherwise it writes the slot's
  date to `current_slot_date` (so after the 15-minute gate only a strictly earlier slot can be
  booked on top), pushes "RESERVED - pay by HH:MM" with a Click link to `/cases`, then sleeps in
  the detached helper and pushes one reminder `PAYMENT_REMINDER_MINUTES` before the deadline,
  re-checking the status first and restoring the previous date on a late cancellation. The deadline
  comes from the create response (`deadline_from_payload()`: a near-future timestamp under a
  pay/expiry-like key), else from step-5 text (`payment_text_js()`), else `PAYMENT_WINDOW_MINUTES`
  (30, as reported by the contributor — **not confirmed live**) from the click.
  Only a 4xx other than 401 and 408 counts as a refusal (`create_was_refused()`). Any other answer without a
  2xx or step 5 (5xx, timeout, lost connection, nothing observed, a message seen only on the page)
  is unknown: the reservation may exist, so `turn_off_auto_confirm()` sets `auto_confirm_reschedule`
  to false until the user turns it back on, and a Settings page loaded before that can't undo it
  (`loaded_auto_confirm_reschedule`). A 4xx while the page reached step 5 is unknown too.
  The stop itself is the gate file, not that config write: `unresolved_booking()` is set while its
  outcome is `PENDING`/`CREATE_CLICKED` (a helper that died after the click leaves these),
  `UNKNOWN` or `DATE_NOT_SAVED`, and `_arm_confirm()` refuses for as long as it is, whatever its
  age. So every path after the click must record a settled outcome (`REFUSED`, `NOT_CLICKED`,
  `CREATED`, ...). `report_unresolved_booking()` runs before each poll, turns a leftover older than
  `HELPER_FINISH_SECONDS` into `UNKNOWN`, and repeats the push until one is delivered. Only turning
  auto-confirm on in Settings clears it (`clear_unresolved_booking()`).
  A gate file that exists but makes no sense counts as unresolved. Gate changes go through
  `_move_gate()`/`record_confirm_cooldown()`, which lock the file and look again; config.json
  read-modify-writes take `fileio.exclusive(CONFIG_FILE)`. Lock order: config, then gate.
  `RESERVATION_DIAG create_response_keys=` logs the response's key names, never values, so the
  first live run shows where the portal really puts the deadline. Steps 2, 3 and 4 share that
  button label,
  so every click before the final one goes through `_poll_until_truthy(..., strict=True)`: a CDP
  exception means "outcome unknown" and the flow stops instead of retrying, because a retried
  step-3 click could land on step 4. Developed and live-tested by a contributor (dragon791,
  2026-10); the maintainer can no longer test against the site.
  - **Pre-warmed standby** (`--standby`, 2026-12-16): `notifier.keep_booking_standby()` →
    `booking.launch.ensure_booking_standby()` starts it after any poll that reached the portal,
    when `reservation.standby_enabled()` (`booking_standby`, default `SERVICE_MODE`, plus
    `auto_open_browser` and `auto_select_slot`) and port 9555 is free. It opens Chrome and fills
    Krok 1 (`fill_step1()`) for the first watched centre **without submitting**: the submit
    (`submit_step1()`) is what asks OneCenterExam for dates and counts against the ~10/hour, so
    it happens only on a hit. A heartbeat goes to `paths.BOOKING_STANDBY_FILE` every 2s.
    `trigger_open_browser()` hands a hit to a fresh, accepting standby through
    `paths.BOOKING_TRIGGER_FILE` (same `_arm_confirm()` gate as the cold launch; the standby
    releases it if it gives up before handing off to `try_select_target_slot()`) and falls back
    to the cold launch otherwise. Every poll rotates the session cookies and the portal stops
    taking the old ones, so the standby re-sends them with `set_cookies` (no reload) when
    `session.json` changes, and again on pickup. `try_select_target_slot()` returns
    `SELECT_ABANDONED`/`SELECT_ON_SUMMARY`/`SELECT_SUBMITTED`/`SELECT_CANCELLED`; after the first
    and last the tab is refilled at once, otherwise it is held untouched for
    `STANDBY_HOLD_SECONDS` (heartbeat "booking", so hits fall to `already_running`) and then
    refilled. **Never a second tab**: the portal allows one ("Aplikacja jest już otwarta"),
    logs every tab out when a second opens, and leaves `localStorage["pudo-auth-logout"]` in the
    profile, which sent every later load to /login despite valid cookies (live 2026-12-16).
    `launch_logged_in_chrome()` therefore registers `CLEAR_LOGOUT_FLAG_JS` on the booking tab's
    every document, cold launches included. A standby that stops for any reason closes its Chrome: a browser left on 9555 makes
    every later hit give up as `already_running`. `RESERVATION_DIAG timing stage=...` lines give
    seconds since the hit.
- `src/info_kierowca_notifier/booking/reschedule.py` — **no longer called** (kept with its tests,
  since its matching logic is still covered there); the notes below describe the pre-v2.4 `/cases`
  flow. Launches Chrome in its own dedicated profile (port `9555`, distinct
  from `src/info_kierowca_notifier/auth/session.py`'s and from a regular browsing profile) and injects the cookies
  already saved in `session.json` via `cdp_client.set_cookies()` before navigating to `/cases`, so
  it opens already authenticated. `set_cookies()` deliberately sets `httpOnly: False` — confirmed
  live that the site's own frontend reads session cookies via `document.cookie` to decide its
  logged-in UI state (it doesn't call `/jwt/refresh` on page load), so an httpOnly copy would be
  sent correctly on requests but invisible to the site's own JS, rendering as logged out. Also
  pre-sets a `CookieScriptConsent` cookie (`consent_cookie()`, defaulting "necessary only" — same
  minimal-footprint stance) shaped like what the real cookie-consent banner writes, so that banner
  never renders either.
  - Runnable by hand, and auto-triggered by `src/info_kierowca_notifier/notifier.py` on a matching urgent slot hit
    (`trigger_open_browser()`, called alongside the ntfy push in `run_check()`) — skipped if
    something's already listening on port `9555` so a slot that keeps reappearing doesn't pile up
    duplicate Chrome windows. Disable via `auto_open_browser: false` in `config.json`.
  - After landing on `/cases`, auto-clicks two buttons in sequence via `wait_and_click()`: "Zmień
    termin" (change date), then — once that opens the confirm-or-cancel modal — "Zmień termin
    rezerwacji" (confirm). Both text matches are deliberately narrow (exact-ish, not the login
    flow's fuzzy multi-target chooser) since the list page also has a nearby "Anuluj" (cancel the
    booking outright) button, and `CONFIRM_CHANGE_DATE_TEXT` is the longer, more specific phrase so
    it can't also match `CHANGE_DATE_TEXT`'s own button. Confirmed live this lands on the actual
    date-picker screen ("Wybierz datę początkową dla nowego terminu") with an empty range and a
    disabled "Przejdź do podsumowania" button — nothing about the booking has changed. Goes no
    further by default: picking the new date, the summary step, and any confirm past that stay
    real clicks from you; no reservation/booking call happens in this file. Reuses `find_chrome()`
    from `src/info_kierowca_notifier/browser/chrome.py` rather than duplicating it.
  - `--target-slot` is the one opt-in exception, gated behind config's experimental, default-off
    `auto_select_slot` flag (Settings → Automation toggle, off by default — hand-editing
    `config.json` still works too)
    — `trigger_open_browser()` only appends it when that flag is on, so an unset config behaves
    exactly as before. Given the fastest hit_dict notifier.py's own search already found
    (word/exam_type/datetime/places — the same object the push notification is built from),
    `try_select_target_slot()` expands the date group matching that datetime in the "Najbliższe
    dostępne terminy" list and clicks the radio button matching its exam type + time
    (`select_slot_js()`/`EXAM_TYPE_LABELS_PL`). Deliberately does not drive the "Data rozpoczęcia"
    date field — every hit notifier.py finds is already within the ~31-day window that list shows
    without it (confirmed live 2026-07-20). It then also clicks `SUMMARY_BUTTON_TEXT` ("Przejdź do
    podsumowania") via `wait_and_click_enabled()` once the selection has enabled it —
    `click_enabled_button_js()` checks `disabled`/`aria-disabled` itself rather than reusing
    `click_text_js()`, since a plain `.click()` on a still-disabled button is a silent no-op in
    most browsers and the poll loop needs to tell that apart from an actual click to keep retrying;
    it's shared between `SUMMARY_BUTTON_TEXT` and `CONFIRM_SUMMARY_TEXT` below. With
    `auto_select_slot` alone (`auto_confirm_reschedule` off), it stops unconditionally on landing on
    that "Potwierdź wybrany egzamin" summary modal — nothing past it is automated on either a
    successful or failed match, since a slot someone else just took or a DOM this hasn't been
    verified against must not submit anything on its own.
  - `--confirm-reschedule` (added by explicit user request after screenshotting the summary
    modal) is a second, separate opt-in — gated behind config's own
    also-experimental, default-off `auto_confirm_reschedule` flag, and only ever appended alongside
    `--target-slot` (`auto_confirm_reschedule` alone does nothing, since without `auto_select_slot`
    the flow never reaches this screen). It goes one click further than `auto_select_slot` alone:
    `wait_and_verify_summary()` first re-checks the summary modal's own visible text actually
    contains the target's date/time/exam-type (a safety check against `select_slot_js()` having
    matched the wrong radio row, biased to false-negative — i.e. err toward *not* confirming — over
    false-positive, since a mismatch here can't be caught any later), and only then clicks
    `CONFIRM_SUMMARY_TEXT` ("Potwierdź i przejdź dalej") via the same `wait_and_click_enabled()`.
    This is the single highest-stakes click in this entire project — the summary modal shows exam
    type/category/date-time/price with no separate payment step (screenshot-confirmed 2026-07-20),
    but unlike every click before it in this file, it actually submits the reservation change and
    can't be undone by just closing the tab. **Confirmed live 2026-07-28 that `select_slot_js()`'s
    original approach was wrong**: it queried `input[type="radio"]` and walked up 6 ancestor levels
    from each match looking for text containing both the exam label and time, but the real modal's
    slot rows aren't necessarily built on a native radio input, and the whole row rectangle is
    clickable (not just the circle) — so it silently found nothing and left the user to pick the
    slot by hand every time. Rewritten to reuse the same find-the-most-specific-matching-element-
    then-walk-up-to-a-clickable-ancestor pattern as `click_text_js`/`__ikw_findAndClick` (already
    proven live elsewhere in this project), matching on both the exam label and time substrings
    together. This fix itself is still unverified against a real confirm-reschedule run — so
    confirm the full flow actually finds/clicks/verifies the right thing before ever
    enabling `auto_confirm_reschedule` for real.
  - **2026-08-11 matching/safety pass** (a security review and a code review independently found
    overlapping bugs in exactly this path; all of the below is logic-level reasoning + the new
    Node-DOM tests in `tests/test_reschedule_slot_matching.py`, **none of it re-verified against
    the live site** — the same caveat the rest of this feature carries):
    - `select_slot_js()` matched exam-label + time **anywhere in the document**, and its
      `t.length <= best[1].length` tie-break preferred the *last* equal-length match in document
      order. Two visible date groups sharing a time/type therefore let the *later* date's row win,
      and the exam centre was never compared at all even though the hit dict carries it as `word`
      — so a same date/time/type slot at the wrong centre (in practice the existing booking's own)
      could be selected and confirmed. Now: the query is scoped to the subtree of the smallest
      visible element containing the target **date + label + time together**, the row must be
      unambiguous *within that subtree* (any disjoint second match abstains), and a centre named
      inside the group must be compatible with the target's. Every refusal returns a named reason
      (`date_group_not_found`, `ambiguous_date_group`, `ambiguous_slot_row`, `center_conflict`, …)
      that `_print_abstention()` logs once to `RESCHEDULE_LOG_FILE` — a fail-closed abstention used
      to be indistinguishable from "the page never rendered".
    - `wait_and_verify_summary()` read `document.body`, which includes the date-picker page still
      mounted *behind* the modal and already showing the expanded date group — so it could pass on
      the page behind a modal showing a different slot. Now scoped to the visible modal container
      (`MODAL_SELECTOR`, the same `[role="dialog"]/[aria-modal="true"]/dialog` set
      `transaction.PAGE_SNAPSHOT_JS` already records as `dialogs`), and it additionally requires a
      **positive** centre match — from the modal, falling back to the page. No modal, several
      plausible modals, a conflicting centre, or no centre named anywhere all refuse. `center_unknown`
      (page named none) and `center_unverifiable` (the *target* named none, i.e. a hand-written
      `--target-slot`) are deliberately distinct reasons. **This is the strictest new rule and the
      most likely to need a live-DOM adjustment**: if a real run refuses with `center_unknown`, the
      picker simply doesn't name the centre where this looks, and that's what needs revisiting —
      not the rule.
    - The final confirm click no longer goes through `_poll_until_truthy()`. That helper swallows
      every exception including `socket.timeout` (`cdp.cdp_call`'s socket has a 5s timeout) and
      retries — but `Runtime.evaluate` runs to completion in the page whether or not the response
      comes back, so a timed-out confirm may already have submitted, and the next iteration would
      click it again. `click_confirm_once()` instead makes the page the record: `confirm_click_js()`
      sets a sessionStorage marker (`CONFIRM_MARKER_KEY`) immediately *before* `.click()` and clears
      it again only when the click demonstrably didn't fire, so "marker present" means exactly "a
      click fired" and survives the navigation that click causes. A retry only ever happens on
      positive evidence nothing was clicked; a lost response returns `CONFIRM_ALREADY_CLICKED` and
      the flow goes straight to verification. A failing *probe* never falls through to a click.
    - `target_beats_current_slot()` re-reads `current_slot_date` from `config.json` right before the
      submit click and aborts if the target isn't strictly earlier (mirroring `notifier.is_urgent()`
      rather than importing it — notifier imports this module). The detached child can reach this
      point a minute or more after `run_check()` judged the slot urgent, and previously only re-read
      the ntfy topic. Fails closed on a missing/unparseable date.
    - Everything after the submit click is best-effort: `recorder.save()` goes through
      `save_diagnostic()`, and the observation/cooldown steps are individually guarded, so a failed
      diagnostic write (`O_EXCL` collision, full/unwritable state dir) can no longer propagate out
      and skip both the `current_slot_date` update *and* every `push_ntfy()` below it — which is
      exactly when the user most needs telling. Pushes now name the diagnostic by basename via
      `diagnostic_reference()`: the full path starts with `$HOME`, so interpolating it leaked the
      local OS username to ntfy.sh.
    - `record_confirm_cooldown()` returns a bool instead of swallowing failures (`except Exception:
      pass` silently removed the one gate on repeat confirm attempts); `try_select_target_slot()`
      refuses to submit if it can't arm, and `booking.launch` withholds `--confirm-reschedule`.
      `write_private_json()` replaces the old write-then-chmod for both this file and `config.json`
      — `os.open(..., 0o600)` on the temp file closes the umask window in which a world-readable
      temp copy of the whole config existed.
    - The Chrome launch here now uses `ensure_private_profile_dir()` + `chrome_debugging_args()`
      (as `auth/session.py` already did) instead of a bare `mkdir()` and hand-built flags: this
      profile has live session cookies injected into it and was being created 0755.
    - Dead code removed: `wait_and_verify_booking()` (no callers, and it called
      `classify_cards(cards, wanted, [])` with an empty baseline, which returns `UNKNOWN`
      unconditionally — so reinstating it as its docstring's "compatibility wrapper" would have
      silently broken) and `transaction.wait_for_booking_cards()`.
  - After `CONFIRM_SUMMARY_TEXT` is clicked, also by explicit user request (the
    button's own "i przejdź dalej" wording implies at least one more screen, so this deliberately
    doesn't try to read anything off of whatever page that click lands on): waits a couple seconds,
    navigates to `/cases` **in a separate CDP target** (the transaction tab is never navigated), and
    `transaction.run_post_submit()`/`classify_cards()` check whether a booking now shows there
    as our exact slot with a "Potwierdzona" (confirmed) status — not just date/time/exam-type match,
    since `/cases` also lists past/cancelled entries side by side (an "Anulowana" card right next to
    a "Potwierdzona" one, per screenshots) that could otherwise false-positive. The confirm click
    succeeding only means the button was clickable and got clicked, not that the backend accepted
    the change — this is the actual signal `update_current_slot_date()` is allowed to act on. On a
    match, it does a minimal, config.json-scoped read-modify-write (`current_slot_date` only, not
    the whole file — see its own docstring for why: this runs in a detached subprocess well after
    `src/info_kierowca_notifier/notifier.py`'s own config read for the cycle that triggered it, so the file may have picked up
    unrelated Settings edits since) so `notifier.is_urgent()`'s very next comparison reflects the
    change immediately — see that function's own bullet above for why this matters alongside the
    exclusive-urgency change. On no match within timeout, config is left untouched and the user is
    told to check/update it by hand — this never guesses at a new date.
  - Two follow-up fixes address the auto-triggered path writing all its outcomes nowhere and being
    able to re-fire before a prior attempt's own outcome was even known:
    - `booking.launch.trigger_open_browser()` launches this file with stdout/stderr going to
      `paths.RESCHEDULE_LOG_FILE` (append mode) instead of `DEVNULL` — otherwise every `print()` in
      `try_select_target_slot()` is unreachable on the auto-triggered path (visible only when run by
      hand from a terminal); the log file makes it inspectable after the fact.
      Deliberately a separate plain file, not shared with `notifier.LOG_FILE`: that one's written by
      a `RotatingFileHandler` from `src/info_kierowca_notifier/notifier.py`'s own process, and a detached subprocess writing raw
      stdout into the same path could straddle a rotation and silently write into an
      already-renamed file.
    - `push_ntfy()` (in this file — duplicated from `notifier.push_ntfy()`, same circular-import
      reason as elsewhere here, and deliberately no `tags` param to match this project's earlier
      decision to drop emoji tags from pushes) now fires, reusing `config`'s existing `ntfy_topic`,
      for every outcome from the point `auto_confirm_reschedule` starts trying to reach the real
      submit click onward: summary-mismatch abort, confirm button never becoming clickable,
      confirmed-but-unverified-on-`/cases`, and confirmed-and-verified. Scoped to only that stage —
      the earlier, lower-stakes `auto_select_slot`-only steps already got their own "slot found"
      push before the browser opened, and aren't worth a second alert on top of the log file.
    - `paths.RESCHEDULE_CONFIRM_COOLDOWN_FILE` is armed by `trigger_open_browser()` at **launch
      time** (moved there 2026-08-11) and refreshed by the child right before the real submit click
      is attempted (regardless of its outcome), and
      `notifier.confirm_reschedule_cooldown_active()` (checked in `trigger_open_browser()` before
      ever appending `--confirm-reschedule`) withholds that flag for
      `notifier.RESCHEDULE_CONFIRM_COOLDOWN_SECONDS` (900s, not user-configurable) after. This
      closes the gap the confirmed-but-unverified case leaves open: if the reschedule actually
      succeeded but `wait_and_verify_booking()` merely timed out, `current_slot_date` stays stale —
      without this cooldown, the very next poll cycle finding some other nearby slot could
      immediately attempt *another* real confirm click before a human has had any chance to see the
      push from the point above and step in. During the cooldown, `auto_select_slot` alone still
      runs normally (just without `--confirm-reschedule`) — only the actual submit step is held
      back. Writing it in the child only (as it was until 2026-08-11) left ~90s between launch and
      that write — Chrome start, `/cases` load, baseline capture, up to four 20s click waits — in
      which the sole guard was the port-9555 probe, and that probe fails *open* for the whole of
      Chrome's startup, so a second poll cycle in that window launched a duplicate confirm flow.
      Arming at launch closes it; the cost is that a run giving up before the submit click would
      burn 15 minutes for nothing, so `try_select_target_slot()` calls `release_confirm_cooldown()`
      on every pre-submit abort path. A crash between arming and that release leaves the gate armed,
      which is the safe direction.
  - A `--no-auto-click` flag skips both clicks and just leaves the logged-in `/cases` tab open —
    used by `src/info_kierowca_notifier/app.py`'s "Open browser" toolbar button (`trigger_open_browser(auto_click=False)`) so
    a manual troubleshooting click doesn't also kick off the reschedule flow; the automatic
    urgent-slot-hit trigger keeps the default `auto_click=True` since that click-through is the
    entire point there.
- `src/info_kierowca_notifier/app.py` — the composed, zero-setup entry point: runs `notifier.loop()` in a background thread,
  serves the first-run setup wizard + the dashboard + `POST /shutdown` (Quit button; hard-exits via
  `os._exit(0)`) from one stdlib HTTP server, and auto-opens the browser. This is what the packaged
  release binaries (`pyinstaller.spec`, built `--windowed`, no console window) actually run; shares
  `src/info_kierowca_notifier/paths.py`'s `CONFIG_DIR`/`STATE_DIR` with the source/systemd path so switching between "ran the
  binary" and "ran from source" never loses config/session/history. Detects an already-running
  instance on the dashboard port and just opens a browser tab at it instead of binding twice.
  - Startup must work or say why not (#122). `check_storage()` really creates and deletes a file in
    both directories before the logger opens, and `fail_startup()` reports the reason: a message box
    on Windows without a console, where `notifier.notify()` does nothing. The port is bound before
    the poll thread starts, so a second copy never searches; `allow_reuse_address` is off on Windows,
    where it would let two copies share the port. Create private directories with
    `fileio.make_private_dir()`, never `mkdir(mode=0o700)` + `chmod`: on Windows the first can lock
    the user out and the second can be denied. Read JSON state with `notifier.load_object()` where a
    damaged file should count as a missing one.
  - `POST /test-push` sends a one-off ntfy message so the user can confirm their topic works;
    `POST /reset-account` deletes `config.json`+`session.json` and drops back to first-run (the
    poll thread keeps running through it, which is why the missing-config path is the silent
    `setup_incomplete` outcome rather than a critical notification every tick).
  - Settings opens `/settings` in a modal (see toolbar below) rather than navigating there; `GET
    /settings` reuses `render_wizard()` — passed the existing `config.json` so the form comes back
    prefilled — rather than a separate edit page; submitting posts to the same `/setup` endpoint
    first-run setup uses, so `build_config()` stays the single place config validation lives. It also
    now calls `build_pkk_prefill()` and passes the result in as `pkk_profiles`, the same as `GET /`
    already did — see the PKK-prefill paragraph above (under "Once `session.json` exists...") for
    what that changes in the wizard's PKK section. It didn't used to: a returning user (session
    already present, as it almost always is by the time they open Settings) previously always saw
    the plain manual PKK field + category pills there regardless, which was the actual bug this was
    fixed for.
  - "Check frequency" (in the merged "Automation" fieldset) is a range slider
    (`#poll_interval_slider`) over `POLL_INTERVAL_STEPS`, a hand-picked non-linear array
    (finer-grained near the low end, coarser near the high end) so it offers many more real
    positions than a dropdown's handful of presets, without a purely linear 15s–1800s scale wasting
    most of the range on intervals nobody wants. The slider's value is just an index into that
    array; the hidden `#poll_interval_seconds` holds the actual seconds submitted —
    `setPollIntervalSeconds()` snaps any existing config value to its nearest step when prefilling,
    so a pre-array value (or a raw `--interval` on the CLI) still lands somewhere sensible rather
    than silently resetting to the default. `POLL_INTERVAL_STEPS`' min/max must stay inside
    `notifier.MIN_POLL_INTERVAL_SECONDS`/`MAX_POLL_INTERVAL_SECONDS` — `build_config()` validates
    the submitted value against those independently, not the array, so a mismatch would only
    surface as the slider offering a step the server then rejects.
  - "Preferred time of day" (in "Exam & centers") is two overlapping native
    `input[type=range]` elements (`#time_from_slider`/`#time_to_slider`, hour granularity, 0-24)
    rather than one custom-built widget — each input's own track is hidden via CSS
    (`.dual-range input[type=range] { background: none; pointer-events: none; }`) with
    `pointer-events: auto` restored on just its thumb pseudo-element, the standard trick for two
    independently-draggable handles on one track without a pointer-capture library; a
    `.dual-range-fill` div drawn between them (`updateTimeWindow()`, positioned by percentage)
    supplies the "selected range" highlight that a single slider's track background normally would.
    `updateTimeWindow()` also enforces a minimum 1-hour gap — whichever handle just fired `input`
    wins and pushes the other one ahead of/behind it, so they can never cross or collapse to a
    zero-width (and so unmatchable-by-design) window. The hidden `#earliest_slot_hour`/
    `#latest_slot_hour` fields hold the actual submitted values; `setTimeWindow()` (mirroring
    `setPollIntervalSeconds()`) prefills both from `EXISTING_CONFIG`, defaulting to the full day
    (`0`/`24`) when absent. `build_config()` validates `0 <= earliest < latest <= 24` server-side
    independently of the slider, same pattern as the check-frequency slider above. Feeds
    `src/info_kierowca_notifier/notifier.py`'s hit filter — see its own bullet above — this file only decides what gets
    submitted, not what it does downstream.
  - "Automation" also has two toggles for the experimental
    `auto_select_slot`/`auto_confirm_reschedule` flags documented on `src/info_kierowca_notifier/booking/reschedule.py`
    above — both default off in the markup itself (no `on` class), matching the flags' own
    config-file default. `auto_confirm_reschedule`'s toggle only does anything once
    `auto_select_slot`'s is also on: `applyAutoConfirmDim()` dims its row and force-clears it via
    `setSwitch()` whenever the dependency is off, mirroring `applyNtfyDim()`'s existing
    dependent-field pattern — same idea, second instance. It's also the one switch on this page not
    wired through the shared `wireSwitch()`: turning it on runs a `confirm()` gate first (only on
    the on-transition, not off), since unlike every other toggle here this one lets the app submit
    a real, unreviewable reservation change — a stray click shouldn't be able to arm that silently.
    `build_config()` re-derives `auto_confirm_reschedule` as `auto_select_slot AND` the submitted
    value rather than trusting the JS-side dimming, so a hand-built POST body (or a config file
    edited while the two were briefly out of sync client-side) can't persist the meaningless
    confirm-without-select combination either.
  - First run is login-first, so the wizard can prefill the PKK number/category instead of asking
    blind: `GET /` serves `LOGIN_PAGE` (not the wizard) whenever neither `config.json` nor
    `session.json` exists yet. Its "Log in with mObywatel" button hits `POST /login-start`
    (`_handle_login_start()` → `trigger_auto_refresh(force=True)` — a deliberate retry bypasses
    persisted automatic backoff, while a live QR login remains protected), then polls `GET /login-status`
    (`{"ready": SESSION_FILE.exists(), "in_progress": auto_refresh_in_progress()}`) every 2s and
    redirects to `/` once ready.
  - Once `session.json` exists but `config.json` still doesn't, `/` renders the wizard with
    `build_pkk_prefill()`'s result — calls `client.fetch_pkk_profiles()` and maps each profile's
    `categoryName` to a `categories.json` id via `pkk_category_id()`, dropping any that don't map
    rather than guessing (an emptied list falls back to today's plain manual fields with no
    special-casing needed). `GET /settings` calls `build_pkk_prefill()` the same way (it internally
    no-ops to `[]` when `session.json` is absent, so this is safe unconditionally) and passes the
    result into `render_wizard()` too — this is what actually fixed the bug that triggered this
    whole investigation: `/settings` used to render `render_wizard(existing_config)` with no
    `pkk_profiles` at all, so a returning user always saw the manual field + pills even though a
    session (and thus real prefill data) almost always already existed by then. With prefill data,
    `web/templates.py`'s `WIZARD_PAGE` picks one of three presentations off `PKK_PROFILES.length`
    (`__PKK_PROFILES_JSON__`, the same list on both `/` and `/settings` now): zero profiles keeps
    today's plain `#pkk-manual-block` (editable, unmasked `#profile_number` + clickable category
    pills) untouched; exactly one profile shows `#pkk-single-block` — the *same* `#profile_number`
    reveal-input DOM node (not a duplicate — physically moved there via `insertBefore`, see
    `pkkRevealWrap` in the script) made read-only and pre-filled, plus a plain non-interactive
    "License category: X" label instead of pills, since the category is bound to that one profile
    rather than user-chosen (the label stays live via a hook in `setCategory()`, so it can't go
    stale relative to whatever's actually about to be submitted — see the comment on
    `updatePkkSingleCategoryLabel()`); two or more profiles keeps the `<select>` (auto-selecting the
    first entry) but masks every option's label to last-4-digits (`••••1234 — B`, derived from
    `pkkNumber.slice(-4)`) behind its own `.reveal`-styled toggle button (`reveal-pkk-select`) that
    rewrites all `<option>` `textContent`s at once — which also updates the closed `<select>`'s own
    displayed text for free, since that's just the selected option's text. All three keep the
    existing "Enter manually instead" link to the full manual block, and its reverse "Use my PKK
    profile instead" link, working as before. On `/settings` specifically, since `EXISTING_CONFIG`'s
    own init code runs after this and always wins for the actually-submitted `profile_number`/
    `category` (unchanged, pre-existing behavior — see its own masking of `#profile_number` there),
    a small extra step re-syncs the *visible* `<select>` selection to whichever profile's
    `pkkNumber` matches the saved config, so the dropdown doesn't visually show profile 0 while a
    different profile's data is what Save would actually submit. `GET /setup` is the escape hatch —
    the login screen's skip link, and a stable direct URL — and always renders the plain manual-only
    wizard with no prefill, regardless of session state. `_handle_setup` returns
    `needs_login` in its JSON response so the first-run "done" screen's Chrome/QR hint only shows
    when `session.json` didn't already exist by submit time — still true on the skip path, which
    still triggers `trigger_auto_refresh()` on submit exactly like every first run did before this
    existed.
  - Inside a frozen build, neither `trigger_auto_refresh()` nor `trigger_open_browser()` (both in
    `src/info_kierowca_notifier/notifier.py`) can shell out to their respective `.py` files (they don't exist on disk, and
    `sys.executable` is the bundled binary itself) — each re-invokes the binary with its own hidden
    flag instead (`--internal-auto-refresh`/`--internal-open-browser`), which `src/info_kierowca_notifier/app.py`'s
    `run_internal_auto_refresh()`/`run_internal_open_browser()` dispatch straight to
    `auto_refresh_session.main()`/`open_logged_in_browser.main()`. These frozen-only paths can only
    be verified against an actual build, not `python -m info_kierowca_notifier` — re-test both (delete `session.json`,
    confirm Chrome/Edge still opens for relogin; then, separately, confirm a slot hit still opens a
    logged-in tab) after any change here before tagging a release.
  - The dashboard's chrome is split across two files by design: `src/info_kierowca_notifier/web/server.py`'s `PAGE` owns
    the structural markup (`#headline-wrap`/`#headline-icon`/`#headline-hint`, and the `poll()` loop
    that fills them in) but leaves it inert — no cursor, no hover styling — since that file alone is
    also served read-only, with no `/pause`/`/settings`/`/manual-login`/`/shutdown` behind it.
    `TOOLBAR_HTML` (in `src/info_kierowca_notifier/web/templates.py`, appended before `</body>` by `src/info_kierowca_notifier/app.py`) layers the actual
    interactivity on top, so
    the plain systemd-dashboard path never shows an affordance it can't back up:
    - **Pause/Resume** is a click (or Enter/Space) on the headline itself, not a separate button.
      Writes `notifier.PAUSE_FILE` (`POST /pause`/`/resume`) — a flag file rather than a config
      field, checked at the top of `run_check()`, so it behaves identically under `src/info_kierowca_notifier/app.py`'s
      in-process loop and a systemd timer tick, and survives a settings resave. Pausing
      deliberately leaves `status.json`'s `outcome`/`message` alone (so Resume falls straight back
      to the last real result instead of being stuck on "Paused" until a fresh check); the handlers
      write `paused` synchronously and return it, read by `TOOLBAR_HTML` via the top-level
      `isPaused` `src/info_kierowca_notifier/web/server.py` declares (the two `<script>` tags share one global scope) —
      so the icon flips on click rather than lagging a whole interval.
    - **Open browser / Settings / Quit** are icon-only buttons in a toolbar that stays hidden until
      the pointer nears the top of the screen or it takes keyboard focus; a low-opacity dot keeps it
      discoverable. Geometry/styling live in `TOOLBAR_HTML`.
    - **Settings** opens `/settings` as a modal — `#ikw-settings-overlay` (a translucent, blurred
      backdrop) containing `#ikw-settings-frame`, an `<iframe>` pointed at `/settings` — rather than
      the old full-page navigation. An iframe was chosen over merging templates because it keeps
      `WIZARD_PAGE` and `dashboard_server.PAGE` fully independent (each still works loaded on its
      own — direct `/settings` visit, first-run `/setup`, the read-only `src/info_kierowca_notifier/web/server.py`-only
      path); the tradeoff is the form scrolls in its own inner viewport rather than the page's.
      `ikwOpenSettingsModal()` always sets `iframe.src` fresh from `about:blank` (which
      `ikwCloseSettingsModal()` resets it back to on every close) so the form is never stale without
      needing a cache-busting query string. Closes via the panel's close button, a backdrop click,
      or Escape. Because the iframe is same-origin, `WIZARD_PAGE` detects embedding via
      `IKW_EMBEDDED = window.parent !== window` and swaps its three `window.location.href = '/'`
      exits (close, save, Reset account) for `postMessage`s instead
      (`ikw-settings-close`/`-saved`/`-reset`), which `TOOLBAR_HTML`'s listener (checked against
      `window.location.origin`) turns into: closing the modal; closing it and calling `poll()`
      immediately so a changed interval/countdown shows without waiting up to 5s; and a full
      `location.href = '/'` (reset clears config/session — there's no dashboard state left to
      return to inside the modal, unlike a plain save). `IKW_EMBEDDED` being false is what keeps
      first-run `/setup` and a direct `/settings` visit navigating exactly as before.
    - **Open browser** (`POST /manual-login`, `_handle_manual_login()` — named for what it does
      rather than "Log in" since it covers two different outcomes) probes the session live via
      `check_session_valid()` (the same `REFRESH_URL` call `run_check()` makes) and routes to
      `trigger_open_browser(auto_click=False)` if the session's still good, or
      `trigger_auto_refresh(force=True)` if not — rather than guessing from file mtimes.
      `auto_click=False` is the important bit: this button is for opening the site or
      troubleshooting, not the reschedule flow, so it lands on `/cases` without clicking through to
      "Zmień termin" — unlike the automatic urgent-slot-hit trigger, which keeps `auto_click=True`
      so the date-picker is ready the moment the push lands. Here `force=True` only bypasses
      persisted automatic backoff; a live QR-login lock still returns "already_running".
      `trigger_open_browser()` has no equivalent because it does not have automatic retry backoff.
    - **"QR login" wording was hardcoded everywhere a relogin could be triggered, even for Profil
      Zaufany (2026-08-12, reported live: Settings' "Get new session now" under a Profil Zaufany
      account said it was opening Chrome for a QR scan).** Profil Zaufany authenticates with a
      saved username/password and an SMS code read from Google Messages — there is no QR code to
      scan for it at all. Fixed by branching every such message on the configured `login_method`:
      `_login_kind(login_method)` here (returns `"Profil Zaufany login"` vs. `"QR login"`, used by
      `_handle_manual_login()`, `_handle_relogin_now()`, `_handle_relogin_restart()`, and
      `_handle_login_start()`'s reply messages) and its client-side mirrors in `web/templates.py`
      (`WIZARD_PAGE`'s `settings-relogin-btn` confirm dialogs and its Alerts-section relogin-alert
      hint text, both now swapped by `updateAuthFields()`/click-time reads of `#login_method`'s
      value; `LOGIN_PAGE`'s post-submit hint text and its own "already open" confirm/error text,
      swapped on the already-in-scope `loginMethod` JS variable). The reset-account hint and confirm
      dialog were made method-neutral instead ("log in again", not "scan the QR again") since after
      a reset the user re-picks the method fresh on `LOGIN_PAGE`. Every new/changed English string
      got a matching entry in `web/localization.py`'s PL dict (exact-string-keyed, see that file's
      own docstring) — a changed key without a matching translation update silently falls back to
      English under the Polish UI language rather than erroring, so this is easy to miss on a future
      wording change; grep both files together when touching either.
- `src/info_kierowca_notifier/web/templates.py` — holds `TOOLBAR_HTML`, `LOGIN_PAGE`, and `WIZARD_PAGE`: the three big HTML/JS
  strings `src/info_kierowca_notifier/app.py` serves, moved out verbatim since they made up the bulk of that file's line
  count (~1180 of ~1750 lines) with none of its request-handling logic. Plain string
  constants only — no rendering logic, no imports of its own; `src/info_kierowca_notifier/app.py` still owns everything that
  touches them (`WIZARD_PAGE.replace("__CENTERS_JSON__", ...)`, splicing `TOOLBAR_HTML` into
  `dashboard_server.PAGE`, etc.), so read `src/info_kierowca_notifier/app.py`'s own notes above for what each template does at
  runtime — this file is just where their markup lives.
- `word_centers.json` — static snapshot (id, name, location) of every active DORD/WORD/MORD/
  PORD/ZORD exam center, used by `src/info_kierowca_notifier/app.py`'s setup wizard to show real, searchable center names
  instead of bare numeric IDs. Baked in rather than fetched live because the wizard has to work
  before the user has ever logged in, and the source endpoint (`/bknd/config/api/v1/dict/words`)
  needs a session (confirmed: 401 without cookies). Regenerate with `tools/fetch_word_centers.py`.
- `tools/fetch_word_centers.py` — maintenance script, run by hand (using your own `session.json`) to
  refresh `word_centers.json` if info-kierowca.pl adds/renames/closes a center. Reuses
  `client.BASE`/`SESSION_FILE`/`client.do_request()` rather than duplicating cookie/request logic.
- `categories.json` — static snapshot (id, code, label) of all 17 license categories (A=1 …
  B=5 … PT=17), used by the setup wizard's "License category" dropdown so the user picks "B — car"
  instead of the bare numeric id the API wants. The wizard also keeps an "Other — enter number"
  escape hatch. Regenerate with `tools/fetch_categories.py`.
- `tools/fetch_categories.py` — maintenance script like `tools/fetch_word_centers.py`, run by hand with your
  own `session.json`. Categories are a two-source join: the **codes** (Am, A1, B, C1E, …) come from
  the Applications service's `GET /bknd/Applications/api/v1/dictionary/licence-category-groups`
  (note: a *different* base from `tools/fetch_word_centers.py`'s `/bknd/config/api/v1` — the category
  catalog lives under Applications, and there is **no `/dict/categories` endpoint**), but the
  **numeric ids** the exam-search `category` field wants are not served by any endpoint — the
  frontend hardcodes a code→id enum in its JS bundle, mirrored here as `CODE_TO_ID` (search `B:5`
  in `main-*.js` to re-derive it if the site ever adds a category). Verified against the live API
  on 2026-07-18: writes all 17 categories.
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
  `src/info_kierowca_notifier/auth/session.py`'s own `print()`s when auto-triggered (see `src/info_kierowca_notifier/auth/session.py`
  above); check this first when a relogin gets stuck partway through the login click-through.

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

## Constraints to respect when changing this code

- Polling/checking stays strictly read-only. The one deliberate exception is the booking assist,
  now `src/info_kierowca_notifier/booking/reservation.py` (see its bullet above). Its ceiling, by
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
  or by hand in `config.json`; unverified against the live site — see `src/info_kierowca_notifier/booking/reschedule.py`
  bullet above); with it on, it also clicks "Przejdź do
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
  (`poll_interval_seconds`, see `src/info_kierowca_notifier/notifier.py`/`src/info_kierowca_notifier/app.py` above) but the floor itself is a hard-coded
  design choice to stay a good citizen of an undocumented API, not just a UI default.
- Session cookies / PKK number must never be sent anywhere except info-kierowca.pl itself.
