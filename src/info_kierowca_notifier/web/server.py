#!/usr/bin/env python3
"""Local-only read-only dashboard for the info-kierowca notifier.

Serves one HTML page plus the notifier's status.json. Binds to
127.0.0.1 only - never reachable off this machine.
"""
import http.server
import json
import os
import socketserver

from info_kierowca_notifier.web import guard
from info_kierowca_notifier.web.favicon import FAVICON_LINK
from info_kierowca_notifier.web.localization import LOCALIZATION_SCRIPT
from info_kierowca_notifier.paths import STATUS_FILE, empty_status

HOST = "127.0.0.1"
PORT = 8787

# Derived from paths.empty_status() rather than hand-written: this used to be a
# literal byte string that had already drifted from the real default shape (it
# grew "urgent"/"paused" keys the notifier's own default dict never had).
EMPTY_STATUS = json.dumps(empty_status()).encode()

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>info-kierowca notifier</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0;
    min-height: 100vh;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    font-family: -apple-system, "Segoe UI", system-ui, sans-serif;
    background: #1c1c1c;
    color: #eee;
    transition: background-color 1.2s ease;
    padding: 2rem;
  }
  body.hit-soon { background: #8b1e1e; }
  body.hit-far  { background: #3a3a3a; }
  body.none     { background: #1c1c1c; }
  body.error    { background: #2e3a5c; }

  #main { text-align: center; max-width: 800px; }

  /* The headline doubles as the pause/resume control when the app module's
     toolbar script is present (see TOOLBAR_HTML, which adds the
     .ikw-pausable class plus the click/hover/focus behavior). This
     structure is inert on its own - no cursor, no hover styling - so
     the plain read-only dashboard (web.server run standalone)
     still renders correctly without implying a click it can't act on.
     The wrap's own top/bottom padding is cancelled out by an equal and
     opposite -0.3rem margin on both sides, so the padding only widens
     the hover/click box - it contributes zero net flow height. That
     matters because inline-block boxes (needed here so the hover
     background hugs the text instead of spanning #main's full width)
     never take part in margin collapsing, unlike the plain block <div>
     this used to be - so any non-cancelled margin would sit here as
     its own separate gap instead of collapsing into #subline/#detail's
     margins the way it used to. Zeroing it out leaves that original
     collapsing chain (#subline's/#detail's own margins into #countdown's)
     as the only thing spacing the headline from what follows, so
     #headline-wrap reproduces the exact old layout. Combined with
     #headline-hint below being position:absolute (out of flow, like
     #headline-icon already is), the headline text lands at the exact
     same spot it sat at before this element existed, whether or not
     the hint or icon are visible. */
  #headline-wrap { position: relative; display: inline-block; border-radius: 12px; padding: 0.3rem 0.7rem; margin: -0.3rem -0.7rem; -webkit-tap-highlight-color: transparent; }
  #headline { font-size: 3rem; font-weight: 700; letter-spacing: -0.02em; transition: opacity 0.15s ease; }
  #headline-icon { position: absolute; top: 50%; left: 50%; width: 3.2rem; height: 3.2rem; transform: translate(-50%, -50%) scale(0.8); opacity: 0; filter: drop-shadow(0 2px 10px rgba(0,0,0,0.45)); transition: opacity 0.15s ease, transform 0.15s ease; pointer-events: none; }
  #headline-hint { position: absolute; top: 100%; left: 50%; transform: translateX(-50%); margin-top: 0.15rem; font-size: 0.8rem; opacity: 0; white-space: nowrap; transition: opacity 0.15s ease; }

  #subline { font-size: 1.2rem; line-height: 1.4; opacity: 0.85; margin-bottom: 0.5rem; }
  #detail { font-size: 1.1rem; line-height: 1.6; white-space: pre-line; opacity: 0.9; }
  /* min-height matches this line's actual rendered height (measured at
     font-size 1rem in this font stack) so tickCountdown() clearing its
     text while paused doesn't collapse the box to zero height and shift
     everything above it - the same reason #headline-hint/#headline-icon
     are handled the way they are above. */
  #countdown { margin-top: 2rem; font-size: 1rem; min-height: 1.25rem; opacity: 0.6; font-variant-numeric: tabular-nums; }
  #meta { margin-top: 0.4rem; font-size: 0.85rem; opacity: 0.45; }
  /* Empty (no text, no layout) whenever notifier.py's run_check() decides
     there's nothing worth showing here - see its own comment on
     session_expires_estimate for when that is. Forcing a fresh login is a
     Settings action now (next to Pair Google Messages Web), not a button
     on this page - see WIZARD_PAGE's #settings-relogin-btn. */
  #session-expiry-wrap { margin-top: 0.15rem; display: flex; align-items: center; justify-content: center; gap: 0.35rem; }
  #session-expiry { font-size: 0.85rem; opacity: 0.45; }
  /* How the app logs in and whether the wake-up alarm is on (status.json's
     "auth" and "alarm_enabled", see notifier.auth_status()). Hidden when
     empty, so a status.json from before these keys shows nothing new. */
  #status-pills { margin-top: 1.1rem; display: flex; flex-wrap: wrap; gap: 0.45rem; justify-content: center; }
  #status-pills:empty { display: none; }
  .pill { display: inline-flex; align-items: center; gap: 0.4rem; font-size: 0.8rem; line-height: 1; padding: 0.38rem 0.75rem; border-radius: 999px; background: rgba(255,255,255,0.07); color: rgba(255,255,255,0.8); font-variant-numeric: tabular-nums; }
  .pill svg { width: 0.95rem; height: 0.95rem; flex: none; opacity: 0.85; }
  .pill .dot { width: 0.45rem; height: 0.45rem; border-radius: 50%; background: #6fcf97; flex: none; }
  .pill.warn { background: rgba(242,201,76,0.12); color: #f2d27a; }

  #current-slots {
    margin-top: 2rem;
    width: 100%;
    max-width: 760px;
    max-height: 34vh;
    overflow-y: auto;
    text-align: left;
    border-top: 1px solid rgba(255,255,255,0.15);
    padding: 0.9rem 0.85rem 0 0;
    scrollbar-gutter: stable;
  }
  #current-slots:empty { display: none; }
  .slots-title {
    position: sticky;
    top: 0;
    padding: 0.25rem 0 0.65rem;
    font-size: 0.9rem;
    font-weight: 650;
    text-align: center;
    background: inherit;
  }
  .slot-day { margin: 0.45rem 0 0.8rem; }
  .slot-day-title {
    font-size: 0.82rem;
    font-weight: 650;
    opacity: 0.65;
    padding: 0.25rem 0;
    border-bottom: 1px solid rgba(255,255,255,0.10);
  }
  .slot-row {
    display: grid;
    grid-template-columns: 4.5rem minmax(0, 1fr) auto;
    gap: 0.75rem;
    align-items: baseline;
    padding: 0.35rem 0;
    border-bottom: 1px solid rgba(255,255,255,0.05);
    font-size: 0.86rem;
  }
  .slot-time { font-variant-numeric: tabular-nums; font-weight: 650; }
  .slot-word { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .slot-places { opacity: 0.72; white-space: nowrap; }
</style>
</head>
<body class="none">
  <div id="main">
    <div id="headline-wrap">
      <span id="headline">Checking&hellip;</span>
      <svg id="headline-icon" viewBox="0 0 24 24" fill="#fff">
        <g id="icon-pause"><rect x="4.5" y="3" width="5.5" height="18" rx="1.6"/><rect x="14" y="3" width="5.5" height="18" rx="1.6"/></g>
        <path id="icon-play" d="M6 3.5v17a1 1 0 0 0 1.53.85l13.5-8.5a1 1 0 0 0 0-1.7L7.53 2.65A1 1 0 0 0 6 3.5z" style="display:none"/>
      </svg>
    </div>
    <div id="headline-hint"></div>
    <div id="subline"></div>
    <div id="detail"></div>
    <div id="countdown"></div>
    <div id="meta"></div>
    <div id="session-expiry-wrap">
      <span id="session-expiry"></span>
    </div>
    <div id="status-pills"></div>
  </div>
  <div id="current-slots"></div>

<script>
let isPaused = false;
const ui = (text) => window.ikwI18n ? window.ikwI18n.t(text) : text;
const uiLocale = () => window.ikwI18n && window.ikwI18n.lang() === "pl" ? "pl-PL" : "en-GB";
const placesLabel = (n) => window.ikwI18n && window.ikwI18n.places ? window.ikwI18n.places(n) : `${n} ${n === 1 ? "spot" : "spots"}`;
// Epoch ms of the next scheduled check, straight off status.json's own
// next_check_at (notifier.py's loop() writes it as the *actual* resolved
// wait, jitter included) - so the countdown counts down to the real next
// check instead of guessing from a fixed interval.
let nextCheckAt = null;
let rateLimitUntil = null;

function fmtDateTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString(uiLocale(), {
    weekday: "short", day: "2-digit", month: "short",
    year: "numeric", hour: "2-digit", minute: "2-digit"
  });
}

function fmtShort(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString(uiLocale(), {
    day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit"
  });
}

function fmtDay(iso) {
  const d = new Date(iso);
  return d.toLocaleDateString(uiLocale(), {
    weekday: "long", day: "2-digit", month: "long", year: "numeric"
  });
}

function fmtTime(iso) {
  const d = new Date(iso);
  return d.toLocaleTimeString(uiLocale(), {hour: "2-digit", minute: "2-digit"});
}

function dayKey(iso) {
  const d = new Date(iso);
  return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,"0")}-${String(d.getDate()).padStart(2,"0")}`;
}

function renderCurrentSlots(container, hits, stale = false) {
  container.innerHTML = "";
  if (!hits || !hits.length) return;

  const sorted = hits.slice().sort((a, b) => new Date(a.datetime) - new Date(b.datetime));
  const title = document.createElement("div");
  title.className = "slots-title";
  title.textContent = stale
    ? `${ui("Last confirmed available slots")} (${sorted.length})`
    : `${ui("Available now")} (${sorted.length})`;
  container.appendChild(title);

  let currentKey = null;
  let dayBox = null;
  for (const hit of sorted) {
    const key = dayKey(hit.datetime);
    if (key !== currentKey) {
      currentKey = key;
      dayBox = document.createElement("div");
      dayBox.className = "slot-day";
      const dayTitle = document.createElement("div");
      dayTitle.className = "slot-day-title";
      dayTitle.textContent = fmtDay(hit.datetime);
      dayBox.appendChild(dayTitle);
      container.appendChild(dayBox);
    }

    const row = document.createElement("div");
    row.className = "slot-row";
    const time = document.createElement("span");
    time.className = "slot-time";
    time.textContent = fmtTime(hit.datetime);
    const word = document.createElement("span");
    word.className = "slot-word";
    word.textContent = hit.word || "";
    const places = document.createElement("span");
    places.className = "slot-places";
    places.textContent = placesLabel(Number(hit.places));
    row.append(time, word, places);
    dayBox.appendChild(row);
  }
}

function fastestOf(hits) {
  if (!hits || !hits.length) return null;
  return hits.reduce((a, b) => (new Date(a.datetime) < new Date(b.datetime) ? a : b));
}

async function poll() {
  let data;
  try {
    const res = await fetch("/status.json", {cache: "no-store"});
    data = await res.json();
  } catch (e) {
    document.body.className = "error";
    document.getElementById("headline").textContent = ui("Dashboard lost contact with the notifier");
    return;
  }

  const body = document.body;
  const headline = document.getElementById("headline");
  const headlineIconPause = document.getElementById("icon-pause");
  const headlineIconPlay = document.getElementById("icon-play");
  const headlineHint = document.getElementById("headline-hint");
  const subline = document.getElementById("subline");
  const detail = document.getElementById("detail");
  const meta = document.getElementById("meta");
  const currentSlots = document.getElementById("current-slots");

  const fastest = fastestOf(data.current_hits);
  // current_hits is a snapshot from the latest successful search. Never merge
  // it with history: a slot seen on an earlier check may already be booked.
  const showStaleSlots = data.outcome === "rate_limited" && data.current_hits && data.current_hits.length;
  renderCurrentSlots(
    currentSlots,
    (data.outcome === "slot_found" || showStaleSlots) ? data.current_hits : [],
    !!showStaleSlots
  );
  isPaused = !!data.paused;
  headlineIconPause.style.display = isPaused ? "none" : "";
  headlineIconPlay.style.display = isPaused ? "" : "none";
  headlineHint.textContent = isPaused ? ui("Click to resume") : ui("Click to pause");

  if (isPaused) {
    // Checked first, ahead of outcome: pausing no longer overwrites the
    // last real outcome/message in status.json (see notifier.run_check),
    // so this only affects what's displayed, not what's stored — Resume
    // falls straight back to the last known state below instead of
    // waiting on a fresh check to stop saying "Paused".
    // subline/detail stay empty here (rather than a "Click to resume
    // checking." message) so pausing matches the shape of the far more
    // common empty-subline/detail states (no_slot, waiting for first
    // check) exactly - nothing to reserve layout space for, so toggling
    // pause never shifts the headline. The hover hint plus the big
    // play-icon overlay already say the same thing.
    body.className = "none";
    headline.textContent = ui("Paused");
    subline.textContent = "";
    detail.textContent = "";
  } else if (data.outcome === "slot_found" && fastest) {
    body.className = data.urgent ? "hit-soon" : "hit-far";
    headline.textContent = fmtDateTime(fastest.datetime);
    subline.textContent = `${fastest.word} · ${placesLabel(Number(fastest.places))}`;
    detail.textContent = "";
  } else if (data.outcome === "rate_limited") {
    body.className = "none";
    const resume = data.rate_limit_until ? new Date(Number(data.rate_limit_until) * 1000) : null;
    const resumeText = resume && !Number.isNaN(resume.getTime())
      ? resume.toLocaleTimeString(uiLocale(), {hour: "2-digit", minute: "2-digit", second: "2-digit"})
      : "";
    headline.textContent = resumeText
      ? ui(`Rate limit reached — search resumes at ${resumeText}`)
      : ui("Rate limit reached");
    subline.textContent = data.last_successful_search
      ? `${ui("Last successful search")}: ${fmtDateTime(data.last_successful_search)}`
      : "";
    detail.textContent = showStaleSlots
      ? ui("The slots below are from the last successful search and may no longer be current.")
      : "";
  } else if (data.outcome === "auth_expired") {
    body.className = "error";
    // relogin_manual_required (see notifier.run_check()'s own comment on
    // it) means auth.launch's consecutive-failure gate has stopped
    // automatic Profil Zaufany attempts outright -- distinct from the
    // ordinary case where it's still quietly retrying on its own, which
    // needs no action from anyone.
    headline.textContent = data.relogin_manual_required
      ? ui("Session expired — manual retry required")
      : ui("Session expired");
    subline.textContent = "";
    detail.textContent = data.relogin_manual_required
      ? ui('Automatic login is paused after repeated failures — open Settings and click "Get new session now."')
      : ui("Log back in via browser and update session.json");
  } else if (data.outcome === "network_error") {
    // Offline is a normal, self-healing state, not an error worth alarming
    // about — styled like "no result yet" rather than red.
    body.className = "none";
    headline.textContent = ui("Offline");
    subline.textContent = "";
    detail.textContent = data.message ? ui(data.message) : ui("Can't reach info-kierowca.pl — will retry");
  } else if (data.outcome === "unexpected" || data.outcome === "unparseable") {
    body.className = "error";
    headline.textContent = ui("Something's wrong");
    subline.textContent = "";
    detail.textContent = data.message ? ui(data.message) : ui("Unexpected response — check manually");
  } else if (data.outcome === "no_slot") {
    body.className = "none";
    headline.textContent = ui("No available slots found");
    subline.textContent = "";
    detail.textContent = "";
  } else {
    body.className = "none";
    headline.textContent = data.last_check ? ui("Waiting for next check…") : ui("Waiting for first check…");
    subline.textContent = "";
    detail.textContent = "";
  }

  meta.textContent = data.last_check ? `${ui("Last checked")}: ${fmtDateTime(data.last_check)}` : ui("No checks yet");
  nextCheckAt = data.next_check_at ? new Date(data.next_check_at).getTime() : null;
  rateLimitUntil = data.rate_limit_until ? Number(data.rate_limit_until) * 1000 : null;

  const sessionExpiry = document.getElementById("session-expiry");
  // Estimate only - the real signal is the "Session expired" outcome above;
  // see SESSION_ESTIMATED_LIFETIME_SECONDS in notifier.py. Minutes, not a
  // live mm:ss ticker like tickCountdown() below: recomputed each 5s poll,
  // which is plenty for an hour-scale estimate and doesn't flicker like a
  // per-second countdown would.
  if (data.session_expires_estimate) {
    const remainingMin = Math.round((new Date(data.session_expires_estimate).getTime() - Date.now()) / 60000);
    sessionExpiry.textContent = remainingMin > 0
      ? `${ui("Session expires in")} ${remainingMin} ${ui("min")}`
      : ui("Session expired");
  } else {
    sessionExpiry.textContent = "";
  }
  renderStatusPills(data);

}

const PILL_ICONS = {
  key: '<path d="M15 7a4 4 0 1 1-3.2 6.4L4 21H2v-2l1-1h2v-2h2l2.2-2.2A4 4 0 0 1 15 7z"/><circle cx="16" cy="8" r="1"/>',
  phone: '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
  bell: '<path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/>',
};
function pillTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toDateString() === new Date().toDateString() ? fmtTime(iso) : fmtShort(iso);
}
function makePill(icon, text, title, warn) {
  const pill = document.createElement("span");
  pill.className = warn ? "pill warn" : "pill";
  if (icon) {
    pill.insertAdjacentHTML("beforeend", `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${PILL_ICONS[icon]}</svg>`);
  } else {
    const dot = document.createElement("span");
    dot.className = "dot";
    pill.appendChild(dot);
  }
  const label = document.createElement("span");
  label.textContent = text;
  pill.appendChild(label);
  if (title) pill.title = title;
  return pill;
}
function renderStatusPills(data) {
  const box = document.getElementById("status-pills");
  const pills = [];
  const auth = data.auth;
  if (auth && auth.method === "profil_zaufany") {
    const at = pillTime(auth.logged_in_at);
    const next = pillTime(auth.next_login_at);
    pills.push(makePill("key",
      at ? `Profil Zaufany · ${ui("logged in")} ${at}` : "Profil Zaufany",
      auth.automatic && next ? `${ui("Logs in again automatically at")} ≈ ${next}` : "", false));
    if (auth.sms_source === "phone") {
      const sms = pillTime(auth.last_sms_at);
      pills.push(makePill("phone",
        sms ? `${ui("SMS from phone")} · ${sms}` : `${ui("SMS from phone")} · ${ui("none yet")}`,
        ui("The Profil Zaufany SMS code is forwarded by your phone's Shortcuts automation."), !sms));
    } else if (auth.sms_source === "google_messages") {
      pills.push(makePill("phone", ui("SMS via Google Messages"), "", false));
    }
  } else if (auth && auth.method === "mobywatel") {
    pills.push(makePill("key", "mObywatel", ui("Each new login needs the mObywatel app."), false));
  }
  if (data.alarm_enabled) {
    pills.push(makePill("bell", ui("Wake-up alarm on"),
      ui("Rings your phone when a reservation is created and needs paying."), false));
  }
  box.replaceChildren(...pills);
}

function tickCountdown() {
  const el = document.getElementById("countdown");
  if (isPaused) { el.textContent = ""; return; }
  if (rateLimitUntil !== null && rateLimitUntil > Date.now()) {
    const remaining = Math.ceil((rateLimitUntil - Date.now()) / 1000);
    const m = Math.floor(remaining / 60);
    const s = remaining % 60;
    el.textContent = ui(`Search resumes in ${m}:${String(s).padStart(2, "0")}`);
    return;
  }
  if (nextCheckAt === null) { el.textContent = ""; return; }
  const remaining = Math.round((nextCheckAt - Date.now()) / 1000);
  if (remaining <= 0) {
    el.textContent = ui("Checking any moment now…");
  } else {
    const m = Math.floor(remaining / 60);
    const s = remaining % 60;
    el.textContent = `${ui("Next check in")} ${m}:${String(s).padStart(2, "0")}`;
  }
}

window.addEventListener("ikw-language-changed", () => { poll(); tickCountdown(); });
poll();
setInterval(poll, 5000);
setInterval(tickCountdown, 1000);
</script>
</body>
</html>
"""

PAGE = PAGE.replace("<head>", "<head>" + FAVICON_LINK, 1)
PAGE = PAGE.replace("<head>", "<head>" + LOCALIZATION_SCRIPT, 1)


class Handler(guard.LocalRequestGuardMixin, http.server.BaseHTTPRequestHandler):
    # This surface is read-only, but /status.json still hands out booking
    # history, so it gets the same Host check as app.py's - see web.guard's
    # docstring on DNS rebinding.
    guard_port = PORT

    def log_message(self, format, *args):
        pass

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.guard_get():
            return
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/status.json":
            data = STATUS_FILE.read_bytes() if STATUS_FILE.exists() else EMPTY_STATUS
            self._send(200, data, "application/json")
        else:
            self._send(404, b"not found", "text/plain")


class Server(socketserver.TCPServer):
    # On POSIX this only skips the TIME_WAIT delay after a restart. On Windows
    # it lets a second process bind a port that is already in use, so two
    # copies of the app could run and search at once.
    allow_reuse_address = os.name != "nt"


def main():
    with Server((HOST, PORT), Handler) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
