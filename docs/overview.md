# Overview

Last updated: 25 December 2026

## What this is

Desk Sonar is a service for one Windows PC that is always on. It senses movement at the desk with sound, listens to what happens in the room, measures the PC, and shows all of it on a dashboard. Everything is stored in one database on the PC.

## How it works

One Python process does the work, in threads that share the database:

1. **Movement.** The speaker plays a 21.5 kHz tone. Something that moves shifts the pitch of the echo, and that shift is what the service looks for, about 23 times a second. [How the sensing works](sensing.md) has the details.
2. **Sounds and speech.** Ten minutes of microphone sound are kept in memory. A second process names the sounds with YAMNet and sends the parts with speech to a whisper.cpp server on the same PC. Then the sound is thrown away and that process ends.
3. **The PC.** Temperatures, load and power every 10 seconds from LibreHardwareMonitor, a ping every 5 seconds, the busiest programs every minute, and a speed test every hour.
4. **Around the house.** Whether the phone is at home, from Tailscale. Weather, air quality and earthquakes for the map.
5. **Notes.** The numbers of the last ten minutes, the day, the month and all time go to Claude Haiku, next to what is usual, and come back as a short text.
6. **The dashboard.** A web server on `127.0.0.1:8740` serves the pages and their data. The live picture of the echo comes over one open connection.

Streams that break are opened again. When the speaker, the microphone, the sensors or the internet are gone, the rest goes on and the dashboard says what is missing.

Full detail is kept for 30 days. After that it becomes one row a minute, and those rows stay. Movements, notes, alerts and speed tests are never deleted. The database is copied to `data/backups` once a week, and the two newest copies are kept.

## Files

| Path | What it is |
| --- | --- |
| `service.py` | Starts everything |
| `engine.py`, `sonar.py` | The tone, the listening and the detection |
| `echo.py`, `diagnose.py`, `analysis.py` | Distance, the likely cause of a movement, and what counts as odd |
| `transcribe.py` | Sounds and speech |
| `pcmon.py`, `procscan.py` | The PC: sensors, power, network, programs |
| `homeintel.py` | Phone, map and alerts |
| `pulse.py`, `patterns.py` | The notes |
| `store.py`, `retention.py` | The database, and what is kept for how long |
| `web.py`, `gateway.py` | The web server, and passing requests on to the Workshop service |
| `dashboard.html` | The dashboard. Sewa, Talk, Cost and Workshop are pages of their own, with `skin.css` for the shared look |
| `sewa.py`, `hermes` | The rental page, and the assistant behind it. See [hermes/README.md](../hermes/README.md) |
| `bridge.py` | The Talk page: messages and files between a phone and the coding agent |
| `costpage.py` | The Cost page: what the coding agent used |
| `data` | The database, log, backups and files. Not in git |

## Privacy and safety

The dashboard answers only on this PC, unless you pass it on yourself, for example with Tailscale. It has no login of its own, so never open it to the internet without one in front. It refuses addresses it does not know, and changes that another website tries to make through your browser.

Sound never leaves the PC and is never saved. What was said is saved as text, and the ten-minute notes send that text to Anthropic. **Listening off** on the Sound & speech page stops both, and the motion sensor goes on.

The Talk page can give orders to an agent that runs commands on this PC. Its link contains a secret, so treat it like a password.

This goes out to other services:

| To | What |
| --- | --- |
| Anthropic | The numbers for the notes and the text of what was said. Only with an API key |
| ntfy.sh | The text of alerts, under a random name. Whoever knows the name can read them |
| Cloudflare | Speed tests |
| 1.1.1.1, 8.8.8.8 | Pings, and the route to the first one |
| Open-Meteo | The position, rounded to about 10 km |
| OpenStreetMap | The position, rounded to about 1 km, for the name of the area. Addresses you search for |
| ipinfo.io | The addresses on the internet path, to place them on the map |

The browser also loads fonts from Google, the map library from cdnjs, and map tiles from OpenStreetMap and RainViewer. The list of earthquakes comes from BMKG and nothing is sent there.

## Limits

- One speaker and one microphone can tell how far away something moved, but not in which direction, and not who it was.
- It sees only what moves. Someone who sits still is not there.
- Dogs and cats can hear 21.5 kHz.
- Not every speaker and microphone can do these high tones. `probe.py` tells.
- Electricity is estimated from what the processor and the graphics card report, about 15 to 25% off. A meter is better.
- The sensor names fit an AMD processor and graphics card. Other hardware needs changes to `MAP` in `pcmon.py`.
- Speech is set to Indonesian. The setting is `LANG` in `transcribe.py`.
