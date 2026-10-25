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

## How it works

1. A 21.5 kHz carrier is played quietly (amplitude 0.12, faded in and out so it does not click).
2. Every ~43 ms the mic signal is FFT'd (8192 samples, ~5.9 Hz bins).
3. Bins 15–250 Hz away from the carrier are the Doppler band (a hand moving at 0.5 m/s shifts the echo by ~60 Hz).
4. Each bin is compared with its own quiet level learned in the first 4 s, averaged over 8 frames; the score is the rise of the strongest bins.
5. Motion = score above `median + max(3 dB, 5 × MAD)` of the quiet score for 3 frames in a row.

## Results (2026-10-26, nobody in the room)

- Self-test: simulated echoes detected in 196/211 frames (93%), 0/317 false alarms while quiet, including a weaker echo shifted the other way.
- Live 20 s in the empty room: stayed `still`, no false alarms.
- Real human motion not tested yet (nobody at the desk).

## Limits

- Range is roughly the desk area; works best when you move toward/away from the speaker.
- Dogs and cats can hear 21.5 kHz.
- Loud sounds near 21 kHz (some chargers, monitors) can raise the noise floor; re-run the baseline.
