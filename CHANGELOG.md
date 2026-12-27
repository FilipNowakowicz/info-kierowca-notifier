# Changelog

All notable changes to **Info Kierowca Notifier** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## [Unreleased]

### Fixed
- If the app, the computer or the container stops right after the final booking click, the app now treats the booking as unknown: it asks you to check info-kierowca.pl and books nothing more until you turn "Auto-confirm the reservation" back on in Settings. Before, a second slot could be booked after 15 minutes.
- The same stop applies when a reservation was made but its date could not be saved. The push says so and asks you to set the date.
- A refused booking request is reported as unknown, not rejected, when the page still moved on to the confirmation step or the session had expired (401).
- A Settings save at the same moment as a booking can no longer bring back the old exam date.
- Turning auto-confirm off while a booking is running now stops the final click.

## [2.8.0] - 2026-12-23
Safer automatic booking, and faster booking in Docker. Thanks @tutuu9 for the waiting booking browser (#136). The fixes below are covered by automated tests with simulated answers; they **have not been tried on the live site**.

### Changed
- Docker: automatic booking starts from a browser that already waits on the reservation form with the centre and PKK profile filled in, instead of opening a new browser when a slot is found. The form never asks the site for dates while it waits, so it uses no searches. `"booking_standby": false` in `config.json` turns it off; on the desktop it is off unless set to `true` (#136).
- The booking steps check the page more often, so each step follows the previous one sooner (#136).
- When the site's answer to a booking is unclear (a server error, a lost connection or no answer), the reservation may exist. The app now turns "Auto-confirm the reservation" off and sends an urgent push asking you to check info-kierowca.pl. Turn it back on in Settings afterwards. Before, this was reported as a refusal, and a second slot could be booked (#146).

### Fixed
- Saving a Settings page that was open while the app booked a slot no longer brings back the old exam date, which could lead to booking a later slot (#140).
- A slow answer to the final booking click is no longer missed after 5 seconds (#142).
- An exam centre is no longer taken for another whose name contains it, such as "WORD Radom" and "WORD Radom M/E Grójec" (#143).
- The 15-minute wait after a booking attempt stays 15 minutes when the clocks change (#147).
- A login lock left behind by a crash or power cut no longer blocks automatic login after a restart (#145).
- Profil Zaufany SMS codes are accepted in the hour that repeats when summer time ends (#144).
- A connection cut off in the middle of an answer is treated as a network error, not a crash (#137).
- "Last successful search" on the dashboard is right when the server and the browser are in different time zones (#148).
- Docker: changing the PKK profile or category refills the waiting booking form (#141).
- Docker: a hand-set `booking_standby` is kept when Settings are saved (#139).
- Docker: `INFO_KIEROWCA_DASHBOARD_URL` from `.env` now reaches the container (#138).

## [2.7.0] - 2026-12-15
The Docker version can now run unattended around the clock: it can book, log in by itself with Profil Zaufany, and you can log in with mObywatel from a single phone. Thanks @tutuu9 for building all of it (#126, #127, #128, #129, #130, #131, #132, #133, #134).

### Added
- Docker: automatic booking works in the container, with the same Settings switches as the desktop app (all off by default). Its browser runs on the virtual screen, so you can watch it and pay in the login viewer (#130).
- After a reservation is created, a push says when it has to be paid, with a reminder 10 minutes before the deadline. The deadline is taken from the site when it names one, otherwise 30 minutes is assumed; this assumption **has not been confirmed on the live site** (#130).
- Docker: Profil Zaufany login without Android. The password comes from a Docker secret, and an iPhone Shortcuts automation forwards the SMS code to the dashboard, so the session renews itself overnight (#133).
- Docker: one-tap mObywatel login from the phone. The push links to the dashboard's `/mobywatel` page over your VPN, which opens mObywatel on the waiting login. The login code itself is never sent in a push (#131, #132).
- Optional Telegram copy of every push, for servers that can't reach ntfy.sh (#132).
- Optional Pushover wake-up alarm for a new reservation that needs paying. It rings through silent mode until you acknowledge it. Settings → Alerts can send a test alarm (#134).
- The dashboard shows how the app logs in and when the next automatic login is due (#133).

### Changed
- After a reservation is created, `current_slot_date` moves to the booked date, so only an earlier slot can be booked after it (#130).

### Fixed
- A reservation the site cancels seconds after creating it ("Brak miejsc na wybranym egzaminie") is reported as cancelled, not as reserved (#130).
- The mObywatel login no longer gets stuck on the gov.pl or "Aplikacja mObywatel" choosers, and no longer keeps clicking on the QR page (#127, #128, #129).

## [2.6.1] - 2026-12-08
Fixes a startup crash on Windows and other cases where the app stopped working without saying why. Thanks @tutuu9 for the report and fix (#122, #123).

### Fixed
- Windows: the app no longer crashes on startup with `PermissionError` (WinError 5) when it isn't allowed to change the attributes of its state folder (#122, #123).
- If the config or state folder can't be used at all, the app names the folder and explains what to do instead of crashing. On Windows this and other startup errors are shown in a message box (#124).
- Windows: folders created by the app keep the permissions of your user profile, so running from source as administrator can't lock you out of them later (#123).
- Windows: two copies of the app can no longer run and search at the same time (#124).
- A damaged `session.json` starts a new login instead of making every check fail, and a damaged `config.json` no longer stops the main page and Settings from loading (#124).
- Settings and session files are flushed to disk when saved, so a power cut is less likely to damage them (#124).

## [2.6.0] - 2026-12-07
Docker support for always-on Linux servers. Thanks @tutuu9 for proposing and building it (#115, #118).

### Added
- Docker Compose setup for running the app on a server without a desktop. The mObywatel QR code is shown through a password-protected browser viewer. Profil Zaufany login and automatic booking are not available in the container. See `docs/DOCKER.md` (#118).
- Optional `INFO_KIEROWCA_ALLOWED_HOSTS` setting for opening the dashboard through a private host name. It is empty by default, so only localhost is accepted (#118).

### Changed
- The dashboard, login and Settings pages fit phone screens, and the toolbar is always visible on touch devices (#118).
- CI now builds the Docker image and checks startup, the Chromium sandbox, port exposure and recovery after hard kills (#118).

### Fixed
- The dashboard's countdowns are correct when it is viewed from a different time zone than the app runs in (#118).

## [2.5.1] - 2026-12-06
Bug fixes, mostly for Windows and for notifications. Thanks @tutuu9 for the reports and fixes in #108 and #110.

### Fixed
- Windows: mObywatel login and the booking helper no longer crash when logging Polish text on systems with a non-Polish code page such as CP1251 (#109, #110, #111, #112).
- A slot alert that ntfy temporarily failed to accept is retried on later checks (up to two retries) instead of being marked as sent (#107, #108).
- Push notifications with non-ASCII characters in the title, including the one sent after an automatic reservation, are now sent (#113).
- Checking no longer stops silently after a failed status write or an invalid `poll_interval_seconds` in a hand-edited config (#113).
- A check running at the same time can no longer undo a fresh login or Reset account (#113, #114).
- A booking browser that failed to launch is retried, and auto-confirm is no longer held back for 15 minutes when the helper exits before submitting anything (#113).
- An unreadable relogin backoff file no longer bypasses the limit of 3 failed automatic Profil Zaufany logins (#113).
- Two login helpers started close together can no longer both run and submit the Profil Zaufany password twice (#114).
- Windows: saving or deleting state files is retried briefly while another process has them open, and state files are always read and written as UTF-8 (#114).

### Changed
- Running from source now requires Python 3.10 or newer (#103). The downloadable apps are not affected.
- The test suite now also runs on Windows in CI (#116).

## [2.5.0] - 2026-10-15
First release from this repository since 2.3.1. Includes the 2.4.x work by @dragon791 (#95, merged via #96; details in the 2.4.x entries below). Highlights and follow-up fixes:

### Fixed
- Session handling: the `__Host-Http-PUDO-DeviceId` cookie is now captured and sent, and a proactive relogin no longer continues with the old session (#92).
- Auto-select can no longer create a reservation by accident: wizard clicks before the final one are not retried after a lost browser response, since steps 2–4 share the "Zapisz i przejdź dalej" label.
- Restored the rule that the earliest acceptable exam date must be before the current booking.
- A paused standalone `--loop` resumes when the pause file is removed instead of waiting forever.
- Fixed the malformed User-Agent string.
- Network timeouts and dropped connections now count as "offline, will retry" instead of crashing a check; the request timeout is 25s (was 15s). Thanks @n1ghtmare13.

### Changed
- Searching now stops before the site's ~10 searches/hour limit (from local search history and `x-ratelimit-remaining`), not only after a 429.
- Default check interval is now 7 minutes (was 60 seconds); the systemd timer runs every 7 minutes (was every minute).
- Auto-confirm's toggle and confirmation dialog state that the existing booking is not cancelled.
- README, ADVANCED.md and CLAUDE.md updated for the reservation flow, search modes and rate limit.

## [2.4.6] - 2026-10-11
- Settings: changing the polling interval now resets the local countdown to the full new value even while paused; saving unrelated settings preserves the current countdown.

### FINAL8 scheduler corrections
- Fixed Pause countdown scheduling: ordinary polling now has one monotonic deadline; Pause converts it to a frozen process-local remaining duration, removes the active dashboard deadline, and Resume creates a new deadline from that exact remainder. This prevents the countdown from expiring in the background and avoids the stuck “check shortly” state after repeated Pause/Resume cycles.
- Server rate-limit deadlines remain absolute and continue to elapse while paused.
- Poll-loop startup logging now reports the configured polling interval rather than the fallback default.
- Pause/Resume state is fully published before the poll thread is woken, removing a race around resume actions.

### UI and localization
- Completed Polish translations in Settings for manual session refresh, the preferred-time-window hint, and the private ntfy notification-link instructions.
- Clarified that the Profil Zaufany login field expects the user email address.
- Expanded the multi-center search description to explain that it shows the earliest slots made available by up to five selected WORD centers.
- Clarified that the currently booked exam date is only a comparison point for alerts and reservation automation; the notifier does not change or cancel an existing reservation, and the portal may require cancellation to be confirmed before a new reservation can be created.
- Removed the “Experimental” label from the tested automatic slot-selection and reservation-creation settings.

### Added
- Added the current `/reservation` wizard automation for matching exam slots.
- Added optional automatic selection of the exact matching slot, confirmation of the slot modal, Polish language selection, and navigation to **Podsumowanie wstępnej rezerwacji** without submitting the reservation.
- Added optional automatic reservation creation through the portal's own final **Zapisz i przejdź dalej** button.
- Added CDP observation of `POST /bknd/exam/api/v1/Reservations/create` so the notifier can distinguish API success, HTTP/API rejection, network failure, and an unobserved response without logging the request payload.
- Added safe logging of reservation-create HTTP status and bounded response fields (`id`, `type`, `message`), with long numeric identifiers redacted from portal messages.
- Search hits now retain the winning WORD organization ID and theory/practice exam ID for reservation handoff.

### Changed
- Replaced the obsolete `/cases` “change date” flow with the live `/reservation` flow.
- Reservation opening always targets the concrete WORD from the winning search result, regardless of whether discovery used single- or multi-center search.
- Browser reservation automation always uses the portal's single-WORD flow and leaves the portal-provided start date unchanged.
- Krok 1 now follows the live portal order: SingleWord mode → target WORD autocomplete → PKK → profile number/category → submit.
- The basic **Open reservation** option now stops on Krok 2 after expanding the matching date, leaving the concrete slot for manual selection.
- **Auto-select** stops on the verified preliminary summary; nothing is submitted unless **Auto-confirm** is also enabled.
- **Auto-confirm** submits at most once, then observes the API/portal result without further interaction and leaves Chrome open for any confirmation or payment.
- Updated Polish and English automation descriptions to reflect reservation creation rather than the obsolete change-date workflow.

### Fixed
- Fixed stale rate-limit status after pause/resume: if the server cooldown expires while checking is paused, resuming no longer shows the old “search resumes at …” message.
- When a server rate-limit expires while checking is paused (including across an application restart), Resume now asks whether to check immediately or start the normal polling countdown; an active cooldown still counts down by wall-clock time.
- Pausing now freezes the ordinary polling schedule instead of letting empty polling intervals roll over in the background; an active server rate-limit still expires by wall-clock time and, once expired during pause, no new normal countdown starts until the user resumes.
- Restored the last successful slot/no-slot dashboard state after an expired rate-limit instead of showing “Waiting for first check”; existing results remain visible until a new successful search replaces them.
- Fixed the saved-password status text so switching Settings back to English restores the English wording instead of retaining the Polish translation.
- Fixed Krok 1 WORD selection by using `#word-input` autocomplete, including WORDs not present in the initial nearby-centers list.
- Fixed PKK/profile selection so the portal can populate the configured category automatically.
- Fixed Krok 1 submission and Krok 2 detection for Angular Material controls that remain mounted off-screen.
- Fixed final summary-button detection when the active submit button is below the viewport while inactive-step buttons remain mounted horizontally off-screen.
- Fixed exact date expansion using the live `mat-expansion-panel-header` structure.
- Fixed slot selection when multiple vehicle rows share the same date/time by choosing the first matching row in DOM order.
- Fixed Angular Material next-step detection when desktop/mobile labels share one button.
- Prevented repeated final reservation-create clicks with a single-fire browser marker and the existing confirm cooldown gate.
- Improved post-create diagnostics so persistent cookie UI cannot be mistaken for the reservation result; the create API response is authoritative and DOM observation is only a fallback/secondary confirmation.


## 2.4.5 — 2026-10-09

### Fixed
- Fixed opening the booking page after a matching exam slot is found.
- Correctly restores the `__Host-Http-PUDO-DeviceId` cookie using the
  host-only, Secure and HttpOnly attributes required by Chromium.
- Prevents Chrome DevTools Protocol `Storage.setCookies` from failing with
  `Invalid cookie fields` when launching the authenticated booking browser.


## [2.4.4] - 2026-10-09

### Changed
- Moved **Earliest acceptable exam date (optional)** from **Alerts** to **Exam and centers**.
- Single-center and multi-center modes now remember their earliest acceptable exam date independently.
- Either mode can keep the earliest acceptable exam date empty while the other mode uses a saved date.
- Per-mode earliest-date selections are persisted in `config.json` and survive application restarts.
- Existing configurations migrate the previously active `search_start_date` to the search mode that was active when the configuration was saved; the other mode starts empty.


## [2.4.3] - 2026-10-09

### Fixed
- Restored the 2.4.1 search-date range after the 2.4.2 frontend regression: earliest selectable date is today + 2 days and latest is today + 6 calendar months.
- The same search-date range again applies to both single-center and multi-center modes and is independent of the current booked exam date.
- Preserved the 2.4.1 localization and search-mode UI behavior while retaining the new per-mode WORD-center memory.


## [2.4.2] - 2026-10-09

### Fixed
- Search-mode switching now remembers the WORD-center selection separately for single-center and multi-center modes.
- Switching from multi-center to single-center no longer destroys the previously selected multi-center list.
- Switching back to multi-center restores the user's previous selection of up to 5 WORD centers.
- The remembered selections are persisted in `config.json` and survive application restarts.
- Existing 2.4.1 configurations are migrated automatically from the active `organization_ids` selection; selections already discarded by an older version cannot be reconstructed.


## [2.4.1] - 2026-10-08

### Fixed

#### Poll scheduling
- Removed polling jitter so configured polling intervals are now predictable.
- Saving Settings no longer triggers an immediate availability search.
- Changing the polling interval now reschedules the next search from the moment the settings are saved.
- Increasing or decreasing the polling interval correctly resets the countdown to the newly configured interval.

#### Relogin and scheduled searches
- Fixed an issue where automatic relogin could replace a scheduled availability search.
- A search that becomes due while the session requires renewal is now kept as pending.
- After successful relogin, a pending search is performed immediately.
- The next polling interval starts after the delayed search is actually performed.
- Proactive session renewal no longer causes a scheduled search to be lost.

#### Rate-limit handling
- Server-provided rate-limit timing is now authoritative.
- `x-ratelimit-reset` and `Retry-After` are used to determine when searching may resume after HTTP 429.
- The notifier does not perform an availability search before the server-defined resume time.
- Current slot results are preserved while temporarily rate-limited.
- Improved handling of server-side search quota windows.

#### Search date range
- Removed the previous local 31-day search restriction.
- The earliest selectable search date is now today + 2 days.
- The latest selectable search date is now today + 6 calendar months.
- The same date-range rules are used for single-center and multi-center searches.
- The search range is no longer restricted by the date of an existing booking.

#### Dashboard
- Improved rate-limit status and resume countdown presentation.
- Current slots now represent only the latest successful search instead of being merged with historical results.
- Previously retrieved slots remain visible during rate limiting with an indication that they may no longer be current.
- Improved Polish and English localization.
- Corrected singular/plural forms for available spots.
- Date formatting now follows the language selected in the dashboard.

### Security

- Removed temporary authentication network diagnostics from the production authentication flow.
- Removed HTTP response-body logging from request and parsing error diagnostics.
- Authentication and rate-limit diagnostics now record only non-sensitive metadata.
- Passwords, SMS/OTP codes, session cookies, authorization data, and PKK data are not intentionally written to application logs.
- Authentication-related headers continue to be stripped on cross-origin redirects.
- The dashboard remains bound to the local loopback interface.
- Existing secure native credential-storage requirements remain enforced.

### Diagnostics

- Improved scheduler logging to distinguish timer rescheduling from actual availability searches.
- Added explicit logging when a scheduled search is waiting for relogin.
- Added logging when a pending search resumes immediately after successful relogin.
- Added safe rate-limit diagnostics for session-refresh and availability-search requests.
- Rate-limit diagnostics include HTTP status and available server-provided limit metadata without recording response bodies or authentication data.

### Changed

- Polling frequency remains user-configurable and is not artificially increased by the application.
- Local rate-limit calculations are used only as a fallback when authoritative server timing is unavailable.
- Session refresh is performed before an availability search and failed authentication prevents the scheduled search from being sent until authentication is restored.

### Notes

- Availability-search quotas and limits are controlled by `info-kierowca.pl` and may change independently of the notifier.
- Users may configure frequent polling. If the server-side request limit is reached, the notifier waits until searching is permitted again.
- Session renewal may temporarily delay a scheduled search; after successful renewal, the pending search is executed immediately.
- Antivirus, SmartScreen, or other endpoint-security software may inspect newly built or downloaded executables. This is external to the notifier and is not treated as an application error.


## [2.4.0]

### Added

- Added **single-center search mode** using the `OneCenterExam` endpoint.
- Added **multi-center search mode** using the `MultipleCentersExams` endpoint.
- Added support for selecting up to 5 WORD centers in multi-center mode.
- Added automatic padding of multi-center API requests to exactly 5 organization IDs, as required by the API, while filtering filler-center results from returned matches.
- Added support for searching exam slots from **2 days ahead up to 6 calendar months ahead**.
- Added display of **all currently available matching exam slots** on the dashboard, grouped by date.
- Added dedicated handling of HTTP `429 Too Many Requests`.
- Added support for the observed API search limit of **10 requests per rate-limit window**.
- Added support for `x-ratelimit-limit`, `x-ratelimit-remaining`, `x-ratelimit-reset`, and `Retry-After` response headers.
- Added server-directed search resume timing after rate limiting.
- Added local rate-limit timing as a fallback when usable server timing information is unavailable.
- Added `rate_limited` notifier status and dashboard countdown until searching resumes.
- Added tracking of the last successful search independently from the last search attempt.
- Added persistence of the last successfully confirmed slot results during temporary rate limiting.
- Added localized rate-limit and stale-result messages.
- Added locale-aware date formatting for Polish and English.
- Added correct English and Polish available-place pluralization.
- Added `__Host-Http-PUDO-DeviceId` to persisted Profil Zaufany authentication cookies.

### Changed

- Removed the previous local **31-day exam search limit**.
- Search start date is no longer limited by the date of the currently booked exam.
- Search-date validation is now consistent between the frontend and backend.
- Six-month date calculations use calendar-month semantics with safe end-of-month handling.
- Dashboard now presents the complete current set of matching slots instead of only the earliest result.
- Dashboard dates now follow the application's selected language instead of the browser/operating-system locale.
- Dashboard slot-list spacing and scrolling were improved.
- Successful searches returning no matching slots now clear previously displayed current results.
- Rate-limited searches preserve the most recently confirmed results and mark them as potentially stale.
- Polling frequency remains user-configurable between **15 and 1800 seconds**; API quota exhaustion is handled independently by the rate-limit mechanism.
- After HTTP 429, server-provided `x-ratelimit-reset` and `Retry-After` values now take precedence over locally estimated reset timing.
- When both usable server timing values are available, the later time is used with an additional safety margin.
- Locally recorded successful-search timestamps are retained only as a fallback when the server provides no usable reset information.
- Search requests are suppressed while the application is waiting for the server-side rate limit to reset.
- Session refresh requests may continue while search requests are rate-limited, keeping the authenticated session available for the next search.
- English slot-count formatting in logs and push notifications now correctly uses `1 spot` and `N spots`.
- New interface text and validation messages are handled through the centralized `web/localization.py` localization layer.
- Profil Zaufany proactive re-login now ends the current notifier cycle after triggering authentication refresh, preventing continued use of stale in-memory session data.
- Application version changed from **2.3.1 to 2.4.0**.

### Fixed

- Fixed premature search-resume calculation after HTTP 429 when locally estimated timing was earlier than the reset information returned by the server.
- Fixed repeated unnecessary search requests while waiting for the API rate limit to reset.
- Fixed current slot results disappearing when the API temporarily returns HTTP 429.
- Fixed `1 spots` wording in notifier logs and push notifications.
- Fixed Profil Zaufany session persistence by retaining the device-identification cookie required by the authentication flow.
- Fixed restoration of `__Host-Http-*` cookies with appropriate cookie attributes.
- Fixed stale session data being used after proactive Profil Zaufany re-authentication was triggered.
- Fixed obsolete UI messages referring to the old 31-day search window.
- Fixed inconsistent Polish/English date presentation on the dashboard.
- Fixed Polish plural forms for available exam places.
- Fixed end-of-month rollover when calculating the maximum selectable search date six months ahead.
