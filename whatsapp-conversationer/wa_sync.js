#!/usr/bin/env node
/**
 * wa_sync.js - pull message history straight from WhatsApp's own API for every chat on an
 * already-linked account into wa_data/, with no per-chat "Export Chat" clicking.
 *
 * What this does NOT remove: the one-time QR scan (WhatsApp > Settings > Linked Devices > Link
 * a Device). That handshake is the account owner's explicit authorization for a device to read
 * the account's end-to-end-encrypted messages - it is not a technical inconvenience this script
 * works around, it IS the thing that makes reading the messages possible at all. There is no API,
 * setting, or script that reads an account's WhatsApp messages without either that link or the
 * account owner's own chat export; anything that claimed to would mean reading someone's private
 * messages without their knowledge, by compromising either WhatsApp's servers or their phone,
 * which this project does not help with. The Business API offers a QR-free integration, but only
 * in exchange for a different authorization step (a verified business account + API token) - see
 * the README.
 *
 * Once linked, re-run this any time to catch up: already-stored messages are skipped (same
 * de-duplication as `wa_assistant.py learn`), so this is safe to schedule (cron, Task Scheduler).
 *
 *   npm install whatsapp-web.js qrcode-terminal      (Node 18+)
 *   node wa_sync.js                    # all 1:1 chats, up to --limit messages each
 *   node wa_sync.js --groups           # also back up group chats (skipped by default)
 *   node wa_sync.js --chat "Aisha"     # only chats whose name/number contains this text
 *   node wa_sync.js --limit 1000       # per-chat cap (default 300)
 *   node wa_sync.js --reset-session    # clear a stuck/corrupt saved session, then connect fresh
 *                                       # (you'll need to scan the QR code again) - see wa_client.js
 *                                       # for the Windows "EBUSY/EPERM...unlink...wwebjs_auth" crash
 *                                       # this is for; a bare run already prints the same advice if
 *                                       # that happens mid-run, so you don't need this pre-emptively
 *
 * On limits: whatsapp-web.js's fetchMessages is known to be unreliable with very large or
 * unlimited (Infinity) limits - depending on the installed version it can return just one
 * message or hang - so this script uses a moderate default and a per-chat timeout instead of
 * trying to pull "everything" in one call; see README.md. It also only has what WhatsApp has
 * synced to THIS device, which depends on the "Message history" option chosen on the phone when
 * you linked it - messages from before that window won't be here no matter how this is written.
 *
 * Env: WA_PYTHON (python executable), WA_DATA_DIR (where messages.txt / patterns.txt live).
 */
'use strict';

const path = require('path');
const { connectWithRetry, runGuarded, resetSession } = require('./wa_client');
const { runPython: runPy } = require('./wa_python');

const TOOL = path.join(__dirname, 'wa_assistant.py');
const MEDIA_TYPES = new Set(['image', 'video', 'audio', 'ptt', 'sticker', 'document']);
const TEXT_TYPES = new Set(['chat', ...MEDIA_TYPES]);
const PER_CHAT_TIMEOUT_MS = 25000;   // fetchMessages is known to hang on some chats; don't wait forever
const BATCH_SIZE = 2000;             // records sent to import-json per call

const argv = process.argv.slice(2);
const flag = (name) => argv.includes(name);
const opt = (name, def) => { const i = argv.indexOf(name); return i >= 0 && argv[i + 1] !== undefined ? argv[i + 1] : def; };
const GROUPS = flag('--groups');
const RESET = flag('--reset-session');
const FILTER = (opt('--chat', '') || '').toLowerCase();
const LIMIT = Math.max(1, parseInt(opt('--limit', '300'), 10) || 300);

function stamp(ms) {
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function withTimeout(promise, ms, label) {
  let timer;
  const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(label)), ms); });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

function runPython(args, input) {
  return runPy(TOOL, args, input);
}
// resolvePython() already gives a complete, actionable message when Python itself can't be
// found; this only needs to format failures from the TOOL (wa_assistant.py) once Python is found.
const errText = (e) => String((e && (e.stderr || e.message)) || e).trim();

function importBatch(records) {
  if (!records.length) return 0;
  try {
    const out = runPython(['import-json', '--no-rebuild'], JSON.stringify(records));
    const m = out.match(/, (\d+) new/);
    return m ? +m[1] : 0;
  } catch (e) {
    console.log('\n  ! failed to save a batch of ' + records.length + ' message(s): ' + errText(e));
    return 0;
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function main() {
  // Fail before opening a browser if the Python side isn't reachable at all.
  try {
    runPython(['--help']);
  } catch (e) {
    console.error(errText(e));
    process.exit(1);
  }

  if (RESET) {
    const r = await resetSession();
    if (!r.ok) {
      console.error(`Could not clear the saved session (${(r.error && r.error.message) || r.error}). ` +
        'Close any leftover Chromium process from a previous run and try again, or delete the ' +
        'folder by hand once nothing is using it.');
      process.exit(1);
    }
    console.log(r.existed ? 'Cleared the saved session - scanning a fresh QR code.' : 'No saved session to clear.');
  }

  console.log('Connecting to WhatsApp Web (first run needs a QR scan; after that this reuses the saved session)...');
  let client;
  try {
    client = await connectWithRetry();
  } catch (e) {
    console.error(String((e && e.message) || e));
    process.exit(1);
  }
  console.log('Connected. Fetching chat list...');

  let chats;
  try {
    chats = await runGuarded(() => client.getChats());
  } catch (e) {
    console.error('Could not list chats: ' + ((e && e.message) || e));
    await client.destroy().catch(() => {});
    process.exit(1);
  }
  chats = chats.filter((c) => !c.isGroup || GROUPS);
  if (FILTER) chats = chats.filter((c) => (c.name || '').toLowerCase().includes(FILTER));
  if (!chats.length) {
    console.log(GROUPS || FILTER ? 'No chats match those filters.' : 'No 1:1 chats found (try --groups).');
    await client.destroy().catch(() => {});
    return;
  }
  console.log(`${chats.length} chat(s) to sync, up to ${LIMIT} messages each.\n`);

  let totalKept = 0, totalAdded = 0, failed = 0, batch = [];
  for (let i = 0; i < chats.length; i++) {
    const chat = chats[i];
    const label = chat.name || (chat.id && (chat.id.user || chat.id._serialized)) || 'unknown';
    process.stdout.write(`  [${i + 1}/${chats.length}] ${label} ... `);
    let msgs;
    try {
      msgs = await withTimeout(runGuarded(() => chat.fetchMessages({ limit: LIMIT })), PER_CHAT_TIMEOUT_MS, 'timed out');
    } catch (e) {
      console.log('skipped (' + ((e && e.message) || e) + ')');
      failed++;
      continue;
    }
    let kept = 0;
    for (const m of msgs) {
      if (!TEXT_TYPES.has(m.type)) continue;
      const text = m.type === 'chat' ? (m.body || '').trim() : '[media]';
      if (!text) continue;
      batch.push({ ts: stamp(m.timestamp * 1000), chat: label, text, fromMe: !!m.fromMe });
      kept++;
    }
    totalKept += kept;
    console.log(`${kept} message(s)`);
    if (batch.length >= BATCH_SIZE) { totalAdded += importBatch(batch); batch = []; }
    await sleep(300 + Math.random() * 400);   // gentle pacing - normal-looking usage, not a scrape burst
  }
  totalAdded += importBatch(batch);
  await client.destroy().catch(() => {});

  console.log(`\n${totalKept} message(s) read, ${totalAdded} new` + (failed ? `, ${failed} chat(s) skipped` : '') + '.');
  if (totalAdded) {
    console.log('Rebuilding patterns...');
    try {
      process.stdout.write(runPython(['rebuild']));
    } catch (e) {
      console.error('rebuild failed: ' + errText(e));
    }
  }
  console.log('Done. Try: python3 wa_assistant.py stats');
}

main().catch((e) => { console.error('Error: ' + ((e && e.message) || e)); process.exit(1); });
