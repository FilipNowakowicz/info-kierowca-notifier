# The retired `/cases` reschedule flow

Notes for people and agents changing this code. `CLAUDE.md` has the rules that always apply; these are the details and the reasons.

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
    change immediately — see that function's own bullet in `poller.md` for why this matters alongside the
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
