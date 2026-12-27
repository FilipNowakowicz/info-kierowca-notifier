#!/usr/bin/env python3
"""Launches a fresh Chrome window pre-authenticated to info-kierowca.pl by
injecting the cookies already saved in session.json — skips the login/QR
step entirely.

Run by hand:

    python -m info_kierowca_notifier.booking.reservation

Uses a dedicated throwaway profile (separate from your regular browsing and
from auth.session's own profile) so it never fights over a
profile lock. Reads only from session.json; nothing but the two
info-kierowca.pl session cookies is sent anywhere, and only to
info-kierowca.pl itself — see browser.cdp's docstring for the
debug-port security note. The one write this file can make is conditional:
with --confirm-reschedule it can submit the verified preliminary reservation
through the portal's own final button.  The resulting Reservations/create
response is observed through CDP without logging its request payload (which
contains PKK/profile data).  The browser is left open for any subsequent
confirmation or payment required by the portal.
"""
import argparse
import json
import re
import os
import select
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from info_kierowca_notifier.browser import cdp as cdp_client
from info_kierowca_notifier.browser.clicking import (
    CLICKABLE_HELPERS_JS,
    sanitize_click_diagnostics,
)
from info_kierowca_notifier.browser.chrome import (
    chrome_debugging_args,
    ensure_private_profile_dir,
    find_chrome,
)
from info_kierowca_notifier import client as http_client
from info_kierowca_notifier import fileio
from info_kierowca_notifier import ntfy_transport
from info_kierowca_notifier.console import configure_output
from info_kierowca_notifier.booking import transaction as rt

from info_kierowca_notifier.paths import (  # noqa: E402
    BOOKING_STANDBY_FILE, BOOKING_TRIGGER_FILE, CATEGORIES_FILE, CONFIG_FILE,
    RESCHEDULE_CONFIRM_COOLDOWN_FILE, SERVICE_MODE, SESSION_FILE, STATE_DIR, WORD_CENTERS_FILE,
)

PROFILE_DIR = STATE_DIR / "chrome-reservation-profile"

# Distinct from pull_session_cookies.py's manual default (9222) and
# auth.session's (9333) so none of the three ever fight over a
# port if run at the same time.
DEFAULT_PORT = 9555
DEFAULT_URL = "https://info-kierowca.pl/reservation"


def consent_cookie():
    """A pre-accepted CookieScriptConsent value, shaped like what the site's
    own consent banner (a CookieScript.com widget) writes when you click
    through it — setting this ourselves means the banner never renders,
    instead of you having to dismiss it on every fresh profile.

    Opts in to "necessary" only, matching this project's existing
    minimal-footprint stance — flip action/categories below to "accept" +
    the full category list if you'd rather auto-accept everything.
    """
    payload = {
        "bannershown": 1,
        "action": "reject",
        "consenttime": int(time.time()),
        "categories": "[]",
        "key": str(uuid.uuid4()),
    }
    return json.dumps(payload)


# The two buttons auto-clicked in sequence: the list button that opens the
# "are you sure" modal, then that modal's own confirm button. Both matches
# are deliberately narrow — exact-ish text against just button/link/
# role=button elements, not the login flow's fuzzy multi-target chooser (see
# AUTO_CLICK_TARGETS in auth.session) — because the list page
# also has an "Anuluj" (cancel the booking outright) button close by, and
# CONFIRM_CHANGE_DATE_TEXT is intentionally the longer, more specific phrase
# so it can't also match CHANGE_DATE_TEXT's own button. By default nothing
# past the second click is automated, so picking the actual new date and
# any final confirm past that stays a real click from you. The only
# optional exception is --target-slot (see try_select_target_slot()),
# itself off unless config's experimental auto_select_slot flag is set —
# it selects the matching slot and clicks "Przejdź do podsumowania", landing
# on the "Potwierdź wybrany egzamin" summary modal. A second, separate flag
# (--confirm-reschedule / config's auto_confirm_reschedule, by explicit user
# request as of 2026-07-20, screenshot-confirmed to show the exam type,
# category, date/time, and price with no separate payment step) goes one
# click further and clicks CONFIRM_SUMMARY_TEXT — the one action in this
# whole file that actually submits the reservation change. It requires
# auto_select_slot to also be on, and try_select_target_slot() verifies the
# summary modal's own text matches the intended slot before ever clicking
# it. This is the single highest-stakes click in this project: unlike
# everything before it, it can't be undone by just closing the tab.
CHANGE_DATE_TEXT = "Zmień termin"
CONFIRM_CHANGE_DATE_TEXT = "Zmień termin rezerwacji"
SUMMARY_BUTTON_TEXT = "Przejdź do podsumowania"
CONFIRM_SUMMARY_TEXT = "Potwierdź i przejdź dalej"


def click_text_js(text):
    # Deliberately stricter than auth.session's chooser matching
    # (buttons/links only, shorter text cap) — see the module docstring — but
    # the clickability heuristic itself is the shared one.
    return CLICKABLE_HELPERS_JS + """
(function(text) { return __ikw_clickByText(text, 'button, a, [role="button"]', false, false); })(%s)
""" % json.dumps(text)


def click_date_expansion_header_js(date_str):
    """Click the Angular Material day accordion header for an exact date.

    Live portal DOM (2026-10-11) uses mat-expansion-panel-header[role=button]
    with the date in a child span and aria-expanded as the authoritative state.
    Generated ids such as mat-expansion-panel-header-0 are intentionally ignored.
    """
    return CLICKABLE_HELPERS_JS + r"""
(function(dateStr) {
  var headers = document.querySelectorAll('mat-expansion-panel-header[role="button"]');
  var matches = [];
  for (var i = 0; i < headers.length; i++) {
    var h = headers[i];
    if (__ikw_text(h) !== dateStr) continue;
    if (h.getAttribute('aria-disabled') === 'true') continue;
    var r = h.getBoundingClientRect();
    // The stepper keeps inactive steps in the DOM off-screen horizontally.
    // Accept a day below the fold, but only from the active horizontal panel.
    if (!(r.width > 0 && r.height > 0 && r.right > 0 && r.left < window.innerWidth)) continue;
    matches.push(h);
  }
  if (matches.length !== 1) {
    var out = __ikw_diagnostics(dateStr, '', matches[0] || null,
      matches.length ? 'ambiguous_date_header' : 'date_header_not_found');
    out.matchCount = matches.length;
    return out;
  }
  var h = matches[0];
  var out = __ikw_diagnostics(dateStr, __ikw_text(h), h, 'date_header_found');
  out.ariaExpandedBefore = h.getAttribute('aria-expanded');
  out.ariaControls = h.getAttribute('aria-controls');
  if (out.ariaExpandedBefore === 'true') { out.clicked = true; out.alreadyExpanded = true; return out; }
  h.scrollIntoView({block:'center', inline:'nearest'});
  h.click();
  out.clicked = true;
  return out;
})(%s)
""" % json.dumps(date_str)


def date_expansion_open_js(date_str):
    return r"""
(function(dateStr) {
  var hs = document.querySelectorAll('mat-expansion-panel-header[role="button"]');
  for (var i = 0; i < hs.length; i++) {
    var h = hs[i], r = h.getBoundingClientRect();
    if ((h.textContent || '').trim() === dateStr &&
        r.width > 0 && r.height > 0 && r.right > 0 && r.left < window.innerWidth &&
        h.getAttribute('aria-expanded') === 'true') return true;
  }
  return false;
})(%s)
""" % json.dumps(date_str)


# notifier.py's hit_dicts use the search API's own exam_type values
# ("Theoretical"/"Practice"); these are the labels the reschedule modal
# renders in each slot row (confirmed from screenshots, not live DOM).
EXAM_TYPE_LABELS_PL = {
    "Theoretical": "Egzamin teoretyczny",
    "Practice": "Egzamin praktyczny",
    "TheoreticalWithPractice": "Egzamin łączony (Teoria + Praktyka)",
}

EXAM_TYPE_VALUES = {
    "Theoretical": "Theoretical",
    "Practice": "Practice",
    "TheoreticalWithPractice": "TheoreticalWithPractice",
    # Accept common notifier spellings for a combined search/result.
    "Combined": "TheoreticalWithPractice",
    "Both": "TheoreticalWithPractice",
}


SLOT_CANDIDATE_SELECTOR = (
    'button, a, [role="button"], [role="radio"], [role="row"], '
    'input[type="radio"], label, li, tr, section, article, div, span'
)
# How much text a container may hold and still be treated as "the date group".
# Generous (a day can list many slots) but far short of a whole page, so a
# body-sized wrapper can't pose as the group.
MAX_DATE_GROUP_TEXT = 4000
MAX_SLOT_ROW_TEXT = 300


def select_slot_js(exam_label, time_str, date_str, center=""):
    # Confirmed live 2026-07-28 that the first version of this (querying
    # `input[type="radio"]` and walking up 6 ancestor levels for matching
    # text) failed to select a slot that was visibly present and correctly
    # labeled — the selection circle in this modal isn't necessarily a real
    # `<input type="radio">`, and by user confirmation the whole slot row
    # is clickable, not just the circle. So this no longer looks for a
    # radio element at all: it reuses the same find-the-most-specific-
    # matching-element-then-walk-up-to-a-clickable-ancestor pattern as
    # click_text_js/__ikw_findAndClick (already proven live for the
    # login/Zmień termin click-throughs elsewhere in this project).
    #
    # Rewritten again 2026-08-11 after a security review and a code review
    # independently found the same shape of bug: the match was
    # exam-label + time *anywhere in the document*, so
    #   * a row under a *different* date group could win — the target date was
    #     only ever used to expand a group, never as part of the row match, and
    #     the `t.length <= best[1].length` tie-break preferred the *last* equal
    #     length match in document order, i.e. the later date; and
    #   * the exam centre was never compared at all, even though the hit dict
    #     carries it, so a same date/time/type slot at the wrong centre (in
    #     practice the existing booking's own) selected silently.
    # Both are now structural rather than heuristic: the query is scoped to the
    # subtree of the *smallest visible element containing the target date, the
    # exam label and the time together*, the row must be unambiguous inside
    # that subtree, and any exam centre named within the group must be
    # compatible with the target's. Anything ambiguous returns a diagnostic
    # instead of clicking — selecting nothing is always recoverable (the user
    # picks by hand), selecting the wrong row is not once --confirm-reschedule
    # is on.
    return CLICKABLE_HELPERS_JS + rt.CENTER_HELPERS_JS + """
(function(dateStr, examLabel, timeStr, wantedCenter, maxGroupText, maxRowText, selector) {
  function diag(reason, el, text) {
    var out = __ikw_diagnostics('%s', text || '', el || null, reason);
    out.slot_date = dateStr; out.slot_time = timeStr;
    return out;
  }
  function disjoint(a, b) { return !a.contains(b) && !b.contains(a); }
  function smallest(list) {
    var best = null;
    for (var i = 0; i < list.length; i++) {
      if (!best || __ikw_text(list[i]).length < __ikw_text(best).length) best = list[i];
    }
    return best;
  }
  var all = document.querySelectorAll(selector);
  var groups = [];
  for (var i = 0; i < all.length; i++) {
    var el = all[i];
    if (!__ikw_isVisible(el)) continue;
    var t = __ikw_text(el);
    if (!t || t.length > maxGroupText) continue;
    if (t.indexOf(dateStr) === -1 || t.indexOf(examLabel) === -1 || t.indexOf(timeStr) === -1) continue;
    groups.push(el);
  }
  if (!groups.length) return diag('date_group_not_found');
  var group = smallest(groups);
  for (var g = 0; g < groups.length; g++) {
    if (disjoint(groups[g], group)) return diag('ambiguous_date_group', group, __ikw_text(group));
  }
  // The group itself counts as a candidate row: a date group holding exactly
  // one slot can legitimately be the same element as its row.
  var scoped = [group].concat(Array.prototype.slice.call(group.querySelectorAll(selector)));
  var rows = [];
  for (var j = 0; j < scoped.length; j++) {
    var row = scoped[j];
    if (!__ikw_isVisible(row)) continue;
    var rt_ = __ikw_text(row);
    if (!rt_ || rt_.length > maxRowText) continue;
    if (rt_.indexOf(examLabel) === -1 || rt_.indexOf(timeStr) === -1) continue;
    rows.push(row);
  }
  if (!rows.length) return diag('slot_row_not_found', group, '');

  // Several rows can legitimately have the same date, exam type and time
  // (for example the WORD may offer different examination vehicles at 07:30).
  // auto-select is intentionally defined to choose the FIRST matching slot in
  // the order shown by the portal.  First reduce nested matches to the most
  // specific row candidates, then keep their DOM order and take candidate 0.
  // This does not use the volatile number of free places as a discriminator.
  var leafRows = [];
  for (var r = 0; r < rows.length; r++) {
    var hasMatchingDescendant = false;
    for (var q = 0; q < rows.length; q++) {
      if (q !== r && rows[r].contains(rows[q])) {
        hasMatchingDescendant = true;
        break;
      }
    }
    if (!hasMatchingDescendant) leafRows.push(rows[r]);
  }
  var ordered = leafRows.length ? leafRows : rows;
  ordered.sort(function(a, b) {
    if (a === b) return 0;
    var pos = a.compareDocumentPosition(b);
    if (pos & Node.DOCUMENT_POSITION_FOLLOWING) return -1;
    if (pos & Node.DOCUMENT_POSITION_PRECEDING) return 1;
    return 0;
  });
  var chosen = ordered[0];
  var verdict = __ikw_centerVerdict(__ikw_text(group), wantedCenter);
  if (verdict === 'conflict') return diag('center_conflict', chosen, __ikw_text(chosen));
  var clickable = __ikw_clickableAncestor(chosen);
  if (__ikw_isExcludedControl(chosen, clickable)) return diag('excluded_control', clickable, __ikw_text(chosen));
  var result = diag('clicked', clickable, __ikw_text(chosen));
  result.center_verdict = verdict;
  clickable.click();
  result.clicked = true;
  return result;
})(%s, %s, %s, %s, %s, %s, %s)
""" % (
        "select-slot",
        json.dumps(date_str), json.dumps(exam_label), json.dumps(time_str),
        json.dumps(center or ""), MAX_DATE_GROUP_TEXT, MAX_SLOT_ROW_TEXT,
        json.dumps(SLOT_CANDIDATE_SELECTOR),
    )


def _print_click_result(result):
    print(
        "browser click result "
        f"label={result.get('requested_label')!r} "
        f"matched={result.get('matched_text')!r} "
        f"url={result.get('page_url')!r} host={result.get('page_host')!r} "
        f"tag={result.get('tag')!r} "
        f"id={result.get('element_id')!r} class={result.get('element_class')!r} "
        f"href={result.get('href')!r}"
    )


def _print_abstention(result, seen):
    """Log *why* a fail-closed check refused, once per distinct reason.

    Every check in this file abstains rather than guesses, so without this a
    refusal is indistinguishable from "the page never rendered" in
    RESCHEDULE_LOG_FILE — and telling `ambiguous_date_group` (our matching is
    too loose for this DOM) apart from `center_conflict` (the picker is showing
    a different exam centre than the hit claimed) is the whole point of having
    separate reasons.
    """
    if not isinstance(result, dict):
        return
    reason = result.get("reason")
    if not reason or reason in seen:
        return
    seen.add(reason)
    safe = sanitize_click_diagnostics(result)
    print(
        f"browser check abstained reason={reason!r} "
        f"label={safe.get('requested_label')!r} matched={safe.get('matched_text')!r} "
        f"tag={safe.get('tag')!r} class={safe.get('element_class')!r}"
    )


# Wall-clock time the current booking attempt was decided (the poller's
# dispatch), so the log can say how many seconds each stage took from the hit.
_timing_origin = {"at": None}


def start_timing(origin=None):
    _timing_origin["at"] = origin if origin is not None else time.time()


def timing(stage):
    origin = _timing_origin["at"]
    if origin is not None:
        print(f"RESERVATION_DIAG timing stage={stage} seconds={time.time() - origin:.1f}")


# Pause between polls of the page. The wizard re-renders within a frame or two
# of each click, so a shorter pause is most of the gap between a step being
# ready and the next click. Each poll is one small Runtime.evaluate.
POLL_PAUSE_SECONDS = 0.15


def _poll_until_truthy(host, port, js, timeout=20, target=None, strict=False):
    """Evaluate `js` in the page every POLL_PAUSE_SECONDS until it returns
    truthy or `timeout`s elapse. Shared body of every wait_*/wait_and_click below: this
    SPA renders content asynchronously after navigation or a prior click, so a
    selector often isn't in the DOM on the first frame. Exceptions are
    swallowed and retried (the page may be mid-navigation/render); returns True
    on the first truthy result, False if it never comes.

    Safe to retry precisely because everything routed through here is either
    read-only or idempotent-by-matching. The one click that is neither — the
    final confirm — deliberately does NOT use this function; see
    click_confirm_once().

    strict=True is for the wizard clicks leading up to that final one. Every
    step's "next" button and the final create button share the label
    "Zapisz i przejdź dalej", so retrying a step-3 click whose CDP response was
    lost (the click may well have run) could land on step 4 and create a
    reservation even with auto-confirm off. In strict mode an exception means
    "outcome unknown": stop and return False instead of retrying. Only a
    returned not-clicked result is retried.
    """
    deadline = time.monotonic() + timeout
    reasons_seen = set()
    while time.monotonic() < deadline:
        try:
            result = cdp_client.evaluate_in_page(host, port, js, target=target)
            if result is True or (isinstance(result, dict) and result.get("clicked")):
                if isinstance(result, dict):
                    _print_click_result(sanitize_click_diagnostics(result))
                return True
            _print_abstention(result, reasons_seen)
        except Exception as exc:
            if strict:
                print(f"Click result unknown ({type(exc).__name__}) — not retrying; "
                      "finish this step yourself.")
                return False
        time.sleep(POLL_PAUSE_SECONDS)
    return False


def wait_and_select_slot(host, port, exam_label, time_str, date_str, center="",
                         timeout=20, target=None):
    """Same polling shape as wait_and_click(), for select_slot_js() instead —
    the matching slot row may not be in the DOM yet right after the date
    group is expanded."""
    return _poll_until_truthy(
        host, port, select_slot_js(exam_label, time_str, date_str, center), timeout, target,
        strict=True,
    )


def click_enabled_button_js(text):
    # Angular Material renders the desktop and mobile labels inside the same
    # <button>.  Consequently button.innerText can be e.g.
    # "Zapisz i przejdź dalej Następny arrow_forward", so an exact match
    # against the whole button can never find the visible desktop label.
    # Match the exact text on a descendant label/span first and click its
    # nearest button.  Keep the conservative enabled/visibility checks.
    return CLICKABLE_HELPERS_JS + r"""
(function(text) {
  if (__ikw_pageIsKnownError()) return __ikw_diagnostics(text, '', null, 'known_error_page');
  var nodes = document.querySelectorAll(
    'button .mdc-button__label span, button span.desktop, button span, [role="button"] span'
  );
  var matches = [];
  for (var i = 0; i < nodes.length; i++) {
    var label = nodes[i];
    if (!__ikw_isVisible(label) || __ikw_text(label) !== text) continue;
    var button = label.closest('button, [role="button"]');
    if (!button || !__ikw_isVisible(button)) continue;
    if (button.disabled || button.getAttribute('aria-disabled') === 'true') continue;
    if (__ikw_isExcludedControl(label, button)) continue;
    if (matches.indexOf(button) === -1) matches.push(button);
  }
  if (!matches.length) return __ikw_diagnostics(text, '', null, 'not_found');
  if (matches.length !== 1) return __ikw_diagnostics(text, '', null, 'ambiguous_match');
  var result = __ikw_diagnostics(text, text, matches[0], 'clicked');
  matches[0].click();
  result.clicked = true;
  return result;
})(%s)
""" % json.dumps(text)


def wait_and_click_enabled(host, port, text, timeout=20, target=None, strict=False):
    """Same polling shape as wait_and_click(), for click_enabled_button_js()
    instead — the target button needs a moment to go from disabled to
    enabled after whatever step precedes it completes. See
    _poll_until_truthy() for strict."""
    return _poll_until_truthy(
        host, port, click_enabled_button_js(text), timeout, target, strict=strict
    )


# --- the one non-idempotent click in this project ---------------------------
# CONFIRM_SUMMARY_TEXT submits the reservation change. Every other wait_* here
# polls happily because re-running its JS either finds nothing or clicks the
# same still-present control again harmlessly; this one cannot, and the retry
# loop had a real double-submit hole in it: cdp.cdp_call()'s socket carries a
# 5s timeout, _poll_until_truthy() swallowed *every* exception including
# socket.timeout, and a lost *response* says nothing about whether the JS ran.
# Runtime.evaluate executes synchronously in the page regardless of whether we
# ever read the reply, so a timed-out confirm may well have clicked — and the
# next poll iteration would have clicked it again.
#
# The fix is to make the page itself the record of what happened: the marker is
# set immediately *before* .click() and cleared again only if the click
# demonstrably didn't fire. Because the whole expression runs to completion in
# the page no matter what happens to our socket, "marker present" means exactly
# "a click fired", and it survives the navigation the confirm click is expected
# to cause (sessionStorage is same-origin and outlives a document; the window
# flag is a fallback for contexts where storage throws). A retry therefore only
# ever happens on positive evidence that nothing was clicked yet.
CONFIRM_MARKER_KEY = "__ikw_confirm_click_fired"
CONFIRM_CLICKED = "clicked"
CONFIRM_ALREADY_CLICKED = "already_clicked"
CONFIRM_SWITCHED_OFF = "switched_off"

CONFIRM_MARKER_JS = """
function __ikw_confirmMarker(action) {
  var KEY = %s, stored = null;
  try {
    if (action === 'set') window.sessionStorage.setItem(KEY, String(Date.now()));
    else if (action === 'clear') window.sessionStorage.removeItem(KEY);
    stored = window.sessionStorage.getItem(KEY);
  } catch (e) { stored = null; }
  if (action === 'set') window[KEY] = true;
  else if (action === 'clear') window[KEY] = false;
  return !!stored || !!window[KEY];
}
""" % json.dumps(CONFIRM_MARKER_KEY)


def confirm_marker_js(action):
    """`get` reads the marker, `clear` resets it — both side-effect-free for
    the booking itself, so they are safe to retry however often."""
    return CONFIRM_MARKER_JS + "\n__ikw_confirmMarker(%s)" % json.dumps(action)


def confirm_click_js(text):
    # The stepper keeps every step mounted side-by-side.  On the live summary
    # page the real step-4 submit can be below the viewport while submit
    # buttons belonging to inactive steps sit far off-screen horizontally.
    # __ikw_clickByText(..., requireVisible=True) therefore rejected the real
    # final button.  Use the same proven active-column rule as Krok 1: exact
    # desktop label, rendered size, horizontal intersection; then scroll and
    # single-fire click under the sessionStorage marker.
    return CLICKABLE_HELPERS_JS + CONFIRM_MARKER_JS + r"""
(function(text) {
  if (__ikw_confirmMarker('get')) {
    return __ikw_diagnostics(text, '', null, 'already_clicked');
  }
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  const inActiveColumn = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && Number(cs.opacity) !== 0 &&
           r.width > 0 && r.height > 0 && r.right > 0 && r.left < window.innerWidth;
  };
  const buttons = Array.from(document.querySelectorAll('button[type="submit"]'));
  const matches = buttons.filter(button => {
    if (!inActiveColumn(button)) return false;
    if (button.disabled || button.getAttribute('aria-disabled') === 'true') return false;
    const label = button.querySelector('.mdc-button__label .desktop, span.desktop');
    return label && norm(label.textContent) === text;
  });
  if (matches.length !== 1) {
    const out = __ikw_diagnostics(text, '', matches[0] || null,
      matches.length ? 'ambiguous_final_submit' : 'final_submit_not_found');
    out.matchCount = matches.length;
    return out;
  }
  const button = matches[0];
  const out = __ikw_diagnostics(text, text, button, 'clicked');
  __ikw_confirmMarker('set');
  try {
    button.scrollIntoView({block:'center', inline:'nearest'});
    button.focus({preventScroll:true});
    button.click();
    out.clicked = true;
    return out;
  } catch (e) {
    __ikw_confirmMarker('clear');
    out.clicked = false;
    out.reason = 'final_click_exception';
    return out;
  }
})(%s)
""" % json.dumps(text)




CREATE_ENDPOINT_PATH = "/bknd/exam/api/v1/Reservations/create"


class ReservationCreateObserver:
    """Observe exactly one Reservations/create response on the retained page.

    Starts before the non-idempotent final click.  It records only response
    metadata and the bounded JSON response body; it never records the request
    payload (which contains the PKK/profile number).
    """
    def __init__(self, host, port, target):
        self.host, self.port, self.target = host, port, target
        self._manager = None
        self._sock = None
        self._thread = None
        self._stop = __import__("threading").Event()
        self._done = __import__("threading").Event()
        self.result = None

    def start(self):
        page = cdp_client.get_page_target(self.host, self.port, self.target.id)
        self._manager = cdp_client.cdp_socket(page.websocket_url)
        self._sock = self._manager.__enter__()
        cdp_client.cdp_call(self._sock, 1, "Network.enable", {
            "maxTotalBufferSize": 1024 * 1024,
            "maxResourceBufferSize": 512 * 1024,
        })
        import threading
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    @staticmethod
    def _is_create_url(url):
        try:
            from urllib.parse import urlparse
            parsed = urlparse(str(url or ""))
            return (parsed.hostname or "").lower() == "info-kierowca.pl" and parsed.path == CREATE_ENDPOINT_PATH
        except Exception:
            return False

    def _run(self):
        response = None
        request_id = None
        try:
            while not self._stop.is_set():
                # A quiet page is normal here (the portal thinking about the
                # create), so wait for data first: reading straight away ended
                # the observer at the socket's 5s timeout, before the answer
                # came. In steps, because on Windows stop()'s shutdown() does
                # not wake a blocked read.
                if not select.select([self._sock], [], [], 0.2)[0]:
                    continue
                msg = json.loads(cdp_client.ws_recv_message(self._sock))
                method = msg.get("method", "")
                params = msg.get("params", {})
                if method == "Network.responseReceived":
                    candidate = params.get("response", {})
                    if self._is_create_url(candidate.get("url")):
                        response = candidate
                        request_id = params.get("requestId")
                elif request_id and params.get("requestId") == request_id and method == "Network.loadingFinished":
                    body = ""
                    try:
                        body_result = cdp_client.cdp_call(self._sock, 9001, "Network.getResponseBody", {"requestId": request_id})
                        body = str(body_result.get("body", ""))[:16384]
                    except Exception:
                        body = ""
                    self.result = self._make_result(response or {}, body)
                    self._done.set()
                    return
                elif request_id and params.get("requestId") == request_id and method == "Network.loadingFailed":
                    self.result = {
                        "status": None, "ok": False, "network_error": str(params.get("errorText", ""))[:200],
                        "error_id": "", "error_type": None, "message": "",
                    }
                    self._done.set()
                    return
        except Exception as exc:
            if not self._stop.is_set():
                self.result = {"observer_error": repr(exc)[:300]}
                self._done.set()

    @staticmethod
    def _make_result(response, body):
        status = response.get("status")
        try:
            status = int(status)
        except Exception:
            pass
        out = {"status": status, "ok": isinstance(status, int) and 200 <= status < 300,
               "error_id": "", "error_type": None, "message": ""}
        try:
            payload = json.loads(body) if body else {}
            if isinstance(payload, dict):
                out["error_id"] = str(payload.get("id") or "")[:200]
                out["error_type"] = payload.get("type")
                out["message"] = _safe_portal_message(payload.get("message"))
            # Key names only, never values: the body may carry personal data,
            # and the names are what tells us where the portal puts its
            # payment deadline.
            out["response_keys"] = response_key_names(payload)
            if out["ok"] and isinstance(payload, dict):
                out["reservation_id"] = reservation_id_from_payload(payload)
                out["reservation"] = reservation_status_fields(payload)
            deadline = deadline_from_payload(payload, datetime.now())
            out["payment_deadline"] = deadline.isoformat() if deadline else None
        except Exception:
            pass
        return out

    def wait(self, timeout=10):
        self._done.wait(timeout)
        return self.result

    def stop(self):
        self._stop.set()
        if self._sock:
            try:
                import socket
                self._sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=1)
        if self._manager:
            try:
                self._manager.__exit__(None, None, None)
            except Exception:
                pass
        return self.result


def post_create_status_js():
    """Read-only probe after the one final create click.

    The portal can either advance to step 5 or briefly render a Material
    dialog/snackbar with a server-side refusal.  Keep this probe read-only: it
    must never dismiss a dialog or click anything after the non-idempotent
    create action.
    """
    return r"""
(function() {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && Number(cs.opacity) !== 0 &&
           r.width > 0 && r.height > 0;
  };
  const body = norm(document.body && (document.body.innerText || document.body.textContent));
  const step5 = Array.from(document.querySelectorAll('mat-step-header, [role="tab"], .mat-step-header'))
    .some(el => visible(el) && /Potwierdzenie/i.test(norm(el.textContent)) &&
      (el.getAttribute('aria-selected') === 'true' || /mat-step-header-selected|mat-mdc-tab-active/.test(el.className || '')));
  if (step5 || (/Potwierdzenie/i.test(body) && !/Podsumowanie wstępnej rezerwacji/i.test(body)))
    return {status:'step5_reached', message:''};

  // Prefer transaction-result alerts/banners over persistent site chrome such
  // as the cookie-settings dialog.  The live portal reports reservation-create
  // refusals in a visible alert banner (for example "Rezerwacja nie powiodła
  // się ..."), while the cookie widget may remain aria-modal for the whole
  // session and must not be mistaken for the create result.
  const resultSelectors = [
    '[role="alert"]', '.alert', '.mat-mdc-snack-bar-container',
    'mat-snack-bar-container', '.mat-mdc-simple-snack-bar',
    '.mat-snack-bar-container'
  ];
  const resultNodes = [];
  resultSelectors.forEach(sel => document.querySelectorAll(sel).forEach(el => {
    if (visible(el) && !resultNodes.includes(el)) resultNodes.push(el);
  }));
  const looksLikeCreateResult = text =>
    /rezerwacj|nie powiod|nie uda|b(?:łą|l)d|error|odrzu|PKK|WORD|płatno|platno/i.test(text);
  const resultMessages = resultNodes
    .map(el => norm(el.innerText || el.textContent))
    .filter(text => text && looksLikeCreateResult(text));
  if (resultMessages.length)
    return {status:'portal_message', message:resultMessages.join(' | ')};

  // Some portal banners have no stable ARIA role.  Search small visible
  // elements for unmistakable create-result wording, but never return the
  // entire document body (which could contain unrelated/profile data).
  const candidates = Array.from(document.querySelectorAll('div, section, aside, p, span'))
    .filter(visible)
    .map(el => norm(el.innerText || el.textContent))
    .filter(text => text && text.length <= 1200 && looksLikeCreateResult(text))
    .filter(text => !/USTAWIENIA PLIKÓW COOKIE/i.test(text));
  candidates.sort((a, b) => a.length - b.length);
  if (candidates.length)
    return {status:'portal_message', message:candidates[0]};

  // Dialogs are a fallback only.  Explicitly ignore the persistent cookie
  // settings/consent UI so it cannot mask the actual reservation response.
  const dialogSelectors = [
    '[role="alertdialog"]', '[role="dialog"]', '[aria-modal="true"]',
    'mat-dialog-container', '.mat-mdc-dialog-container'
  ];
  const dialogMessages = [];
  dialogSelectors.forEach(sel => document.querySelectorAll(sel).forEach(el => {
    if (!visible(el)) return;
    const text = norm(el.innerText || el.textContent);
    if (text && !/USTAWIENIA PLIKÓW COOKIE/i.test(text) && looksLikeCreateResult(text))
      dialogMessages.push(text);
  }));
  if (dialogMessages.length)
    return {status:'portal_message', message:dialogMessages.join(' | ')};
  return {status:'pending', message:''};
})()
"""


def _safe_portal_message(text):
    # A portal error normally contains no secrets, but fail closed if it ever
    # echoes a PKK/profile-like long number.
    return re.sub(r"\b\d{10,}\b", "<redacted-number>", str(text or ""))[:1200]


# A created reservation stays unpaid for a limited time before the portal
# releases it. The deadline is taken from the create response or the step-5
# page when either names one; otherwise this window from the create click is
# assumed (the portal's usual 30 minutes, as reported by the user).
PAYMENT_WINDOW_MINUTES = 30
PAYMENT_REMINDER_MINUTES = 10
PAYMENT_URL = "https://info-kierowca.pl/cases"
RESERVATION_URL = "https://info-kierowca.pl/bknd/exam/api/v1/Reservations/{id}"
# A 200 from Reservations/create is not the end of it: on 2026-12-15 the
# portal cancelled a just-created reservation seconds later ("Brak miejsc na
# wybranym egzaminie" - the place had gone), after the bot had already pushed
# "RESERVED - pay by". So the reservation is re-read for about 45 seconds
# before anything is reported or current_slot_date moves.
RESERVATION_STATUS_CHECK_DELAYS = (2, 3, 5, 5, 10, 10, 10)
CANCELLED_STATUS_RE = re.compile(r"cancel|anul|reject|odrzu|expir|wygas", re.IGNORECASE)
RESERVATION_ACTIVE = "active"
RESERVATION_CANCELLED = "cancelled"
RESERVATION_UNVERIFIED = "unverified"


def reservation_id_from_payload(payload):
    """The reservation id from a create/read response, or None."""
    value = payload.get("id") if isinstance(payload, dict) else None
    value = str(value or "").strip()
    return value if re.fullmatch(r"[0-9A-Za-z-]{1,64}", value) else None


def reservation_status_fields(payload):
    """Only the status fields of a reservation: no personal data."""
    if not isinstance(payload, dict):
        return None
    return {
        "status": str(payload.get("status") or "")[:60],
        "statusEnum": payload.get("statusEnum"),
        "cancellationReason": _safe_portal_message(payload.get("cancellationReason")),
    }


def reservation_state(fields):
    """RESERVATION_CANCELLED, RESERVATION_ACTIVE or None (nothing known)."""
    if not isinstance(fields, dict):
        return None
    status = str(fields.get("status") or "")
    if fields.get("cancellationReason") or CANCELLED_STATUS_RE.search(status):
        return RESERVATION_CANCELLED
    if status or fields.get("statusEnum") is not None:
        return RESERVATION_ACTIVE
    return None


def fetch_reservation_status(reservation_id, request=None, session_file=None):
    """Read-only GET of one reservation with the saved session; status fields or None."""
    if not reservation_id:
        return None
    request = request or http_client.do_request
    try:
        session = json.loads((session_file or SESSION_FILE).read_text(encoding="utf-8"))
        status, body, _headers = request(RESERVATION_URL.format(id=reservation_id), session)
        if status != 200:
            return None
        return reservation_status_fields(json.loads(body))
    except Exception:
        return None


def confirm_reservation_state(reservation_id, initial=None, fetch=fetch_reservation_status,
                              sleep=time.sleep, delays=RESERVATION_STATUS_CHECK_DELAYS):
    """Watch a just-created reservation; return (state, cancellation_reason).

    Every delay is waited out even after an "active" read, because the
    cancellation seen live came after the create had already answered 200.
    """
    state = reservation_state(initial)
    if state == RESERVATION_CANCELLED:
        return state, initial.get("cancellationReason") or ""
    seen_active = state == RESERVATION_ACTIVE
    if reservation_id:
        for delay in delays:
            sleep(delay)
            fields = fetch(reservation_id)
            current = reservation_state(fields)
            if current == RESERVATION_CANCELLED:
                return current, fields.get("cancellationReason") or ""
            if current == RESERVATION_ACTIVE:
                seen_active = True
    return (RESERVATION_ACTIVE if seen_active else RESERVATION_UNVERIFIED), ""


def reservation_cancelled_message(exam_label, date_str, time_str, center, reason):
    """Title and body of the push sent when the portal cancels the new reservation."""
    title = "info-kierowca: reservation cancelled by the portal"
    body = (
        f"The portal cancelled {exam_label}, {date_str} at {time_str}, {center} "
        f"right after creating it: {reason or 'no reason given'}. "
        "Nothing to pay. The bot keeps searching."
    )
    return title, body
# A deadline further out than this is not a payment deadline (an exam date,
# a validity period) and is ignored.
_MAX_PAYMENT_WINDOW = timedelta(hours=24)
_DEADLINE_KEY = re.compile(r"pay|płat|plat|expir|deadline|valid|until|due", re.I)


def response_key_names(payload, prefix="", depth=0):
    """Dotted key names of a JSON value, without any of its values."""
    names = []
    if depth > 3:
        return names
    if isinstance(payload, dict):
        for key, value in payload.items():
            name = prefix + str(key)[:40]
            names.append(name)
            names += response_key_names(value, name + ".", depth + 1)
    elif isinstance(payload, list) and payload:
        names += response_key_names(payload[0], prefix + "[].", depth + 1)
    return names[:80]


def _parse_portal_datetime(value):
    """Naive local datetime from an ISO timestamp, or None."""
    if not isinstance(value, str) or not re.match(r"\s*\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # .NET writes up to 7 fractional digits; Python before 3.11 takes 6.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _plausible_deadline(candidate, now):
    return candidate is not None and now < candidate <= now + _MAX_PAYMENT_WINDOW


def deadline_from_payload(payload, now, depth=0):
    """The first near-future timestamp under a payment/expiry-like key."""
    if depth > 3:
        return None
    if isinstance(payload, dict):
        items = payload.items()
    elif isinstance(payload, list):
        items = ((None, value) for value in payload)
    else:
        return None
    for key, value in items:
        if isinstance(key, str) and _DEADLINE_KEY.search(key):
            candidate = _parse_portal_datetime(value)
            if _plausible_deadline(candidate, now):
                return candidate
        if isinstance(value, (dict, list)):
            found = deadline_from_payload(value, now, depth + 1)
            if found:
                return found
    return None


def payment_text_js():
    """Read-only: short page snippets that talk about paying and name a time."""
    return r"""
(function() {
  const body = String(document.body && (document.body.innerText || document.body.textContent) || '')
    .replace(/\s+/g, ' ');
  const re = /(?:opłac|oplac|płatno|platno|zapłac|zaplac)[^!?]{0,160}/gi;
  const out = [];
  let m;
  while ((m = re.exec(body)) && out.length < 5) {
    if (/\d{1,2}:\d{2}|\d+\s*min/i.test(m[0])) out.push(m[0].slice(0, 200));
  }
  return out;
})()
"""


def deadline_from_page_text(snippets, now):
    """A payment deadline named in step-5 text, or None."""
    for snippet in snippets or ():
        text = str(snippet)
        full = re.search(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})\D{0,15}?(\d{1,2}):(\d{2})", text)
        if full:
            day, month, year, hour, minute = (int(part) for part in full.groups())
            try:
                candidate = datetime(year, month, day, hour, minute)
            except ValueError:
                candidate = None
            if _plausible_deadline(candidate, now):
                return candidate
        minutes = re.search(r"(\d{1,4})\s*min", text, re.I)
        if minutes and 1 <= int(minutes.group(1)) <= _MAX_PAYMENT_WINDOW.total_seconds() // 60:
            return now + timedelta(minutes=int(minutes.group(1)))
        clock = re.search(r"\b(?:do|przed)\s+(?:godz(?:iny)?\.?\s*)?(\d{1,2}):(\d{2})", text, re.I)
        if clock and int(clock.group(1)) < 24 and int(clock.group(2)) < 60:
            candidate = now.replace(hour=int(clock.group(1)), minute=int(clock.group(2)),
                                    second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)
            if _plausible_deadline(candidate, now):
                return candidate
    return None


def resolve_payment_deadline(api_result, page_snippets, created_at):
    """Return (deadline, source): portal_api, portal_page or assumed."""
    raw = api_result.get("payment_deadline") if isinstance(api_result, dict) else None
    from_api = _parse_portal_datetime(raw) if raw else None
    if _plausible_deadline(from_api, created_at):
        return from_api, "portal_api"
    from_page = deadline_from_page_text(page_snippets, created_at)
    if from_page:
        return from_page, "portal_page"
    return created_at + timedelta(minutes=PAYMENT_WINDOW_MINUTES), "assumed"


def read_payment_text(host, port, target=None):
    """Best-effort: payment snippets from the open page, [] on any failure."""
    try:
        result = cdp_client.evaluate_in_page(host, port, payment_text_js(), target=target)
    except Exception:
        return []
    return [str(item)[:200] for item in result] if isinstance(result, list) else []


def reservation_created_message(exam_label, date_str, time_str, center, deadline, source,
                                now, ui_confirmed=True, status_verified=True):
    """Title and body of the "reserved, pay by ..." push."""
    minutes_left = max(0, int((deadline - now).total_seconds() // 60))
    title = f"info-kierowca: RESERVED - pay by {deadline:%H:%M}"
    lines = [
        f"Reserved: {exam_label}, {date_str} at {time_str}, {center}.",
        f"Pay by {deadline:%H:%M} ({minutes_left} min left), "
        "otherwise the portal releases the reservation.",
    ]
    if source == "assumed":
        lines.append(f"The portal named no deadline; {PAYMENT_WINDOW_MINUTES} min from booking assumed.")
    if not ui_confirmed:
        lines.append("The portal accepted it, but the confirmation screen was not seen: check it.")
    if not status_verified:
        lines.append("Its status could not be read back from the portal: check it on info-kierowca.pl.")
    lines.append("Pay in the open browser or on info-kierowca.pl. "
                 "Your previous booking is not cancelled.")
    return title, "\n".join(lines)


def remind_before_deadline(topic, deadline, exam_label, date_str, time_str,
                           sleep=time.sleep, now=datetime.now, still_active=None):
    """Sleep until shortly before the deadline, then push one reminder.

    Runs in the detached helper after the reservation exists; nothing else
    waits on it. ``still_active`` (optional) re-reads the reservation first:
    no "pay" reminder for one the portal has cancelled meanwhile. Returns
    whether a reminder was sent.
    """
    wait = (deadline - timedelta(minutes=PAYMENT_REMINDER_MINUTES) - now()).total_seconds()
    if wait <= 0:
        return False
    print(f"Payment reminder scheduled for {deadline - timedelta(minutes=PAYMENT_REMINDER_MINUTES):%H:%M}.")
    sleep(wait)
    if still_active is not None and not still_active():
        print("RESERVATION_DIAG reminder=skipped_reservation_cancelled")
        return False
    push_ntfy(
        topic,
        f"info-kierowca: {PAYMENT_REMINDER_MINUTES} min left to pay",
        f"The reservation {exam_label}, {date_str} at {time_str} is released at "
        f"{deadline:%H:%M} unless it is paid. Ignore this if you have paid already.",
        priority="high",
        click=PAYMENT_URL,
    )
    return True


def observe_post_create(host, port, timeout=10, target=None):
    """Observe, but never interact with, the portal after create was clicked."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            result = cdp_client.evaluate_in_page(host, port, post_create_status_js(), target=target)
            if isinstance(result, dict):
                last = result
                status = result.get("status")
                if status in ("step5_reached", "portal_message"):
                    return result
        except Exception:
            pass
        time.sleep(0.25)
    return last or {"status": "unknown", "message": ""}

def reset_confirm_marker(host, port, target=None, evaluate=None):
    """Clear the marker before the confirm phase starts.

    A fresh CDP page target starts with empty sessionStorage, so this is
    belt-and-braces — but a marker left over from anything else would be read
    as "a confirm click already fired" and would make this run skip its own
    submit and report UNKNOWN. Best-effort: if the clear itself fails we keep
    going, and the worst case is that same fail-closed skip.
    """
    evaluate = evaluate or cdp_client.evaluate_in_page
    try:
        evaluate(host, port, confirm_marker_js("clear"), target=target)
        return True
    except Exception as e:
        print(f"Couldn't reset the confirm-click marker ({e!r}); continuing.")
        return False


def click_confirm_once(host, port, text, timeout=20, target=None,
                       evaluate=None, sleep=None, monotonic=None, still_wanted=None):
    """Click CONFIRM_SUMMARY_TEXT at most once, ever.

    Returns CONFIRM_CLICKED (we saw the click land), CONFIRM_ALREADY_CLICKED (a
    click fired but its response was lost — treat the submit as attempted and
    verify rather than retry), or None (never clicked; nothing was submitted).
    ``still_wanted`` is asked right before every click; when it says no, the
    result is CONFIRM_SWITCHED_OFF and nothing was submitted either.
    The clock/evaluate/sleep hooks exist so the retry logic can be tested
    without a browser.
    """
    evaluate = evaluate or cdp_client.evaluate_in_page
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    deadline = monotonic() + timeout
    reasons_seen = set()
    last_result = None
    click_unread = False
    while monotonic() < deadline:
        try:
            already = evaluate(host, port, confirm_marker_js("get"), target=target)
        except Exception:
            # Read-only probe: a failure here tells us nothing, and retrying it
            # cannot submit anything. Never fall through to a click on it.
            sleep(0.5)
            continue
        if already:
            return CONFIRM_ALREADY_CLICKED
        if still_wanted is not None and not still_wanted():
            return CONFIRM_SWITCHED_OFF
        click_unread = False
        try:
            result = evaluate(host, port, confirm_click_js(text), target=target)
        except Exception:
            # The click JS may or may not have run. Only the marker knows, and
            # the next iteration's probe is what reads it.
            click_unread = True
            sleep(0.5)
            continue
        if isinstance(result, dict) and result.get("clicked"):
            _print_click_result(sanitize_click_diagnostics(result))
            return CONFIRM_CLICKED
        # A summary-step button can briefly be absent while Angular settles.
        # Keep transient abstentions quiet; if the whole timeout expires, emit
        # one final diagnostic instead of a misleading stream of not-found
        # messages immediately before a successful click.
        last_result = result
        sleep(0.5)
    if click_unread:
        # Time ran out right after a click with no reply. Unless the page now
        # says it never fired, never report that as "nothing submitted".
        try:
            fired = evaluate(host, port, confirm_marker_js("get"), target=target)
        except Exception:
            fired = True
        if fired:
            return CONFIRM_ALREADY_CLICKED
    _print_abstention(last_result, reasons_seen)
    return None


MODAL_SELECTOR = '[role="dialog"], [aria-modal="true"], dialog'


def verify_summary_js(date_str, time_str, exam_label, center=""):
    """The summary-modal check, scoped to the modal itself.

    Until 2026-08-11 this read `document.body`'s entire visible text, which
    made it far weaker than its own docstring claimed: the date-picker page is
    still mounted *behind* the modal, already showing the date group that
    select_slot_js() expanded, so the expected "date, time" and exam label
    could all be satisfied by the page behind the modal even when the modal
    itself showed a different slot — precisely the case this check exists to
    catch. It now finds the visible modal container (the same selector
    transaction.PAGE_SNAPSHOT_JS already records as `dialogs`) and reads only
    that subtree, and it additionally requires the exam centre to check out:

      * conflict (a different centre named in the modal, or on the page when
        the modal names none) -> refuse;
      * unknown (no centre named anywhere) -> also refuse, because this is the
        last gate before an irreversible submit and "the page never told us
        which centre this is" is not evidence that it is the right one.

    No modal, or more than one plausible modal, likewise refuses. Every one of
    those refusals is recoverable — the user confirms by hand — while a false
    positive here submits a real reservation change.
    """
    expected_datetime = f"{date_str}, {time_str}"
    return CLICKABLE_HELPERS_JS + rt.CENTER_HELPERS_JS + """
(function(expectedDateTime, examLabel, wantedCenter, modalSelector) {
  function diag(reason, el, text) { return __ikw_diagnostics('%s', text || '', el || null, reason); }
  var nodes = document.querySelectorAll(modalSelector), modals = [];
  for (var i = 0; i < nodes.length; i++) {
    if (__ikw_isVisible(nodes[i]) && __ikw_text(nodes[i])) modals.push(nodes[i]);
  }
  if (!modals.length) return diag('summary_modal_not_found');
  var matching = [];
  for (var m = 0; m < modals.length; m++) {
    var text = __ikw_text(modals[m]);
    if (text.indexOf(expectedDateTime) !== -1 && text.indexOf(examLabel) !== -1) matching.push(modals[m]);
  }
  if (!matching.length) return diag('summary_mismatch', modals[0], __ikw_text(modals[0]));
  var outermost = matching[0];
  for (var n = 1; n < matching.length; n++) {
    if (matching[n].contains(outermost)) outermost = matching[n];
    else if (!outermost.contains(matching[n])) return diag('ambiguous_summary_modal', outermost, '');
  }
  var modalText = __ikw_text(outermost);
  var verdict = __ikw_centerVerdict(modalText, wantedCenter);
  // The modal may legitimately not repeat the centre; the page it sits on
  // belongs to one specific booking, so it is the next best evidence.
  if (verdict === 'unknown') verdict = __ikw_centerVerdict(__ikw_text(document.body), wantedCenter);
  if (verdict !== 'match') return diag('center_' + verdict, outermost, '');
  return true;
})(%s, %s, %s, %s)
""" % (
        "verify-summary",
        json.dumps(expected_datetime), json.dumps(exam_label),
        json.dumps(center or ""), json.dumps(MODAL_SELECTOR),
    )


def wait_and_verify_summary(host, port, date_str, time_str, exam_label, center="",
                            timeout=10, target=None):
    """Safety check run before CONFIRM_SUMMARY_TEXT is ever clicked: does the
    summary modal's own visible text actually show the date, time, exam type
    and exam centre we intended to select? This is the one guard against
    select_slot_js() having matched the wrong row before a real reservation
    change gets submitted — unlike every earlier step in this flow, that click
    can't be undone by just closing the tab. See verify_summary_js() for what
    each refusal means.
    """
    return _poll_until_truthy(
        host, port, verify_summary_js(date_str, time_str, exam_label, center), timeout, target
    )


def read_config():
    """Best-effort read of config.json — {} on any failure (missing file,
    bad JSON), so callers needing just one optional value (e.g. ntfy_topic)
    can treat a missing/unreadable config the same as an empty one, rather
    than every caller needing its own try/except. NOT used by
    update_current_slot_date() below — that read must raise on failure so
    its own except block can skip the write instead of silently clobbering
    config.json with a near-empty dict.
    """
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def push_ntfy(topic, title, message, priority="default", click=None, alarm=False):
    """Send a plain ntfy notification through the shared safe transport.

    Used only for the handful of outcomes in try_select_target_slot() tied
    to auto_confirm_reschedule actually attempting or completing the final
    submit click — not for the earlier, lower-stakes auto_select_slot
    steps, which already got their own "slot found" push before the
    browser ever opened and whose own failures are logged but not worth a
    second, separate alert.
    """
    outcome = ntfy_transport.push_ntfy(topic, title, message, priority=priority, click=click, alarm=alarm)
    if not outcome.ok:
        print("Couldn't send push notification (reason={}).".format(outcome.kind))
    return outcome


def update_current_slot_date(new_date_iso):
    """Best-effort: after wait_and_verify_booking() confirms the reschedule
    actually went through, update config.json's current_slot_date to the
    newly-booked date — so notifier.is_urgent()'s very next comparison
    reflects the change immediately. Without this, current_slot_date would
    stay on the old (later) date until the user updated Settings by hand,
    and every check in between could treat the slot we just booked into —
    or anything else on the same stale side of the old cutoff — as still
    urgent, potentially re-triggering auto_confirm_reschedule on a booking
    that's already been moved.

    Reimplements notifier.save_json()'s atomic-write/chmod pattern rather
    than importing notifier: notifier.py imports this module at module
    level (OPEN_BROWSER_PORT = open_logged_in_browser.DEFAULT_PORT), so
    importing notifier back here would be circular.

    Deliberately only ever overwrites this one key, not the whole config —
    this runs in a detached subprocess launched well after notifier.py read
    its own config for this cycle, so the file on disk may have picked up
    unrelated Settings changes (e.g. a poll-interval edit) since; a
    read-modify-write of just current_slot_date preserves those instead of
    clobbering them with whatever this process's own inputs were built
    from.
    """
    try:
        with fileio.exclusive(CONFIG_FILE):  # Settings saves take it too
            config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            config["current_slot_date"] = new_date_iso
            write_private_json(CONFIG_FILE, config, durable=True)
        print(f"Updated current_slot_date to {new_date_iso} in config.json.")
        return True
    except Exception as e:
        print(
            f"Booking confirmed, but couldn't update current_slot_date automatically ({e!r}) "
            "— update 'Date of your current booked slot' in Settings yourself."
        )
        return False


def auto_confirm_enabled():
    """Whether auto-confirm is on in config.json right now; an unreadable file is a no."""
    return bool(read_config().get("auto_confirm_reschedule"))


def turn_off_auto_confirm():
    """Switch auto_confirm_reschedule off in config.json; whether it is off now.

    For a create request whose outcome is unknown: the reservation may exist,
    and the 15-minute gate alone would let the next hit create a second one.
    Only the user can tell, by looking at the portal, so booking stays off
    until they turn it back on in Settings. The unresolved gate file is what
    stops the booking (see unresolved_booking()); this makes the switch in
    Settings show it, so a failure here is not a way around the stop. Like
    update_current_slot_date(), this changes one key and keeps any other edit
    made meanwhile. Settings clears the gate under the same lock, so a user who
    has just turned auto-confirm back on is not overruled.
    """
    try:
        with fileio.exclusive(CONFIG_FILE):
            config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if config.get("auto_confirm_reschedule") and unresolved_booking():
                config["auto_confirm_reschedule"] = False
                write_private_json(CONFIG_FILE, config)
        return not config.get("auto_confirm_reschedule")
    except Exception as e:
        print(f"Couldn't switch auto-confirm off in config.json ({e!r}).")
        return False


def create_was_refused(api_result):
    """Whether the portal clearly refused the create request.

    Only a 4xx says that nothing was booked. A 5xx or a 408 can come from a
    proxy that gave up while the portal was still creating the reservation,
    and after a 401 the page may renew the session and send the request again.
    """
    status = api_result.get("status") if isinstance(api_result, dict) else None
    return isinstance(status, int) and 400 <= status < 500 and status not in (401, 408)


def booking_stopped_lines(switched_off):
    """What the user has to do before the app books again on its own."""
    line = ("Then turn \"Auto-confirm the reservation\" back on in Settings: "
            "until you do, the app books nothing on its own.")
    if not switched_off:
        line += " If it still shows as on, turn it off, save, and turn it on again."
    return line


def unknown_outcome_message(slot, detail, switched_off):
    """Title and body of the push for a create request without a clear answer."""
    title = "info-kierowca: booking outcome unknown - check now"
    lines = [
        f"The app tried to book {slot}, "
        f"but got no clear answer ({detail}). The reservation may exist.",
        "Check your reservations on info-kierowca.pl. If it is there, pay for it in time "
        "or the portal releases it.",
    ]
    lines.append(
        ("Auto-confirm is switched off" if switched_off else "Automatic booking is stopped")
        + " so nothing is booked twice. If the reservation exists, first set your current "
        "exam date in Settings to the new one. " + booking_stopped_lines(switched_off))
    return title, "\n".join(lines)


def date_not_saved_line(date_str, switched_off):
    """For a created reservation whose date config.json does not have."""
    return (
        f"The app could not save the new exam date, so "
        f"{'auto-confirm is switched off' if switched_off else 'automatic booking is stopped'}. "
        f"Set your current exam date in Settings to {date_str} first. "
        + booking_stopped_lines(switched_off)
    )


def write_private_json(path, payload, durable=False):
    """Atomic replace via a temp file that is owner-only from the moment it
    exists.

    The previous shape here (`tmp.write_text(...)` then `chmod` on the final
    path) left two windows open: the temp file was created with whatever the
    process umask allowed — 0644 on a typical desktop — and it held the entire
    contents of config.json (PKK number, centres, ntfy topic) for as long as
    the write took, world-readable on a multi-user box. os.open() with an
    explicit mode closes both, the same way transaction.DiagnosticRecorder.save()
    already does for its trace files. The trailing chmod stays for the case
    where `path` already existed with looser permissions. The thread id keeps
    the poller and a Settings request, which share a process, off each other's
    temp file. durable=True returns only once a power cut can't undo the write.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, indent=2))
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        fileio.replace(tmp, path)
        if durable:
            fileio.sync_directory(path.parent)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if os.name == "posix":
        path.chmod(0o600)
    return path


# Gate outcomes after which a reservation may exist that config.json does not
# know about. PENDING and CREATE_CLICKED are written around the create click
# and replaced as soon as the outcome is known, so one that stays means the
# helper died in between (a shutdown, a container restart, a crash).
_GATE_IN_FLIGHT = ("PENDING", "CREATE_CLICKED")
_GATE_STOPPED = ("UNKNOWN", "DATE_NOT_SAVED")
_GATE_DAMAGED = "DAMAGED"  # never written: the file is there but makes no sense
# Longer than a live helper can need from the click to its outcome (about 4.5
# minutes with every timeout used up), and well inside the 15-minute gate.
HELPER_FINISH_SECONDS = 420


def unresolved_booking():
    """The gate file's content if the last create click has no settled outcome.

    booking.launch does not arm another confirm while this is set, however old
    it is. clear_unresolved_booking() ends it. An in-flight outcome without a
    "slot" is from 2.8.0 or older and doesn't count: those versions also left
    CREATE_CLICKED after a plain refusal and PENDING when the button was never
    clicked. Raises OSError if the file exists but can't be read, which proves
    nothing.
    """
    try:
        raw = RESCHEDULE_CONFIRM_COOLDOWN_FILE.read_text(encoding="utf-8").strip()
        if raw and not raw.startswith("{"):
            datetime.fromisoformat(raw)  # all that the oldest versions wrote
            return None
        gate = json.loads(raw)
        outcome = gate["outcome"]
        datetime.fromisoformat(gate["attempted_at"])
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError):
        return {"outcome": _GATE_DAMAGED}
    if outcome in _GATE_STOPPED or (outcome in _GATE_IN_FLIGHT and gate.get("slot")):
        return gate
    return None


def _move_gate(expected, **changes):
    """Change an unresolved gate that is still in one of the `expected`
    outcomes; the new content, or None if somebody else has settled it."""
    with fileio.exclusive(RESCHEDULE_CONFIRM_COOLDOWN_FILE):
        gate = unresolved_booking()
        if gate is None or gate["outcome"] not in expected:
            return None
        gate = {"attempted_at": datetime.now(timezone.utc).isoformat(), **gate, **changes}
        write_private_json(RESCHEDULE_CONFIRM_COOLDOWN_FILE, gate, durable=True)
        return gate


def clear_unresolved_booking():
    """The user has checked the portal and turned auto-confirm back on.

    Keeps the attempt's time, so its 15-minute gate still runs out normally.
    A click that has not been reported to the user yet is left alone. Raises
    OSError if the file can't be written.
    """
    _move_gate((*_GATE_STOPPED, _GATE_DAMAGED), outcome="CHECKED_BY_USER")


def _mark_reported():
    """Don't push this one again. Best-effort: a repeated push does no harm."""
    try:
        _move_gate(_GATE_STOPPED, reported=True)
    except OSError as e:
        print(f"Couldn't note that the unclear booking was reported ({e!r}).")


def report_unresolved_booking(helpers_gone=False):
    """Tell the user about a create click nobody has settled; True if one is open.

    Called by the notifier before every poll, so it also covers a helper that
    died with the app or the container, a push that failed, and a config.json
    that could not be written when the helper tried. ``helpers_gone`` says that
    no helper can be running, so there is nothing to wait for.
    """
    gate = unresolved_booking()
    if gate is None:
        return False
    if gate["outcome"] in _GATE_IN_FLIGHT:
        try:
            age = time.time() - datetime.fromisoformat(gate["attempted_at"]).timestamp()
        except (KeyError, TypeError, ValueError):
            age = None
        if not helpers_gone and age is not None and 0 <= age < HELPER_FINISH_SECONDS:
            return True  # its helper may still be working on it
        gate = _move_gate(_GATE_IN_FLIGHT, outcome="UNKNOWN",
                          detail="the app stopped before it saw the answer")
    elif gate["outcome"] == _GATE_DAMAGED:
        gate = _move_gate((_GATE_DAMAGED,), outcome="UNKNOWN",
                          detail="its record of the last attempt is damaged")
    if gate is None:
        return False  # settled a moment ago
    switched_off = not auto_confirm_enabled() or turn_off_auto_confirm()
    if gate.get("reported"):
        return True
    if gate["outcome"] == "DATE_NOT_SAVED":
        title = "info-kierowca: RESERVED - pay in time"
        body = (f"Reserved: {gate['slot']}. Pay on info-kierowca.pl in time or the portal releases it.\n"
                + date_not_saved_line(gate.get("date", "the new one"), switched_off))
    else:
        title, body = unknown_outcome_message(
            gate.get("slot") or "an exam slot", gate.get("detail") or "no answer was seen", switched_off)
    if push_ntfy(read_config().get("ntfy_topic"), title, body, priority="urgent", click=PAYMENT_URL).ok:
        _mark_reported()
    return True


def _checked_by_user():
    try:
        gate = json.loads(RESCHEDULE_CONFIRM_COOLDOWN_FILE.read_text(encoding="utf-8"))
        return gate["outcome"] == "CHECKED_BY_USER"
    except (OSError, ValueError, KeyError, TypeError):
        return False


def record_confirm_cooldown(outcome="PENDING", **details):
    """Arm/refresh the 15-minute confirm gate, and say whether it is armed.

    Returns True only when the file is actually on disk with the new
    timestamp. It used to swallow every failure (`except Exception: pass`),
    which meant a read-only or full state dir silently removed the one gate
    standing between an uncertain confirm attempt and the next poll cycle
    attempting another one — with nothing anywhere to notice. Callers now
    decide: booking.launch.trigger_open_browser() withholds --confirm-reschedule
    entirely if it can't arm the gate, and try_select_target_slot() refuses to
    click submit for the same reason.
    """
    try:
        payload = {"attempted_at": datetime.now(timezone.utc).isoformat(), "outcome": outcome, **details}
        with fileio.exclusive(RESCHEDULE_CONFIRM_COOLDOWN_FILE):
            if outcome in ("CREATE_CLICKED", "UNKNOWN") and _checked_by_user():
                return True  # a helper that was very late: the user knows more
            write_private_json(RESCHEDULE_CONFIRM_COOLDOWN_FILE, payload, durable=True)
        return True
    except Exception as e:
        print(
            f"Couldn't write the confirm-reschedule cooldown file ({e!r}) — "
            "the 15-minute gate on repeat confirm attempts is NOT armed."
        )
        return False


def release_confirm_cooldown():
    """Drop the gate booking.launch armed at launch time.

    trigger_open_browser() arms the cooldown *before* spawning this process (a
    ~90s window used to sit between launch and the child's own write, guarded
    only by a port probe that fails open while Chrome is still starting), so a
    run that gives up before ever reaching the submit click would otherwise
    cost 15 minutes of confirm attempts for nothing. Only ever called from
    paths where nothing was submitted; once the marker for the real click goes
    down, the gate stays up regardless of outcome.

    Only a gate still in its launch-time state ("LAUNCHED") is dropped. One
    refreshed right before a submit click ("PENDING", "CREATE_CLICKED", ...)
    belongs to an attempt that may have submitted, possibly another helper
    started by hand, and must stay up for its full 15 minutes.
    """
    try:
        with fileio.exclusive(RESCHEDULE_CONFIRM_COOLDOWN_FILE):
            try:
                raw = RESCHEDULE_CONFIRM_COOLDOWN_FILE.read_text(encoding="utf-8")
            except FileNotFoundError:
                return True
            try:
                outcome = json.loads(raw).get("outcome")
            except (ValueError, AttributeError):
                outcome = None
            if outcome != "LAUNCHED":
                print("Leaving the confirm-reschedule cooldown armed: it belongs to a submit attempt.")
                return False
            fileio.unlink(RESCHEDULE_CONFIRM_COOLDOWN_FILE)
            return True
    except Exception as e:
        print(f"Couldn't clear the confirm-reschedule cooldown file ({e!r}).")
        return False


def target_beats_current_slot(target_dt, config=None):
    """Re-check, right before the submit click, that the slot is still an
    improvement on the booking we hold.

    notifier.run_check() decided this slot was urgent, but that was in another
    process, possibly a minute or more earlier, and this process only ever
    re-read config.json for the ntfy topic. In between: a previous confirm may
    have succeeded while its verification timed out (leaving current_slot_date
    stale then updated late), or the user may have changed the date in Settings
    themselves. Mirrors notifier.is_urgent()'s strict comparison — same
    midnight cutoff, same "strictly earlier date only" rule — deliberately
    rather than importing it, since notifier imports this module.

    Fails closed: an unreadable or absent current_slot_date returns False. We
    cannot show the slot is better, so we do not submit.
    """
    config = read_config() if config is None else config
    raw = config.get("current_slot_date")
    if not raw:
        return False
    try:
        cutoff = datetime.fromisoformat(str(raw)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    except Exception:
        return False
    return target_dt < cutoff


def diagnostic_reference(path):
    """How a diagnostic file is named in an ntfy push.

    Only the file name, never the path: the full path starts with the user's
    home directory, so interpolating it (as this did until 2026-08-11) shipped
    the local OS username to ntfy.sh — a third-party server this project
    otherwise tells only the times of exam slots. Local stdout keeps the full
    path; it goes to RESCHEDULE_LOG_FILE on the user's own machine.
    """
    if not path:
        return "no diagnostic file"
    return f"{os.path.basename(str(path))} (in the reschedule-diagnostics folder)"


def save_diagnostic(recorder):
    """Best-effort recorder.save(); never let it break the outcome handling.

    save() opens with O_EXCL and writes into the state dir, so it can raise on
    a name collision, a full disk, or an unwritable directory. It used to be
    called bare, right after the irreversible submit click — so an exception
    propagated out of try_select_target_slot(), skipping the current_slot_date
    update *and* every push below it, at the exact moment the user most needs
    to be told what just happened to their booking.
    """
    try:
        return recorder.save()
    except Exception as e:
        print(f"Couldn't save the reschedule diagnostic trace ({e!r}).")
        return None


def update_slot_date_for_outcome(outcome, new_date_iso):
    """The sole outcome gate for mutating current_slot_date."""
    if outcome == rt.VERIFIED_SUCCESS:
        update_current_slot_date(new_date_iso)
        return True
    return False


def wait_and_expand_date(host, port, date_str, timeout=20, target=None):
    """Expand one exact live Angular Material date header and verify aria-expanded."""
    deadline = time.monotonic() + timeout
    reasons_seen = set()
    clicked = False
    while time.monotonic() < deadline:
        try:
            if cdp_client.evaluate_in_page(host, port, date_expansion_open_js(date_str), target=target) is True:
                print(f"RESERVATION_DIAG step2 date_expanded={date_str}")
                return True
            if not clicked:
                result = cdp_client.evaluate_in_page(host, port, click_date_expansion_header_js(date_str), target=target)
                if isinstance(result, dict) and result.get("clicked"):
                    safe = sanitize_click_diagnostics(result)
                    print(
                        "RESERVATION_DIAG step2 date_header_click "
                        f"date={date_str!r} matched={safe.get('matched_text')!r} "
                        f"tag={safe.get('tag')!r} class={safe.get('element_class')!r} "
                        f"ariaExpandedBefore={result.get('ariaExpandedBefore')!r} "
                        f"ariaControls={result.get('ariaControls')!r}"
                    )
                    clicked = True
                else:
                    _print_abstention(result, reasons_seen)
        except Exception as exc:
            if 'exception' not in reasons_seen:
                print(f"RESERVATION_DIAG step2 date_header_exception={type(exc).__name__}")
                reasons_seen.add('exception')
        time.sleep(POLL_PAUSE_SECONDS)
    print(f"RESERVATION_DIAG step2 date_expand_timeout={date_str}")
    return False


def wait_and_click(host, port, text, timeout=20, target=None):
    """Poll for an element containing `text` and click it once it renders —
    content on this SPA loads asynchronously after navigation/a previous
    click, so it isn't there on the very first frame. Gives up quietly
    after `timeout`s if it never shows (site copy changed, modal didn't
    open, etc.) — you can still click it yourself, same fallback as the
    login auto-click.
    """
    return _poll_until_truthy(host, port, click_text_js(text), timeout, target)


def click_form_choice_js(text):
    """Click a labelled radio/form choice on the reservation wizard.

    The live portal renders step-1 PKK and WORD-mode choices as labelled
    radio cards, not buttons.  The generic click_text_js() is intentionally
    button-only for high-risk actions, so use this broader helper only for
    harmless step-1 form choices.
    """
    return CLICKABLE_HELPERS_JS + r"""
(function(text) {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLocaleLowerCase('pl-PL');
  const wanted = norm(text);
  const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const candidates = Array.from(document.querySelectorAll(
    'label, [role="radio"], input[type="radio"], button, [role="button"], div'
  )).filter(visible);

  // Prefer the smallest visible element/container whose text contains the
  // requested label.  This avoids clicking a large section containing both
  // radio choices.
  let matches = candidates.filter(el => norm(el.innerText || el.textContent).includes(wanted));
  matches.sort((a, b) => norm(a.innerText || a.textContent).length - norm(b.innerText || b.textContent).length);
  for (const el of matches) {
    let node = el;
    for (let i = 0; node && i < 4; i++, node = node.parentElement) {
      if (!visible(node)) continue;
      if (node.matches('label, [role="radio"], button, [role="button"]')) { node.click(); return {clicked:true}; }
      const radio = node.matches('input[type="radio"]') ? node : node.querySelector('input[type="radio"]');
      if (radio && visible(radio)) { radio.click(); radio.dispatchEvent(new Event('change', {bubbles:true})); return {clicked:true}; }
    }
    el.click();
    return {clicked:true};
  }
  return {clicked:false};
})(%s)
""" % json.dumps(text, ensure_ascii=False)


def wait_and_click_form_choice(host, port, text, timeout=20, target=None):
    return _poll_until_truthy(host, port, click_form_choice_js(text), timeout, target)


def select_radio_by_value_or_text_js(value, text):
    """Prefer a radio carrying the stable backend ID; fall back to visible text."""
    return r"""
(function(value, text) {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLocaleLowerCase('pl-PL');
  const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
  const exact = radios.find(r => String(r.value) === String(value));
  function clickRadio(r) {
    if (!r) return false;
    const id = r.id;
    const label = id ? document.querySelector('label[for="' + CSS.escape(id) + '"]') : null;
    (label || r).click();
    return true;
  }
  if (clickRadio(exact)) return {clicked:true, reason:'radio_value'};
  const wanted = norm(text);
  for (const r of radios) {
    let node = r;
    for (let i=0; node && i<6; i++, node=node.parentElement) {
      if (wanted && norm(node.innerText || node.textContent).includes(wanted)) {
        clickRadio(r); return {clicked:true, reason:'radio_text'};
      }
    }
  }
  return {clicked:false, reason:'radio_not_found'};
})(%s, %s)
""" % (json.dumps(value), json.dumps(text, ensure_ascii=False))


def wait_and_select_radio(host, port, value, text, timeout=15, target=None):
    return _poll_until_truthy(host, port, select_radio_by_value_or_text_js(value, text), timeout, target)



def click_radio_selector_js(name, value):
    """Click one exact native radio by its stable portal name/value pair.

    Angular Material keeps the backend value on the native input.  Dispatch
    input/change after click so Angular sees the same events as a user click.
    """
    return r"""
(function(name, value) {
  const esc = (window.CSS && CSS.escape) ? CSS.escape : (s => String(s).replace(/["\\]/g, '\\$&'));
  const selector = 'input[type="radio"][name="' + esc(String(name)) + '"][value="' + esc(String(value)) + '"]';
  const radio = document.querySelector(selector);
  if (!radio) return {clicked:false, reason:'radio_not_found', selector:selector};
  if (radio.checked) return {clicked:true, reason:'already_checked', selector:selector};
  radio.click();
  radio.dispatchEvent(new Event('input', {bubbles:true}));
  radio.dispatchEvent(new Event('change', {bubbles:true}));
  return {clicked:true, reason:'native_radio', selector:selector, checked:radio.checked};
})(%s, %s)
""" % (json.dumps(str(name)), json.dumps(str(value)))


def wait_and_click_radio_selector(host, port, name, value, timeout=15, target=None):
    return _poll_until_truthy(
        host, port, click_radio_selector_js(name, value), timeout, target
    )


def exam_type_value(exam_type):
    return EXAM_TYPE_VALUES.get(str(exam_type or "").strip(), str(exam_type or "").strip())


def wait_and_select_exam_type(host, port, exam_type, timeout=15, target=None):
    """Select the live step-2 exam type by its stable Angular radio value.

    The group name is generated, so only the backend value is treated as
    stable: Theoretical, Practice, or TheoreticalWithPractice.
    """
    value = exam_type_value(exam_type)
    js = r"""
(function(value) {
  const esc = (window.CSS && CSS.escape) ? CSS.escape : (s => String(s).replace(/["\\]/g, '\\$&'));
  const radio = document.querySelector('input[type="radio"][value="' + esc(String(value)) + '"]');
  if (!radio) return {clicked:false, reason:'exam_type_not_found', value:value};
  if (radio.checked) return {clicked:true, reason:'already_checked', value:value};
  radio.click();
  radio.dispatchEvent(new Event('input', {bubbles:true}));
  radio.dispatchEvent(new Event('change', {bubbles:true}));
  return {clicked:true, reason:'exam_type_radio', value:value, checked:radio.checked};
})(%s)
""" % json.dumps(value)
    return _poll_until_truthy(host, port, js, timeout, target)



def _center_key(name):
    """A centre name as the page scripts' norm() sees it."""
    return " ".join(str(name or "").split()).lower()


def other_center_names(word_name):
    """Every known centre except `word_name`, as _center_key()s."""
    try:
        centers = json.loads(WORD_CENTERS_FILE.read_text(encoding="utf-8"))
        names = {_center_key(center.get("name")) for center in centers}
    except (OSError, ValueError, AttributeError, TypeError):
        return []
    return sorted(names - {"", _center_key(word_name)})


def longer_center_names(word_name):
    """Known centres whose name contains this one: "WORD Radom" is also the
    start of "WORD Radom M/E Grójec", a different town. Longest first."""
    wanted = _center_key(word_name)
    return sorted((name for name in other_center_names(word_name) if wanted and wanted in name),
                  key=len, reverse=True)


def select_word_search_js(word_name):
    """Use the live WORD search combobox to expose a centre not present in the
    initial five nearby cards.

    The Angular control has stable id ``word-input``.  Choose the dropdown
    option matching the target WORD name; afterwards the normal WORD radio
    carrying organizationId can be selected exactly.
    """
    return r"""
(function(wordName, longerNames, otherNames) {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLocaleLowerCase('pl-PL');
  const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const wanted = norm(wordName);

  // If the dropdown is open, prefer an exact name; otherwise allow the portal
  // option to contain the configured name (for minor presentation suffixes),
  // but never one that names another known centre.
  const options = Array.from(document.querySelectorAll(
    '[role="option"], mat-option, li, [class*="option"], [class*="Option"]'
  )).filter(visible);
  let option = options.find(el => norm(el.innerText || el.textContent) === wanted);
  if (!option) {
    option = options.find(el => {
      const txt = norm(el.innerText || el.textContent);
      if (!wanted || !txt || otherNames.includes(txt)) return false;
      if (longerNames.some(name => txt.includes(name))) return false;
      return txt.includes(wanted) || wanted.includes(txt);
    });
  }
  if (option) {
    option.click();
    return {clicked:true, reason:'word_option', text:option.innerText || option.textContent};
  }

  const input = document.querySelector('#word-input');
  if (!input || !visible(input)) return {clicked:false, reason:'word_input_not_found'};

  // Open the Angular autocomplete.  Typing the full WORD name narrows the
  // list and avoids relying on the initial five centres.
  input.focus();
  input.click();
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  setter.call(input, String(wordName || ''));
  input.dispatchEvent(new Event('input', {bubbles:true}));
  input.dispatchEvent(new Event('change', {bubbles:true}));
  return {clicked:false, reason:'word_search_typed'};
})(%s, %s, %s)
""" % (
        json.dumps(str(word_name), ensure_ascii=False),
        json.dumps(longer_center_names(word_name), ensure_ascii=False),
        json.dumps(other_center_names(word_name), ensure_ascii=False),
    )


def wait_and_select_word_search(host, port, word_name, timeout=15, target=None):
    return _poll_until_truthy(
        host, port, select_word_search_js(word_name), timeout, target
    )



def verify_selected_word_js(word_name):
    """Confirm that Angular accepted the WORD autocomplete selection.

    Do not use focus as a signal.  The live portal may leave the caret in
    #word-input after a successful selection.  Acceptance is instead confirmed
    by the input value and, when present, the selected-WORD summary card.
    """
    return r"""
(function(wordName) {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLocaleLowerCase('pl-PL');
  const wanted = norm(wordName);
  const input = document.querySelector('#word-input');
  const inputMatches = !!input && norm(input.value) === wanted;

  // After a successful autocomplete choice the portal renders a selected WORD
  // card above the map.  Match text outside the autocomplete panel as a second
  // independent confirmation of Angular state.
  const candidates = Array.from(document.querySelectorAll('div, section, article, mat-card'));
  const cardMatches = candidates.some(el => {
    const txt = norm(el.innerText || el.textContent);
    if (!txt || !txt.includes(wanted)) return false;
    if (input && el.contains(input)) return false;
    return txt.length < 500;
  });
  return inputMatches && cardMatches;
})(%s)
""" % json.dumps(str(word_name), ensure_ascii=False)
def wait_for_selected_word(host, port, word_name, timeout=8, target=None):
    return _poll_until_truthy(
        host, port, verify_selected_word_js(word_name), timeout, target
    )



def step2_loaded_js():
    """Return true when the wizard has actually advanced to Krok 2.

    Angular Material keeps all wizard panels mounted and its native radio
    inputs are visually hidden inside the rendered radio controls. Therefore
    checking whether the native exam-type input itself is onscreen produces
    false negatives. Detect the active second step plus the onscreen start
    date instead; keep an onscreen Krok-2 heading as an independent fallback.
    """
    return r"""
(function() {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLocaleLowerCase('pl-PL');
  const onscreen = el => {
    if (!el) return false;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || Number(cs.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.right > 0 && r.bottom > 0 &&
           r.left < window.innerWidth && r.top < window.innerHeight;
  };
  const start = document.querySelector('#startDate');
  if (!onscreen(start)) return false;
  const step2Header = document.querySelector('#cdk-stepper-0-label-1');
  const headerActive = !!step2Header && (
    document.activeElement === step2Header ||
    step2Header.getAttribute('aria-selected') === 'true' ||
    step2Header.getAttribute('aria-current') === 'step' ||
    step2Header.classList.contains('mat-step-header-selected')
  );
  if (headerActive) return true;
  const heading = Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,div,span,p'))
    .find(el => onscreen(el) && norm(el.innerText || el.textContent).includes('wybór terminu egzaminu dla'));
  return !!heading;
})()
"""


def step1_diagnostics_js():
    """Return non-sensitive diagnostics for the live Krok 1 form."""
    return r"""
(function() {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  const visible = el => { if (!el) return false; const r=el.getBoundingClientRect(); const cs=getComputedStyle(el); return cs.display!=='none' && cs.visibility!=='hidden' && Number(cs.opacity)!==0 && r.width>0 && r.height>0 && r.right>0 && r.bottom>0 && r.left<window.innerWidth && r.top<window.innerHeight; };
  const radios = (name) => Array.from(document.querySelectorAll(`input[type="radio"][name="${name}"]`))
    .map(x => ({value:x.value, checked:!!x.checked, visible:visible(x), disabled:!!x.disabled}));
  const p = document.querySelector('#profileNumber-input');
  const cat = Array.from(document.querySelectorAll('input')).find(x =>
    String(x.getAttribute('aria-label') || '').toLocaleLowerCase('pl-PL').includes('kategoria'));
  const buttons = Array.from(document.querySelectorAll('button[type="submit"]')).map((b, i) => ({
    i, text:norm(b.innerText || b.textContent), visible:visible(b), disabled:!!b.disabled,
    ariaDisabled:b.getAttribute('aria-disabled'), formNoValidate:!!b.formNoValidate,
    formPresent:!!b.form, formValid:b.form ? b.form.checkValidity() : null,
    rect:(() => { const r=b.getBoundingClientRect(); return [Math.round(r.x),Math.round(r.y),Math.round(r.width),Math.round(r.height)]; })()
  }));
  return {
    activeTag:document.activeElement ? document.activeElement.tagName : null,
    activeId:document.activeElement ? document.activeElement.id : null,
    documentType:radios('documentType'), requestType:radios('requestType'),
    profilePresent:!!p, profileHasValue:!!(p && norm(p.value)), profileFocused:document.activeElement===p,
    categoryHasValue:!!(cat && norm(cat.value)),
    submitButtons:buttons,
    startDatePresent:!!document.querySelector('#startDate'), startDateOnscreen:visible(document.querySelector('#startDate')), viewport:[window.innerWidth,window.innerHeight]
  };
})()
"""


def _diag_step1(host, port, label, target=None):
    try:
        data = cdp_client.evaluate_in_page(host, port, step1_diagnostics_js(), target=target)
        print(f"RESERVATION_DIAG step1 {label}: {json.dumps(data, ensure_ascii=False, sort_keys=True)}")
    except Exception as exc:
        print(f"RESERVATION_DIAG step1 {label}: diagnostic_error={type(exc).__name__}")


def step1_submit_js():
    """Submit Krok 1 through the form that owns the exact live submit button.

    Use the exact live submit button and move focus to it before clicking.
    This mirrors the important part of the manual interaction: leaving the
    Angular autocomplete before its submit handler runs.
    """
    return r"""
(function() {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  // The active Krok-1 panel can be taller than the viewport.  Its submit
  // button is therefore legitimately below the fold (y > innerHeight).
  // Inactive Angular step panels, however, are translated horizontally far
  // outside the viewport.  Distinguish the active panel by horizontal
  // intersection and rendered size, then scroll its button into view.
  const inActiveColumn = el => {
    if (!el) return false;
    const r=el.getBoundingClientRect();
    const cs=getComputedStyle(el);
    return cs.display!=='none' && cs.visibility!=='hidden' && Number(cs.opacity)!==0 &&
           r.width>0 && r.height>0 && r.right>0 && r.left<window.innerWidth;
  };
  const buttons = Array.from(document.querySelectorAll('button[type="submit"]'));
  const matches = buttons.filter(button => {
    if (!inActiveColumn(button)) return false;
    const label = button.querySelector('.mdc-button__label .desktop, span.desktop');
    return label && norm(label.textContent) === 'Zapisz i przejdź dalej';
  });
  if (matches.length !== 1) {
    return {submitted:false, reason:matches.length ? 'ambiguous_submit' : 'submit_not_found',
            matchCount:matches.length};
  }

  const button = matches[0];
  if (button.disabled || button.getAttribute('aria-disabled') === 'true') {
    return {submitted:false, reason:'submit_disabled'};
  }

  // Do not call form.requestSubmit() here.  The live Angular autocomplete can
  // still own focus after its option has been selected.  A real user advances
  // by clicking this button, which first moves focus away from the autocomplete
  // and then runs the button/Angular handlers.  requestSubmit() skips that
  // interaction and can leave Krok 1 on screen even though all values are set.
  button.scrollIntoView({block:'center', inline:'nearest'});
  button.focus({preventScroll:true});
  button.click();
  return {submitted:true, reason:'focused_button_click'};
})()
"""


def wait_and_click_step1_next(host, port, timeout=20, target=None):
    """Submit Krok 1 and require Krok 2 to appear, with diagnostics."""
    deadline = time.monotonic() + timeout
    attempts = 0
    _diag_step1(host, port, "before_submit_loop", target)
    while time.monotonic() < deadline:
        try:
            if cdp_client.evaluate_in_page(host, port, step2_loaded_js(), target=target) is True:
                print("RESERVATION_DIAG step1 step2_detected_before_click")
                return True

            result = cdp_client.evaluate_in_page(host, port, step1_submit_js(), target=target)
            print(f"RESERVATION_DIAG step1 submit_result: {json.dumps(result, ensure_ascii=False, sort_keys=True)}")
            if isinstance(result, dict) and result.get("submitted"):
                attempts += 1
                _diag_step1(host, port, f"after_click_{attempts}", target)
                verify_until = min(deadline, time.monotonic() + 4.0)
                while time.monotonic() < verify_until:
                    try:
                        if cdp_client.evaluate_in_page(host, port, step2_loaded_js(), target=target) is True:
                            print(f"RESERVATION_DIAG step1 step2_detected_after_click={attempts}")
                            return True
                    except Exception as exc:
                        print(f"RESERVATION_DIAG step1 verify_exception={type(exc).__name__}")
                    time.sleep(POLL_PAUSE_SECONDS)
                _diag_step1(host, port, f"verify_timeout_{attempts}", target)
                if attempts >= 3:
                    print("Krok 1 submit was issued but Krok 2 did not render.")
                    return False
            else:
                _diag_step1(host, port, "submit_abstained", target)
                time.sleep(0.5)
        except Exception as exc:
            print(f"RESERVATION_DIAG step1 submit_exception={type(exc).__name__}: {exc}")
            time.sleep(0.5)
    _diag_step1(host, port, "overall_timeout", target)
    return False

def category_code(category_id):
    """Return the portal's visible category code (for example 5 -> ``B``)."""
    try:
        wanted = int(category_id)
        rows = json.loads(CATEGORIES_FILE.read_text(encoding="utf-8"))
        for row in rows:
            if int(row.get("id")) == wanted:
                return str(row.get("code") or "").strip()
    except Exception as exc:
        print(f"Couldn't map category id {category_id!r} ({exc!r}).")
    return ""


def select_category_js(code):
    """Select a category in the live step-1 control.

    The portal currently renders this as a dropdown/combobox after PKK is
    selected.  Support both a native <select> and the custom combobox build.
    Exact visible text is required so category B cannot accidentally match B1
    or B+E.
    """
    return r"""
(function(code) {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLocaleLowerCase('pl-PL');
  const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const wanted = norm(code);

  for (const sel of Array.from(document.querySelectorAll('select')).filter(visible)) {
    const opt = Array.from(sel.options || []).find(o => {
      const t = norm(o.textContent);
      return t === wanted || t.startsWith(wanted + ' ') || t.startsWith(wanted + '—') || t.startsWith(wanted + ' -');
    });
    if (opt) {
      sel.value = opt.value;
      sel.dispatchEvent(new Event('input', {bubbles:true}));
      sel.dispatchEvent(new Event('change', {bubbles:true}));
      return {clicked:true, reason:'native_select'};
    }
  }

  const options = Array.from(document.querySelectorAll('[role="option"], li, [data-value]')).filter(visible);
  const exact = options.find(el => norm(el.innerText || el.textContent) === wanted);
  if (exact) { exact.click(); return {clicked:true, reason:'custom_option'}; }

  const controls = Array.from(document.querySelectorAll('[role="combobox"], button, [aria-haspopup="listbox"], input')).filter(visible);
  for (const el of controls) {
    let node = el;
    for (let i=0; node && i<5; i++, node=node.parentElement) {
      const t = norm(node.innerText || node.textContent);
      if (t.includes('kategoria')) {
        el.click();
        return {clicked:false, reason:'category_dropdown_opened'};
      }
    }
  }
  return {clicked:false, reason:'category_control_not_found'};
})(%s)
""" % json.dumps(code, ensure_ascii=False)


def wait_and_select_category(host, port, code, timeout=15, target=None):
    return _poll_until_truthy(host, port, select_category_js(code), timeout, target)


def select_profile_number_js(profile_number):
    """Select the logged-in PKK profile from the live custom dropdown.

    After choosing the PKK profile type the portal exposes a ``Numer profilu``
    combobox.  Its option text is currently ``<profile_number> — <category>``;
    selecting it also fills the disabled category field, so category must not
    be clicked separately.
    """
    return r"""
(function(profileNumber) {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
  const wanted = String(profileNumber || '').trim();

  // Angular can destroy/recreate the autocomplete overlay while an option
  // click is being processed.  In that case the CDP evaluation that performed
  // the click can lose its execution context even though the selection itself
  // succeeded.  Therefore treat the stable live control value as authoritative
  // completion state on the next poll instead of reopening the combobox forever.
  const selectedInput = document.querySelector('#profileNumber-input');
  if (selectedInput && visible(selectedInput)) {
    const current = norm(selectedInput.value);
    if (current === wanted || current.startsWith(wanted + ' ') || current.startsWith(wanted + '—')) {
      return {clicked:true, reason:'profile_already_selected', value:current};
    }
  }

  // If the list is already open, choose the option whose visible text starts
  // with the exact PKK number.  The suffix is the category (for example — B).
  const options = Array.from(document.querySelectorAll(
    '[role="option"], li, [data-value], [class*="option"], [class*="Option"]'
  )).filter(visible);
  for (const opt of options) {
    const t = norm(opt.innerText || opt.textContent);
    if (t === wanted || t.startsWith(wanted + ' ') || t.startsWith(wanted + '—')) {
      opt.click();
      return {clicked:true, reason:'profile_option'};
    }
  }

  // The live portal exposes a stable input id for this Angular combobox.
  const profileInput = document.querySelector('#profileNumber-input');
  if (profileInput && visible(profileInput)) {
    profileInput.click();
    return {clicked:false, reason:'profile_dropdown_opened_by_id'};
  }

  // Fallback for older builds: open specifically the control belonging to
  // "Numer profilu".  Do not use the category combobox: it is populated
  // automatically after the profile option is chosen.
  const controls = Array.from(document.querySelectorAll(
    '[role="combobox"], [aria-haspopup="listbox"], input, button'
  )).filter(visible);
  for (const el of controls) {
    let node = el;
    for (let i = 0; node && i < 6; i++, node = node.parentElement) {
      const t = norm(node.innerText || node.textContent).toLocaleLowerCase('pl-PL');
      if (t.includes('numer profilu') && !t.includes('wybór numeru profilu i kategorii')) {
        el.click();
        return {clicked:false, reason:'profile_dropdown_opened'};
      }
    }
  }

  // Material UI often keeps the label as a sibling rather than an ancestor.
  // Find the smallest visible container containing "Numer profilu" and click
  // its combobox/input.
  const containers = Array.from(document.querySelectorAll('div, fieldset')).filter(visible)
    .filter(el => norm(el.innerText || el.textContent).toLocaleLowerCase('pl-PL').includes('numer profilu'))
    .sort((a,b) => norm(a.innerText || a.textContent).length - norm(b.innerText || b.textContent).length);
  for (const box of containers) {
    const control = box.querySelector('[role="combobox"], [aria-haspopup="listbox"], input');
    if (control && visible(control)) {
      control.click();
      return {clicked:false, reason:'profile_dropdown_opened'};
    }
  }
  return {clicked:false, reason:'profile_control_not_found'};
})(%s)
""" % json.dumps(str(profile_number), ensure_ascii=False)


def wait_and_select_profile_number(host, port, profile_number, timeout=15, target=None):
    return _poll_until_truthy(
        host, port, select_profile_number_js(profile_number), timeout, target
    )


def page_contains_js(*parts):
    return """
(function(parts) {
  const norm = s => String(s || '').replace(/\\s+/g, ' ').trim().toLocaleLowerCase('pl-PL');
  const text = norm(document.body && (document.body.innerText || document.body.textContent));
  return parts.every(p => text.includes(norm(p)));
})(%s)
""" % json.dumps(list(parts), ensure_ascii=False)


def wait_for_page_text(host, port, *parts, timeout=20, target=None):
    return _poll_until_truthy(host, port, page_contains_js(*parts), timeout, target)


def summary_matches_js(center, *parts):
    """page_contains_js() for `parts`, plus the exam centre by its own name: a
    longer centre name that contains it does not count."""
    return r"""
(function(center, longerNames, parts) {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLocaleLowerCase('pl-PL');
  const text = norm(document.body && (document.body.innerText || document.body.textContent));
  if (!parts.every(p => text.includes(norm(p)))) return false;
  const rest = longerNames.reduce((t, name) => t.split(name).join(' | '), text);
  return rest.includes(norm(center));
})(%s, %s, %s)
""" % (
        json.dumps(center, ensure_ascii=False),
        json.dumps(longer_center_names(center), ensure_ascii=False),
        json.dumps(list(parts), ensure_ascii=False),
    )


def summary_matches_target(host, port, target, page_target=None, timeout=20):
    dt = datetime.fromisoformat(target["datetime"])
    exam_label = EXAM_TYPE_LABELS_PL.get(target["exam_type"], target["exam_type"])
    # Step 4 is a normal page, not the old change-date modal.  Require the
    # page heading plus every identifying field before an irreversible click.
    js = summary_matches_js(
        target.get("word", ""), "Podsumowanie wstępnej rezerwacji",
        dt.strftime("%d/%m/%Y"), dt.strftime("%H:%M"), exam_label,
    )
    return _poll_until_truthy(host, port, js, timeout, page_target)


def _read_target(target_slot_json):
    target = json.loads(target_slot_json)
    for key in ("word", "exam_type", "datetime", "organization_id"):
        if target.get(key) in (None, ""):
            raise ValueError(f"target slot is missing {key}")
    datetime.fromisoformat(target["datetime"])
    return target


def open_reservation_results(host, port, target, page_target=None):
    """Drive the live /reservation wizard to step 2 for one concrete WORD.

    Search mode is intentionally irrelevant here: MultipleCentersExams is a
    discovery mechanism.  Once notifier has a winning hit, reservation always
    uses that hit's concrete WORD and lets the portal issue OneCenterExam.
    """
    if not fill_step1(host, port, target["word"], page_target=page_target):
        return False
    return submit_step1(host, port, target, page_target=page_target)


def fill_step1(host, port, word, page_target=None):
    """Fill Krok 1 (single WORD, the centre, PKK, profile) without submitting.

    Nothing here asks the portal for exam dates: that happens on the Krok 1
    submit (OneCenterExam), which counts against the same ~10 an hour as the
    notifier's own searches. The standby browser therefore stops here and
    only submits once a hit arrives.
    """
    config = read_config()
    category = category_code(config.get("category"))
    if not category:
        print("Missing/unknown category in config — leaving /reservation open.")
        return False

    if not wait_for_page_text(host, port, "Rezerwacja egzaminu", timeout=25, target=page_target):
        print("Reservation wizard did not load.")
        return False

    # Krok 1 — use the live portal's dependency order:
    # 1) SingleWord request type, 2) concrete WORD autocomplete,
    # 3) PKK document type, 4) concrete profile number/category.
    print("RESERVATION_DIAG step1 stage=requestType_start")
    if not wait_and_click_radio_selector(
        host, port, "requestType", "SingleWord", timeout=12, target=page_target
    ):
        print("Couldn't switch to the single-WORD reservation mode (requestType=SingleWord).")
        return False
    print("RESERVATION_DIAG step1 stage=requestType_ok")

    print("RESERVATION_DIAG step1 stage=word_start")
    if not wait_and_select_word_search(
        host, port, word, timeout=18, target=page_target
    ):
        print(f"Couldn't find/select target WORD {word!r} in the WORD search.")
        return False
    print("RESERVATION_DIAG step1 stage=word_ok")
    # A successful autocomplete option click is the completion signal for the
    # WORD field.  Do not wait for #word-input to lose focus or for a second
    # DOM confirmation: the live Angular form legitimately leaves the chosen
    # WORD in the combobox and may keep focus there.  Proceed immediately to
    # the next independent control (PKK).
    print("RESERVATION_DIAG step1 stage=pkk_start")
    if not wait_and_click_radio_selector(
        host, port, "documentType", "Pkk", timeout=12, target=page_target
    ):
        print("Couldn't select the PKK profile type (documentType=Pkk).")
        return False
    print("RESERVATION_DIAG step1 stage=pkk_ok")

    profile_number = str(config.get("profile_number") or "").strip()
    if not profile_number:
        print("Missing profile_number in config — leaving /reservation open.")
        return False
    print("RESERVATION_DIAG step1 stage=profile_start")
    if not wait_and_select_profile_number(host, port, profile_number, timeout=18, target=page_target):
        print("Couldn't select the configured PKK profile number.")
        return False
    print("RESERVATION_DIAG step1 stage=profile_ok")
    _diag_step1(host, port, "after_profile_ok", page_target)
    return True


def submit_step1(host, port, target, page_target=None):
    """Submit a filled Krok 1 and pick the hit's exam type on Krok 2."""
    # Selecting the PKK autocomplete option is the completion signal for the
    # profile field.  The live Angular control legitimately keeps focus in
    # #profileNumber-input after the value and derived category are already
    # populated.  Do not wait for focus loss, an extra category text check, or
    # another DOM transition; proceed directly to the Krok 1 submit.
    print("RESERVATION_DIAG step1 stage=submit_start")
    if not wait_and_click_step1_next(host, port, timeout=20, target=page_target):
        print("Couldn't continue from Krok 1 — Profil i WORD.")
        return False
    print("RESERVATION_DIAG step1 stage=step2_ok")

    exam_value = exam_type_value(target["exam_type"])
    exam_label = EXAM_TYPE_LABELS_PL.get(exam_value, target["exam_type"])
    if not wait_and_select_exam_type(host, port, exam_value, timeout=20, target=page_target):
        print(f"Couldn't select {exam_label!r} ({exam_value}) on the term step.")
        return False
    # Do not overwrite the portal's start date here.  This helper is no longer
    # reproducing the notifier's search; it is opening the concrete WORD that
    # already produced the winning hit.  OneCenterExam shows that centre's
    # available dates and auto-select can expand the target date directly.
    print(f"Reservation results opened for {target['word']} ({exam_label}).")
    return True


SELECT_ABANDONED = None
SELECT_ON_SUMMARY = "summary"
SELECT_SUBMITTED = "submitted"
SELECT_CANCELLED = "cancelled"


def try_select_target_slot(host, port, target_slot_json, confirm=False, page_target=None,
                           baseline_booking=None, baseline_booking_candidates=None):
    """Select the exact live reservation slot and stop at preliminary summary.

    With confirm=True, the only irreversible action is the final click on
    step 4.  The portal itself then issues POST /Reservations/create; this
    helper never constructs or submits that API request directly.

    Returns SELECT_ABANDONED (None) when it gave up before that click, with
    nothing submitted; SELECT_ON_SUMMARY when it stopped on the verified
    summary because confirm was off; SELECT_CANCELLED when the reservation was
    created and the portal cancelled it at once, so nothing is left to pay;
    and SELECT_SUBMITTED for every other outcome once the create click may
    have fired. The standby browser leaves the tab alone for a while after
    SELECT_ON_SUMMARY and SELECT_SUBMITTED.
    """
    def abandon():
        if confirm:
            release_confirm_cooldown()

    try:
        target = _read_target(target_slot_json)
        dt = datetime.fromisoformat(target["datetime"])
    except Exception as exc:
        print(f"Couldn't parse --target-slot ({exc!r}) — pick the slot yourself.")
        abandon(); return

    exam_label = EXAM_TYPE_LABELS_PL.get(target["exam_type"], target["exam_type"])
    date_str, time_str = dt.strftime("%d/%m/%Y"), dt.strftime("%H:%M")
    center = target["word"]
    slot = f"{exam_label}, {date_str} at {time_str}, {center}"
    print(f"Looking for {exam_label} at {time_str} on {date_str} ({center})...")

    if not wait_and_expand_date(host, port, date_str, timeout=20, target=page_target):
        print(f"Couldn't expand {date_str}; pick the slot manually."); abandon(); return
    if not wait_and_select_slot(host, port, exam_label, time_str, date_str, center, target=page_target):
        print("Couldn't select the first matching slot; pick it manually."); abandon(); return

    # Live step 2 renders concrete times with Angular Material checkbox inputs
    # whose generated IDs are unstable. select_slot_js deliberately identifies
    # the exact row structurally by date + exam type + time and clicks that row;
    # do not depend on mat-mdc-checkbox-NNN IDs.
    # Selecting a slot opens "Potwierdź wybrany egzamin".
    if not wait_and_click_enabled(host, port, "Potwierdź i przejdź dalej", timeout=15, target=page_target, strict=True):
        print("Couldn't confirm the selected slot modal."); abandon(); return
    # Back on step 2, the chosen slot is checked; this advances to language.
    if not wait_and_click_enabled(host, port, "Zapisz i przejdź dalej", timeout=15, target=page_target, strict=True):
        print("Couldn't advance from the term step."); abandon(); return
    if not wait_for_page_text(host, port, "Wybór języka egzaminu", timeout=15, target=page_target):
        print("Language step did not appear."); abandon(); return
    # Use the live stable language radio instead of matching visible text.
    if not wait_and_click_radio_selector(
        host, port, "language", "Polish", timeout=8, target=page_target
    ):
        print("Couldn't select Polish on the language step."); abandon(); return
    if not wait_and_click_enabled(host, port, "Zapisz i przejdź dalej", timeout=15, target=page_target, strict=True):
        print("Couldn't advance from the language step."); abandon(); return
    if not summary_matches_target(host, port, target, page_target=page_target, timeout=20):
        print("Preliminary reservation summary did not match the intended slot — stopping.")
        abandon(); return

    print("Reached 'Podsumowanie wstępnej rezerwacji' and verified the intended slot.")
    timing("summary_verified")
    if not confirm:
        print("Auto-select stops here. Nothing has been submitted.")
        return SELECT_ON_SUMMARY

    if not target_beats_current_slot(dt):
        print("Target no longer beats current_slot_date — NOT creating a reservation.")
        abandon(); return
    if not record_confirm_cooldown("PENDING", slot=slot):
        print("Couldn't arm repeat-confirm safety gate — NOT creating a reservation.")
        return

    # This is the sole non-idempotent action.  On the live site this causes
    # POST /bknd/exam/api/v1/Reservations/create and then proceeds to the
    # confirmation/payment flow.  Use the single-fire marker, never a poller.
    reset_confirm_marker(host, port, page_target)
    api_observer = None
    try:
        api_observer = ReservationCreateObserver(host, port, page_target).start()
        print("RESERVATION_DIAG create_observer=armed")
    except Exception as exc:
        print(f"RESERVATION_DIAG create_observer=unavailable error={repr(exc)[:240]}")

    def still_wanted():
        """Settings may have changed since this attempt started."""
        config = read_config()
        return bool(config.get("auto_confirm_reschedule")) and target_beats_current_slot(dt, config)

    timing("create_click")
    result = click_confirm_once(host, port, "Zapisz i przejdź dalej", target=page_target,
                                still_wanted=still_wanted)
    created_at = datetime.now()
    if result in (None, CONFIRM_SWITCHED_OFF):
        if api_observer:
            api_observer.stop()
        record_confirm_cooldown("NOT_CLICKED")
        if result == CONFIRM_SWITCHED_OFF:
            print("Auto-confirm is off now, or the slot no longer beats current_slot_date — "
                  "NOT creating a reservation.")
            return SELECT_ON_SUMMARY
        print("Couldn't click the final reservation-create button automatically.")
        # Most likely nothing fired, but the page is left for a person to
        # look at rather than reset: SELECT_SUBMITTED keeps standby away.
        return SELECT_SUBMITTED
    record_confirm_cooldown("CREATE_CLICKED", slot=slot)
    print("Reservation create was clicked once. Observing the API response and portal without further interaction...")

    api_result = api_observer.wait(timeout=10) if api_observer else None
    if api_observer:
        api_observer.stop()

    # The create API is authoritative.  Never log its request payload: it
    # contains the PKK/profile number.  Log only status and bounded response
    # fields.  DOM observation remains a fallback/secondary confirmation.
    if isinstance(api_result, dict) and api_result.get("status") is not None:
        print("RESERVATION_DIAG create_request=sent")
        print(f"RESERVATION_DIAG create_http_status={api_result.get('status')}")
        if api_result.get("response_keys"):
            print(f"RESERVATION_DIAG create_response_keys={','.join(api_result['response_keys'])}")
        if api_result.get("ok"):
            print("RESERVATION_DIAG create_result=api_success")
        else:
            print("RESERVATION_DIAG create_result=api_error")
            if api_result.get("error_id"):
                print(f"RESERVATION_DIAG create_error_id={api_result.get('error_id')!r}")
            if api_result.get("error_type") is not None:
                print(f"RESERVATION_DIAG create_error_type={api_result.get('error_type')!r}")
            if api_result.get("message"):
                print(f"RESERVATION_DIAG create_message={api_result.get('message')!r}")
    elif isinstance(api_result, dict) and api_result.get("network_error"):
        print("RESERVATION_DIAG create_result=network_error")
        print(f"RESERVATION_DIAG create_network_error={api_result.get('network_error')!r}")
    elif isinstance(api_result, dict) and api_result.get("observer_error"):
        print("RESERVATION_DIAG create_observer=error")
        print(f"RESERVATION_DIAG create_observer_error={api_result.get('observer_error')!r}")
    else:
        print("RESERVATION_DIAG create_api_response=not_observed")

    outcome = observe_post_create(host, port, timeout=10, target=page_target)
    status = outcome.get("status") if isinstance(outcome, dict) else "unknown"
    message = _safe_portal_message(outcome.get("message")) if isinstance(outcome, dict) else ""
    # Any failed answer, a clear refusal or not: the page must not overrule it.
    api_error = isinstance(api_result, dict) and not api_result.get("ok") and bool(
        api_result.get("status") is not None or api_result.get("network_error"))
    api_success = isinstance(api_result, dict) and api_result.get("ok") is True
    topic = read_config().get("ntfy_topic")
    if not api_error and (status == "step5_reached" or api_success):
        ui_confirmed = status == "step5_reached"
        if ui_confirmed:
            print("RESERVATION_DIAG create_result=step5_reached")
            print("Portal advanced to step 5 (Potwierdzenie). The browser is left open for payment.")
        else:
            print("RESERVATION_DIAG create_result=api_success_ui_unverified")
            print("Portal API accepted the reservation-create request, but step 5 was not observed within 10 seconds.")
        deadline, source = resolve_payment_deadline(
            api_result, read_payment_text(host, port, page_target), created_at
        )
        print(f"RESERVATION_DIAG payment_deadline={deadline.isoformat(timespec='minutes')} source={source}")
        reservation_id = api_result.get("reservation_id") if isinstance(api_result, dict) else None
        initial_fields = api_result.get("reservation") if isinstance(api_result, dict) else None
        state, cancel_reason = confirm_reservation_state(reservation_id, initial_fields)
        print(f"RESERVATION_DIAG reservation_state={state} id_known={bool(reservation_id)}")
        if state == RESERVATION_CANCELLED:
            # Nothing exists to pay for: current_slot_date stays as it was,
            # so the search keeps chasing the same range.
            print(f"Portal cancelled the new reservation: {cancel_reason!r}. current_slot_date unchanged.")
            record_confirm_cooldown("CANCELLED_BY_PORTAL")
            push_title, push_message = reservation_cancelled_message(
                exam_label, date_str, time_str, center, cancel_reason)
            push_ntfy(topic, push_title, push_message, priority="high", click=PAYMENT_URL)
            return SELECT_CANCELLED
        # The reservation now exists: stop the next poll from chasing anything
        # that is not earlier than it, and mark the gate with the outcome. The
        # gate comes second: dying in between must not look settled.
        previous_slot_date = read_config().get("current_slot_date")
        booked_slot_date = dt.date().isoformat()
        date_saved = update_current_slot_date(booked_slot_date)
        if date_saved:
            record_confirm_cooldown("CREATED")
        else:
            record_confirm_cooldown("DATE_NOT_SAVED", slot=slot, date=date_str)
            switched_off = turn_off_auto_confirm()
        push_title, push_message = reservation_created_message(
            exam_label, date_str, time_str, center, deadline, source,
            datetime.now(), ui_confirmed=ui_confirmed,
            status_verified=state == RESERVATION_ACTIVE,
        )
        if not date_saved:
            push_message += "\n" + date_not_saved_line(date_str, switched_off)
        pushed = push_ntfy(topic, push_title, push_message, priority="urgent", click=PAYMENT_URL, alarm=True)
        if not date_saved and pushed.ok:
            _mark_reported()

        def still_active():
            fields = fetch_reservation_status(reservation_id)
            if reservation_state(fields) != RESERVATION_CANCELLED:
                return True
            # Undo the date this run wrote, unless something changed it since.
            if previous_slot_date and read_config().get("current_slot_date") == booked_slot_date:
                update_current_slot_date(previous_slot_date)
            title, body = reservation_cancelled_message(
                exam_label, date_str, time_str, center, fields.get("cancellationReason"))
            if not date_saved:
                try:
                    _move_gate(("DATE_NOT_SAVED",), outcome="CANCELLED_BY_PORTAL")
                except OSError as e:
                    print(f"Couldn't settle the confirm gate ({e!r}).")
                body += " To let the app book again, turn auto-confirm back on in Settings."
            push_ntfy(topic, title, body, priority="high", click=PAYMENT_URL)
            return False

        remind_before_deadline(topic, deadline, exam_label, date_str, time_str,
                               still_active=still_active if reservation_id else None)
        return SELECT_SUBMITTED
    # A refusal and the confirmation step contradict each other (the page may
    # have repeated the request after, say, a 401), so that is unknown too.
    if create_was_refused(api_result) and status != "step5_reached":
        record_confirm_cooldown("REFUSED")
        api_message = _safe_portal_message(api_result.get("message"))
        print("Portal API rejected the reservation-create request; no further action was taken.")
        push_ntfy(
            topic, "info-kierowca: reservation create rejected",
            f"Portal rejected the create request: {api_message or ('HTTP ' + str(api_result.get('status')))}",
            priority="urgent",
        )
        return SELECT_SUBMITTED
    # Everything else is unknown, a message on the page included: the probe
    # matches any text that mentions a reservation, so it proves no refusal.
    if status == "portal_message":
        print(f"RESERVATION_DIAG portal_message={message!r}")
    if api_error and api_result.get("status") is not None:
        detail = f"HTTP {api_result['status']}"
        message = _safe_portal_message(api_result.get("message")) or message
    elif api_error:
        detail = "the connection failed"
    else:
        detail = "no answer was seen"
    if message:
        detail += f"; the portal said: {message}"
    if status == "step5_reached":
        detail += "; the page moved on to the confirmation step"
    print("RESERVATION_DIAG create_result=unknown")
    record_confirm_cooldown("UNKNOWN", slot=slot, detail=detail)
    switched_off = turn_off_auto_confirm()
    print(f"The reservation may exist. Auto-confirm switched off: {switched_off}.")
    push_title, push_message = unknown_outcome_message(
        slot, detail, switched_off)
    if push_ntfy(topic, push_title, push_message, priority="urgent", click=PAYMENT_URL).ok:
        _mark_reported()
    return SELECT_SUBMITTED


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=DEFAULT_URL, help="Page to open Chrome to (default: %(default)s)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-auto-click", action="store_true",
                        help="Just open a logged-in /reservation tab; do not drive the wizard")
    parser.add_argument("--target-slot", default=None,
                        help="JSON hit dict including word/exam_type/datetime/organization_id")
    parser.add_argument("--auto-select-slot", action="store_true",
                        help="After opening step 2, select the exact hit and stop on preliminary summary")
    parser.add_argument("--confirm-reschedule", action="store_true",
                        help="After verified preliminary summary, click once to create the reservation")
    parser.add_argument("--standby", action="store_true",
                        help="Keep a logged-in browser on a filled Krok 1 and book hits handed over "
                             "through the trigger file (started by the notifier)")
    parser.add_argument("--utf8-output", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    # booking.launch redirects our output to RESCHEDULE_LOG_FILE; without this
    # a Windows code page such as CP1251 cannot encode the Polish labels and
    # WORD names printed below, and the first one kills the helper (#111).
    configure_output(utf8=args.utf8_output)
    start_timing()

    if args.standby:
        run_standby(args.port, args.url)
        return

    # booking.launch arms the confirm cooldown before starting us. Every exit
    # before try_select_target_slot() is reached (no session, Chrome failed,
    # Krok 1 failed, bad target) is before any submit click, so release the
    # gate there; from the hand-off on, try_select_target_slot() owns it and a
    # crash keeps it armed, which is the safe direction.
    progress = {"handed_off": False}
    try:
        _open_and_drive(args, progress)
    finally:
        if args.confirm_reschedule and not progress["handed_off"]:
            release_confirm_cooldown()


def load_session_cookies():
    if not cdp_client.SESSION_FILE.exists():
        raise SystemExit(f"No session found at {cdp_client.SESSION_FILE} — log in first.")
    session = json.loads(cdp_client.SESSION_FILE.read_text(encoding="utf-8"))
    cookies = session.get("cookies", {})
    missing = cdp_client.COOKIE_NAMES - cookies.keys()
    if missing:
        raise SystemExit(f"session.json is missing {sorted(missing)} — log in again.")
    return cookies


# The portal allows one tab per browser ("Aplikacja jest już otwarta"); a
# second one logs every tab out and leaves this localStorage flag behind (seen
# live 2026-12-16). Kept in the dedicated profile, it sends every later load
# of /reservation to /login despite valid cookies, cold launches included, so
# it is removed before the portal's own scripts run on each document.
LOGOUT_FLAG_KEY = "pudo-auth-logout"
CLEAR_LOGOUT_FLAG_JS = (
    "try { window.localStorage.removeItem(%s); } catch (e) {}" % json.dumps(LOGOUT_FLAG_KEY)
)


def launch_logged_in_chrome(port, url, cookies):
    """Start the booking Chrome, inject the session and open `url` in a tab."""
    chrome = find_chrome()
    ensure_private_profile_dir(PROFILE_DIR)
    subprocess.Popen([
        chrome, *chrome_debugging_args(port, PROFILE_DIR), "--no-first-run",
        "--no-default-browser-check", "--start-maximized",
        # The page must keep rendering while the relogin window or the user's
        # own windows cover it: a throttled tab answers clicks late.
        "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
        "--disable-background-timer-throttling",
        "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    cdp_client.wait_for_debug_port("127.0.0.1", port, timeout=20)
    cdp_client.set_cookies("127.0.0.1", port, {**cookies, "CookieScriptConsent": consent_cookie()})
    page_target = cdp_client.create_page_target("127.0.0.1", port)
    cdp_client.navigate_target("127.0.0.1", port, page_target, url, script=CLEAR_LOGOUT_FLAG_JS)
    cdp_client.bring_target_to_front("127.0.0.1", port, page_target)
    print(f"Chrome opened at {url}, logged in using {cdp_client.SESSION_FILE}.")
    return page_target


def _open_and_drive(args, progress):
    cookies = load_session_cookies()
    page_target = launch_logged_in_chrome(args.port, args.url, cookies)

    if args.no_auto_click:
        print("Manual browser open requested; reservation wizard left untouched.")
    elif not args.target_slot:
        print("No target slot supplied; reservation wizard left open for manual use.")
    else:
        try:
            target = _read_target(args.target_slot)
        except Exception as exc:
            print(f"Invalid target slot ({exc!r}); reservation wizard left open.")
        else:
            if open_reservation_results("127.0.0.1", args.port, target, page_target=page_target):
                if args.auto_select_slot:
                    progress["handed_off"] = True
                    try_select_target_slot(
                        "127.0.0.1", args.port, args.target_slot,
                        confirm=args.confirm_reschedule, page_target=page_target,
                    )
                else:
                    # Option 1 stops on Krok 2, but it should expose the exact
                    # winning date so the user can immediately see and choose
                    # the concrete time manually.  Do not select any slot here.
                    try:
                        target_dt = datetime.fromisoformat(target["datetime"])
                        target_date = target_dt.strftime("%d/%m/%Y")
                    except Exception as exc:
                        print(f"Couldn't parse target date ({exc!r}); leaving available exams open.")
                    else:
                        if wait_and_expand_date(
                            "127.0.0.1", args.port, target_date, timeout=20, target=page_target
                        ):
                            print(
                                f"Auto-open stops with {target_date} expanded; "
                                "choose the slot yourself."
                            )
                        else:
                            print(
                                f"Couldn't expand {target_date}; "
                                "available exams remain open for manual selection."
                            )
    print("Close the window whenever you're done — this script doesn't manage it further.")


# --- Pre-warmed booking browser ----------------------------------------------
#
# A cold booking spends much of its time before the portal is even asked for
# the slot: Chrome start, the /reservation load and the four Krok 1 fields.
# Live on 2026-12-15 the create click came about 35 seconds after the hit, and
# both slots chased that way were gone by then. The standby browser does all of that in
# advance and waits on the filled Krok 1. booking.launch hands it a hit
# through BOOKING_TRIGGER_FILE and it carries on from the Krok 1 submit, the
# first step that asks the portal for dates (and so the first that counts
# against the ~10 searches an hour; it must not be repeated while waiting).

STANDBY_HEARTBEAT_SECONDS = 2
# booking.launch hands a hit over only to a standby this recently alive.
STANDBY_FRESH_SECONDS = 15
# Reload and refill Krok 1 this often even if nothing changed, so a hit never
# lands on a form the portal has quietly stopped accepting.
STANDBY_REFILL_SECONDS = 600
STANDBY_CHECK_SECONDS = 5
STANDBY_TRIGGER_POLL_SECONDS = 0.1
# A hand-over older than this did not come from the poll that is running now.
STANDBY_TRIGGER_MAX_AGE_SECONDS = 120
STANDBY_RETRY_SECONDS = 30

STANDBY_STARTING = "starting"
STANDBY_FILLING = "filling"
STANDBY_READY = "ready"
STANDBY_RETRYING = "retrying"
STANDBY_BOOKING = "booking"
# A standby in any of these still takes a hand-over: it books it as soon as
# the fill in progress is done, which is still sooner than a cold start.
STANDBY_ACCEPTING = (STANDBY_STARTING, STANDBY_FILLING, STANDBY_READY, STANDBY_RETRYING)

STANDBY_MARKER = "__ikw_standby_filled"
STANDBY_OLD_DOCUMENT = "__ikw_standby_old_document"

# What the standby does with its tab after a hand-over: fill it again at
# once when nothing is left on it, or first leave it alone for
# STANDBY_HOLD_SECONDS when it shows something for a person (a slot on the
# summary, a reservation whose outcome is unclear). It can't wait in a second
# tab meanwhile: the portal logs every tab out when a second one opens. A
# created reservation stays payable from /cases on the phone either way.
_STANDBY_REFILL = "refill"
_STANDBY_HOLD = "hold"
STANDBY_HOLD_SECONDS = 300


def standby_enabled(config):
    """Whether the notifier keeps a pre-warmed booking browser.

    On by default only in the container, where it sits on the Xvfb screen; on
    a desktop it would be a Chrome window that never goes away, so there it
    takes booking_standby: true in config.json (which also turns it off in the
    container). It only pays off once the slot is picked automatically.
    """
    return bool(
        config.get("booking_standby", SERVICE_MODE)
        and config.get("auto_open_browser", True)
        and config.get("auto_select_slot", False)
    )


def standby_center(config, centers_file=None):
    """(organization_id, name) of the first watched centre, or (None, None)."""
    ids = config.get("organization_ids") or []
    if not ids:
        return None, None
    wanted = str(ids[0])
    try:
        centers = json.loads((centers_file or WORD_CENTERS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    for center in centers if isinstance(centers, list) else []:
        if isinstance(center, dict) and str(center.get("id")) == wanted and center.get("name"):
            return ids[0], center["name"]
    return None, None


def read_standby(path=None, now=None):
    """The standby's last heartbeat if it is recent enough to hand a hit to."""
    try:
        data = json.loads((path or BOOKING_STANDBY_FILE).read_text(encoding="utf-8"))
        age = (time.time() if now is None else now) - float(data["updated_at"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    # A little negative age is clock jitter between two processes.
    if not -5 <= age <= STANDBY_FRESH_SECONDS:
        return None
    return data


def write_trigger(target, auto_select, confirm, path=None, now=None):
    write_private_json(path or BOOKING_TRIGGER_FILE, {
        "target": target,
        "auto_select": bool(auto_select),
        "confirm": bool(confirm),
        "written_at": time.time() if now is None else now,
    })


def take_trigger(path=None):
    """Claim the pending hand-over: None if there is none, {} if unreadable.

    The rename is the claim, so a hand-over is acted on at most once.
    """
    path = path or BOOKING_TRIGGER_FILE
    taken = path.with_name(path.name + ".taken")
    try:
        os.replace(path, taken)
    except FileNotFoundError:
        return None
    except OSError as exc:
        print(f"Couldn't claim the booking hand-over ({exc!r}).")
        return None
    try:
        data = json.loads(taken.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    finally:
        try:
            fileio.unlink(taken)
        except OSError:
            pass
    return data if isinstance(data, dict) else {}


def trigger_pending(path=None, now=None):
    """Whether a recent hand-over is still waiting for the standby to take it."""
    try:
        data = json.loads((path or BOOKING_TRIGGER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    age = trigger_age(data, now=now) if isinstance(data, dict) else None
    return age is not None and -5 <= age <= STANDBY_TRIGGER_MAX_AGE_SECONDS


def trigger_age(trigger, now=None):
    try:
        return (time.time() if now is None else now) - float(trigger["written_at"])
    except (KeyError, TypeError, ValueError):
        return None


def standby_page_ready_js(marker):
    return (
        "(() => window.%s === %s && location.pathname.indexOf('/reservation') === 0"
        " && !!document.body && document.body.innerText.indexOf('Rezerwacja egzaminu') >= 0)()"
        % (STANDBY_MARKER, json.dumps(str(marker)))
    )


def _profile_key(config):
    """What Krok 1 is filled with besides the centre."""
    return str(config.get("profile_number") or "").strip(), str(config.get("category"))


def _cookie_signature(cookies):
    return json.dumps({name: cookies.get(name) for name in sorted(cdp_client.COOKIE_NAMES)})


class StandbyHeartbeat:
    """Writes BOOKING_STANDBY_FILE every couple of seconds from its own thread,
    so a long Krok 1 fill still reads as alive, and removes it on stop."""

    def __init__(self, path=None, interval=STANDBY_HEARTBEAT_SECONDS):
        self.path = path or BOOKING_STANDBY_FILE
        self.interval = interval
        self.state = STANDBY_STARTING
        self.organization_id = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def write(self):
        with self._lock:
            try:
                write_private_json(self.path, {
                    "pid": os.getpid(),
                    "state": self.state,
                    "organization_id": self.organization_id,
                    "updated_at": time.time(),
                })
            except Exception as exc:
                print(f"Couldn't write the standby heartbeat ({exc!r}).")

    def set(self, state, organization_id=None):
        self.state = state
        if organization_id is not None:
            self.organization_id = organization_id
        self.write()

    def start(self):
        self.write()

        def beat():
            while not self._stop.wait(self.interval):
                self.write()

        self._thread = threading.Thread(target=beat, name="standby-heartbeat", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval + 1)
        with self._lock:
            try:
                fileio.unlink(self.path)
            except OSError:
                pass


def run_standby(port, url):
    config = read_config()
    if not standby_enabled(config):
        print("Booking standby is off in config.json; nothing to do.")
        return
    cookies = load_session_cookies()
    beat = StandbyHeartbeat()
    beat.start()
    try:
        print(f"--- {datetime.now().isoformat()} booking standby starting ---")
        page_target = launch_logged_in_chrome(port, url, cookies)
        StandbyBrowser("127.0.0.1", port, url, page_target, beat, cookies).run()
    except Exception as exc:
        print(f"Booking standby failed ({type(exc).__name__}: {exc}).")
    finally:
        beat.stop()
        # A browser left on the booking port without its standby would make
        # every later hit find the port taken and give up, so it goes too.
        # A reservation it may hold stays payable from /cases.
        try:
            cdp_client.close_browser("127.0.0.1", port)
        except Exception:
            pass
        print(f"--- {datetime.now().isoformat()} booking standby stopped ---")


class StandbyBrowser:
    def __init__(self, host, port, url, page_target, beat, cookies):
        self.host, self.port, self.url = host, port, url
        self.page_target = page_target
        self.beat = beat
        self.signature = _cookie_signature(cookies)
        self.filled = None  # organization id Krok 1 is filled for
        self.filled_at = 0.0
        self.retry_at = 0.0
        self.config = read_config()
        self.filled_profile = _profile_key(self.config)  # PKK and category in that fill

    def run(self):
        next_check = 0.0
        while True:
            trigger = take_trigger()
            if trigger is not None:
                if self.handle(trigger) == _STANDBY_HOLD:
                    self.hold()
                elif self.beat.state == STANDBY_BOOKING:
                    self.beat.set(STANDBY_FILLING)
                self.filled = None  # the page has left the filled Krok 1
                continue
            now = time.monotonic()
            if now >= next_check:
                next_check = now + STANDBY_CHECK_SECONDS
                if not self.healthy():
                    return
            if self.filled is None and now >= self.retry_at:
                self.prefill()
            time.sleep(STANDBY_TRIGGER_POLL_SECONDS)

    def healthy(self):
        """Periodic checks; False means stop. Clears self.filled when the
        page needs a reload."""
        self.config = read_config()
        if not standby_enabled(self.config):
            print("Booking standby was turned off; closing its browser.")
            return False
        try:
            cdp_client.browser_ws_url(self.host, self.port)
        except Exception:
            print("The standby browser is gone; stopping.")
            return False
        self.sync_cookies()
        if self.filled is not None:
            if time.monotonic() - self.filled_at > STANDBY_REFILL_SECONDS:
                self.filled = None
            elif self.filled_profile != _profile_key(self.config):
                print("The PKK profile changed in Settings; filling Krok 1 again.")
                self.filled = None
            elif not self.page_ready(self.filled):
                print("The filled Krok 1 is no longer on screen; filling it again.")
                self.filled = None
        return True

    def sync_cookies(self):
        """Give the browser the cookies the notifier saved last.

        Every poll's session refresh rotates them, and the portal stops
        accepting the old ones, so a page left on its launch-time cookies
        would fail the very request a hit needs. The page reads them per
        request, so setting them is enough; no reload.
        """
        try:
            cookies = load_session_cookies()
        except (SystemExit, OSError, ValueError):
            return  # mid-relogin: keep what the page has
        signature = _cookie_signature(cookies)
        if signature == self.signature:
            return
        try:
            cdp_client.set_cookies(
                self.host, self.port, {**cookies, "CookieScriptConsent": consent_cookie()}
            )
            self.signature = signature
        except Exception as exc:
            print(f"Couldn't hand the new session to the standby browser ({type(exc).__name__}).")
            self.filled = None

    def hold(self, seconds=STANDBY_HOLD_SECONDS, sleep=time.sleep):
        """Leave the tab as it is for a while. The heartbeat says "booking"
        meanwhile, so a hit found now goes nowhere instead of to this tab."""
        print(f"Leaving the tab as it is for {seconds // 60} minutes.")
        self.beat.set(STANDBY_BOOKING)
        sleep(seconds)
        # Hand-overs written meanwhile are not for this tab's state: drop
        # them (releasing their gate) rather than book on a stale hit.
        stale = take_trigger()
        if stale is not None and stale.get("confirm"):
            release_confirm_cooldown()
        self.beat.set(STANDBY_FILLING)

    def page_ready(self, marker):
        try:
            return cdp_client.evaluate_in_page(
                self.host, self.port, standby_page_ready_js(marker), target=self.page_target
            ) is True
        except Exception:
            return False

    def prefill(self):
        organization_id, word = standby_center(self.config)
        if organization_id is None:
            print("No watched centre to prefill; checking again later.")
            self.retry_at = time.monotonic() + STANDBY_RETRY_SECONDS
            self.beat.set(STANDBY_RETRYING)
            return
        self.beat.set(STANDBY_FILLING)
        if self.reload_and_fill(word, organization_id):
            self.filled, self.filled_at = organization_id, time.monotonic()
            self.beat.set(STANDBY_READY, organization_id)
            print(f"Standby ready on Krok 1 for {word}.")
        else:
            self.retry_at = time.monotonic() + STANDBY_RETRY_SECONDS
            self.beat.set(STANDBY_RETRYING)

    def reload_and_fill(self, word, marker):
        try:
            cookies = load_session_cookies()
            cdp_client.set_cookies(
                self.host, self.port, {**cookies, "CookieScriptConsent": consent_cookie()}
            )
            self.signature = _cookie_signature(cookies)
            # Read before the fill: a change during it then counts as one.
            self.filled_profile = _profile_key(read_config())
            self.navigate()
            if not fill_step1(self.host, self.port, word, page_target=self.page_target):
                return False
            cdp_client.evaluate_in_page(
                self.host, self.port,
                "window.%s = %s; true" % (STANDBY_MARKER, json.dumps(str(marker))),
                target=self.page_target,
            )
            return True
        except SystemExit as exc:
            print(f"Standby can't log in: {exc}")
        except Exception as exc:
            print(f"Standby couldn't fill Krok 1 ({type(exc).__name__}: {exc}).")
        return False

    def navigate(self):
        """Load self.url fresh, and wait until the old document is gone so
        fill_step1 doesn't read the page being replaced."""
        try:
            cdp_client.evaluate_in_page(
                self.host, self.port, f"window.{STANDBY_OLD_DOCUMENT} = true; true",
                target=self.page_target,
            )
            cdp_client.navigate_target(self.host, self.port, self.page_target, self.url)
        except cdp_client.TargetNotFoundError:
            self.page_target = cdp_client.create_page_target(self.host, self.port)
            cdp_client.navigate_target(self.host, self.port, self.page_target, self.url,
                                       script=CLEAR_LOGOUT_FLAG_JS)
            return
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if cdp_client.evaluate_in_page(
                    self.host, self.port, f"window.{STANDBY_OLD_DOCUMENT} !== true",
                    target=self.page_target,
                ) is True:
                    return
            except Exception:
                pass  # mid-navigation
            time.sleep(POLL_PAUSE_SECONDS)

    def handle(self, trigger):
        """Book one hand-over: _STANDBY_REFILL when nothing is left on the
        tab, _STANDBY_HOLD when it shows something for a person."""
        confirm = bool(trigger.get("confirm"))
        handed_off = False
        try:
            age = trigger_age(trigger)
            target = trigger.get("target")
            if age is None or not isinstance(target, dict) or not -5 <= age <= STANDBY_TRIGGER_MAX_AGE_SECONDS:
                print(f"Ignoring a stale or unreadable booking hand-over (age {age}).")
                return _STANDBY_REFILL
            start_timing(float(trigger["written_at"]))
            self.beat.set(STANDBY_BOOKING)
            print(f"\n--- {datetime.now().isoformat()} standby booking: "
                  f"{json.dumps({k: target.get(k) for k in ('word', 'exam_type', 'datetime')})} ---")
            timing("picked_up")
            # The hit's own poll has just rotated the session.
            self.sync_cookies()
            try:
                cdp_client.bring_target_to_front(self.host, self.port, self.page_target)
            except Exception:
                pass  # the checks below find out whether the tab is usable
            ready = (
                self.filled is not None
                and str(target.get("organization_id")) == str(self.filled)
                # The hit was searched with the PKK and category in config.json
                # now. Nothing after Krok 1 checks them, so a form filled
                # before a Settings change would book the old category.
                and self.filled_profile == _profile_key(read_config())
                and self.page_ready(self.filled)
            )
            print(f"RESERVATION_DIAG standby prefilled={ready}")
            if not ready and not self.reload_and_fill(target["word"], target.get("organization_id")):
                print("Couldn't fill Krok 1 for the hit; back to waiting.")
                return _STANDBY_REFILL
            if not submit_step1(self.host, self.port, target, page_target=self.page_target):
                print("Couldn't open the hit's exams; back to waiting.")
                return _STANDBY_REFILL
            timing("step2_ready")
            if not trigger.get("auto_select"):
                dt = datetime.fromisoformat(target["datetime"])
                wait_and_expand_date(self.host, self.port, dt.strftime("%d/%m/%Y"),
                                     timeout=20, target=self.page_target)
                print("Left on the hit's date for you to pick the slot.")
                return _STANDBY_HOLD
            handed_off = True
            result = try_select_target_slot(
                self.host, self.port, json.dumps(target), confirm=confirm,
                page_target=self.page_target,
            )
            if result in (SELECT_ABANDONED, SELECT_CANCELLED):
                print("Nothing is left to pay for; back to waiting.")
                return _STANDBY_REFILL
            return _STANDBY_HOLD
        except Exception as exc:
            print(f"Standby booking stopped ({type(exc).__name__}: {exc}).")
            return _STANDBY_HOLD if handed_off else _STANDBY_REFILL
        finally:
            if confirm and not handed_off:
                release_confirm_cooldown()
            _timing_origin["at"] = None
            # The heartbeat stays "booking" until run() decides between a
            # hold and a refill, so no hit is handed over in between only
            # to be dropped by hold() five minutes later.


if __name__ == "__main__":
    main()
