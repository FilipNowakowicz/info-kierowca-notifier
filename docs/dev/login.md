# Login and relogin

Notes for people and agents changing this code. `CLAUDE.md` has the rules that always apply; these are the details and the reasons.
The unsolved Windows stall has its own file, `login-windows-stall.md`. What a relogin needs from
the desktop session, and how its lock behaves, is in `operations.md`.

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
  reasoning, as `booking.launch.trigger_open_browser()`'s `RESCHEDULE_LOG_FILE` (`booking-retired-reschedule.md`): a detached, auto-triggered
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
