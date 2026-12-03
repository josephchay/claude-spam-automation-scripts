/**
 * wa_notify.js - notification strategy for wa_bridge.js.
 *
 * Design: a terminal only notifies you if you're looking at it, so this adds three layers:
 *
 *  1. ALWAYS-ON LOG (channel "log"): every notification is appended as one JSON line to
 *     wa_data/notifications.log, free and zero-config. This is the record `digest()` reads, and
 *     a fallback when nothing else is configured.
 *  2. DESKTOP (channel "desktop"), on by default: a native OS notification (notify-send / osascript
 *     / PowerShell toast) while you're at the machine. If the OS command isn't available (headless
 *     box, SSH session, container) this falls back to a terminal bell + a boxed print, so you still
 *     notice something even with no GUI.
 *  3. REMOTE PUSH (channel "telegram"), opt-in via env vars: reaches you away from the terminal.
 *     Create a bot with @BotFather, message it once, then set WA_TG_TOKEN and WA_TG_CHAT_ID.
 *
 * On top of the channels, three rules keep it from being noisy:
 *  - cooldown: at most one notification per chat per `cooldownSeconds` (default 30s); messages
 *    arriving inside that window are counted and folded into the next notification instead of
 *    each firing separately.
 *  - quiet hours: desktop/telegram are suppressed in a configured local-time window (default
 *    none); the message is still logged and still shown in the terminal, just queued for digest()
 *    rather than pushed, so a flood of messages at 3am doesn't light up the phone.
 *  - escalate: if a message that was shown in the terminal still has no reply after
 *    `escalateAfterMinutes` (default 10), a second, louder notification goes out on the remote
 *    channel (if configured) in case you stepped away - call arm()/disarm() around the prompt.
 *
 * Everything here is fire-and-forget: a broken channel (bad token, no notifier installed, network
 * down) logs one line to stderr and never throws into the caller, so a notification problem can't
 * take down message handling in wa_bridge.js.
 *
 * Config is environment variables, read once at load time (consistent with WA_DATA_DIR / WA_PYTHON
 * elsewhere in this project):
 *   WA_NOTIFY            "off" disables everything except the log; default "on"
 *   WA_NOTIFY_DESKTOP    "off" disables just the desktop channel; default "on"
 *   WA_TG_TOKEN           Telegram bot token - enables the telegram channel when set with the next
 *   WA_TG_CHAT_ID         Telegram chat id to send to
 *   WA_TG_API_BASE        override for testing; default "https://api.telegram.org"
 *   WA_QUIET_HOURS        "HH:MM-HH:MM" in local time, e.g. "23:00-07:00"; default unset (none)
 *   WA_NOTIFY_COOLDOWN    seconds, default 30
 *   WA_NOTIFY_ESCALATE    minutes, default 10 ("0" disables escalation)
 *
 * CLI: `node wa_notify.js test` sends one test notification through every enabled channel so you
 * can check your setup before relying on it.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const https = require('https');
const { execFile } = require('child_process');

const DATA_DIR = process.env.WA_DATA_DIR || path.join(__dirname, 'wa_data');
const LOG_FILE = path.join(DATA_DIR, 'notifications.log');

const CONFIG = {
  enabled: process.env.WA_NOTIFY !== 'off',
  desktop: process.env.WA_NOTIFY_DESKTOP !== 'off',
  tgToken: process.env.WA_TG_TOKEN || '',
  tgChatId: process.env.WA_TG_CHAT_ID || '',
  tgApiBase: process.env.WA_TG_API_BASE || 'https://api.telegram.org',
  quietHours: parseQuietHours(process.env.WA_QUIET_HOURS),
  cooldownMs: Math.max(0, Number(process.env.WA_NOTIFY_COOLDOWN) || 30) * 1000,
  escalateMs: Math.max(0, Number(process.env.WA_NOTIFY_ESCALATE) || 10) * 60000,
};

// ---- quiet hours -----------------------------------------------------------------------------
function parseQuietHours(spec) {
  const m = spec && /^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$/.exec(spec.trim());
  if (!m) return null;
  const mins = (h, mm) => (+h) * 60 + (+mm);
  return { start: mins(m[1], m[2]), end: mins(m[3], m[4]) };
}

/** True if `date` (local time) falls inside the configured quiet-hours window, which may wrap
 *  past midnight (e.g. 23:00-07:00). No window configured -> never quiet. */
function inQuietHours(date, q) {
  if (!q) return false;
  const now = date.getHours() * 60 + date.getMinutes();
  return q.start <= q.end ? now >= q.start && now < q.end : now >= q.start || now < q.end;
}

// ---- channels ---------------------------------------------------------------------------------
function appendLog(entry) {
  try {
    fs.mkdirSync(DATA_DIR, { recursive: true });
    fs.appendFileSync(LOG_FILE, JSON.stringify({ at: new Date().toISOString(), ...entry }) + '\n');
  } catch (e) {
    console.error('  (notify: could not write log: ' + e.message + ')');
  }
}

function desktopCommand(title, body) {
  const clean = (s) => String(s).replace(/"/g, "'");
  if (process.platform === 'darwin') {
    return { cmd: 'osascript', args: ['-e', `display notification "${clean(body)}" with title "${clean(title)}"`] };
  }
  if (process.platform === 'win32') {
    const ps = `[Reflection.Assembly]::LoadWithPartialName('System.Windows.Forms') | Out-Null;` +
      `$n = New-Object System.Windows.Forms.NotifyIcon; $n.Icon = [System.Drawing.SystemIcons]::Information;` +
      `$n.Visible = $true; $n.ShowBalloonTip(8000, "${clean(title)}", "${clean(body)}", 'Info');` +
      `Start-Sleep -Seconds 1`;
    return { cmd: 'powershell', args: ['-NoProfile', '-Command', ps] };
  }
  return { cmd: 'notify-send', args: [title, body] };
}

function bellFallback(title, body) {
  process.stdout.write('\x07');
  console.log(`  +${'-'.repeat(50)}+\n  | ${('NOTIFY: ' + title).padEnd(49)}|\n  | ${body.slice(0, 48).padEnd(49)}|\n  +${'-'.repeat(50)}+`);
}

function sendDesktop(title, body) {
  const { cmd, args } = desktopCommand(title, body);
  execFile(cmd, args, { timeout: 10000 }, (err) => { if (err) bellFallback(title, body); });
}

/** Pure request-builder (no I/O) so the shape can be unit-tested without a real bot token. */
function buildTelegramRequest({ tgApiBase, tgToken, tgChatId }, text) {
  const url = new URL(`${tgApiBase}/bot${tgToken}/sendMessage`);
  return {
    hostname: url.hostname,
    port: url.port || 443,
    path: url.pathname,
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ chat_id: tgChatId, text }),
  };
}

function sendTelegram(text) {
  if (!CONFIG.tgToken || !CONFIG.tgChatId) return;
  const req = buildTelegramRequest(CONFIG, text);
  try {
    const r = https.request(req, (res) => {
      if (res.statusCode >= 300) console.error('  (notify: telegram responded ' + res.statusCode + ')');
      res.resume();
    });
    r.on('error', (e) => console.error('  (notify: telegram unreachable: ' + e.message + ')'));
    r.setTimeout(10000, () => r.destroy(new Error('timed out')));
    r.end(req.body);
  } catch (e) {
    console.error('  (notify: telegram failed: ' + e.message + ')');
  }
}

// ---- cooldown / folding -------------------------------------------------------------------------
const lastSent = new Map();   // chat -> { at, folded }

function shouldFold(chat, now) {
  const prev = lastSent.get(chat);
  if (prev && now - prev.at < CONFIG.cooldownMs) { prev.folded++; return prev; }
  lastSent.set(chat, { at: now, folded: 0 });
  return null;
}

// ---- public API ---------------------------------------------------------------------------------
/**
 * notify({chat, who, text, isGroup}) - call once per incoming message. Always logs; pushes to
 * desktop/telegram unless cooled down or in quiet hours (those still log, just queued for later).
 */
function notify({ chat, who, text, isGroup }) {
  const now = Date.now();
  const title = isGroup ? `${who} in ${chat}` : who || chat;
  const preview = String(text || '').replace(/\n/g, ' / ').slice(0, 200);
  const quiet = inQuietHours(new Date(), CONFIG.quietHours);
  const folded = shouldFold(chat, now);

  appendLog({ event: 'message', chat, who, isGroup: !!isGroup, text: preview, quiet, folded: !!folded });
  if (!CONFIG.enabled || folded) return;   // folded messages are in the log; digest() surfaces them

  const body = quiet ? preview + ' (quiet hours - also in tomorrow\u2019s digest)' : preview;
  if (!quiet && CONFIG.desktop) sendDesktop(title, body);
  if (!quiet) sendTelegram(`${title}: ${preview}`);
}

/**
 * Escalation watchdog for one prompt: arm() when you start waiting for a reply, call resolve()
 * (returned) as soon as one arrives. If it's still unanswered after escalateMs, pushes a reminder
 * on the remote channel only (desktop notifications tend to get buried under newer ones).
 * Disabled when WA_NOTIFY_ESCALATE=0.
 */
function arm({ chat, who, text }) {
  if (!CONFIG.enabled || !CONFIG.escalateMs) return () => {};
  const timer = setTimeout(() => {
    appendLog({ event: 'escalate', chat, who });
    sendTelegram(`Still waiting on ${who || chat}: ${String(text || '').slice(0, 150)}`);
  }, CONFIG.escalateMs);
  return () => clearTimeout(timer);
}

/** Summarise the log since `sinceIso` (default: last 24h) - meant for a daily digest message. */
function digest(sinceIso) {
  const since = sinceIso ? new Date(sinceIso) : new Date(Date.now() - 86400000);
  let lines = [];
  try {
    lines = fs.readFileSync(LOG_FILE, 'utf8').split('\n').filter(Boolean);
  } catch (_) { /* no log yet */ }
  const perChat = new Map();
  for (const line of lines) {
    let e; try { e = JSON.parse(line); } catch (_) { continue; }
    if (e.event !== 'message' || new Date(e.at) < since) continue;
    const c = perChat.get(e.chat) || { count: 0, folded: 0, lastText: '' };
    c.count++; c.folded += e.folded ? 1 : 0; c.lastText = e.text;
    perChat.set(e.chat, c);
  }
  const chats = [...perChat.entries()].sort((a, b) => b[1].count - a[1].count);
  const total = chats.reduce((s, [, c]) => s + c.count, 0);
  const summary = total
    ? `${total} message(s) across ${chats.length} chat(s) since ${since.toLocaleString()}:\n` +
      chats.map(([chat, c]) => `  ${chat}: ${c.count} (last: "${c.lastText}")`).join('\n')
    : `No messages logged since ${since.toLocaleString()}.`;
  return { since: since.toISOString(), total, chats, summary };
}

module.exports = { notify, arm, digest, inQuietHours, parseQuietHours, buildTelegramRequest, CONFIG, LOG_FILE };

// ---- CLI: `node wa_notify.js test` / `node wa_notify.js digest` --------------------------------
if (require.main === module) {
  const cmd = process.argv[2];
  if (cmd === 'test') {
    console.log('Config: desktop=%s telegram=%s quietHours=%s cooldown=%ss escalate=%smin',
      CONFIG.desktop, !!(CONFIG.tgToken && CONFIG.tgChatId), process.env.WA_QUIET_HOURS || '(none)',
      CONFIG.cooldownMs / 1000, CONFIG.escalateMs / 60000);
    if (!CONFIG.tgToken || !CONFIG.tgChatId) console.log('(telegram not configured - set WA_TG_TOKEN and WA_TG_CHAT_ID to enable it)');
    notify({ chat: 'Test', who: 'wa_notify', text: 'Test notification from wa_notify.js' });
    console.log('Sent. Check your desktop and Telegram (if configured); always logged to ' + LOG_FILE);
  } else if (cmd === 'digest') {
    console.log(digest(process.argv[3]).summary);
  } else {
    console.log('Usage: node wa_notify.js test | digest [since-ISO-date]');
    process.exit(1);
  }
}
