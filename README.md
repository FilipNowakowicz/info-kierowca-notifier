# Info-Kierowca Notifier — wolne terminy egzaminu na prawo jazdy

### Notifications and reservation assistance

[Pełna dokumentacja po polsku](README.pl.md) · English

**Po polsku:** Bezpłatna i otwartoźródłowa alternatywa dla aplikacji takich jak
Złap Termin, PrawkoBot, PrawkoSniper, Szybki Egzamin i SzybkiePrawko. Wyszukuje
wolne, wcześniejsze terminy egzaminu na prawo jazdy w WORD, wysyła powiadomienia
i może automatycznie otworzyć proces rezerwacji znalezionego terminu w info-kierowca.pl.
Działa na Twoim komputerze, bez abonamentu i przekazywania sesji zewnętrznemu
operatorowi. Logujesz się raz przez Profil Zaufany, a kolejne logowania i
odnawianie sesji odbywają się automatycznie.

Find earlier Polish driving exam dates and quickly open or automate the reservation flow on
[info-kierowca.pl](https://info-kierowca.pl). Sign in once with Profil Zaufany, and the app keeps
your session active, monitors your chosen exam centers, and alerts you on the dashboard and your
phone when a suitable slot appears. Slots earlier than your current booking count as better. When one appears, you can choose it yourself or let the optional automation select it, verify the preliminary summary, and create the reservation through the portal.

## Features

- **Sign in once:** Profil Zaufany login and session renewal can run automatically.
- **Find the right slot:** monitor selected WORD centers, exam types, dates, and times.
- **Get notified immediately:** see matches on the dashboard and receive optional phone alerts.
- **Reservation assist:** open the right WORD's reservation flow, optionally select the slot and create the reservation for you.
- **Keep control of your data:** credentials and session stay on your computer.
- **Use it for free:** open source, MIT-licensed, and subscription-free.

## Download

| Windows | macOS | Linux |
|---|---|---|
| [Download `.exe`](../../releases/latest/download/info-kierowca-notifier-windows.exe) | [Download](../../releases/latest/download/info-kierowca-notifier-macos) | [Download](../../releases/latest/download/info-kierowca-notifier-linux) |

[View all releases and release notes](../../releases)

---

<p align="center">
  <img src="docs/dashboard.png" alt="Dashboard showing a found slot" width="760">
  <br>
  <em>The dashboard when an earlier slot is found</em>
</p>

## Get started

1. Download the build for your OS above — no installer or Python installation required.
2. Run it. A browser tab opens automatically.
3. Choose **Profil Zaufany** (recommended), enter your username and password, and pair Google
   Messages Web when prompted. This lets the app complete both the initial login and later
   session renewals automatically. Google Messages Web needs an Android phone; on an iPhone you
   can type the SMS code into the login window yourself, so renewals need you each time.
   mObywatel QR login remains available as a manual fallback.
4. Confirm the PKK number/license category it found for you (or fill them in manually if needed) and pick your exam center(s).
5. Enter the date of the exam you're currently booked for — only slots before it count as better —
   then set the earliest acceptable exam date, your other search criteria, and how you want to be
   notified.

That's it — from then on, that browser tab is your dashboard, with a **Quit** button whenever you
want to shut it down.

**First run only:** since these builds aren't code-signed, Windows/macOS will show a one-time
warning. Windows: click "More info" → "Run anyway". macOS: right-click the file → "Open".

## How it works

### Authentication

Profil Zaufany is the recommended login method because it can renew expired sessions without
waiting for a QR scan. mObywatel QR login remains available as a manual alternative. Profil
Zaufany stores the password only in the operating system's
credential vault (Windows Credential Manager, macOS Keychain, or a supported
Linux Secret Service); it is never written to `config.json` or page source.
Pair Google Messages Web once in the app's dedicated Chrome profile so fresh
PZePUAP verification messages can be read during unattended relogin. If no
secure credential backend is available, Profil Zaufany setup fails closed.

Pairing Google Messages Web is required for automatic Profil Zaufany login and
session recovery. Because the government and Google page structure is external
and may change, watch one complete live login before relying on unattended recovery.

It checks the same endpoints info-kierowca.pl's own site uses to show you slots (multi-center or
single-center search) — it just does that automatically, on a timer, instead of you refreshing
the page by hand. Checking is strictly read-only: no booking, no reserving, nothing beyond checking
availability. The site allows about 10 searches per hour, so the app checks every 7 minutes by
default and waits rather than going over the limit.

If you turn on the reservation assist (on by default, toggle with `auto_open_browser`), a matching
slot also opens a Chrome window already logged in with your session. Regardless of whether the slot
was found in single- or multi-center search, the browser opens the normal reservation flow for the
WORD where that slot was found and loads that centre's available exams. By default it stops on the
available-exams screen so you still choose the slot yourself.
Settings → Automation has two optional toggles, both off by default: auto-select chooses the exact
matching slot and advances to the preliminary reservation summary without submitting anything;
auto-confirm additionally verifies that summary and lets the portal create the reservation, leaving
the browser open for any required confirmation/payment. Auto-confirm creates a new reservation — it
does not cancel your existing booking. See [docs/ADVANCED.md](docs/ADVANCED.md).

The info-kierowca.pl session still expires after roughly an hour. With Profil Zaufany configured,
the app starts refreshing it five minutes before the estimated expiry: it opens its dedicated
Chrome profile, submits the securely stored credentials, reads the fresh PZePUAP verification
code from the paired Google Messages Web tab, and restores the session automatically. Settings
can run this browser headlessly so no window appears during automatic renewal. With mObywatel
selected, it waits for actual expiry, then opens the QR screen for you to scan. See
[Auto-relogin on session expiry](docs/ADVANCED.md#auto-relogin-on-session-expiry) for requirements,
fallback behavior, and troubleshooting.

Your session cookies and PKK number never go anywhere except info-kierowca.pl itself.

It relies on an undocumented API that info-kierowca.pl could change or block at any time, so use
it at your own risk and in line with the site's terms of service.

## Notifications

During setup you'll get a private link — install the [ntfy app](https://ntfy.sh/app) and
subscribe to it exactly to get a push the moment a slot appears in your chosen window.

## Running from source / advanced setup

Want to run this from source, use it on Linux with systemd, or see exactly how the auto-login
works? See [docs/ADVANCED.md](docs/ADVANCED.md).

To keep it running on an always-on Linux server or VPS, see
[docs/DOCKER.md](docs/DOCKER.md).

## Contributing

Issues and PRs welcome.
I no longer have access to info-kierowca.pl, so changes need to be tested against the live site
by whoever makes them. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and guidelines.

## License

MIT — see [LICENSE](LICENSE).
