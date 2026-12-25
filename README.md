# Desk Sonar

A motion sensor made from the speaker and the microphone your PC already has. The speaker plays a tone you can't hear, the microphone listens for its echo, and the PC knows when something moves in front of it. No camera and nothing to buy.

The same small service looks after the PC itself: heat, power, network and sounds, all on one dashboard.

- **Sees movement without a camera.** It works a few metres around the desk, and tells coming closer from going away.
- **Says what it probably was.** Someone at the desk, typing, a pet, air from a fan or a sharp noise, each with the evidence.
- **Reads simple gestures.** Push, pull and wave. A wave can play or pause your music.
- **Measures distance like a bat.** A short chirp shows how far away the movement was and whether something in the room changed.
- **Knows what it hears.** Speech, music, a dog, a doorbell. Labels and text are kept, sound never is, and one button switches it off.
- **Watches the PC.** Temperatures, programs, network drop-outs, internet speed, and what the electricity costs by day and by month.
- **Tells your phone.** Movement while you are out, internet down, too hot, out of memory.
- **Writes it up.** Claude Haiku turns the numbers into a short note every ten minutes, every day and every month, with a daily limit on the cost.

It also has a page for the WhatsApp assistant that answers people who ask about renting an apartment, and a page to talk to the coding agent on this PC from a phone.

## Quick start

You need Windows, Python 3.12 or newer, a speaker and a microphone.

```powershell
py -3.12 -m pip install -r requirements.txt
py -3.12 probe.py
```

`probe.py` measures which speaker the microphone hears best at these high tones. If it doesn't know your microphone, it lists the ones you have: put the name in `MIC` at the top of `sonar.py` and run it again. The best speaker goes in `SPEAKER`, on the same line.

Then start the sensor and sit still for a few seconds while it learns what quiet looks like:

```powershell
py -3.12 sonar.py
```

When it prints `MOTION` as you wave, start the service and open http://127.0.0.1:8740.

```powershell
py -3.12 service.py
```

To start it with Windows, without a window:

```powershell
powershell -ExecutionPolicy Bypass -File startup.ps1
```

Temperatures, speech and notes each need one more thing. See [settings](docs/settings.md).

## Commands

| Command | What it does |
| --- | --- |
| `python service.py` | The service with the dashboard. With `pythonw` it runs without a window |
| `python probe.py` | Find the speaker and the tone the microphone hears best |
| `python sonar.py` | Only the motion sensor, in this window |
| `python sonar.py --selftest` | Test with a made-up echo and save a picture of the result. Needs `matplotlib` |
| `python diagnose_history.py` | Work out the cause of old movements again. Changes nothing without `--apply` |

## Development

```powershell
python -m unittest discover -s tests
```

The tests need no microphone, speaker, internet or other service. The pages are read from disk on every request, so a change to them shows after a reload.

## Documentation

- [Overview](docs/overview.md): how it works, what leaves the PC, and the limits
- [How the sensing works](docs/sensing.md): the signal, the distances, the causes and what was measured
- [Settings](docs/settings.md)
- [The rental assistant](hermes/README.md)
- [Roadmap](docs/roadmap.md)
- [Changelog](CHANGELOG.md)
