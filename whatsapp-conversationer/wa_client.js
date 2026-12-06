/**
 * wa_client.js - shared WhatsApp Web client bootstrap for wa_sync.js and wa_bridge.js.
 *
 * Both scripts reuse the same linked session (saved under .wwebjs_auth/), so linking happens
 * at most once: whichever script you run first shows the QR code, and the other then connects
 * straight away. This is the one authorization step WhatsApp requires and there is no flag or
 * setting here that skips it - see the comment at the top of wa_sync.js for why.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const { Client, LocalAuth } = require('whatsapp-web.js');
const qrcode = require('qrcode-terminal');

const AUTH_DIR = path.join(__dirname, '.wwebjs_auth');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function createClient() {
  installCrashGuard();
  const headful = process.env.WA_HEADFUL === '1';
  return new Client({
    authStrategy: new LocalAuth({ dataPath: AUTH_DIR }),
    ...(headful ? { puppeteer: { headless: false } } : {}),
  });
}

/** Resolves once the client is ready to use; rejects on auth failure. Caller still owns
 *  'message' / 'disconnected' handling for anything after that. One attempt, no retry - see
 *  connectWithRetry() below for the version that handles the known startup races. */
function connect(client) {
  return new Promise((resolve, reject) => {
    client.on('qr', (qr) => {
      console.log('\nScan this QR code in WhatsApp > Settings > Linked devices > Link a device:\n');
      qrcode.generate(qr, { small: true });
    });
    client.on('authenticated', () => console.log('Authenticated.'));
    client.on('auth_failure', (m) => reject(new Error('Authentication failed: ' + m)));
    client.on('ready', () => resolve());
    client.initialize().catch(reject);
  });
}

// ---- two known whatsapp-web.js/Puppeteer bugs that escape ordinary try/catch -------------------
//
// Both of the errors classified below are thrown from deep inside whatsapp-web.js's own internal
// code, from a promise chain that is never awaited or returned anywhere our own connect()/
// initialize() calls can see - so no try/catch of ours, written any way at all, ever receives
// them directly. They reach Node's default fatal-error handler instead and crash the whole
// process with a raw native stack trace. This is not something fixed by writing our own code more
// carefully; runGuarded() below is the one place such an escape CAN be caught (a process-level
// listener), which is what makes catching, classifying, and retrying any of this possible.
//
// 1. SESSION LOCK: LocalAuth.logout() deletes .wwebjs_auth/ with a plain fs.rmSync and no retry.
//    If Windows reports any file inside it as locked (a Chromium process from a previous run that
//    hasn't fully exited, antivirus, or a cloud-sync agent such as OneDrive scanning a folder
//    under Desktop/Documents), the EBUSY/EPERM throw escapes exactly as described above.
//    Confirmed, long-standing bug: github.com/pedroslopez/whatsapp-web.js/issues/2110
//
// 2. PAGE RACE: WhatsApp Web's own page sometimes navigates (redirects/reloads), or the
//    underlying browser connection drops, at the exact moment whatsapp-web.js (or our own
//    cleanup, tearing down a client that just failed to start) is reading from or acting on it.
//    Depending on exactly which internal Puppeteer check notices first, this surfaces as either
//    "Execution context was destroyed, most likely because of a navigation" or "Attempted to use
//    detached Frame '...'" - the same underlying race, just two different wordings. This is a
//    well-known general Puppeteer issue (github.com/puppeteer/puppeteer/issues/12294 among many),
//    and several different whatsapp-web.js internal calls can hit it (during initialize(), during
//    getChats(), even hours into an otherwise-working session) - it is a structural fragility of
//    the library, not one single bug to patch around. It is usually transient: the same call
//    tends to succeed on a retry a few seconds later, with a fresh browser connection (reusing
//    the same broken one does not help - see puppeteer/puppeteer#12423). Confirmed in
//    whatsapp-web.js at github.com/wwebjs/whatsapp-web.js/issues/2897 and /issues/5733.

function isSessionLockError(e) {
  const text = String((e && e.stack) || (e && e.message) || e);
  return /(EBUSY|EPERM)/.test(text) && text.includes('.wwebjs_auth') && /unlink|rmdir|rm\b/i.test(text);
}

function sessionLockAdvice(attempt) {
  const persistent = attempt >= 2;
  return [
    `WhatsApp Web's login library tried to clear out its saved session folder (${AUTH_DIR})`,
    'and Windows reported a file inside it as locked. This is a known issue in whatsapp-web.js',
    'itself on Windows, not something wrong with your setup.',
    ...(persistent ? [
      '',
      'This happened again on a retry a few seconds later, not just once - a quick antivirus or',
      'OneDrive scan usually clears within a second or two, so seeing it repeat like this points',
      'more at something ONGOING holding the lock (most likely #1 below) than a brief scan.',
    ] : []),
    '',
    'What helps, roughly in order:',
    '  1. Check Task Manager for a lingering "chrome" / "chromium" process left over from a',
    '     previous run of this script (not your regular browser) and end it.',
    '  2. If this project folder is under OneDrive-synced Desktop/Documents, move it somewhere',
    '     not synced (or pause OneDrive sync) - cloud-sync agents are a common cause of this.',
    '  3. Re-run with --reset-session to clear the saved session (you will need to scan the QR',
    '     code again), or delete the .wwebjs_auth folder yourself once nothing is using it.',
  ].join('\n');
}

function isNavigationRaceError(e) {
  return /Execution context was destroyed|Attempted to use detached Frame/i.test(String((e && e.stack) || (e && e.message) || e));
}

function navigationRaceAdvice() {
  return [
    "WhatsApp Web's own page navigated, or the browser connection dropped, while whatsapp-web.js",
    'was reading from it ("Execution context was destroyed..." / "Attempted to use detached',
    'Frame..."). Usually this is a brief, one-off Puppeteer/whatsapp-web.js race condition that',
    'clears up by itself on a retry with a fresh browser connection - but you are seeing this',
    'message because it just happened on every single attempt, not just once, which is no longer',
    '"a brief blip" and points at something consistently interfering rather than bad luck. In',
    'roughly the order worth trying:',
    '  1. An unstable or restricted connection (VPN, proxy, corporate firewall, weak WiFi) - the',
    '     page needs to stay connected through its whole startup; try a plain, stable network.',
    '  2. A degraded saved session - if this folder has been through several crashes while',
    '     debugging this, re-run with --reset-session for a completely clean slate (new QR scan).',
    '     Worth trying even without a specific reason to suspect it, given how many different',
    '     failures this one session folder has already been through.',
    "  3. An outdated or incompatible whatsapp-web.js/puppeteer-core version - WhatsApp Web's own",
    '     web app changes periodically in ways that break specific library versions; check',
    '     `npm outdated whatsapp-web.js puppeteer-core`, or try the actively maintained fork at',
    '     github.com/wwebjs/whatsapp-web.js if a plain upgrade does not help.',
    '',
    'To see what is actually happening instead of only an error message, set WA_HEADFUL=1 (in',
    'PowerShell: $env:WA_HEADFUL=1 ; node wa_sync.js) to show the real browser window and watch',
    'what the page does right before it fails - that will say more than any error text can.',
  ].join('\n');
}

// 3. BROWSER ALREADY RUNNING: Chromium's own, explicit refusal to open a second instance against
//    a profile directory ("userDataDir") that another Chromium process already has open. Unlike
//    the two races above, this is not transient and will not clear up by waiting - whatever
//    already has it open needs to be closed first, almost always a Chromium process left over
//    from an earlier run of this script that never fully shut down (sometimes because of the
//    very bugs above: client.destroy() - which this project's own retry cleanup also calls - is
//    documented to sometimes silently fail to end the process once the Puppeteer connection is
//    already broken: github.com/pedroslopez/whatsapp-web.js/issues/2117). Because of that,
//    connectWithRetry()'s own cleanup below also force-kills the browser process directly rather
//    than relying on client.destroy() alone, so retries from THIS run don't add to the problem -
//    but that can only reach a process this run itself launched, never one left over from an
//    earlier, separate run (a different OS process the current one has no handle to), which is
//    why this case still needs the person to close it themselves.

function isBrowserAlreadyRunningError(e) {
  return /already running for/i.test(String((e && e.stack) || (e && e.message) || e));
}

function browserAlreadyRunningAdvice() {
  return [
    `Chromium refused to start because something is already using this session folder (${AUTH_DIR}).`,
    "This is Chromium's own safety check, not a transient race - retrying will not fix it on its",
    'own. It is almost always a Chromium process left over from an earlier run of this script',
    'that never fully shut down.',
    '',
    "In PowerShell, see what's using it first (this only lists, it does not close anything):",
    '  Get-CimInstance Win32_Process -Filter "Name=\'chrome.exe\'" | Where-Object { $_.CommandLine -like \'*wwebjs_auth*\' } | Select-Object ProcessId, CommandLine',
    '',
    'If that lists one or more processes, close them (this only matches Chromium processes tied',
    'to this project\'s own session folder, never your regular browser) and then run the command',
    'again:',
    '  Get-CimInstance Win32_Process -Filter "Name=\'chrome.exe\'" | Where-Object { $_.CommandLine -like \'*wwebjs_auth*\' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }',
  ].join('\n');
}

/** Matches an error against the known cases above. Returns null for anything else, so callers can
 *  tell "known startup failure" apart from "something genuinely unexpected". retryable is false
 *  for the one case (above) where waiting and trying again will not help on its own. */
function classifyStartupError(e, attempt) {
  if (isBrowserAlreadyRunningError(e)) return { kind: 'browser-running', retryable: false, label: 'A Chromium process is already using this session folder', advice: browserAlreadyRunningAdvice() };
  if (isSessionLockError(e)) return { kind: 'session-lock', retryable: true, label: 'Saved session folder looked locked', advice: sessionLockAdvice(attempt) };
  if (isNavigationRaceError(e)) return { kind: 'navigation-race', retryable: true, label: 'The browser page became unusable mid-startup (a known Puppeteer race)', advice: navigationRaceAdvice() };
  return null;
}

/** The underlying error's own stack trace, as supplementary detail below the human-readable
 *  advice above it - useful if this keeps happening and is worth reporting upstream, or sharing
 *  for further help: it can say more precisely which internal call failed than the classification
 *  above it does. */
function technicalDetail(e) {
  return 'Technical detail: ' + String((e && e.stack) || e || '(no further detail available)');
}

let guardInstalled = false;
let activeGuardedCalls = 0;   // > 0 while a runGuarded() call owns handling the next escape itself

/** Installs a process-wide, last-resort safety net for errors that escape as described above
 *  OUTSIDE any runGuarded() call (while one is active, this defers to it instead - see below, and
 *  see runGuarded()'s comment for why both can safely be registered at once). Does not change
 *  behavior for any error that already has a .catch()/try-catch somewhere in its own chain - only
 *  something that would otherwise reach Node's default uncaught-exception handler passes through
 *  here. Idempotent. */
function installCrashGuard() {
  if (guardInstalled) return;
  guardInstalled = true;
  const handle = (e) => {
    if (activeGuardedCalls > 0) return;   // a runGuarded() call is already handling this one
    console.error();
    const classified = classifyStartupError(e);
    console.error(classified ? `${classified.advice}\n\n${technicalDetail(e)}` : 'Unexpected error:\n' + ((e && e.stack) || e));
    process.exit(1);
  };
  process.on('uncaughtException', handle);
  process.on('unhandledRejection', handle);
}

/** Runs fn() (which may return a promise), converting ANY error that would otherwise escape as an
 *  uncaught exception / unhandled rejection - per the two bugs described above - into an ordinary
 *  rejection of the promise this returns, so a normal try/catch around runGuarded(...) works the
 *  way it looks like it should. Temporarily adds its own process-level listeners for exactly the
 *  duration of the call (removed as soon as it settles, however it settles) and tracks
 *  activeGuardedCalls so installCrashGuard()'s permanent listener steps back and lets this one
 *  handle it instead - both listeners fire for the same event, in registration order, so this
 *  only works because the permanent one checks the counter before acting. Safe to nest or run
 *  concurrently; each call only ever settles its own promise once. */
function runGuarded(fn) {
  activeGuardedCalls++;
  let settled = false;
  return new Promise((resolve, reject) => {
    const done = (isResolve, value) => {
      if (settled) return;
      settled = true;
      process.removeListener('uncaughtException', onEscape);
      process.removeListener('unhandledRejection', onEscape);
      activeGuardedCalls--;
      if (isResolve) resolve(value); else reject(value);
    };
    const onEscape = (e) => done(false, e);
    process.on('uncaughtException', onEscape);
    process.on('unhandledRejection', onEscape);
    Promise.resolve().then(fn).then((v) => done(true, v), (e) => done(false, e));
  });
}

const DEFAULT_CONNECT_ATTEMPTS = Number(process.env.WA_CONNECT_RETRIES) > 0 ? Number(process.env.WA_CONNECT_RETRIES) : 3;
const DEFAULT_RETRY_DELAY_MS = Number(process.env.WA_CONNECT_RETRY_DELAY_MS) > 0 ? Number(process.env.WA_CONNECT_RETRY_DELAY_MS) : 4000;

/** Connects with automatic retry on the two known-transient startup races above. Creates a fresh
 *  Client for each attempt (one that hit either bug is not safe to reuse). Resolves with the
 *  connected client. Throws a ready-to-print Error (message already includes the relevant advice)
 *  once attempts are exhausted, or immediately, with no retry, for anything that isn't one of the
 *  two known cases.
 *
 *  Unlike runGuarded() (one guarded window per call), this keeps a SINGLE continuous window open
 *  for its entire run, re-armed after each phase (connect, cleanup, retry delay) rather than
 *  closed and reopened for each: a delayed escape from tearing down a client that just failed to
 *  start (as above) can fire some time after the call that triggered it already returned, and a
 *  per-call window would have already closed and stopped listening by then - which is exactly how
 *  this escaped uncaught before this was written this way. */
async function connectWithRetry(attempts = DEFAULT_CONNECT_ATTEMPTS, retryDelayMs = DEFAULT_RETRY_DELAY_MS) {
  installCrashGuard();
  activeGuardedCalls++;
  let rejectCurrent;
  let pendingEscape;
  const arm = () => {
    pendingEscape = new Promise((_, reject) => { rejectCurrent = reject; });
    pendingEscape.catch(() => {});   // a prior phase's now-stale escape channel must never warn as unhandled
  };
  arm();
  const onEscape = (e) => rejectCurrent(e);
  process.on('uncaughtException', onEscape);
  process.on('unhandledRejection', onEscape);
  const guarded = (p) => Promise.race([p, pendingEscape]);

  try {
    let lastClassified;
    let lastFailure;
    for (let attempt = 1; attempt <= attempts; attempt++) {
      const client = createClient();
      let failure;
      try {
        await guarded(connect(client));
        return client;
      } catch (e) {
        failure = e;
      }
      arm();   // that escape, if any, is now consumed - listen fresh for whatever cleanup below triggers
      try {
        await guarded(Promise.race([client.destroy(), sleep(5000)]));
      } catch (e) {
        failure = failure || e;   // keep the ORIGINAL failure as the reason for this attempt if there was one
      }
      // Belt-and-suspenders: client.destroy() (and even pupBrowser.close() directly) is
      // documented to sometimes silently fail to end the underlying Chromium process once the
      // Puppeteer connection is already broken (see the BROWSER ALREADY RUNNING comment above),
      // which would otherwise leave this attempt's browser process orphaned and locking the
      // session folder for the next one. Force-killing it directly, if still reachable,
      // guarantees it is actually gone before this run tries again.
      try {
        const proc = client.pupBrowser && typeof client.pupBrowser.process === 'function' && client.pupBrowser.process();
        if (proc && !proc.killed) proc.kill('SIGKILL');
      } catch (_) { /* best-effort - nothing more to do if even this fails */ }
      arm();
      const classified = classifyStartupError(failure, attempt);
      if (!classified) throw new Error(`${String((failure && failure.message) || failure)}\n\n${technicalDetail(failure)}`);
      if (!classified.retryable) throw new Error(`${classified.label}.\n\n${classified.advice}\n\n${technicalDetail(failure)}`);
      if (classified.kind === 'session-lock') {
        // client.destroy() above calls LocalAuth.logout() internally, which is exactly the
        // unprotected delete that just failed - relying on it again next attempt would just
        // repeat the same failure. resetSession() exists specifically to succeed where that
        // doesn't (Node's own maxRetries/retryDelay on the same EBUSY/EPERM case), so use it here
        // too rather than leaving it as a manual-only option. Visible, not silent, since it does
        // mean a fresh QR scan if it works - though this attempt's connection already failed
        // either way, so there is nothing further being given up by trying.
        console.log('  Also clearing the saved session directly, since the above is exactly what just failed...');
        const r = await resetSession();
        console.log(!r.ok ? `  Could not clear it either (${(r.error && r.error.message) || r.error}).`
          : r.existed ? '  Cleared - this attempt\'s connection failed regardless, so a QR scan will be needed either way.'
            : '  Already clear (nothing left to remove).');
      }
      lastClassified = classified;
      lastFailure = failure;
      if (attempt === attempts) break;
      console.log(`\n${classified.label} (attempt ${attempt}/${attempts}) - usually clears up on its ` +
        `own, retrying in ${Math.round(retryDelayMs / 1000)}s...`);
      try { await guarded(sleep(retryDelayMs)); } catch (_) { /* a stray hiccup during the wait itself - next attempt uses a fresh client regardless */ }
      arm();
    }
    throw new Error(`${lastClassified.label}, even after ${attempts} attempt(s).\n\n${lastClassified.advice}` +
      `\n\n${technicalDetail(lastFailure)}`);
  } finally {
    process.removeListener('uncaughtException', onEscape);
    process.removeListener('unhandledRejection', onEscape);
    activeGuardedCalls--;
  }
}

/** Clears the saved session so the next connect() starts fresh (a new QR scan). Uses Node's own
 *  maxRetries/retryDelay for exactly the EBUSY/EPERM transient-lock case described above, which
 *  LocalAuth's own delete call does not - so this succeeds in some cases where a single plain
 *  delete (ours or the library's) would not. Safe to call when nothing exists to clear. */
async function resetSession() {
  if (!fs.existsSync(AUTH_DIR)) return { ok: true, existed: false };
  try {
    fs.rmSync(AUTH_DIR, { recursive: true, force: true, maxRetries: 10, retryDelay: 300 });
    return { ok: true, existed: true };
  } catch (e) {
    return { ok: false, existed: true, error: e };
  }
}

module.exports = {
  createClient, connect, connectWithRetry, runGuarded, resetSession, installCrashGuard,
  isSessionLockError, isNavigationRaceError, isBrowserAlreadyRunningError, AUTH_DIR,
};
