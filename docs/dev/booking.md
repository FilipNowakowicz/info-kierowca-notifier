# Booking (the live flow)

Notes for people and agents changing this code. `CLAUDE.md` has the rules that always apply; these are the details and the reasons.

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
  The site replaced the `/cases` "Zmień termin" (change date) flow (`booking-retired-reschedule.md`) with a `/reservation`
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
