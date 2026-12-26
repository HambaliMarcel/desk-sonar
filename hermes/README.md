# Rental assistant

Two people answer on one WhatsApp number, both run by [Hermes Agent](https://github.com/NousResearch/hermes-agent): Cindy, the owners' own assistant, and a rental admin for everyone else. The rental admin answers questions about one apartment, keeps every chat as a lead and tells the owners when someone is serious. The Sewa page of the dashboard shows the leads.

This folder holds the parts that are not Hermes itself.

| Path | What it is | Goes to |
| --- | --- | --- |
| `plugins/owner-guard` | Only the owners get Cindy and her tools. Everyone else who ends up in her profile gets a short answer and no tools | `plugins` |
| `skills/admin`, `skills/cindy` | `/admin` lets an owner try the rental admin as if they were a prospect, `/cindy` switches back | `skills` |
| `profiles/sewa` | The rental admin: what it knows (`SOUL`), how it writes (`STYLE`, `VOICE`), its settings, and the plugin that keeps the leads. The apartment in the examples is invented | `profiles/sewa` |
| `patches` | A change to the WhatsApp part of Hermes, so that `reply_to_mode: off` works | `hermes-agent` |
| `sim` | Tries the rental admin without WhatsApp | stays here |

## Install

The third column is a folder in `%LOCALAPPDATA%\hermes`.

1. Copy `profiles/sewa/sewa.example.json` to `%LOCALAPPDATA%\hermes\profiles\sewa\sewa.json` and fill in the owners, the bot's number, the address of the Sewa page and the apartment. Do this first: without that file nobody is an owner, and Cindy loses her tools for everyone.
2. Copy the folders from the table. Save `SOUL.example.md`, `STYLE.example.md` and `VOICE.example.md` without `.example` in the name, and describe your own apartment in them.
3. In the settings of Hermes, send the owners' numbers to the default profile and everyone else to `sewa` (`gateway.profile_routes`).
4. Restart the Hermes gateway.

The patch has to be applied again after every update of Hermes. `sewa.json`, `SOUL.md`, `STYLE.md`, `VOICE.md`, `leads.db` and `peak.json` hold private data and never belong in git.

## How a chat goes

1. A message comes in. Spam, floods and very long texts are dropped before any model sees them, and still kept in the log.
2. The local Qwen model on port 8081 writes the answer from `SOUL.md`. It has no tools, so there is nothing to talk it into. Nothing goes to a cloud model.
3. After 90 quiet seconds the same model places the lead: cold, warm or hot. The owners get a short summary at the first warm and again at hot.
4. After 24 hours without an answer the prospect gets one reminder, and warm or hot leads get another one two days later.
5. When an owner takes over a chat on the Sewa page, the rental admin stays out of it.

## Try it without WhatsApp

These use the installed copy in `%LOCALAPPDATA%\hermes` and the local model. Nothing is sent.

| Command | What it does |
| --- | --- |
| `python probe.py "Berapa per malam?"` | Answers each question in a fresh chat |
| `python run_sim.py R1` | Plays 20 made-up prospects. Add numbers to play only those. Their chats show up on the Sewa page as leads marked SIMULASI |
| `python summarize.py R1` | Adds up a round |
