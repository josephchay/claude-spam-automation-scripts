#!/usr/bin/env python3
"""
wa_assistant.py - learn how YOU reply on WhatsApp, then suggest ranked replies in the terminal.

Everything is kept as plain text files in ./wa_data (next to this script; change with --data):
  messages.txt   every message from the chats you imported (de-duplicated, one per line)
  patterns.txt   incoming-message patterns -> the replies you gave, with frequency counts

  python3 wa_assistant.py learn "WhatsApp Chat with Aisha.txt" --me "Your Name"
  python3 wa_assistant.py chat                       # paste a message, pick a ranked reply
  python3 wa_assistant.py suggest "are you free tonight?"
  python3 wa_assistant.py stats

Other commands: rebuild (regenerate patterns.txt from messages.txt), record (teach one pair;
used by wa_bridge.js). Python 3.8+, standard library only.
"""
import argparse
import difflib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

# ------------------------------------------------------------------ settings
MAX_GAP_HOURS = 12     # a message only counts as a reply if you sent it within this time
MAX_REPLY_LEN = 300    # longer replies stay in messages.txt but are not suggested
KEY_MAX = 200          # longest pattern key stored
MEDIA_KEY, QUESTION_KEY, STATEMENT_KEY = "*media*", "*question*", "*statement*"

# Chat shorthand folded together so "hello", "hey" and "hii" become one pattern.
# Add your own as  word: canonical_word.
ALIASES = {
    "u": "you", "ur": "your", "r": "are", "pls": "please", "plz": "please",
    "thx": "thanks", "thanx": "thanks", "tq": "thanks", "ty": "thanks",
    "k": "ok", "kk": "ok", "okay": "ok", "okey": "ok", "okie": "ok",
    "yeah": "yes", "yep": "yes", "yup": "yes", "ya": "yes", "nope": "no",
    "hello": "hi", "hey": "hi",
}
CANON = set(ALIASES.values())
QUESTION_WORDS = {"what", "when", "where", "why", "how", "who", "which"}

DATA = MSG_FILE = PAT_FILE = ME_FILE = None   # set by set_data_dir()


def set_data_dir(path):
    global DATA, MSG_FILE, PAT_FILE, ME_FILE
    DATA = Path(path).expanduser()
    DATA.mkdir(parents=True, exist_ok=True)
    MSG_FILE, PAT_FILE, ME_FILE = DATA / "messages.txt", DATA / "patterns.txt", DATA / "me.txt"


# -------------------------------------------------------------- text helpers
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
NUM_RE = re.compile(r"\d+(?:[.,:]\d+)*")
LAUGH_RE = re.compile(r"^(?:h[aeiou]){2,}h?$|^(?:wk){2,}w?$|^l+o+l+$|^lm+f?a+o+$|^rofl$")
MEDIA_RE = re.compile(
    r"^(?:<media omitted>|<media tidak disertakan>|\[media\]|<attached: .*>|.*\(file attached\)|"
    r"(?:image|video|audio|sticker|gif|document|contact card) omitted)$", re.I)
SKIP_RE = re.compile(
    r"^(?:this message was deleted|you deleted this message|missed (?:voice|video) call|"
    r"waiting for this message.*|null)$", re.I)
_INVISIBLE = {ord(c): None for c in "\u200e\u200f\u200b\ufeff\u2068\u2069\u202a\u202b\u202c"}
_DROP = set("\u200d\ufe0f\ufe0e\u20e3")   # emoji glue characters


def esc(s):
    return s.replace("\\", "\\\\").replace("\r", "").replace("\t", " ").replace("\n", "\\n")


def unesc(s):
    return re.sub(r"\\(n|\\)", lambda m: "\n" if m.group(1) == "n" else "\\", s)


def canon_token(tok):
    if LAUGH_RE.match(tok):
        return "haha"
    stretched = re.sub(r"(.)\1{2,}", r"\1", tok)      # hellooo -> hello, sooooo -> so
    for cand in (tok, stretched, re.sub(r"(.)\1+", r"\1", tok)):   # last: heyy -> hey, okk -> ok
        if cand in ALIASES:
            return ALIASES[cand]
        if cand in CANON:
            return cand
    return stretched                                   # keeps real double letters: "good", "see"


def pattern_key(text):
    """Normalise an incoming message so near-identical ones share one pattern."""
    t = unicodedata.normalize("NFKC", text).translate(_INVISIBLE).strip()
    if MEDIA_RE.match(t):
        return MEDIA_KEY
    t = NUM_RE.sub("\x02", URL_RE.sub("\x01", t.lower()))
    t = t.replace("'", "").replace("\u2019", "")
    out = []
    for ch in t:
        if ch in _DROP:
            continue
        out.append(" " if ch.isspace() or unicodedata.category(ch)[0] in "PS" else ch)
    key = " ".join(canon_token(w) for w in "".join(out).split())
    key = key.replace("\x01", "{url}").replace("\x02", "{n}")
    if not key:                                        # emoji-only / punctuation-only message
        key = re.sub(r"(.)\1+", r"\1", "".join(t.split()))
    return key[:KEY_MAX]


def bucket_key(text):
    t = unicodedata.normalize("NFKC", text).lower()
    first = re.split(r"\W+", t.strip(), maxsplit=1)[0] if t.strip() else ""
    return QUESTION_KEY if ("?" in t or first in QUESTION_WORDS) else STATEMENT_KEY


def reply_key(text):
    """Replies that differ only in case / spacing / stretched letters count as one."""
    t = unicodedata.normalize("NFKC", text).translate(_INVISIBLE)
    t = re.sub(r"\s+", " ", t).strip().casefold()
    t = re.sub(r"(.)\1{2,}", r"\1\1", t)
    return t.rstrip(".") or t


def usable_reply(text):
    t = text.strip()
    return bool(t) and len(t) <= MAX_REPLY_LEN and not MEDIA_RE.match(t) and not SKIP_RE.match(t)


# ------------------------------------------------------------ export parsing
HEADER_RE = re.compile(
    r"^\[?(?P<d>\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}),?\s+"
    r"(?P<t>\d{1,2}[:.]\d{2}(?::\d{2})?)"
    r"(?:\s?(?P<ap>[AaPp]\.?\s?[Mm]\.?))?"
    r"(?:\]\s*|\s+[-\u2013\u2014]\s+)(?P<rest>.*)$")
SENDER_RE = re.compile(r"^(?P<s>[^:\n]{1,100}?):\s(?P<m>.*)$", re.S)


def read_export(path):
    p = Path(path)
    if not p.exists():
        raise SystemExit("File not found: %s" % path)
    if p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p) as z:
            names = sorted((n for n in z.namelist() if n.lower().endswith(".txt")),
                           key=lambda n: (not n.endswith("_chat.txt"), len(n)))
            if not names:
                raise SystemExit("%s: no .txt chat file inside the zip" % path)
            raw = z.read(names[0])
    else:
        raw = p.read_bytes()
    return raw.decode("utf-8-sig", errors="replace")


def detect_dayfirst(entries):
    first_big = second_big = False
    for d, *_ in entries:
        parts = re.split(r"[/.\-]", d)
        if len(parts[0]) == 4:
            continue
        first_big |= int(parts[0]) > 12
        second_big |= int(parts[1]) > 12
    return not (second_big and not first_big)        # ambiguous -> day first


def to_dt(d, t, ap, dayfirst):
    p, tp = re.split(r"[/.\-]", d), re.split(r"[:.]", t)
    hh, mm = int(tp[0]), int(tp[1])
    if ap:
        hh = hh % 12 + (12 if ap[0].lower() == "p" else 0)
    if len(p[0]) == 4:
        orders = [(int(p[0]), int(p[1]), int(p[2]))]              # y, month, day
    else:
        a, b, y = int(p[0]), int(p[1]), int(p[2])
        y += 2000 if y < 100 else 0
        orders = [(y, b, a), (y, a, b)] if dayfirst else [(y, a, b), (y, b, a)]
    for y, month, day in orders:
        try:
            return datetime(y, month, day, hh % 24, mm)
        except ValueError:
            continue
    return None


def parse_export(text):
    """Exported chat text -> [(datetime, sender, message)], handling Android + iOS layouts."""
    entries, cur = [], None
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = line.translate(_INVISIBLE).replace("\u202f", " ").replace("\u00a0", " ")
        m = HEADER_RE.match(line)
        if m:
            s = SENDER_RE.match(m.group("rest"))
            cur = [m.group("d"), m.group("t"), m.group("ap"), s.group("s").strip(), s.group("m")] if s else None
            if cur:
                entries.append(cur)
        elif cur is not None:                         # continuation of a multi-line message
            cur[4] += "\n" + line
    dayfirst, last, out = detect_dayfirst(entries), None, []
    for d, t, ap, sender, body in entries:
        dt = to_dt(d, t, ap, dayfirst) or last or datetime(1970, 1, 1)
        last = dt
        if body.strip():
            out.append((dt, sender, body.strip()))
    return out


def chat_name(path):
    stem = Path(path).stem
    m = re.match(r"(?i)^whatsapp chat (?:with|-)\s*(.+)$", stem)
    name = re.sub(r"\s*\(\d+\)$", "", m.group(1) if m else stem)      # "Aisha (1)" -> "Aisha"
    return re.sub(r"\s+", " ", name).strip() or "chat"


# ------------------------------------------------------------ text file store
MSG_HEADER = ("# wa_assistant messages - one message per line, tab separated\n"
              "# timestamp <TAB> role (ME/THEM) <TAB> chat <TAB> text (\\n = line break)\n")


def load_messages():
    recs = []
    if MSG_FILE.exists():
        for line in MSG_FILE.read_text(encoding="utf-8", errors="replace").split("\n"):
            if line and not line.startswith("#"):
                parts = line.split("\t", 3)
                if len(parts) == 4:
                    recs.append(tuple(parts))
    return recs


def write_messages(recs):
    tmp = MSG_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(MSG_HEADER)
        for r in recs:
            f.write("\t".join(r) + "\n")
    tmp.replace(MSG_FILE)


def merge_messages(new):
    """Add messages not already stored (identical lines are matched one-for-one). Returns count added."""
    old = load_messages()
    have, seen, added = Counter(old), Counter(), []
    for r in new:
        seen[r] += 1
        if seen[r] > have[r]:
            added.append(r)
    if added:
        write_messages(sorted(old + added, key=lambda r: (r[2], r[0])))   # stable: chat, then time
    return len(added)


def append_messages(recs):
    new_file = not MSG_FILE.exists()
    with open(MSG_FILE, "a", encoding="utf-8", newline="\n") as f:
        if new_file:
            f.write(MSG_HEADER)
        for r in recs:
            f.write("\t".join(r) + "\n")


def load_me():
    return [l.strip() for l in ME_FILE.read_text(encoding="utf-8").split("\n") if l.strip()] if ME_FILE.exists() else []


def save_me(names):
    ME_FILE.write_text("\n".join(sorted(set(names))) + "\n", encoding="utf-8")


# ------------------------------------------------------------- pair mining
def to_iso(ts):
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def derive_pairs(recs, max_gap_h=MAX_GAP_HOURS):
    """(incoming message, your reply) pairs: your first message after theirs, within the gap."""
    by_chat = defaultdict(list)
    for ts, role, chat, text in recs:
        by_chat[chat].append((ts, role, unesc(text)))
    gap, pairs = timedelta(hours=max_gap_h), []
    for msgs in by_chat.values():
        last_in, prev = None, None
        for ts, role, text in msgs:
            dt = to_iso(ts)
            if role == "THEM":
                last_in = None if SKIP_RE.match(text.strip()) else (dt, text)
            else:
                if (prev == "THEM" and last_in and usable_reply(text)
                        and (dt is None or last_in[0] is None or dt - last_in[0] <= gap)):
                    pairs.append((last_in[1], text))
                last_in = None
            prev = role
    return pairs


# ------------------------------------------------------------- the model
def affix_match(a, b):
    """True if the shorter token list (2+ words) is the start or end of the longer one."""
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    n = len(short)
    return n >= 2 and (long_[:n] == short or long_[-n:] == short)


class Model:
    """pats: pattern key -> [times seen, {reply key: [count, display text]}]"""

    def __init__(self):
        self.pats = {}
        self.meta = {"messages": 0, "pairs": 0}

    @staticmethod
    def keys_for(incoming):
        key = pattern_key(incoming)
        if key == MEDIA_KEY:
            return [key]
        return ([key] if key else []) + [bucket_key(incoming)]

    @classmethod
    def build(cls, pairs):
        tmp, seen = defaultdict(lambda: defaultdict(Counter)), Counter()
        for incoming, reply in pairs:
            for key in cls.keys_for(incoming):
                seen[key] += 1
                tmp[key][reply_key(reply)][reply] += 1
        m = cls()
        for key, reps in tmp.items():
            m.pats[key] = [seen[key], {rk: [sum(c.values()), c.most_common(1)[0][0]] for rk, c in reps.items()}]
        m.meta["pairs"] = len(pairs)
        return m

    def learn(self, incoming, reply):
        rk = reply_key(reply)
        for key in self.keys_for(incoming):
            entry = self.pats.setdefault(key, [0, {}])
            entry[0] += 1
            slot = entry[1].get(rk)
            if slot:
                slot[0] += 1
            else:
                entry[1][rk] = [1, reply]
        self.meta["pairs"] += 1

    # ---- text file persistence
    def save(self):
        real = sum(1 for k in self.pats if not k.startswith("*"))
        lines = [
            "# wa_assistant patterns - generated %s" % datetime.now().strftime("%Y-%m-%d %H:%M"),
            "# messages: %d" % self.meta["messages"],
            "# pairs: %d" % self.meta["pairs"],
            "# patterns: %d" % real,
            "#",
            "# '## N | pattern'   an incoming message (normalised) that you received N times",
            "# '-- n | share | reply'   a reply you gave to it, most frequent first",
            "# Keys starting with * are fallbacks: *media*, *question*, *statement*",
            "",
        ]
        for key, (seen, reps) in sorted(self.pats.items(), key=lambda kv: (-kv[1][0], kv[0])):
            total = sum(c for c, _ in reps.values()) or 1
            lines.append("## %d | %s" % (seen, key))
            for _, (c, disp) in sorted(reps.items(), key=lambda kv: (-kv[1][0], kv[0])):
                lines.append("-- %d | %d%% | %s" % (c, round(100.0 * c / total), esc(disp)))
            lines.append("")
        tmp = PAT_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        tmp.replace(PAT_FILE)

    @classmethod
    def load(cls):
        m, cur = cls(), None
        for line in PAT_FILE.read_text(encoding="utf-8", errors="replace").split("\n"):
            hm = re.match(r"# (messages|pairs): (\d+)", line)
            if hm:
                m.meta[hm.group(1)] = int(hm.group(2))
            elif line.startswith("## "):
                head, _, key = line[3:].partition(" | ")
                cur = [int(head), {}] if head.isdigit() else None
                if cur:
                    m.pats[key] = cur
            elif line.startswith("-- ") and cur is not None:
                parts = line[3:].split(" | ", 2)
                if len(parts) == 3 and parts[0].isdigit():
                    text = unesc(parts[2])
                    cur[1][reply_key(text)] = [int(parts[0]), text]
        return m

    # ---- ranking
    def fuzzy(self, key, threshold, limit=30):
        sm = difflib.SequenceMatcher(None, autojunk=False)
        sm.set_seq2(key)
        qtok, hits = key.split(), []
        for k, (seen, _) in self.pats.items():
            if k == key or k.startswith("*"):
                continue
            r = 0.0
            sm.set_seq1(k)
            if sm.real_quick_ratio() >= threshold and sm.quick_ratio() >= threshold:
                r = sm.ratio()
            if r < threshold and affix_match(qtok, k.split()):
                r = max(r, 0.8)                      # "thank you" inside "thank you so much"
            if r >= threshold:
                hits.append((r, seen, k))
        hits.sort(key=lambda h: (-h[0], -h[1]))
        return hits[:limit]

    def suggest(self, text, top=5, threshold=0.7):
        key = pattern_key(text)
        exact = self.pats.get(key) if key else None
        sources, mode = [], "none"                       # (pattern key, entry, weight, similarity)
        if exact and (exact[0] >= 2 or key.startswith("*")):
            sources, mode = [(key, exact, 1.0, 1.0)], "exact"
        elif key and not key.startswith("*"):
            if exact:
                sources.append((key, exact, 1.0, 1.0))
            if len(key) >= 5:                        # very short messages must match exactly
                sources += [(k, self.pats[k], r ** 3, r) for r, _, k in self.fuzzy(key, threshold)]
            mode = "none" if not sources else ("fuzzy" if len(sources) > 1 or not exact else "exact")
        if not sources:
            b = bucket_key(text)
            if b in self.pats:
                sources, mode = [(b, self.pats[b], 1.0, 1.0)], "generic"

        agg = {}
        for _, (_, reps), weight, _sim in sources:
            for rk, (c, disp) in reps.items():
                a = agg.setdefault(rk, {"w": 0.0, "count": 0, "text": disp, "best": 0})
                a["w"] += c * weight
                a["count"] += c
                if c > a["best"]:
                    a["best"], a["text"] = c, disp
        total = sum(a["w"] for a in agg.values())
        options = []
        for a in sorted(agg.values(), key=lambda a: (-a["w"], a["text"]))[:top]:
            share = a["w"] / total
            stars = max(1, min(5, math.ceil(share * min(1.0, total / 5.0) * 5 - 1e-9)))
            options.append({"text": a["text"], "count": a["count"], "share": round(share, 3), "stars": stars})
        matched = [{"pattern": k, "similarity": round(sim, 2), "seen": e[0]} for k, e, _, sim in sources[:3]]
        return {"incoming": text, "key": key, "mode": mode, "matched": matched, "options": options}


# ------------------------------------------------------------------ output
def can_encode(s):
    try:
        s.encode(sys.stdout.encoding or "utf-8")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def stars_str(n):
    full, empty = ("\u2605", "\u2606") if can_encode("\u2605\u2606") else ("*", ".")
    return full * n + empty * (5 - n)


def show(res):
    mode, m = res["mode"], res["matched"]
    if not res["options"]:
        print("  nothing to suggest yet.")
        return
    if mode == "exact":
        print('  matched "%s" (seen %dx)' % (m[0]["pattern"], m[0]["seen"]))
    elif mode == "fuzzy":
        print("  similar to " + ", ".join('"%s" %d%%' % (x["pattern"], round(x["similarity"] * 100)) for x in m))
    else:
        kind = "questions" if m[0]["pattern"] == QUESTION_KEY else "other messages"
        print("  no close pattern - your most common replies to %s:" % kind)
    for i, o in enumerate(res["options"], 1):
        print("  [%d] %s  %s   %d%% (%dx)" % (i, stars_str(o["stars"]), o["text"].replace("\n", " / "),
                                              round(o["share"] * 100), o["count"]))


def print_stats(model, top=10):
    pats = [(k, v) for k, v in model.pats.items() if not k.startswith("*")]
    print("%d messages, %d reply pairs, %d patterns" % (model.meta["messages"], model.meta["pairs"], len(pats)))
    print("\nMost frequent incoming patterns -> what you usually answer")
    for k, (seen, reps) in sorted(pats, key=lambda kv: -kv[1][0])[:top]:
        c, best = max(reps.values(), key=lambda r: r[0])
        print("  %5dx  %-34s -> %s (%d%%)" % (seen, k[:34], best[:30].replace("\n", " "), round(100.0 * c / seen)))
    overall, shown = Counter(), {}
    for b in (QUESTION_KEY, STATEMENT_KEY):
        for rk, (c, disp) in model.pats.get(b, [0, {}])[1].items():
            overall[rk] += c
            shown.setdefault(rk, disp)
    print("\nYour most common replies overall")
    for rk, c in overall.most_common(top):
        print("  %5dx  %s" % (c, shown[rk][:60].replace("\n", " ")))


def copy_to_clipboard(text):
    if sys.platform == "darwin":
        cmds = [["pbcopy"]]
    elif os.name == "nt":
        cmds = [["clip"]]
    else:
        cmds = [["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    data = text.encode("utf-16") if os.name == "nt" else text.encode("utf-8")
    for cmd in cmds:
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=data, check=True, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except Exception:
                pass
    return False


# ---------------------------------------------------------------- commands
def rebuild(max_gap=MAX_GAP_HOURS):
    recs = load_messages()
    model = Model.build(derive_pairs(recs, max_gap))
    model.meta["messages"] = len(recs)
    model.save()
    return model, recs


def need_model(create=False):
    if PAT_FILE.exists():
        return Model.load()
    if MSG_FILE.exists():
        return rebuild()[0]
    if create:
        return Model()
    raise SystemExit('No patterns yet. Start with:\n  python3 wa_assistant.py learn "<exported chat>.txt" --me "Your Name"')


def teach(model, incoming, reply, chat):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    append_messages([(ts, "THEM", chat, esc(incoming)), (ts, "ME", chat, esc(reply))])
    model.learn(incoming, reply)
    model.meta["messages"] += 2
    model.save()


def resolve_me(senders, wanted, partial):
    found = set()
    for w in wanted:
        wl = w.casefold()
        exact = [n for n in senders if n.casefold() == wl]
        part = [n for n in senders if wl in n.casefold()]
        found.update(exact or (part if partial and len(part) == 1 else []))
    return found


def listing(senders):
    return "\n".join("  %d. %s  (%d messages)" % (i, n, c) for i, (n, c) in enumerate(senders.most_common(), 1))


def cmd_learn(args):
    if args.reset:
        for f in (MSG_FILE, PAT_FILE):
            if f.exists():
                f.unlink()
    for path in args.files:
        parsed = parse_export(read_export(path))
        if not parsed:
            print("! %s: no WhatsApp messages found (use the exported chat .txt or .zip)" % path, file=sys.stderr)
            continue
        senders = Counter(s for _, s, _ in parsed)
        if args.me:
            mine = resolve_me(senders, args.me, partial=True)
            if not mine:
                raise SystemExit("No sender in %s matches --me. Senders are:\n%s" % (path, listing(senders)))
        else:
            mine = resolve_me(senders, load_me(), partial=False)
        if not mine:
            if not sys.stdin.isatty():
                raise SystemExit('Cannot tell which sender is you in %s. Re-run with --me "<name>":\n%s'
                                 % (path, listing(senders)))
            names = [n for n, _ in senders.most_common()]
            print("\nWhich sender are you in %s?\n%s" % (Path(path).name, listing(senders)))
            pick = ""
            while not (pick.isdigit() and 1 <= int(pick) <= len(names)):
                pick = input("number> ").strip()
            mine = {names[int(pick) - 1]}
        save_me(mine | set(load_me()))
        recs = [(dt.strftime("%Y-%m-%d %H:%M"), "ME" if s in mine else "THEM",
                 re.sub(r"\s+", " ", args.chat or chat_name(path)), esc(body)) for dt, s, body in parsed]
        added = merge_messages(recs)
        print("%s: %d messages (%d yours as '%s'), %d new" % (
            Path(path).name, len(recs), sum(r[1] == "ME" for r in recs), "', '".join(sorted(mine)), added))
    model, recs = rebuild(args.max_gap_hours)
    real = sum(1 for k in model.pats if not k.startswith("*"))
    print("\n%d messages -> %d reply pairs -> %d patterns" % (len(recs), model.meta["pairs"], real))
    if not model.meta["pairs"]:
        print("No reply pairs found. Check --me, or raise --max-gap-hours.")
    print("Saved: %s\n       %s" % (MSG_FILE, PAT_FILE))


def cmd_rebuild(args):
    model, recs = rebuild(args.max_gap_hours)
    print("%d messages -> %d reply pairs -> %s" % (len(recs), model.meta["pairs"], PAT_FILE))


def cmd_stats(args):
    print_stats(need_model(), args.top)


def cmd_suggest(args):
    text = sys.stdin.buffer.read().decode("utf-8", "replace") if args.stdin else " ".join(args.text)
    if not text.strip():
        raise SystemExit("Give the incoming message as text (or use --stdin).")
    res = need_model().suggest(text.strip(), args.top, args.threshold)
    if args.json:
        print(json.dumps(res))
    else:
        print('incoming: "%s"' % text.strip())
        show(res)


def cmd_import_json(args):
    """Bulk-load records a Node script already read via an API (no export file involved).
    Expects a JSON array on stdin: [{"ts": "YYYY-MM-DD HH:MM", "chat": str, "text": str, "fromMe": bool}, ...]
    ts/chat/text are required; records missing any of them, or with blank text, are skipped."""
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit("import-json: invalid JSON on stdin (%s)" % e)
    recs, skipped = [], 0
    for d in data if isinstance(data, list) else []:
        if not (isinstance(d, dict) and d.get("ts") and d.get("chat") and str(d.get("text", "")).strip()):
            skipped += 1
            continue
        recs.append((d["ts"], "ME" if d.get("fromMe") else "THEM",
                     re.sub(r"\s+", " ", str(d["chat"])).strip(), esc(str(d["text"]).strip())))
    added = merge_messages(recs)
    print("%d messages received, %d new%s" % (len(recs), added, " (%d skipped: incomplete)" % skipped if skipped else ""))
    if not args.no_rebuild:
        model, allrecs = rebuild(args.max_gap_hours)
        print("%d messages -> %d reply pairs -> %d patterns" % (
            len(allrecs), model.meta["pairs"], sum(1 for k in model.pats if not k.startswith("*"))))


def cmd_record(args):
    if args.stdin:
        d = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        incoming, reply, chat = d["incoming"], d["reply"], d.get("chat") or "live"
    else:
        incoming, reply, chat = args.incoming, args.reply, args.chat
    if not (incoming and reply and incoming.strip() and reply.strip()):
        raise SystemExit("record needs both an incoming message and a reply.")
    teach(need_model(create=True), incoming.strip(), reply.strip(), re.sub(r"\s+", " ", chat))


def cmd_chat(args):
    model = need_model()
    print("wa_assistant: %d patterns from %d reply pairs." % (
        sum(1 for k in model.pats if not k.startswith("*")), model.meta["pairs"]))
    print("Type or paste the message you received (one line). Commands: :stats  :quit")
    while True:
        try:
            line = input("\nthem> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line in (":q", ":quit", ":exit"):
            break
        if line == ":stats":
            print_stats(model)
            continue
        res = model.suggest(line, args.top, args.threshold)
        show(res)
        n = len(res["options"])
        try:
            ans = input("you> [%sr <own reply>, Enter = skip] " % ("1-%d, " % n if n else "")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        reply = None
        if ans.isdigit() and 1 <= int(ans) <= n:
            reply = res["options"][int(ans) - 1]["text"]
        elif re.match(r"(?i)^r\s+\S", ans):
            reply = ans[2:].strip()
        elif ans:
            print("  (not understood - skipped)")
        if reply:
            copied = copy_to_clipboard(reply)
            teach(model, line, reply, "live")
            print("  copied to clipboard - paste it into WhatsApp." if copied else "  reply: " + reply)


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(prog="wa_assistant", description="Learn your WhatsApp reply habits and suggest ranked replies.")
    ap.add_argument("--data", help="folder for messages.txt / patterns.txt (default: wa_data next to this script, or $WA_DATA_DIR)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def ranking(p):
        p.add_argument("--top", type=int, default=5, help="how many reply options to show (default 5)")
        p.add_argument("--threshold", type=float, default=0.7, help="fuzzy match cut-off 0-1 (default 0.7)")

    p = sub.add_parser("learn", help="import exported chats and rebuild patterns")
    p.add_argument("files", nargs="+", help="exported chat .txt or .zip file(s)")
    p.add_argument("--me", action="append", help="your name as it appears in the export (repeatable)")
    p.add_argument("--chat", help="label for these chats (default: taken from the file name)")
    p.add_argument("--max-gap-hours", type=float, default=MAX_GAP_HOURS)
    p.add_argument("--reset", action="store_true", help="delete stored messages/patterns first")
    p.set_defaults(fn=cmd_learn)

    p = sub.add_parser("rebuild", help="regenerate patterns.txt from messages.txt")
    p.add_argument("--max-gap-hours", type=float, default=MAX_GAP_HOURS)
    p.set_defaults(fn=cmd_rebuild)

    p = sub.add_parser("chat", help="interactive terminal assistant")
    ranking(p)
    p.set_defaults(fn=cmd_chat)

    p = sub.add_parser("suggest", help="ranked reply options for one message")
    p.add_argument("text", nargs="*", help="the incoming message")
    p.add_argument("--stdin", action="store_true", help="read the message from stdin")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    ranking(p)
    p.set_defaults(fn=cmd_suggest)

    p = sub.add_parser("stats", help="most common patterns and replies")
    p.add_argument("--top", type=int, default=10)
    p.set_defaults(fn=cmd_stats)

    p = sub.add_parser("import-json", help="bulk-load [{ts,chat,text,fromMe}, ...] JSON from stdin (used by wa_sync.js)")
    p.add_argument("--no-rebuild", action="store_true", help="skip rebuilding patterns.txt (caller will run `rebuild` itself)")
    p.add_argument("--max-gap-hours", type=float, default=MAX_GAP_HOURS)
    p.set_defaults(fn=cmd_import_json)

    p = sub.add_parser("record", help="teach one incoming/reply pair")
    p.add_argument("--incoming")
    p.add_argument("--reply")
    p.add_argument("--chat", default="live")
    p.add_argument("--stdin", action="store_true", help='read {"incoming","reply","chat"} JSON from stdin')
    p.set_defaults(fn=cmd_record)

    args = ap.parse_args()
    set_data_dir(args.data or os.environ.get("WA_DATA_DIR") or Path(__file__).resolve().parent / "wa_data")
    args.fn(args)


if __name__ == "__main__":
    main()
