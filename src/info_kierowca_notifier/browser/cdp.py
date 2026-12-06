#!/usr/bin/env python3
"""Shared Chrome DevTools Protocol (CDP) helpers for reading (and, for
booking.reschedule, writing) info-kierowca.pl session cookies via a
Chrome instance's local remote-debugging port. Used by pull_session_cookies.py
(manual, Chrome already running), auth.session (launches Chrome itself and
waits for login), and booking.reschedule (launches Chrome
and injects an already-saved session instead of waiting for a fresh login).

Everything here talks to 127.0.0.1 only and writes straight to session.json.
Nothing is sent to info-kierowca.pl, ntfy.sh, or anywhere else by this module.
"""
import base64
import contextlib
import json
import os
import socket
import struct
import threading
import time
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

from info_kierowca_notifier import fileio
from info_kierowca_notifier.paths import CONFIG_DIR, SESSION_FILE

COOKIE_NAMES = {"__Secure-PUDOJT", "__Secure-PUDOJTMD", "__Host-Http-PUDO-DeviceId"}
DOMAIN_SUFFIX = "info-kierowca.pl"


class TargetNotFoundError(RuntimeError):
    """Raised when an explicitly requested CDP page target is unavailable."""


class StaleTargetError(TargetNotFoundError):
    """Raised when a target that was selected earlier has since disappeared."""


class ExecutionContextLostError(RuntimeError):
    """Raised when a retained target is navigating between JS contexts."""


@dataclass(frozen=True)
class PageTarget:
    """Stable metadata for one debuggable Chrome page target.

    Keep this object (especially ``id``), rather than re-selecting a tab by
    position after a navigation opens another tab.
    """

    id: str
    url: str
    title: str
    websocket_url: str
    type: str = "page"

    @classmethod
    def from_cdp(cls, raw):
        return cls(
            id=raw.get("id", ""), url=raw.get("url", ""),
            title=raw.get("title", ""), websocket_url=raw.get("webSocketDebuggerUrl", ""),
            type=raw.get("type", ""),
        )


def ws_handshake(sock, host, path):
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    )
    sock.sendall(req.encode())
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("Chrome closed the connection during handshake")
        resp += chunk
    if b" 101 " not in resp.split(b"\r\n", 1)[0]:
        raise ConnectionError(f"WebSocket handshake failed: {resp[:200]!r}")


def ws_send_text(sock, text):
    ws_send_frame(sock, 0x1, text.encode())


def ws_send_frame(sock, opcode, payload=b""):
    mask = os.urandom(4)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    length = len(payload)
    header = bytearray([0x80 | opcode])  # FIN + opcode
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header += struct.pack(">H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", length)
    sock.sendall(bytes(header) + mask + masked)


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Chrome closed the connection")
        buf += chunk
    return buf


def ws_recv_message(sock):
    """Read one full (possibly fragmented) WebSocket message, ignoring pings."""
    parts = []
    while True:
        first2 = _recv_exact(sock, 2)
        fin = first2[0] & 0x80
        opcode = first2[0] & 0x0F
        length = first2[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", _recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack(">Q", _recv_exact(sock, 8))[0]
        payload = _recv_exact(sock, length) if length else b""
        if opcode == 0x9:  # ping -> pong, then keep waiting
            ws_send_frame(sock, 0xA, payload)
            continue
        if opcode == 0xA:  # pong -- not message data, keep waiting
            continue
        if opcode == 0x8:  # close -- payload is a status code, not JSON
            raise ConnectionError("Chrome closed the websocket")
        parts.append(payload)
        if fin:
            break
    return b"".join(parts).decode()


def cdp_call(sock, req_id, method, params=None):
    ws_send_text(sock, json.dumps({"id": req_id, "method": method, "params": params or {}}))
    while True:
        msg = json.loads(ws_recv_message(sock))
        if msg.get("id") == req_id:
            if "error" in msg:
                raise RuntimeError(f"{method} failed: {msg['error']}")
            return msg.get("result", {})
        # else: an unrelated event fired in the meantime — keep reading


class NetworkObserver:
    """Collect bounded, metadata-only Network events for one explicit target."""
    def __init__(self, host, port, target, monotonic=None):
        self.host, self.port, self.target = host, port, target
        self.monotonic = monotonic or time.monotonic
        self.started = None
        self.events, self._requests = [], {}
        self._stop = threading.Event()
        self._sock = None
        self._thread = None
        self._manager = None

    def start(self):
        current = get_page_target(self.host, self.port, _target_id(self.target))
        manager = cdp_socket(current.websocket_url)
        self._manager = manager
        self._sock = manager.__enter__()
        cdp_call(self._sock, 1, "Network.enable", {"maxTotalBufferSize": 0})
        self.started = self.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _safe_url(self, url):
        p = urlparse(url or "")
        if p.scheme not in ("http", "https"):
            return ""
        return f"{p.scheme}://{p.netloc}{p.path or '/'}"

    def _run(self):
        while not self._stop.is_set():
            try: msg = json.loads(ws_recv_message(self._sock))
            except Exception: break
            self.process_message(msg)

    def process_message(self, msg):
        method, params = msg.get("method", ""), msg.get("params", {})
        rid = params.get("requestId")
        if method == "Network.requestWillBeSent":
            request = params.get("request", {})
            url = self._safe_url(request.get("url"))
            host = (urlparse(url).hostname or "").lower()
            if host == DOMAIN_SUFFIX or host.endswith("." + DOMAIN_SUFFIX):
                item = {"elapsed_seconds": round(self.monotonic()-self.started, 3), "event": "request",
                        "request_id": rid, "method": request.get("method", ""), "url": url,
                        "resource_type": params.get("type", "")}
                redirect = params.get("redirectResponse") or {}
                if redirect: item["redirect_status"] = redirect.get("status")
                self._requests[rid] = True
                self.events.append(item)
        elif rid in self._requests and method == "Network.responseReceived":
            response = params.get("response", {})
            self.events.append({"elapsed_seconds": round(self.monotonic()-self.started, 3), "event": "response",
                                "request_id": rid, "status": response.get("status"),
                                "url": self._safe_url(response.get("url")), "resource_type": params.get("type", "")})
        elif rid in self._requests and method in ("Network.loadingFinished", "Network.loadingFailed"):
            item = {"elapsed_seconds": round(self.monotonic()-self.started, 3),
                    "event": "finished" if method.endswith("Finished") else "failed", "request_id": rid}
            if method.endswith("Failed"):
                item["error"] = str(params.get("errorText", ""))[:120]
            self.events.append(item)

    def stop(self):
        self._stop.set()
        if self._sock:
            try: self._sock.shutdown(socket.SHUT_RDWR)
            except Exception: pass
        if self._thread: self._thread.join(timeout=1)
        if self._manager:
            try: self._manager.__exit__(None, None, None)
            except Exception: pass
        return list(self.events)


def wait_for_debug_port(host, port, timeout=15):
    """Poll /json/version until Chrome's debug port answers, or raise TimeoutError."""
    url = f"http://{host}:{port}/json/version"
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                return json.loads(resp.read())
        except Exception as e:
            last_err = e
            time.sleep(0.5)
    raise TimeoutError(f"Chrome debug port never came up at {url}: {last_err}")


def browser_ws_url(host, port):
    """Websocket URL of the browser-level debugger target."""
    with urllib.request.urlopen(f"http://{host}:{port}/json/version", timeout=5) as resp:
        return json.loads(resp.read())["webSocketDebuggerUrl"]


def close_browser(host, port):
    """Ask the dedicated Chromium instance on ``port`` to close cleanly."""
    with cdp_socket(browser_ws_url(host, port)) as sock:
        cdp_call(sock, 1, "Browser.close")


def list_page_targets(host, port):
    """Return metadata for every current page target, in Chrome's order."""
    with urllib.request.urlopen(f"http://{host}:{port}/json", timeout=5) as resp:
        raw_targets = json.loads(resp.read())
    return [PageTarget.from_cdp(raw) for raw in raw_targets if raw.get("type") == "page"]


def get_page_target(host, port, target_id):
    """Return ``target_id`` if it still exists, else raise StaleTargetError."""
    for target in list_page_targets(host, port):
        if target.id == target_id:
            return target
    raise StaleTargetError(f"CDP page target {target_id!r} no longer exists")


def find_page_target(host, port, *, target_id=None, host_match=None, url_match=None, title_match=None):
    """Find one page target by explicit ID or URL/host/title criteria.

    A supplied criterion is mandatory.  This deliberately never falls back to
    another page: a changed tab order must not redirect browser automation.
    """
    if not any((target_id, host_match, url_match, title_match)):
        raise ValueError("Specify target_id, host_match, url_match, or title_match")
    for target in list_page_targets(host, port):
        if target_id and target.id != target_id:
            continue
        parsed_host = (urlparse(target.url).hostname or "").lower()
        expected_host = host_match.lower() if host_match else ""
        if host_match and parsed_host != expected_host and not parsed_host.endswith("." + expected_host):
            continue
        if url_match and url_match.lower() not in target.url.lower():
            continue
        if title_match and title_match.lower() not in target.title.lower():
            continue
        return target
    criteria = ", ".join(
        f"{name}={value!r}" for name, value in (
            ("target_id", target_id), ("host_match", host_match),
            ("url_match", url_match), ("title_match", title_match),
        ) if value
    )
    raise TargetNotFoundError(f"No CDP page target matches {criteria}")


def page_ws_url(host, port, *, target_id=None, host_match=None, url_match=None, title_match=None):
    """Return a requested page target's socket URL, or None with no pages.

    The no-criteria form remains for legacy single-tab callers only.  Any
    requested match is strict and raises TargetNotFoundError if absent.
    """
    if any((target_id, host_match, url_match, title_match)):
        return find_page_target(
            host, port, target_id=target_id, host_match=host_match,
            url_match=url_match, title_match=title_match,
        ).websocket_url
    pages = list_page_targets(host, port)
    return pages[0].websocket_url if pages else None


@contextlib.contextmanager
def cdp_socket(ws_url):
    """Connected, handshaken websocket to `ws_url`, closed on exit."""
    parsed = urlparse(ws_url.replace("ws://", "http://"))
    sock = socket.create_connection((parsed.hostname, parsed.port), timeout=5)
    try:
        ws_handshake(sock, f"{parsed.hostname}:{parsed.port}", parsed.path)
        yield sock
    finally:
        sock.close()


def fetch_cookies(host, port):
    """Return the raw list of cookie dicts Chrome reports via Storage.getCookies."""
    with cdp_socket(browser_ws_url(host, port)) as sock:
        result = cdp_call(sock, 1, "Storage.getCookies")
    return result.get("cookies", [])


def set_cookies(host, port, cookies):
    """Inject `cookies` (name -> value) into Chrome's cookie jar for
    info-kierowca.pl via Storage.setCookies (browser-level, same target as
    fetch_cookies) — call before the profile's first navigation there so the
    site sees an already-authenticated session instead of a login page.

    The two __Secure-* session cookies remain script-readable because the
    site's frontend uses document.cookie for its logged-in UI state. The
    __Host-Http-* device cookie is different: Chromium requires it to be
    host-only, Secure, Path=/ and HttpOnly.
    """
    cookie_params = []
    for name, value in cookies.items():
        if name.startswith("__Host-Http-"):
            cookie_params.append({
                "name": name,
                "value": value,
                "url": f"https://{DOMAIN_SUFFIX}/",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "sameSite": "Lax",
            })
        else:
            cookie_params.append({
                "name": name,
                "value": value,
                "domain": DOMAIN_SUFFIX,
                "path": "/",
                "secure": True,
                "httpOnly": False,
                "sameSite": "Lax",
            })
    with cdp_socket(browser_ws_url(host, port)) as sock:
        cdp_call(sock, 1, "Storage.setCookies", {"cookies": cookie_params})


def create_page_target(
    host, port, url="about:blank", *, registration_timeout=1.5,
    poll_interval=0.05, monotonic=None, sleep=None,
):
    """Create and return a new page target without depending on tab order.

    Chrome can acknowledge ``Target.createTarget`` just before the new page
    appears in ``/json``.  Poll only for the returned target ID for a short,
    bounded interval; never substitute another page while registration is in
    flight.  The clock and sleeper are injectable for deterministic tests.
    """
    with cdp_socket(browser_ws_url(host, port)) as sock:
        result = cdp_call(sock, 1, "Target.createTarget", {"url": url})
    target_id = result.get("targetId")
    if not target_id:
        raise RuntimeError("Chrome did not return a target ID for the new tab")
    monotonic = monotonic or time.monotonic
    sleep = sleep or time.sleep
    deadline = monotonic() + max(0, registration_timeout)
    while True:
        try:
            return get_page_target(host, port, target_id)
        except StaleTargetError:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TargetNotFoundError(
                    f"Created CDP page target {target_id!r} did not register "
                    f"within {registration_timeout:g} seconds"
                )
            sleep(min(max(0, poll_interval), remaining))


def _target_id(target):
    return target.id if isinstance(target, PageTarget) else target


def navigate_target(host, port, target, url, script=None):
    """Optionally inject a script then navigate exactly ``target``.

    Target existence is checked immediately before opening its websocket.  A
    closed tab therefore fails loudly instead of selecting a replacement tab.
    """
    current = get_page_target(host, port, _target_id(target))
    with cdp_socket(current.websocket_url) as sock:
        cdp_call(sock, 1, "Page.enable")
        if script:
            cdp_call(sock, 2, "Page.addScriptToEvaluateOnNewDocument", {"source": script})
        cdp_call(sock, 3, "Page.navigate", {"url": url})


def evaluate_in_target(host, port, target, expression):
    """Evaluate JavaScript in exactly ``target`` and return its JSON value."""
    current = get_page_target(host, port, _target_id(target))
    with cdp_socket(current.websocket_url) as sock:
        result = cdp_call(
            sock, 1, "Runtime.evaluate", {"expression": expression, "returnByValue": True}
        )
    return result.get("result", {}).get("value")


def call_function_in_target(host, port, target, function_declaration, arguments=None):
    """Call JavaScript in exactly ``target`` with CDP value arguments.

    Authentication secrets belong in the protocol arguments, never formatted
    into the function source (where diagnostics or exceptions might expose
    them).
    """
    current = get_page_target(host, port, _target_id(target))
    params = {
        "functionDeclaration": function_declaration,
        "arguments": [{"value": value} for value in (arguments or [])],
        "returnByValue": True,
        "awaitPromise": True,
    }
    try:
        with cdp_socket(current.websocket_url) as sock:
            global_result = cdp_call(sock, 1, "Runtime.evaluate", {"expression": "globalThis"})
            object_id = global_result.get("result", {}).get("objectId")
            if not object_id:
                raise ExecutionContextLostError("Target page execution context is unavailable")
            params["objectId"] = object_id
            result = cdp_call(sock, 2, "Runtime.callFunctionOn", params)
    except RuntimeError as exc:
        detail = str(exc).lower()
        if ("cannot find context with specified id" in detail or
                "execution context was destroyed" in detail):
            raise ExecutionContextLostError(
                "Target page execution context changed during navigation"
            ) from exc
        raise
    if result.get("exceptionDetails"):
        raise RuntimeError("Target page function failed")
    return result.get("result", {}).get("value")


def insert_text_in_target(host, port, target, text):
    """Insert text through Chrome's input pipeline in exactly ``target``.

    The value is carried as a CDP protocol parameter, not JavaScript source.
    This more closely matches real typing for framework-controlled forms.
    """
    current = get_page_target(host, port, _target_id(target))
    with cdp_socket(current.websocket_url) as sock:
        cdp_call(sock, 1, "Input.insertText", {"text": text})


def bring_target_to_front(host, port, target):
    """Focus exactly ``target``; raise if it has disappeared."""
    current = get_page_target(host, port, _target_id(target))
    with cdp_socket(current.websocket_url) as sock:
        cdp_call(sock, 1, "Page.bringToFront")


def navigate(host, port, url, target=None):
    """Navigate ``target`` or, for legacy callers, the current first page."""
    if target is not None:
        return navigate_target(host, port, target, url)
    ws_url = page_ws_url(host, port)
    if ws_url is None:
        raise TargetNotFoundError("No page target found to navigate")
    with cdp_socket(ws_url) as sock:
        cdp_call(sock, 1, "Page.navigate", {"url": url})


def evaluate_in_page(host, port, expression, target=None, **match):
    """Run a JS expression in the first open page/tab and return its value.

    Unlike fetch_cookies (which talks to the browser-level debugger target,
    fine for the browser-scoped Storage.getCookies), Runtime.evaluate needs
    a specific page target's own websocket — so this queries /json for the
    open tabs first.
    """
    if target is not None:
        return evaluate_in_target(host, port, target, expression)
    ws_url = page_ws_url(host, port, **match)
    if ws_url is None:
        return None
    with cdp_socket(ws_url) as sock:
        result = cdp_call(
            sock, 1, "Runtime.evaluate", {"expression": expression, "returnByValue": True}
        )
    return result.get("result", {}).get("value")


def inject_and_navigate(host, port, url, script, target=None):
    """Register `script` to run on every future document in the first open
    page/tab, then navigate it to `url`. `script=None` skips the injection
    and just navigates (see navigate()).

    Page.addScriptToEvaluateOnNewDocument runs before any of a document's
    own scripts — including across cross-origin navigations within the same
    target — so a script registered here is already watching the DOM from
    the very first paint of `url` (and every redirect after it), instead of
    only reacting after our own next poll tick.
    """
    if target is not None:
        return navigate_target(host, port, target, url, script=script)
    ws_url = page_ws_url(host, port)
    if ws_url is None:
        raise TargetNotFoundError("No page target found to navigate")
    with cdp_socket(ws_url) as sock:
        cdp_call(sock, 1, "Page.enable")
        if script:
            cdp_call(sock, 2, "Page.addScriptToEvaluateOnNewDocument", {"source": script})
        cdp_call(sock, 3, "Page.navigate", {"url": url})


def extract_info_kierowca_cookies(raw_cookies, all_cookies=False):
    cookies = {}
    for c in raw_cookies:
        domain = c.get("domain", "").lstrip(".")
        if domain != DOMAIN_SUFFIX and not domain.endswith("." + DOMAIN_SUFFIX):
            continue
        if not all_cookies and c["name"] not in COOKIE_NAMES:
            continue
        cookies[c["name"]] = c["value"]
    return cookies


def write_session_file(cookies):
    """Same atomic-write-at-0600 pattern as notifier.save_json() (see its own
    docstring for why the old open()-then-chmod-after ordering left a brief
    world-readable window): os.open()'s mode argument applies before any
    data is written, and os.rename (Path.replace) carries that mode onto
    SESSION_FILE when it lands, so no separate chmod is needed afterward.
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    CONFIG_DIR.chmod(0o700)
    with fileio.exclusive(SESSION_FILE):  # see notifier.save_refreshed_session()
        fileio.write_private_text(
            SESSION_FILE, json.dumps({"cookies": cookies, "captured_at": time.time()}, indent=2)
        )
