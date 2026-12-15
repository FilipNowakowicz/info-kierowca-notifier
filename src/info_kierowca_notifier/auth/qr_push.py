"""Let the phone open a pending mObywatel login with one tap, in the container.

login.mobywatel.gov.pl fetches each login code from ``api/login/auth/qr-code``
as ``{"token": ..., "value": "data:image/png;base64,..."}``. On a phone the
page itself turns ``token`` into a "Przejdź do aplikacji" button that opens
``mobywatel://app/institutions?qrCode=<token>`` (``deepLinkPrefix`` in the
page's own ``main-*.js``, read 2026-12-09). This module captures that token
inside the relogin browser and keeps it in ``paths.MOBYWATEL_CODE_FILE``
(0600); the dashboard's ``GET /mobywatel`` page redirects the phone to that
deep link. The push itself carries only the link to that page.

The code never goes into a push (maintainer decision 2026-12-15, #131/#132):
ntfy topics can be read *and written* by anyone who knows the name. A reader
could answer the code first, and a forged push carrying someone else's code
would teach the user to log an attacker's browser in as themselves. Real
pushes only ever point at the user's own dashboard, over their VPN.

So this runs only in the container (``paths.SERVICE_MODE``) with a dashboard
URL the phone can reach (``mobywatel_page_url()``). On the desktop the QR is
on the user's own screen and nothing changes.

A code lives five minutes and the page then shows an "Odśwież kod" button.
:class:`QrLoginPusher` clicks it and sends a fresh reminder, but only
``MAX_PUSHED_CODES`` times per login, so a login nobody answers does not
buzz the phone all night.
"""
import html
import json
import os
import time
from contextlib import contextmanager

from info_kierowca_notifier import fileio
from info_kierowca_notifier.browser import cdp as cdp_client
from info_kierowca_notifier.paths import SERVICE_MODE
from info_kierowca_notifier.web import guard


QR_HOST = "login.mobywatel.gov.pl"
QR_API_PATH = "api/login/auth/qr-code"
DEEP_LINK_PREFIX = "mobywatel://app/institutions?qrCode="
QR_LIFETIME_SECONDS = 300
# Seconds past the code's lifetime before the refresh button is clicked, so
# the page has rendered its expired state.
REFRESH_GRACE_SECONDS = 3
REFRESH_RETRY_SECONDS = 10
MAX_PUSHED_CODES = 6  # 6 x 5 minutes: half an hour of fresh codes per login

# Registered with Page.addScriptToEvaluateOnNewDocument before the login
# chain starts, so it is in place when login.mobywatel.gov.pl's app asks for
# its first code. It only observes responses; requests are not changed.
QR_CAPTURE_JS = r"""
(function () {
  if (location.hostname !== '%(host)s' || window.__ikw_qr_hooked) return;
  window.__ikw_qr_hooked = true;
  var PATH = '%(path)s';
  function matches(url) {
    try { return String(url).indexOf(PATH) >= 0; } catch (e) { return false; }
  }
  function record(text) {
    try {
      var data = typeof text === 'string' ? JSON.parse(text) : text;
      if (!data || typeof data.token !== 'string' || !data.token) return;
      window.__ikw_qr = {token: data.token};
    } catch (e) {}
  }
  var open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    try {
      if (matches(url)) {
        this.addEventListener('load', function () {
          if (this.status < 200 || this.status >= 300) return;
          record(this.responseType === '' || this.responseType === 'text'
            ? this.responseText : this.response);
        });
      }
    } catch (e) {}
    return open.apply(this, arguments);
  };
  if (window.fetch) {
    var originalFetch = window.fetch;
    window.fetch = function (input) {
      var promise = originalFetch.apply(this, arguments);
      try {
        var url = typeof input === 'string' ? input : (input && input.url) || '';
        if (matches(url)) {
          promise.then(function (response) {
            if (response.ok) response.clone().json().then(record, function () {});
          }, function () {});
        }
      } catch (e) {}
      return promise;
    };
  }
})();
""" % {"host": QR_HOST, "path": QR_API_PATH}

READ_QR_JS = (
    "(function(){var q=window.__ikw_qr;"
    "return (location.hostname==='%s'&&q)?{token:q.token}:null;})()" % QR_HOST
)

# The expired view's button carries this aria-label; the narrow layout's
# combined copy/refresh button reads "Odśwież kod" only once expired.
REFRESH_QR_JS = r"""
(function () {
  var buttons = document.querySelectorAll('button');
  for (var i = 0; i < buttons.length; i++) {
    var label = (buttons[i].getAttribute('aria-label') || '').toLowerCase();
    var text = (buttons[i].textContent || '').replace(/\s+/g, ' ').trim();
    if (label.indexOf('odświeżenie kodu qr') >= 0 || text === 'Odśwież kod') {
      buttons[i].click();
      return true;
    }
  }
  return false;
})()
"""


@contextmanager
def register_capture(host, port, target):
    """Keep the QR script registered for the duration of a login attempt."""
    current = cdp_client.get_page_target(host, port, target.id)
    with cdp_client.cdp_socket(current.websocket_url) as sock:
        cdp_client.cdp_call(sock, 1, "Page.enable")
        cdp_client.cdp_call(
            sock, 2, "Page.addScriptToEvaluateOnNewDocument", {"source": QR_CAPTURE_JS}
        )
        # Chromium removes the registration when this CDP connection closes.
        yield


def deep_link(token):
    """The link the official page opens on a phone, or None for a bad token."""
    if not isinstance(token, str) or not token or len(token) > 512:
        return None
    if not all(33 <= ord(ch) < 127 for ch in token):
        return None
    return DEEP_LINK_PREFIX + token


MOBYWATEL_PAGE_PATH = "/mobywatel"
DASHBOARD_URL_ENV = "INFO_KIEROWCA_DASHBOARD_URL"


def save_current_code(path, token, now=time.time):
    """Publish the code on screen for the dashboard's /mobywatel page."""
    if deep_link(token) is None:
        return False
    try:
        fileio.write_private_text(path, json.dumps({"token": token, "captured_at": now()}))
        return True
    except OSError:
        return False


def forget_current_code(path):
    try:
        fileio.unlink(path)
    except OSError:
        pass


def current_link(path, now=time.time):
    """The deep link for a code still within its lifetime, else None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        age = now() - float(data["captured_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not 0 <= age < QR_LIFETIME_SECONDS:
        return None
    return deep_link(data.get("token"))


def enabled(environ=None, service_mode=None):
    """Whether this login should capture its code and push the /mobywatel link."""
    service_mode = SERVICE_MODE if service_mode is None else service_mode
    return bool(service_mode) and mobywatel_page_url(environ) is not None


def mobywatel_page_url(environ=None):
    """https URL of the dashboard's /mobywatel page as the phone reaches it.

    INFO_KIEROWCA_DASHBOARD_URL wins; otherwise the first extra dashboard host
    (INFO_KIEROWCA_ALLOWED_HOSTS, the VPN name the phone already uses). None
    when neither is set: a loopback address means nothing on a phone.
    """
    environ = os.environ if environ is None else environ
    base = (environ.get(DASHBOARD_URL_ENV) or "").strip().rstrip("/")
    if not base:
        try:
            hosts = sorted(guard.parse_extra_hosts(environ.get(guard.ALLOWED_HOSTS_ENV)))
        except ValueError:
            hosts = []
        if not hosts:
            return None
        base = f"https://{hosts[0]}"
    if not base.startswith("https://"):
        return None
    return base + MOBYWATEL_PAGE_PATH


def open_app_page(link):
    """HTML for /mobywatel: jump straight into the app, with a button fallback."""
    if link is None:
        return (
            "<!doctype html><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>mObywatel</title>"
            "<body style='font-family:system-ui;text-align:center;padding:3rem 1rem'>"
            "<p>No current login code. A new login notification arrives when the "
            "notifier needs you to log in.</p></body>"
        )
    href = html.escape(link, quote=True)
    return (
        "<!doctype html><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>mObywatel</title>"
        "<body style='font-family:system-ui;text-align:center;padding:3rem 1rem'>"
        "<p>Opening mObywatel...</p>"
        f"<p><a id='go' href='{href}' style='display:inline-block;padding:1rem 2rem;"
        "background:#2f6fde;color:#fff;border-radius:.6rem;text-decoration:none;"
        "font-size:1.2rem'>Open mObywatel</a></p>"
        "<script>location.replace(document.getElementById('go').href)</script></body>"
    )


class QrLoginPusher:
    """Called once per wait loop tick; pushes each new code exactly once.

    ``evaluate(expression)`` runs JS in the login tab and returns its value;
    ``push_code(link, number)`` sends the login reminder for a new code; ``push_exhausted()``
    says codes stopped refreshing. Errors from ``evaluate`` (Chrome
    mid-navigation) are expected and simply retried on the next tick.
    """

    def __init__(self, evaluate, push_code, push_exhausted, *, clock=time.monotonic,
                 logger=None, max_codes=MAX_PUSHED_CODES):
        self.evaluate = evaluate
        self.push_code = push_code
        self.push_exhausted = push_exhausted
        self.clock = clock
        self.log = logger or (lambda _message: None)
        self.max_codes = max_codes
        self.last_token = None
        self.captured_at = None
        self.next_refresh_at = None
        self.pushed = 0
        self.exhausted = False

    def tick(self):
        try:
            state = self.evaluate(READ_QR_JS)
        except Exception:
            return
        token = state.get("token") if isinstance(state, dict) else None
        if not token:
            return
        now = self.clock()
        if token != self.last_token:
            self.last_token = token
            self.captured_at = now
            self.next_refresh_at = now + QR_LIFETIME_SECONDS + REFRESH_GRACE_SECONDS
            self._push(token)
            return
        if self.exhausted or now < self.next_refresh_at:
            return
        if self.pushed >= self.max_codes:
            self.exhausted = True
            self.log(f"mObywatel code push: stopped after {self.pushed} code(s)")
            self.push_exhausted()
            return
        self.next_refresh_at = now + REFRESH_RETRY_SECONDS
        try:
            clicked = self.evaluate(REFRESH_QR_JS)
        except Exception:
            clicked = False
        if clicked:
            self.log("mObywatel code expired; requested a new one")

    def _push(self, token):
        link = deep_link(token)
        if link is None:
            self.log("mObywatel code push: unexpected token format, not sent")
            return
        self.pushed += 1
        outcome = self.push_code(link, self.pushed)
        detail = getattr(outcome, "detail", outcome)
        self.log(f"mObywatel code push #{self.pushed}: {detail}")
