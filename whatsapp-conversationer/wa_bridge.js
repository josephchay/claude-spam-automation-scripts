#!/usr/bin/env node
/**
 * wa_bridge.js - live WhatsApp in your terminal, with ranked reply options from wa_assistant.py
 * and notifications from wa_notify.js (desktop / Telegram / an always-on log - see that file for
 * the full notification strategy: channels, quiet hours, per-chat cooldown, escalation).
 *
 * Each incoming text message is shown here with your most likely replies (ranked by how often
 * you gave them to similar messages), AND a notification is fired per wa_notify.js's rules.
 * NOTHING is sent until you pick an option or type your own; every reply you send is fed back
 * into wa_data/ so the frequencies keep learning. Run wa_sync.js first (or `learn`) to seed data.
 *
 *   npm install whatsapp-web.js qrcode-terminal        (Node 18+)
 *   node wa_bridge.js [--dry-run] [--groups]
 *
 *   --dry-run   only show suggestions; never prompt, send, record, or notify
 *   --groups    also handle group chats (ignored by default)
 *
 * UNOFFICIAL: whatsapp-web.js drives WhatsApp Web in a headless browser. WhatsApp does not
 * allow unofficial clients, so the account you link CAN be blocked. Use at your own risk.
 *
 * Env: WA_PYTHON (python executable), WA_DATA_DIR (where wa_data/ lives), plus wa_notify.js's
 * WA_NOTIFY* / WA_TG_* / WA_QUIET_HOURS variables (`node wa_notify.js test` to check your setup).
 */
'use strict';

const path = require('path');
const readline = require('readline');
const { execFileSync } = require('child_process');
const { createClient, connect } = require('./wa_client');
const notifier = require('./wa_notify');

const PYTHON = process.env.WA_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const TOOL = path.join(__dirname, 'wa_assistant.py');
const DRY_RUN = process.argv.includes('--dry-run');
const GROUPS = process.argv.includes('--groups');
const MEDIA_TYPES = new Set(['image', 'video', 'audio', 'ptt', 'sticker', 'document']);

const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
const ask = (q) => new Promise((resolve) => rl.question(q, resolve));

// ---- talk to the Python tool (message text goes via stdin, so no quoting/escaping issues)
function py(args, input) {
  return execFileSync(PYTHON, [TOOL, ...args], {
    input, encoding: 'utf8', maxBuffer: 16 * 1024 * 1024, stdio: ['pipe', 'pipe', 'pipe'],
  });
}
const errText = (e) => (e && e.code === 'ENOENT'
  ? `Python not found ("${PYTHON}"). Set WA_PYTHON to your python executable.`
  : String((e && (e.stderr || e.message)) || e).trim());
const lastLine = (e) => errText(e).split('\n').pop();

function getSuggestions(text) {
  try {
    return JSON.parse(py(['suggest', '--json', '--stdin', '--top', '5'], text));
  } catch (e) {
    console.log('   (could not get suggestions: ' + lastLine(e) + ')');
    return { options: [] };
  }
}

function teach(chat, incoming, reply) {
  try {
    py(['record', '--stdin'], JSON.stringify({ chat, incoming, reply }));
  } catch (e) {
    console.log('   (sent, but could not save to patterns: ' + lastLine(e) + ')');
  }
}

// ---- terminal output
const stars = (n) => '\u2605'.repeat(n) + '\u2606'.repeat(5 - n);

function showOptions(res) {
  const m = res.matched || [];
  const opts = res.options || [];
  if (!opts.length) return console.log('   nothing to suggest yet.');
  if (res.mode === 'exact' && m[0]) console.log(`   matched "${m[0].pattern}" (seen ${m[0].seen}x)`);
  else if (res.mode === 'fuzzy') {
    console.log('   similar to ' + m.map((x) => `"${x.pattern}" ${Math.round(x.similarity * 100)}%`).join(', '));
  } else if (res.mode === 'generic') console.log('   no close pattern - your most common replies:');
  opts.forEach((o, i) => console.log(
    `   [${i + 1}] ${stars(o.stars)}  ${o.text.replace(/\n/g, ' / ')}   ${Math.round(o.share * 100)}% (${o.count}x)`));
}

// ---- WhatsApp client
const client = createClient();

async function shutdown() {
  try {
    await Promise.race([client.destroy(), new Promise((r) => setTimeout(r, 5000))]);
  } catch (_) { /* ignore */ }
  process.exit(0);
}
rl.on('SIGINT', shutdown);
rl.on('close', shutdown);
process.on('SIGTERM', shutdown);

async function handle(msg) {
  if (msg.fromMe || msg.from === 'status@broadcast') return;
  const isGroup = msg.from.endsWith('@g.us');
  if (isGroup && !GROUPS) return;

  let text;
  if (msg.type === 'chat') text = (msg.body || '').trim();
  else if (MEDIA_TYPES.has(msg.type)) text = '[media]';   // matches how media is learned from exports
  else return;                                            // calls, locations, notifications ...
  if (!text) return;

  let who = msg.from;
  let chatName = msg.from;
  try {
    const contact = await msg.getContact();
    who = contact.name || contact.pushname || contact.number || msg.from;
    const chat = await msg.getChat();
    chatName = chat.name || who;
  } catch (_) { /* keep the raw ids */ }

  console.log('\n' + '-'.repeat(60));
  console.log(`${who}${isGroup ? ' in ' + chatName : ''}: ${text}`);
  const res = getSuggestions(text);
  showOptions(res);
  if (DRY_RUN) return;

  try { notifier.notify({ chat: chatName, who, text, isGroup }); } catch (e) { console.error('  (notify failed: ' + e.message + ')'); }

  const n = (res.options || []).length;
  const hint = (n ? `1-${n}, ` : '') + 'r <own reply>, Enter = skip, q = quit';
  const disarm = notifier.arm({ chat: chatName, who, text });   // pings the remote channel if this sits unanswered
  const ans = (await ask(`reply [${hint}] > `)).trim();
  disarm();

  let reply = null;
  if (/^\d+$/.test(ans) && +ans >= 1 && +ans <= n) reply = res.options[+ans - 1].text;
  else if (/^r\s+\S/i.test(ans)) reply = ans.replace(/^r\s+/i, '');
  else if (ans.toLowerCase() === 'q') await shutdown();
  else if (ans) console.log('   (not understood - skipped)');
  if (!reply) return;

  await client.sendMessage(msg.from, reply);
  console.log('   sent: ' + reply);
  teach(chatName, text, reply);
}

// Messages are handled one at a time so prompts never overlap.
let queue = Promise.resolve();
client.on('message', (msg) => {
  queue = queue.then(() => handle(msg)).catch((e) => console.error('Error: ' + ((e && e.message) || e)));
});

client.on('disconnected', (reason) => { console.error('Disconnected: ' + reason); process.exit(1); });

async function main() {
  // Fail early (before opening a browser) if the Python side is not ready.
  try {
    py(['suggest', '--json', '--stdin'], 'hi');
  } catch (e) {
    console.error(errText(e));
    process.exit(1);
  }
  console.log('Starting WhatsApp Web (first run needs a QR scan; after that this reuses the saved session)...');
  try {
    await connect(client);
  } catch (e) {
    console.error(String((e && e.message) || e));
    process.exit(1);
  }
  console.log(`Connected${DRY_RUN ? ' (dry run: nothing will be sent, saved, or notified)' : ''}. Waiting for messages... (Ctrl+C to quit)`);
}

main();
