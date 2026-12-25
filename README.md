# desk-sonar

Motion detection in front of the PC with no extra hardware: the speaker plays an inaudible 21.5 kHz tone and the mic listens for Doppler-shifted echoes from anything moving.

## Hardware used (Uranium PC)

- Output: `Speakers (Realtek)`. It is the only output whose near-ultrasonic tone the mic picks up (22–32 dB above noise; the KiiP M9 headphone output, LG and Mi monitor outputs gave nothing).
- Input: `Microphone (KiiP M9)`.
- Run `python probe.py` to re-check which speaker/frequency works after changing devices.

## Run

```bash
python sonar.py              # live: prints MOTION / still, writes status.json
python sonar.py --selftest   # 30 s: quiet -> simulated echo -> quiet, saves selftest.png + selftest.json
```

Keep still for the first ~5 s so it can learn the quiet baseline.

## Always-on service + dashboard

`service.py` runs the engine, the store and a dashboard in one light process (~0.1% CPU, ~50 MB RAM):

- Dashboard: http://127.0.0.1:8740 on this PC; from your other devices https://pc.example.ts.net (Tailscale Serve, tailnet only; turn off with `tailscale serve --https=443 off`). Pages: **Sonar** (live state, what happened since you left the desk, how the last movement was explained, activity, 24 h and weekly history; raw signal charts are folded at the bottom), **Gestures**, **Odd motion**, **Sound & speech**, **PC health**, **Power & cost**, **Network**, **Map**, **Alerts**, **AI notes**. **Workshop** (tools, project recipes, stock) is another service on 127.0.0.1:8760 with its own repository, `uranium-workshop`; `workshop.html` gives it the sidebar and `gateway.py` passes `/workshop/*` on to it. `dashboard.html` is read from disk on every request, so replacing the file updates the page without a restart.
- Background: Task Scheduler task `DeskSonar` starts it at logon and re-checks every 15 min (one instance only). Stop: `Stop-ScheduledTask DeskSonar` then end the `pythonw service.py` process; disable with `Disable-ScheduledTask DeskSonar`.
- Storage: `data/sonar.db` (SQLite, WAL). Per-second samples (score, carrier, Doppler, compressed spectrum row), loudness levels per second (no audio is recorded), motion events, health log, daily reports. Kept for good (`retention.py`): full detail for 30 days, then rolled up into per-minute tables (`samples_min`, `audio_min`, `pc_min`, `ping_min`, hourly `procs_hour`) that are never deleted; events, odd motion, health log, AI notes, speed tests and weather are never deleted. A full DB copy goes to `data/backups/` every 7 days (newest 2 kept). Roughly 600 MB for the rolling 30 days plus ~150 MB a year of history. Logs: `data/service.log` (rotating).
- Self-healing: audio streams reopen after device errors/sleep; carrier drop (speaker muted) is logged; the motion threshold adapts to the room.
- `/debug/simulate?seconds=5&shift=60` injects a simulated echo for an end-to-end check; such events are tagged SIM and never counted as activity.

## Gestures, fingerprints, presence, listening

- **Gestures** (after SoundWave, Gupta et al., CHI 2012): motions under 3 s are named from the sign of the Doppler shift frame by frame: push (toward), pull (away), push-pull / pull-push, wave (3+ direction changes). A frame only counts when the echo is clearly stronger on one side of the carrier; airflow, vibration, clicks and a fading carrier raise both sides and get no gesture name. It reads direction, not hand shape.
- **Wave to play/pause**: optional, off by default; switch in the Gestures tab (`POST /api/settings?wave_action=media|off`). Presses the Windows media key. Simulated echoes never trigger it.
- **Fingerprints**: every event stores its own echo spectrum (48 time steps x 43 frequency cells, ~2 KB) in `events.sig`; `/api/sig?id=N`.
- **At the desk**: presence sittings (events less than 90 s apart) drawn on the 24 h strip; readout shows the current sitting or how long since anyone was seen.
- **Listen to the echo**: the dashboard re-voices the ±250 Hz Doppler band as audible tones in the browser (Web Audio). Toward = higher pitch. Nothing leaves the PC except the same spectrum rows the waterfall uses.
- Test any of these with `/debug/simulate?seconds=2&shift=70&pattern=wave` (or `shift=-80` for a pull).

## PC health, power and network (`pcmon.py`)

The same service also watches the PC itself; tabs **PC health**, **Power & cost**, **Network**.

- Sensors: LibreHardwareMonitor v0.9.6 (`C:\Users\you\Tools\LibreHardwareMonitor`, PawnIO 2.2.0 driver) runs from the elevated logon task `UraniumSensors`, minimised to tray, updating every 5 s, JSON at `http://127.0.0.1:8085/data.json` (Windows Firewall has no inbound rule for it, so it is local only). Cindy's `cindy-hwlog` reads the same instance.
- Every 10 s: CPU/GPU temperature, load, watts, clocks, Vcore, fans, RAM, DIMM and SSD temperature, SSD throughput, board temperature, +3.3 V, network throughput (psutil). Top programs every 60 s.
- Power: wall watts = (CPU package + GPU package + overhead) / PSU efficiency + extra devices. An estimate (±15–25%), not a meter. Tariff defaults to PLN R-1 900 VA RTM, Rp1.352/kWh; all of it is editable in the Power tab.
- Network: ICMP ping every 5 s to the router, 1.1.1.1 and 8.8.8.8 (Windows ICMP API, no subprocess); drop-out = both public targets silent for 15 s+. Cloudflare speed test every 60 min (25 MB down + 10 MB up, about 0.8 GB a day; set `speedtest_min` to 0 to stop).
- Location: priority is your own pin (Network tab: tap the map, or "Use this device's location" from a phone next to the PC) > Windows Location (Wi-Fi positioning, about ±150–200 m here) > the ISP's registry point (here ~48 km off, in another city). The area name comes from OpenStreetMap reverse geocoding with ~1 km-rounded coordinates; weather gets ~10 km-rounded ones. Refreshed every 6 h; `POST /api/net/pin?lat=..&lon=..` / `?clear=1`.
- Cost: the service plus LHM measured ~0.8% CPU and ~35 MB RAM together.

## Daily notes (Claude Haiku 5.5)

Once a day after 06:00 (and on "Re-analyze last 24 h") one call to `claude-haiku-5-5` summarises everything in a short Indonesian note: sonar activity and odd motion, PC heat/RAM/top programs, estimated kWh and Rp, ping/drop-outs/speed tests. Numbers only, never audio. Thinking off, effort low, JSON schema, 2000-token cap: about 5k tokens in / 1k out, **~Rp15 a note**. Key: an Anthropic API key, read live via `ANTHROPIC_KEY_FILE` in `desk-sonar/.env`.

## Anomaly scanner

Motion that does not fit an ordinary pattern (night, isolated, very brief, no clear direction), plotted on a 24 h radar (angle = time of day, radius = speed) with the physical causes that fit each signature. Sonar detects moving matter only; nothing here is paranormal.

## How it works

1. A 21.5 kHz carrier is played quietly (amplitude 0.12, faded in and out so it does not click).
2. Every ~43 ms the mic signal is FFT'd (8192 samples, ~5.9 Hz bins).
3. Bins 15–250 Hz away from the carrier are the Doppler band (a hand moving at 0.5 m/s shifts the echo by ~60 Hz).
4. Each bin is compared with its own quiet level learned in the first 4 s, averaged over 8 frames; the score is the rise of the strongest bins.
5. Motion = score above the usual quiet score + 5 × its spread for 3 frames in a row, never less than 3 dB or more than 8 dB above it. The spread is measured below the median, so someone fidgeting does not raise the limit; it is updated every ~2 s (`python tests/test_detector.py`).

## Room echo (`echo.py`)

The other half of a bat's toolkit. On top of the carrier the speaker plays a 20 ms rising chirp (22.1 → 23.5 kHz) every 80 ms. Every 2 s the last 2 s of mic audio go through a matched filter, so each echo becomes a peak whose delay is its distance (~12 cm resolution, shown up to 5.5 m). Speaker and mic run on separate clocks, so every chirp is aligned on the direct speaker→mic sound and the ~25 chirps are added coherently (~14 dB gain). A slow baseline (~2 min, frozen while something moves) is the room; the live profile minus the baseline, against each distance's usual wobble, marks how far away a mover is, and motion events get `range_m`. The baseline resets itself if the profile changes a lot for 10 s (speaker or mic moved). Static baselines are saved every 5 min in the `echo` table.

Measured 2026-10-30: the chirp adds <0.1 dB to the Doppler bands, the audible bands and the 19.5–20.9 kHz click detector (which now watches only the side below the carrier); Doppler noise score 3.70 dB vs 3.72 dB the day before; simulated wave still detected. Two runs of the same room correlate 0.96. Service CPU ~3.6% of one core with the chirp. One speaker + one mic gives distance only, no direction; the first 30 cm is hidden by the direct sound. Off switch on the dashboard (`settings.echo`).

## What moved the sonar (`diagnose.py`)

Every motion event gets a cause with its evidence (`events.kind`, `kind_conf`, `kind_why`). The fingerprint separates three physical kinds of echo change: a one-sided Doppler shift per frame (a reflector really moving; simulated movement measures ~0.3 on the mirror scale), a mirrored narrow wobble (echo strength modulated but nothing travels: fan/AC airflow, vibration, insect wings) and a broadband splash (an impulsive sound or dropout). Context narrows it: seconds since the last keyboard/mouse input (`GetLastInputInfo`, stored as `idle_s`), the room-loudness jump at that second, phone presence, CPU load, time of day, echo range, and whether events repeat on the same second every minute.

Causes: person-desk, typing, person-room, someone-away, pet-or-small, faint (weak and brief: something small up close or someone far off), flutter, insect, sound, machine-timer, glitch, unexplained. Machine-timer events are filed as `artifact='periodic'` (kept, not counted). History was diagnosed with `diagnose_history.py --apply --redo` (backup `data/sonar-before-diagnose-*.db` first). On 2026-10-30 this found 154 machine-timer events (e.g. 17:22–18:40 a 0.7 s "motion" at :22 of almost every minute, gone after a service restart; source not identified) and showed most "motion" is mirrored flutter (495 of 1063), not movement.

## AI notes (`pulse.py`, `patterns.py`)

* **Live, every 10 min** (`pulse.py`): one compact digest of the window (events with causes, loudness, echo, PC sensors, power, top programs, ping/speed, presence, alerts, weather/air/quakes) next to the usual for that hour over 7 days, plus its own last 3 notes. Windows where nothing changed are skipped without a call (heartbeat every 3 h). Haiku 5.5, thinking off, effort low, instructions cached for 1 h. ~Rp7–12 per note, daily cap `pulse_cap_idr` (default Rp1.500). Table `pulses`.
* **Daily / Monthly / All time** (`patterns.py`): Python counts first (hour by hour vs the same hours of the last 7 days; day by day with weekday vs weekend and last month; month by month with the room's rhythm per cause by hour and records), then Haiku writes a diagnostic note: room story, patterns, a verdict per cause, odd moments explained, PC/power/network, tips, trust. Auto after 06:00: yesterday's day note, the month-to-date once a day, all time weekly. ~Rp30–50 each. Stored in `reports` as `day:`, `month:`, `all:`.
* The first-generation daily notes stay under "Earlier format".

## Results (2026-10-26, nobody in the room)

- Self-test: simulated echoes detected in 196/211 frames (93%), 0/317 false alarms while quiet, including a weaker echo shifted the other way.
- Live 20 s in the empty room: stayed `still`, no false alarms.
- Real human motion not tested yet (nobody at the desk).

## Limits

- Range is roughly the desk area; works best when you move toward/away from the speaker.
- Dogs and cats can hear 21.5 kHz.
- Loud sounds near 21 kHz (some chargers, monitors) can raise the noise floor; re-run the baseline.

## Load and false motion

Heavy jobs (whisper, blender) can starve the audio callbacks; a dropout splashes energy across every Doppler bin and looks like motion. The service runs at above-normal priority, ignores ~0.6 s after any flagged under/overflow or brief carrier dip (>8 dB, <3 s), and walks the process list in a separate child (`procscan.py`) so it never holds the GIL against audio. Measured: ~4 false events/min at 80–95% CPU before. What gets through is a lone minimum-length spike (0.7–0.8 s) while the CPU is pinned; those are stored with `events.artifact = 'cpu-spike'` and never counted (a 60 s 100% CPU stress test produced 6, all caught; a simulated wave right after was still detected). Trade-off: a real sub-second movement while the CPU is above 70% is filed as an artifact too.

Past data was cleaned with `cleanup_artifacts.py` (marks, never deletes; full DB copy saved first as `data/sonar-before-cleanup-*.db`): 166 of 205 events on 2026-10-26, all of 01:51–03:12 (131 events in 80 min from an empty room, ~60x the normal rate) plus 36 later CPU spikes.

## Home intelligence (`homeintel.py`, no extra hardware)

- **Who's home**: your phone on Tailscale. If one of the addresses it reports sits in this PC's LAN subnet, it is on the home Wi-Fi (home); online elsewhere = away; an idle iPhone that drops off Tailscale keeps its last place for 6 h, then "phone offline". Pick the phone in the Alerts tab. Shown in the Sonar readout and given to the daily AI note.
- **Map tab** (Leaflet + OpenStreetMap): position used, ISP's guess, RainViewer rain radar, BMKG earthquakes (M5+ and felt, last 30 days, with distance), and the internet path to 1.1.1.1 from `tracert` every 6 h. A hop whose registry location is farther than light in fibre could reach at its round-trip time (~200 km/ms) is marked impossible and left off the map (1.1.1.1 "Brisbane" at 3 ms, for example). Air quality (PM2.5, PM10, US AQI) from Open-Meteo hourly. Set the exact spot by searching an address, pasting coordinates or a full Google Maps link, tapping the map, or "Use this device's location" from a phone next to the PC.
- **Alerts tab**: push to your phone through ntfy (ntfy.sh, no account). Subscribe to the random topic shown there. Rules: internet down/back, CPU 95 °C or GPU hot spot 100 °C for 2 min, RAM 95% for 5 min, motion while you are away (or at night with the phone offline), sensors offline 5 min, the daily note. Each rule has a switch and a cooldown, and there are at most 40 a day.
