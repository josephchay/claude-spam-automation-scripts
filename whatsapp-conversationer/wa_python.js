/**
 * wa_python.js - find a working Python 3.8+ and run wa_assistant.py through it.
 *
 * Used by wa_sync.js and wa_bridge.js instead of guessing a single command name. On Windows,
 * "python" and "python3" are often not the real interpreter at all: if no Python is installed
 * under those names, Windows substitutes a stub that just prints a Microsoft Store prompt and
 * exits - so the OLD code's single hardcoded guess could fail even when Python was installed
 * (as `py`, or not on PATH under those specific names). This tries several real candidates in
 * order and actually checks each one reports a usable version before trusting it.
 *
 * Respects WA_PYTHON if set (and only that, so an explicit override is never silently ignored
 * in favor of auto-detection); otherwise tries, in order:
 *   Windows:        py -3        python        python3
 *   macOS / Linux:  python3      python
 */
'use strict';

const { execFileSync } = require('child_process');

const VERSION_RE = /Python (\d+)\.(\d+)/;

function candidatesFor(platform) {
  return platform === 'win32'
    ? [['py', ['-3']], ['python', []], ['python3', []]]
    : [['python3', []], ['python', []]];
}

function probe(cmd, args) {
  try {
    const out = execFileSync(cmd, [...args, '--version'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], timeout: 5000 });
    return { raw: out };
  } catch (e) {
    return { raw: String((e && (e.stdout || e.stderr)) || (e && e.message) || ''), enoent: !!(e && e.code === 'ENOENT') };
  }
}

function parseVersion(raw) {
  const m = VERSION_RE.exec(raw || '');
  return m ? { major: +m[1], minor: +m[2] } : null;
}

function isUsable(v) {
  return !!v && (v.major > 3 || (v.major === 3 && v.minor >= 8));
}

function friendlyError(envPython, tried) {
  if (envPython) {
    return new Error(`WA_PYTHON="${envPython}" did not run a usable Python 3.8+ (${tried[0].detail}). ` +
      'Check the path, or unset WA_PYTHON to let this auto-detect Python.');
  }
  const names = tried.map((t) => t.cmd).join(', ');
  const storeAlias = tried.some((t) => /microsoft store/i.test(t.detail));
  const tip = storeAlias
    ? 'Windows is redirecting "python" / "python3" to the Microsoft Store instead of a real install. ' +
      'Install Python from https://python.org/downloads (tick "Add python.exe to PATH" during setup), ' +
      'then open a NEW terminal window - this will then pick up the "py" launcher automatically. ' +
      '(Or disable the redirect yourself at Settings > Apps > Advanced app settings > App execution aliases.)'
    : 'Install Python 3.8+ from https://python.org/downloads, then open a new terminal window.';
  return new Error(`Could not find a working Python 3.8+ (tried: ${names}).\n  ${tip}\n  ` +
    'Or set WA_PYTHON to the full path of a working python/py executable.');
}

let cached = null;   // {cmd, args} once resolved, or an Error - resolved at most once per process

/** Finds a working Python 3.8+. Throws a plain, actionable Error (never a raw OS/Store message)
 *  if none of the candidates work. Safe to call repeatedly; only probes the system once. */
function resolvePython() {
  if (cached) { if (cached instanceof Error) throw cached; return cached; }
  const envPython = process.env.WA_PYTHON;
  const candidates = envPython ? [[envPython, []]] : candidatesFor(process.platform);
  const tried = [];
  for (const [cmd, args] of candidates) {
    const r = probe(cmd, args);
    if (isUsable(parseVersion(r.raw))) { cached = { cmd, args }; return cached; }
    tried.push({ cmd: [cmd, ...args].join(' '), detail: r.enoent ? 'not found' : (r.raw.trim().split('\n')[0] || 'unexpected output') });
  }
  cached = friendlyError(envPython, tried);
  throw cached;
}

/** Runs `<python> <toolPath> ...args`, piping `input` to stdin if given. Throws resolvePython's
 *  error if Python can't be found, or execFileSync's usual error if the tool itself fails. */
function runPython(toolPath, args, input) {
  const { cmd, args: pre } = resolvePython();
  return execFileSync(cmd, [...pre, toolPath, ...(args || [])], {
    input, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024, stdio: ['pipe', 'pipe', 'pipe'],
  });
}

module.exports = { resolvePython, runPython, candidatesFor, probe, parseVersion, isUsable };
