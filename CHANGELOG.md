# Changelog

## 26 December 2026

### Changed

- What the rental admin knows and how it writes are examples now, with an invented apartment. The ones in use stay outside git.

## 25 December 2026

### Added

- Electricity month by month on the Power & cost page.
- A switch for listening on the Sound & speech page.
- How often the internet speed is tested, on the Network page.
- `startup.ps1` starts the service with Windows.
- More names for the dashboard can be allowed with `DESK_SONAR_HOSTS`.
- Tests for every part. They need no microphone, internet or Hermes.
- Documentation in `docs`.

### Changed

- Whatever changes something is a POST from the dashboard's own address. Old links that did it with a GET are refused.
- `service.py` only starts things. The rest is in `engine.py`, `store.py` and `web.py`.
- The apartment, the owners and their numbers are in `sewa.json`, outside git.
- `probe.py` tries every speaker, and names the microphones when the chosen one is missing.
- All packages are at their current versions and listed in `requirements.txt`.

### Removed

- The clean-up script for one night in October, old test scripts of the rental admin and the saved self-test.

### Fixed

- A missing microphone or speaker no longer ends the service. It is tried again every 10 seconds, also when it is plugged in later.
- A write that fails no longer blocks the ones after it, and the seconds it was for are saved later.
- Energy: hours in which the PC was off are not counted, and days older than 30 days are no longer 0.
- The weekly copy of the database takes seconds. It used to start over whenever the service wrote something.
- A speed test runs when it is due, not after every restart.
- A ping that Windows can't send is reported as a fault and not as an internet drop-out.
- One broken earthquake record no longer empties the list.
- The daily limit for notes also holds for the button.
- "Music for children" is music and not a person.
- The Talk page reads messages with unusual line breaks as a whole, and files called `CON` or `NUL` can be sent.
- The rental admin tells 45rb from 450rb, and gives up on a slow model after 20 seconds instead of 90.
- When it can't be checked who writes on WhatsApp, that person counts as a stranger.

## 11 to 24 December 2026

- The dashboard in black glass, with the likely cause of every movement and what needs attention first.
- Speech goes to a whisper.cpp server that other programs share.
- The rental admin runs on the local Qwen model.
- The Workshop service as a page.
- Strict security headers.

## October and November 2026

- First version: movement, gestures, distance and causes.
- PC sensors, electricity, network, map, alerts and notes.
- Sounds and speech.
- The Talk, Sewa and Cost pages.
