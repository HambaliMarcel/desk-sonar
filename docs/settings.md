# Settings

Last updated: 25 December 2026

## The `.env` file

A text file with the name `.env` in the project folder. It is not in git.

| Name | What it does |
| --- | --- |
| `ANTHROPIC_API_KEY` | Key for the written notes. Without one the rest works as before |
| `ANTHROPIC_KEY_FILE` | Instead of the key: the path of another `.env` file that has it. It is read each time and not copied |
| `DESK_SONAR_HOSTS` | More names under which the dashboard may be opened, separated by commas. This PC and Tailscale names (`….ts.net`) always work. Needs a restart |

## On the dashboard

| Page | Setting | Default |
| --- | --- | --- |
| Sonar | The chirp that measures distance | on |
| Gestures | A wave presses play/pause | off |
| Sound & speech | Listening for sounds and speech | on |
| Power & cost | Price per kWh | Rp1,352 |
| | Power the sensors don't see, such as board, fans and drives | 30 W |
| | Efficiency of the power supply | 0.85 |
| | Other devices on the same meter | 0 W |
| Network | How often the speed is tested, or only by hand | every hour |
| Map | Where the PC is. Without a pin it asks Windows, then guesses from the internet address | none |
| Alerts | Your phone in Tailscale, to know whether you are home | none |
| | Each of the six alerts | on |
| AI notes | The ten-minute notes | on |
| | The most they may cost a day | Rp1,500 |

A speed test moves about 35 MB, which is 0.8 GB a day at one an hour.

## In the code

| Where | What |
| --- | --- |
| `SPEAKER`, `MIC` in `sonar.py` | The devices, by the start of their Windows names |
| `LANG` in `transcribe.py` | The language of the speech |
| `MAP` in `pcmon.py` | Which sensor of LibreHardwareMonitor is which |
| `RAW_DAYS` in `retention.py` | How many days full detail is kept |

## Other programs

None of these is needed for the motion sensor.

- **Temperatures and power:** [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor), started as administrator, with its web server on port 8085.
- **Speech:** a [whisper.cpp](https://github.com/ggml-org/whisper.cpp) server on port 8790. Without it only the kinds of sounds are kept.
- **Your phone at home or not:** [Tailscale](https://tailscale.com/) on the PC and the phone.
- **Alerts:** the [ntfy](https://ntfy.sh/) app, subscribed to the name shown on the Alerts page.

To open the dashboard from your other devices in Tailscale, and to stop that again:

```powershell
tailscale serve --bg --https=443 http://127.0.0.1:8740
```

```powershell
tailscale serve --https=443 off
```
