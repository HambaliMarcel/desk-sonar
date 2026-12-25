# How the sensing works

Last updated: 25 December 2026

## Movement

The speaker plays a steady tone of 21.5 kHz, quietly and faded in so that it doesn't click. The microphone hears it directly and as an echo from everything around. An echo from something that moves comes back slightly higher or lower, the Doppler effect. A hand at half a metre per second shifts it by about 60 Hz.

1. About 23 times a second the last 170 ms of sound are split into frequencies, in steps of 5.9 Hz.
2. Everything between 15 and 250 Hz away from the tone is where movement shows up.
3. Each step is compared with its own quiet level, which is learned in the first 6 seconds, and averaged over 8 rounds. The score is how far the strongest two rise above it.
4. The score counts as movement when it stays above the limit for 3 rounds. The limit follows the room: the usual quiet score plus five times its spread, at least 3 dB and at most 8 dB above it. It is updated every 2 seconds and learns only from the quiet side, so someone who fidgets does not teach it to look away.

Higher means coming closer, lower means going away. The service names a direction only when one side is clearly stronger. Air from a fan, a vibrating desk and a click raise both sides.

## Gestures

Movements of up to 3 seconds get a name from the order of their directions: push, pull, push-pull, pull-push, or wave when it changes at least twice. The idea comes from [SoundWave](https://www.microsoft.com/en-us/research/publication/soundwave-using-doppler-effect-sense-gestures/) by Microsoft Research. It reads the direction of a hand, not its shape.

## Distance

On top of the tone the speaker plays a chirp that rises from 22.1 to 23.5 kHz in 20 ms, every 80 ms. Every 2 seconds the echoes of about 25 chirps are lined up on the direct sound and added. Each surface becomes a peak, and its delay is its distance, to about 12 cm and up to 5.5 m. The first 30 cm are hidden by the direct sound.

A slow average of two minutes is the room. What differs from it is how far away something moved. The same average shows what has changed since yesterday, such as a door or a chair.

## Causes

Every movement gets a likely cause, how sure it is, and the reasons. The shape of the echo comes first:

| Shape | Meaning |
| --- | --- |
| On one side of the tone | Something really moved closer or away |
| The same on both sides | The echo gets stronger and weaker, but nothing travels: air, vibration, an insect |
| All over the band | A sharp sound or a drop-out, not an echo |

Then come the time since the last key or mouse input, the loudness at that second, the phone being home or not, the distance, the hour, how busy the processor was, and what the microphone heard. The possible causes are listed at the top of `diagnose.py`. What fits nothing is called unexplained.

Two kinds are kept but not counted as activity: events that return on the same second of every minute, which only a machine does, and short spikes while the processor is busy, when sound drops out.

"Odd motion" on the dashboard means that at least two of these are true: at night, alone in half an hour, shorter than 1.5 seconds, no clear direction. The page lists the ordinary causes that fit.

## What was measured

On the PC it was made for, with one room and one set of devices:

- Of four speakers, only the one at the motherboard's own output reached the microphone at these tones, 22 to 32 dB above the noise.
- In the self-test 196 of 211 rounds with a made-up echo were found, and none of 317 quiet rounds was taken for movement (October 2026).
- The chirp adds less than 0.1 dB to the movement band and to normal sound. Two looks at the same room agree to 0.96.
- With the chirp the service uses about 3.6% of one processor core.
- With the processor pinned at 100% for a minute, 6 false movements appeared and all 6 were recognised as such.
