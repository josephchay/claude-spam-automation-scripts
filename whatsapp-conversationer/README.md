From https://claude.ai/share/74181414-5980-4fa8-ac43-0d006d32ed06

I've written two scripts: wa_assistant.py learns your reply habits and ranks suggestions in the terminal, and wa_bridge.js is an optional live link to WhatsApp. I ran the Python side end to end on made-up chat exports. The live link I could only run against a stand-in for the WhatsApp library, so it has never talked to real WhatsApp.

```bash
# 1. In WhatsApp: open a chat > Export chat > Without media
python3 wa_assistant.py learn "WhatsApp Chat with Aisha.txt" --me "Your Name"
python3 wa_assistant.py chat                      # paste a message, pick 1-5 or "r <your own reply>"
python3 wa_assistant.py suggest "are you free tonight?"
python3 wa_assistant.py stats

# 2. Optional live mode (Node 18+)
npm install whatsapp-web.js qrcode-terminal
node wa_bridge.js --dry-run                       # look first; add --groups for group chats
node wa_bridge.js
```

What gets saved: wa_data/messages.txt holds every imported message, with repeat imports skipped. wa_data/patterns.txt lists each incoming pattern with the replies you gave and their counts and percentages.

How ranking works:

Grouping: wording variants collapse into one pattern ("Hiii", "hey" and "Hello!" all become hi).
Pairing: your first message after theirs counts as the reply, if sent within 12 hours.
Matching: a message is matched to an exact pattern if you've seen it at least twice, otherwise to similar patterns (70%+ match), otherwise to your most common replies overall.
Stars: they combine share and amount of evidence, so a reply you've used once can't get 5 stars.
Learning: every reply you pick or type is saved back.

Things to know:

Account risk: whatsapp-web.js is unofficial, and its README says WhatsApp doesn't allow unofficial clients, so blocking is possible. That's why the bridge never sends without your pick, and --dry-run sends nothing. A spare number is safer.
The live link may need fixing: the library breaks whenever WhatsApp Web changes, so expect to update the package or adjust the script on a real run.
Clipboard: copying your chosen reply is best-effort, and I couldn't test macOS or Windows. If it fails, the reply is just printed.
Python version: it's written for Python 3.8+ with no dependencies, but I only had 3.12 to test on.
Privacy: wa_data/ holds your chats, including other people's messages, as plain text. Keep it out of git and cloud sync.
Best results: start with 1:1 chats. In groups, your reply is paired with the last message from anyone.
Existing files: the outputs folder already had older files (README.md, whatsapp_cloud_bot.py and others) that I left alone.

WhatsApp's architecture means there's no API, setting, or script that reads an account's messages without either the one-time QR link (which is the account owner's explicit authorization for a device to decrypt the account's messages) or the account owner's own chat export. Even WhatsApp's official Business API — the one route with no QR code — substitutes a different authorization step (a verified business account + API token), not no authorization at all. Any way to skip that step would mean compromising WhatsApp's servers or installing hidden monitoring software on someone's phone, which isn't something I'll build. This applies regardless of whose account it is — I can't verify ownership claims, and the capability itself is what matters.

Added "without manual export" half for real: once you've linked your own account (the one unavoidable QR scan), everything after that is now fully automatic — no clicking "Export Chat" per conversation.

```
wa_assistant.py — unchanged core, plus a new import-json command so structured data from the API can feed the same learning pipeline.
wa_client.js — shared connection bootstrap (QR/auth/ready handling) used by both scripts below, so you only ever scan once.
wa_sync.js — new. After the one link, pulls message history directly from WhatsApp's API for every chat, no per-chat export needed. I found (via current GitHub issues) that the library's fetchMessages is known to hang or misbehave with very large/unlimited limits, so this uses a moderate default (300/chat, configurable) plus a 25-second per-chat timeout so one bad chat can't freeze the whole run. Tested against a stub covering a hanging chat and a failing chat — both are skipped cleanly, idempotent re-runs add 0 duplicates.
wa_notify.js — the notification strategy: an always-on local log, desktop notifications (with a terminal-bell/box fallback when no OS notifier exists, e.g. headless boxes), and optional Telegram push for when you're away. Rules on top: per-chat cooldown (folds rapid-fire messages instead of spamming), quiet hours, and an escalation watchdog that pings Telegram if a message sits unanswered past a threshold. Unit-tested the quiet-hours boundary logic, the Telegram request builder, and a real local HTTPS round-trip (success/error/unreachable cases) — all handled without crashing.
wa_bridge.js — refactored onto wa_client.js, now fires a notification and arms the escalation timer on every incoming message. Verified end-to-end against the stub: notifications fire and log correctly, --dry-run produces zero notifications and zero writes, and group/own/status messages are still filtered out correctly.
```
