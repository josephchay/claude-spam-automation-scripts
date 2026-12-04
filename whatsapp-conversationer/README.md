# WhatsApp reply assistant

Five files. Put them all in one folder:

| File | What it does |
|---|---|
| `wa_assistant.py` | Learns your reply habits from stored messages; ranks reply options; the terminal chat loop. No dependencies beyond Python 3.8+. |
| `wa_client.js` | Shared WhatsApp Web connection (QR scan + session) used by the two scripts below. |
| `wa_python.js` | Finds a working `python`/`python3`/`py` so `wa_sync.js`/`wa_bridge.js` don't have to guess one command name (see Troubleshooting). |
| `wa_sync.js` | One-time/repeatable: pulls full chat history via the API into `wa_data/` - no per-chat "Export Chat" clicking. |
| `wa_bridge.js` | Live mode: shows ranked replies for incoming messages in your terminal and (optionally) sends your pick. |
| `wa_notify.js` | The notification strategy - desktop/Telegram/log, quiet hours, cooldown, escalation. Used by `wa_bridge.js`; also runnable on its own. |

## The one step that can't be automated away

Reading an account's WhatsApp messages - through this project or any other tool - requires either:

1. **Linking a device** (WhatsApp > Settings > Linked Devices > Link a Device, a QR scan), or
2. **The account owner's own chat export**, or
3. **WhatsApp's official Business API**, which swaps the QR code for a different authorization step (a verified business account + API token).

That's not a limitation of this code - it's what end-to-end encryption means. The link/export/token step *is* the account owner's authorization for a device to read their messages; there's no setting or script that removes it without instead compromising WhatsApp's servers or installing hidden monitoring software on someone's phone, neither of which this project does.

What `wa_sync.js` removes is the *manual, repeated* part: after that one QR scan, it pulls every chat's history straight from the API, so you're not exporting conversations one at a time. Run it again any time to catch up - already-stored messages are skipped.

**Completeness note:** a linked device only has what WhatsApp has synced to it, which depends on the "Message history" option chosen on the phone when you linked this device. Messages from before that window, or from chats never opened on this device, won't be available here regardless.

## Setup

```bash
npm install whatsapp-web.js qrcode-terminal      # Node 18+

node wa_sync.js                  # scan the QR code once; pulls your chat history in
python3 wa_assistant.py stats    # see what it learned

node wa_bridge.js                # live: ranked replies in your terminal, nothing sent without your OK
```

Useful flags: `wa_sync.js --groups` / `--chat "name"` / `--limit 1000`; `wa_bridge.js --dry-run` (show suggestions only, never sends/saves/notifies) / `--groups`.

Both Node scripts share one saved session (`.wwebjs_auth/`) - whichever you run first shows the QR code, the other just connects.

## Notification strategy

A terminal only notifies you if you're looking at it, so `wa_notify.js` layers three channels and three rules on top of `wa_bridge.js`:

**Channels**
- **Log** (always on) - every notification is appended to `wa_data/notifications.log`. Free, zero-config, and what `digest()` reads.
- **Desktop** (on by default) - a native OS notification (`notify-send` / `osascript` / a PowerShell toast). No GUI available (headless box, SSH, container)? Falls back to a terminal bell + boxed text, so you still notice.
- **Telegram** (opt-in) - reaches you away from the terminal. Message your own bot once (create one with [@BotFather](https://t.me/BotFather)), then set `WA_TG_TOKEN` and `WA_TG_CHAT_ID`.

**Rules**
- **Cooldown** - at most one push per chat per `WA_NOTIFY_COOLDOWN` seconds (default 30); messages inside that window are folded into the log instead of each firing separately.
- **Quiet hours** (`WA_QUIET_HOURS="23:00-07:00"`, default off) - desktop/Telegram go silent in that local-time window; still logged, still shown in the terminal, just queued for the next `digest()`.
- **Escalation** - if a message shown in the terminal still has no reply after `WA_NOTIFY_ESCALATE` minutes (default 10; `0` disables it), a reminder goes out on Telegram only, in case you stepped away.

**Config** (env vars, all optional):

```
WA_NOTIFY=off              disable everything except the log
WA_NOTIFY_DESKTOP=off      disable just the desktop channel
WA_TG_TOKEN=...            Telegram bot token
WA_TG_CHAT_ID=...          Telegram chat id to push to
WA_QUIET_HOURS=23:00-07:00
WA_NOTIFY_COOLDOWN=30      seconds
WA_NOTIFY_ESCALATE=10      minutes (0 = off)
```

```bash
node wa_notify.js test      # send one test notification through every enabled channel
node wa_notify.js digest    # summarize the log since 24h ago
```

A notification failure (bad token, offline, no OS notifier) only ever logs a line to the console - it can't crash message handling.

## Troubleshooting

**"Python was not found; run without arguments to install from the Microsoft Store..."** This is Windows, not this project: `python`/`python3` are stub commands that print this when no real Python resolves under those exact names, even if Python is installed - just as `py`, or in a folder not on PATH. `wa_sync.js`/`wa_bridge.js` now try `py -3`, `python`, and `python3` in turn (via `wa_python.js`) and use whichever actually reports a usable Python 3.8+, so this is usually already fixed. If none of the three work, the scripts now say so plainly and point you to python.org or to setting `WA_PYTHON` to the full path of a working interpreter (e.g. `C:\Users\you\AppData\Local\Programs\Python\Python312\python.exe`) - re-open your terminal after installing, since PATH changes don't apply to already-open windows.

## Other things worth knowing

- **Account risk**: `whatsapp-web.js` is an unofficial client; WhatsApp doesn't allow these and the account you link can be blocked. A spare number is safer than your main one. `wa_sync.js` paces its requests between chats for the same reason.
- **`wa_sync.js` limits are deliberate**: the library's history fetch is known to hang or misbehave with very large/unlimited limits, so this uses a moderate per-chat default (300, raise with `--limit`) plus a timeout so one bad chat can't block the rest.
- **Fragile dependency**: `whatsapp-web.js` breaks whenever WhatsApp changes its web client internals. Expect to update the package (or switch to whichever fork is active) after a run stops working.
- **Privacy**: `wa_data/` holds your messages, including other people's, as plain text. Keep it out of git and cloud sync.
- **Clipboard copy** (in `wa_assistant.py chat`) is best-effort and untested on macOS/Windows; if it fails, the reply is just printed.
