"""Shared helpers: text measuring, path handling and the command-line tokenizer."""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import sys
import time
import unicodedata
from functools import lru_cache
from typing import Callable, List, Optional, Tuple

# ── text / display ──────────────────────────────────────────────────────────
_NAT = re.compile(r"(\d+)")


@lru_cache(maxsize=131072)
def natural_key(s: str):
    """Sort key where 'file2' < 'file10' and case is ignored (cached: listings are re-sorted often)."""
    return [(0, int(t), "") if t.isdigit() else (1, 0, t.lower()) for t in _NAT.split(s) if t]


def human_size(n: float) -> str:
    f = float(n)
    unit = "B"
    for unit in "BKMGTP":
        if f < 1024 or unit == "P":
            break
        f /= 1024
    if unit == "B":
        return f"{int(f)}B"
    return f"{f:.1f}{unit}" if f < 10 else f"{f:.0f}{unit}"


def fmt_time(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def noun(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def cw(ch: str) -> int:
    """Terminal cell width of one character."""
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def swidth(s: str) -> int:
    return sum(cw(c) for c in s)


def printable(s: str) -> str:
    """Replace control characters / undecodable bytes so they cannot corrupt the screen."""
    return "".join(c if c.isprintable() else "?" for c in s)


def clip(s: str, width: int, ell: str = "…") -> str:
    """Truncate to a display width, marking the cut with an ellipsis."""
    if width <= 0:
        return ""
    if swidth(s) <= width:
        return s
    limit = width - swidth(ell)
    out, w = [], 0
    for ch in s:
        c = cw(ch)
        if w + c > limit:
            break
        out.append(ch)
        w += c
    return "".join(out) + ell


def pad(s: str, width: int, right: bool = False, ell: str = "…") -> str:
    s = clip(s, width, ell)
    gap = " " * max(0, width - swidth(s))
    return gap + s if right else s + gap


# ── paths / globbing ────────────────────────────────────────────────────────
_COMPOUND = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")


def split_ext(name: str) -> Tuple[str, str]:
    low = name.lower()
    for c in _COMPOUND:
        if low.endswith(c) and len(name) > len(c):
            return name[: -len(c)], name[-len(c):]
    stem, ext = os.path.splitext(name)
    if not stem:  # dotfile such as ".bashrc"
        return name, ""
    return stem, ext


def unique_path(path: str) -> str:
    """'a.txt' -> 'a (1).txt' (first name that does not exist yet)."""
    if not os.path.lexists(path):
        return path
    d, n = os.path.split(path)
    stem, ext = split_ext(n)
    i = 1
    while True:
        cand = os.path.join(d, f"{stem} ({i}){ext}")
        if not os.path.lexists(cand):
            return cand
        i += 1


def expand_path(p: str, base: str) -> str:
    p = os.path.expandvars(os.path.expanduser(p))
    if not os.path.isabs(p):
        p = os.path.join(base, p)
    return os.path.normpath(p)


def is_within(path: str, parent: str) -> bool:
    path = os.path.normcase(os.path.abspath(path))        # normcase: C:\\Users == c:\\users on Windows
    parent = os.path.normcase(os.path.abspath(parent))
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def has_glob(s: str) -> bool:
    return any(c in s for c in "*?[")


def smart_match(name: str, pat: str) -> bool:
    """Glob match, case-insensitive unless the pattern contains capitals."""
    if pat != pat.lower():
        return fnmatch.fnmatchcase(name, pat)
    return fnmatch.fnmatchcase(name.lower(), pat)


def text_match(name: str, pat: str) -> bool:
    """Glob if the pattern has wildcards, otherwise a smart-case substring test."""
    if not pat:
        return True
    if has_glob(pat):
        return smart_match(name, pat)
    return (pat in name) if pat != pat.lower() else (pat in name.lower())


def shell_quote(s: str) -> str:
    """Quote one argument for the platform's shell (sh, or cmd.exe on Windows)."""
    if WINDOWS:
        return subprocess.list2cmdline([s])
    return quote(s)


def quote(s: str) -> str:
    """Quote one argument so tokenize() reads it back unchanged."""
    if s and re.fullmatch(r"[A-Za-z0-9_@%+=:,./~*?\[\]-]+", s):
        return s
    return "'" + s.replace("'", "'\"'\"'") + "'"


# ── tokenizer ───────────────────────────────────────────────────────────────
class SyntaxErr(Exception):
    """Bad quoting, undefined variable or malformed statement."""


Piece = Tuple[str, bool]  # (text, expand-variables?)
Token = List[Piece]

# Commands whose argument is handed over verbatim (no quote processing, no ';' splitting).
RAW_COMMANDS = ("shell", "sh", "!")

# On Windows a backslash is a path separator, so it only escapes the characters below
# (and `\\server\share` or `C:\Users\me` survive untouched). Elsewhere it escapes anything.
WINDOWS = sys.platform == "win32"
_WIN_ESC = "'\" $#;"


def _escapes(next_char: str) -> bool:
    return (not WINDOWS) or next_char in _WIN_ESC


def _raw_head(s: str) -> bool:
    w = s.split(None, 1)
    return bool(w) and w[0].lower() in RAW_COMMANDS


def split_statements(line: str) -> List[str]:
    """Split a physical line on unquoted ';' and drop trailing comments."""
    out: List[str] = []
    buf: List[str] = []
    q: Optional[str] = None
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if not q and not "".join(buf).strip() and _raw_head(line[i:]):
            buf.append(line[i:])  # shell lines keep ';' and '#'
            break
        if q:
            buf.append(c)
            if c == "\\" and q == '"' and i + 1 < n and _escapes(line[i + 1]):
                buf.append(line[i + 1])
                i += 1
            elif c == q:
                q = None
        elif c == "\\" and i + 1 < n and _escapes(line[i + 1]):
            buf.append(c)
            buf.append(line[i + 1])
            i += 1
        elif c in "'\"":
            q = c
            buf.append(c)
        elif c == "#" and (not buf or buf[-1].isspace()):
            break
        elif c == ";":
            out.append("".join(buf))
            buf = []
        else:
            buf.append(c)
        i += 1
    out.append("".join(buf))
    return [s.strip() for s in out if s.strip()]


def tokenize(line: str) -> List[Token]:
    """Shell-like tokenizer. '…' is literal, "…" expands $vars, \\x escapes, # starts a comment."""
    toks: List[Token] = []
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c.isspace():
            i += 1
            continue
        if c == "#":
            break
        pieces: Token = []
        cur: List[str] = []
        while i < n and not line[i].isspace():
            c = line[i]
            if c == "\\" and i + 1 < n and _escapes(line[i + 1]):
                if cur:
                    pieces.append(("".join(cur), True))
                    cur = []
                pieces.append((line[i + 1], False))
                i += 2
            elif c == "'":
                if cur:
                    pieces.append(("".join(cur), True))
                    cur = []
                j = line.find("'", i + 1)
                if j < 0:
                    raise SyntaxErr("unterminated ' quote")
                pieces.append((line[i + 1:j], False))
                i = j + 1
            elif c == '"':
                if cur:
                    pieces.append(("".join(cur), True))
                    cur = []
                i += 1
                buf: List[str] = []
                while True:
                    if i >= n:
                        raise SyntaxErr('unterminated " quote')
                    ch = line[i]
                    if ch == '"':
                        i += 1
                        break
                    if ch == "\\" and i + 1 < n and line[i + 1] in ('"$' if WINDOWS else '"\\$'):
                        if buf:
                            pieces.append(("".join(buf), True))
                            buf = []
                        pieces.append((line[i + 1], False))
                        i += 2
                    else:
                        buf.append(ch)
                        i += 1
                pieces.append(("".join(buf), True))
            else:
                cur.append(c)
                i += 1
        if cur:
            pieces.append(("".join(cur), True))
        toks.append(pieces)
    return toks


def tok_raw(tok: Token) -> str:
    return "".join(t for t, _ in tok)


_VAR = re.compile(r"\$(?:\{(\w+)(?::-([^}]*))?\}|(\w+))")
Lookup = Callable[[str], Optional[str]]


class Quoted(str):
    """A value that is already shell-quoted (e.g. $SEL) and must not be quoted again."""


def _expand_text(text: str, lookup: Lookup, strict: bool = True, shell: bool = False) -> str:
    def sub(m: "re.Match[str]") -> str:
        name = m.group(1) or m.group(3)
        v = lookup(name)
        if v is None:
            if m.group(2) is not None:
                return m.group(2)
            if strict:
                raise SyntaxErr(f"undefined variable ${name}")
            return m.group(0)  # not ours: the shell may know it
        return v if (not shell or isinstance(v, Quoted)) else shell_quote(v)

    return _VAR.sub(sub, text)


def expand_token(tok: Token, lookup: Lookup) -> str:
    return "".join(_expand_text(t, lookup) if ex else t for t, ex in tok)


def expand_raw(text: str, lookup: Lookup) -> str:
    """Variable expansion for raw (shell) lines. Our values are inserted shell-quoted (names with
    spaces are safe); unknown $names are left for the shell (`for f in *; do echo $f; done` works);
    '\\$' forces a literal dollar."""
    parts = text.split("\\$")
    return "$".join(_expand_text(p, lookup, strict=False, shell=True) for p in parts)


def parse_statement(text: str, lookup: Lookup) -> Tuple[str, List[str]]:
    """'cmd arg "two words" $VAR' -> ('cmd', ['arg', 'two words', value])."""
    text = text.strip()
    if _raw_head(text):
        head, _, rest = text.partition(" ")
        rest = rest.strip()
        return head.lower(), ([expand_raw(rest, lookup)] if rest else [])
    words = [expand_token(t, lookup) for t in tokenize(text)]
    if not words:
        raise SyntaxErr("empty statement")
    return words[0], words[1:]


def split_opts(args: List[str]) -> Tuple[List[str], dict]:
    """Separate '--flag', '--key=value' and '-x' options from positional arguments."""
    pos: List[str] = []
    opts: dict = {}
    rest = False
    for a in args:
        if rest:
            pos.append(a)
        elif a == "--":
            rest = True
        elif a.startswith("--") and len(a) > 2:
            k, eq, v = a[2:].partition("=")
            opts[k.replace("-", "_")] = v if eq else True
        elif len(a) > 1 and a[0] == "-" and a[1].isalpha():
            for ch in a[1:]:
                opts[ch] = True
        else:
            pos.append(a)
    return pos, opts


def format_result(res) -> List[str]:
    """Turn a command's return value into display lines."""
    if res is None:
        return []
    if isinstance(res, dict):
        return [f"{k}: {v}" for k, v in res.items()]
    if isinstance(res, (list, tuple)):
        return [str(x) for x in res]
    return str(res).splitlines() or [""]
