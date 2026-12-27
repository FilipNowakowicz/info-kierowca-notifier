# Poller, paths, Telegram copy and data snapshots

Notes for people and agents changing this code. `CLAUDE.md` has the rules that always apply; these are the details and the reasons.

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
    date (see the function's own docstring for why, tied to `auto_confirm_reschedule` in `booking.md`). The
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
- `src/info_kierowca_notifier/telegram_transport.py` — optional Telegram copy of every push
  (#132: the contributor's VPS stalls the TLS handshake to ntfy.sh while HTTPS to
  api.telegram.org works). `ntfy_transport.push_ntfy()` sends Telegram first when
  `INFO_KIEROWCA_TELEGRAM_BOT_TOKEN`/`_CHAT_ID` are set (environment only, so the token is never
  in `config.json` or Settings) and counts the push delivered if either channel took it, so
  callers that retry failed pushes don't repeat one that arrived. Telegram buttons take only
  https links, which is why the login push uses `telegram_button` for the `/mobywatel` page. The
  token is in every request URL: outcomes and logs never carry exception text from this module.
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
