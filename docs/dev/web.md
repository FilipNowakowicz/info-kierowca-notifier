# App, dashboard and web pages

Notes for people and agents changing this code. `CLAUDE.md` has the rules that always apply; these are the details and the reasons.

- `src/info_kierowca_notifier/web/server.py` — stdlib HTTP server, binds `127.0.0.1:8787`, serves `status.json` state.
  History entries carry only the fastest hit (`{"seen_at", "fastest"}`), not the whole hits list —
  the only field either dashboard renders, and a busy check returning dozens of hits would
  otherwise be rewritten every cycle and re-parsed by the page every 5s. Entries written before
  that narrowing still carry `hits`; the page reads `entry.fastest || fastestOf(entry.hits)`, so
  don't drop that fallback while anyone's `status.json` predates it. The next-check countdown reads
  `status.json`'s `next_check_at` directly (see `poller.md`):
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
    `src/info_kierowca_notifier/notifier.py`'s hit filter — see its own bullet in `poller.md` — this file only decides what gets
    submitted, not what it does downstream.
  - "Automation" also has two toggles for the experimental
    `auto_select_slot`/`auto_confirm_reschedule` flags documented on `src/info_kierowca_notifier/booking/reschedule.py`
    in `booking-retired-reschedule.md` — both default off in the markup itself (no `on` class), matching the flags' own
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
