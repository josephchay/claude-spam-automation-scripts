/**
 * WhatsApp auto-reply bot for a PERSONAL (or WhatsApp Business app) account, via whatsapp-web.js.
 *
 * WARNING - unofficial. This drives WhatsApp Web in a headless browser. WhatsApp does not allow
 * bots or unofficial clients, so the number you link can be restricted or banned. Use a spare
 * number, keep volumes small, and use the allow-list below. For anything you depend on, use
 * whatsapp_cloud_bot.py (the official API) instead.
 *
 * Setup (Node 18+):
 *     npm install whatsapp-web.js qrcode-terminal
 *     node whatsapp_web_bot.js
 * Scan the QR code in WhatsApp > Settings > Linked devices > Link a device.
 * The session is kept in .wwebjs_auth/, so you only scan once.
 */
'use strict';

const { Client, LocalAuth } = require('whatsapp-web.js');
const qrcode = require('qrcode-terminal');

// ─────────────────────────────── EDIT ME ───────────────────────────────
const CONFIG = {
  // Who the bot may answer: digits only, with country code (e.g. '14155550123').
  // An empty allowList means "anyone who is not on the blockList".
  allowList: [],
  blockList: [],
  replyInGroups: false,

  // Sent when no rule matches, at most once per chat per awayCooldownMin minutes.
  awayMessage: "Hi! I can't reply right now, but I'll get back to you as soon as I can.",
  awayCooldownMin: 60,

  // Human-like pacing (also keeps you well away from any rate limits).
  minDelayMs: 1500,
  maxDelayMs: 4000,

  // Safety nets.
  maxRepliesPer10Min: 8,   // per chat; stops bot-to-bot reply loops
  ignoreOlderThanSec: 120, // don't answer messages that were sitting in a backlog
  markAsRead: false,       // true = blue ticks; set false if sending errors mention sendSeen
};

// Keyword rules; the first match wins. `reply` is a string or ({ name, text }) => string.
const RULES = [
  { match: /\b(hours?|opening|closing|what time)\b/i,
    reply: "We're open Mon-Fri, 9:00-18:00." },
  { match: /\b(price|prices|pricing|cost|how much)\b/i,
    reply: 'Our prices:\n- Service A: $10\n- Service B: $25' },
  { match: /\b(address|location|directions?|where are you)\b/i,
    reply: 'You can find us at 123 Example Street.' },
  { match: /^\s*(hi+|hello+|hey+)\W*$/i,
    reply: ({ name }) => `Hi ${name}! Ask me about *hours*, *prices* or *location*.` },
];
// ───────────────────────────────────────────────────────────────────────

const client = new Client({
  authStrategy: new LocalAuth({ dataPath: '.wwebjs_auth' }),
  puppeteer: {
    headless: true,
    args: ['--no-sandbox', '--disable-setuid-sandbox'], // needed in Docker / most Linux servers
  },
});

const lastAway = new Map(); // chatId -> time of last away message
const replyLog = new Map(); // chatId -> timestamps of recent replies

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const randomBetween = (min, max) => Math.floor(min + Math.random() * (max - min));
const digits = (value) => String(value || '').replace(/\D/g, '');

function isAllowed(ids) {
  const listed = (list) => list.some((n) => ids.has(digits(n)));
  if (listed(CONFIG.blockList)) return false;
  return CONFIG.allowList.length === 0 || listed(CONFIG.allowList);
}

function pickReply(text, ctx) {
  for (const rule of RULES) {
    if (rule.match.test(text)) {
      return typeof rule.reply === 'function' ? rule.reply(ctx) : rule.reply;
    }
  }
  return null;
}

function awayMessageDue(chatId) {
  const last = lastAway.get(chatId) || 0;
  if (Date.now() - last < CONFIG.awayCooldownMin * 60_000) return false;
  lastAway.set(chatId, Date.now());
  return true;
}

function underReplyLimit(chatId) {
  const now = Date.now();
  const recent = (replyLog.get(chatId) || []).filter((t) => now - t < 10 * 60_000);
  if (recent.length >= CONFIG.maxRepliesPer10Min) return false;
  recent.push(now);
  replyLog.set(chatId, recent);
  return true;
}

client.on('qr', (qr) => {
  console.log('Scan this QR code with WhatsApp > Linked devices:');
  qrcode.generate(qr, { small: true });
});
client.on('authenticated', () => console.log('Authenticated.'));
client.on('auth_failure', (message) => console.error('Authentication failed:', message));
client.on('ready', () => console.log('Bot is ready and listening for messages.'));
client.on('disconnected', (reason) => {
  console.error('Disconnected:', reason);
  process.exit(1); // let pm2 / systemd / docker restart the bot
});

client.on('message', async (msg) => {
  try {
    if (msg.fromMe || msg.isStatus || /@(broadcast|newsletter)$/.test(msg.from)) return;
    if (msg.from.endsWith('@g.us') && !CONFIG.replyInGroups) return;
    if (Date.now() / 1000 - msg.timestamp > CONFIG.ignoreOlderThanSec) return;

    const contact = await msg.getContact().catch(() => null);
    const ids = new Set([digits(msg.from.split('@')[0]), digits(contact && contact.number)].filter(Boolean));
    if (!isAllowed(ids)) {
      console.log(`Skipped (allow/block list): ${msg.from}`); // WhatsApp may use '@lid' ids: add what you see here
      return;
    }

    const text = msg.type === 'chat' ? (msg.body || '').trim() : ''; // only plain text is matched
    const name = (contact && (contact.pushname || contact.name)) || 'there';
    const reply = pickReply(text, { name, text }) ?? (awayMessageDue(msg.from) ? CONFIG.awayMessage : null);
    if (!reply) return;
    if (!underReplyLimit(msg.from)) {
      console.warn(`Reply limit reached for ${msg.from}; staying quiet.`);
      return;
    }

    const chat = await msg.getChat();
    await chat.sendStateTyping().catch(() => {}); // cosmetic
    await sleep(randomBetween(CONFIG.minDelayMs, CONFIG.maxDelayMs));
    await client.sendMessage(msg.from, reply, { sendSeen: CONFIG.markAsRead });
    await chat.clearState().catch(() => {});
  } catch (err) {
    console.error('Failed to handle message:', err);
  }
});

process.on('SIGINT', async () => {
  console.log('Shutting down...');
  try { await client.destroy(); } catch { /* already closed */ }
  process.exit(0);
});

client.initialize();
