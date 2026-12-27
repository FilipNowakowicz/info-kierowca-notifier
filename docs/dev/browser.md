# Shared browser code

Notes for people and agents changing this code. `CLAUDE.md` has the rules that always apply; these are the details and the reasons.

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
