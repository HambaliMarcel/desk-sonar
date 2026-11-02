# Hermes side of the Sewa admin (snapshot of the live install)

The WhatsApp rental admin "Cindy" (NestHaven Arunika) runs in Hermes on this PC; the Sewa page in this repo
(sewa.py / sewa.html) manages its leads.db. This folder is a copy of the live files so they are versioned:

- profiles/sewa/  -> %LOCALAPPDATA%\hermes\profiles\sewa  (SOUL/VOICE/STYLE, config, sewa-leads plugin)
- plugins/owner-guard, skills/admin, skills/cindy -> %LOCALAPPDATA%\hermes\  (default profile)
- patches/whatsapp-reply-to-mode.patch -> hermes-agent (re-apply after a Hermes update)
- sim/ -> the 20-persona simulator, cost summary and the offline tests (they live in ~/sonarlab)

Never copied: .env, leads.db, peak.json, logs. The live files are the source of truth; re-copy after changes.
