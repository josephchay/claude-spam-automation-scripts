"""Curses front-end.

Layout:  header (tabs · path · script badge)
         parent │ current (cursor, selection, flashes) │ preview
         live panel: script source with the running line, then a transcript (bottom or right)
         status / prompt line

Colour carries meaning: green = created, cyan = copied, yellow = moved, magenta = renamed,
red = deleted, blue = information / spotlight. A scripted action is first shown *armed*
(underlined, in its colour), then applied, then fades out - that is the live feedback loop.
"""
from __future__ import annotations

import curses
import locale
import os
import stat
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from typing import Any, Callable, Dict, List, Optional

from .core import CommandError, Pick, VERSION, resolve_command
from .fsops import Cancelled
from .script import Runner, ScriptError, parse
from .util import (clip, cw, fmt_time, format_result, has_glob, human_size, noun, pad, printable, quote,
                   split_statements, swidth, text_match)

SYM_U = dict(cur="▸", sel="●", ok="✓", err="✗", run="▶", vbar="│", hbar="─", tl="┌", tr="┐", bl="└", br="┘",
             ell="…", live="●", pause="❚❚", arrow="→", dot="·")
SYM_A = dict(cur=">", sel="*", ok="+", err="x", run=">", vbar="|", hbar="-", tl="+", tr="+", bl="+", br="+",
             ell="~", live="*", pause="||", arrow="->", dot="-")

KEYMAP: Dict[str, str] = {
    "j": "down", "down": "down", "k": "up", "up": "up",
    "h": "parent", "left": "parent", "backspace": "parent",
    "l": "enter", "right": "enter", "enter": "enter",
    "g": "top", "home": "top", "G": "bottom", "end": "bottom",
    "pgdn": "pagedown", "ctrl-d": "pagedown", "pgup": "pageup", "ctrl-u": "pageup",
    "H": "back", "L": "forward", "~": "home",
    "space": "mark --down", "a": "select_all", "i": "invert",
    "y": "copy", "x": "cut", "p": "paste",
    "d": "delete", "D": "@purge", "r": "@rename", "R": "@bulk", "m": "@mkdir", "t": "@touch",
    "u": "undo", "ctrl-r": "redo",
    "/": "@search", "n": "next", "N": "prev", "F": "@filter",
    "o": "sort", "O": "reverse", ".": "hidden", "P": "preview", "z": "details", "I": "@info",
    "e": "edit", "v": "pager",
    ":": "@cmd", "!": "@shell", "ctrl-l": "refresh", "f5": "refresh", "?": "@help",
    "tab": "tab_next", "shift-tab": "tab_prev", "ctrl-t": "tab_new", "ctrl-w": "tab_close",
    "`": "panel", "q": "quit", "esc": "@escape",
}

KEY_HELP = [
    "── Keys ──",
    "  j k ↑ ↓        move                 g G      top / bottom",
    "  h ←            parent folder        l → ⏎    enter / open",
    "  H L            history back / fwd   ~        home folder",
    "  Space          mark + next          a  i     all / invert    Esc  clear",
    "  y  x  p        copy · cut · paste   d        delete (to trash)",
    "  D              delete forever       u  ^R    undo / redo",
    "  r  R           rename · regex       m  t     new folder / file",
    "  /  n  N        search, next, prev   F        filter",
    "  o  O           sort next / reverse  .        hidden files",
    "  P  z           preview / details    I        info",
    "  e  v           edit / view file     !        shell command",
    "  :              command line (Tab completes, ↑ history)",
    "  Tab  S-Tab     switch tab           ^T  ^W   new / close tab",
    "  `              move or hide the live panel",
    "  ?  q           this help · quit",
    "── While a script is running ──",
    "  Space  pause / resume     Esc  abort     [  ]  slower / faster",
    "",
]

FX = {"create": ("G", "K"), "copy": ("C", "K"), "move": ("Y", "K"), "rename": ("M", "W"),
      "delete": ("R", "W"), "info": ("B", "W"), "focus": ("W", "K")}
BLOCK_WORDS = {"for", "repeat", "while", "if", "elif", "else", "end", "set", "unset", "incr", "wait", "sleep",
               "pause", "waitfor", "include", "exit", "return", "break", "continue", "try"}

WIN = sys.platform == "win32"
DIM = getattr(curses, "A_DIM", 0)

# curses builds differ a little (ncurses vs PDCurses on Windows): only use the keys that exist
INT_KEYS = {getattr(curses, k): v for k, v in [
    ("KEY_UP", "up"), ("KEY_DOWN", "down"), ("KEY_LEFT", "left"), ("KEY_RIGHT", "right"), ("KEY_HOME", "home"),
    ("KEY_END", "end"), ("KEY_PPAGE", "pgup"), ("KEY_NPAGE", "pgdn"), ("KEY_BACKSPACE", "backspace"),
    ("KEY_DC", "delete"), ("KEY_ENTER", "enter"), ("KEY_BTAB", "shift-tab"), ("KEY_RESIZE", "resize")]
    if hasattr(curses, k)}
INT_KEYS.update({curses.KEY_F0 + i: f"f{i}" for i in range(1, 13)})

# Used when the terminal cannot show our symbols: fold them to ASCII instead of printing '?'
_FOLD = str.maketrans({"▸": ">", "▶": ">", "→": "->", "←": "<-", "↑": "^", "↓": "v", "·": "-", "—": "-", "–": "-",
                       "…": "~", "✓": "+", "✗": "x", "●": "*", "•": "*", "│": "|", "─": "-", "┌": "+", "┐": "+",
                       "└": "+", "┘": "+", "❚": "|", "’": "'", "“": '"', "”": '"', "−": "-"})


def terminal_codeset() -> str:
    """The C library's character set (what ncurses can really output), not Python's own default:
    Python's UTF-8 mode reports UTF-8 even when the terminal locale is plain 'C'."""
    if hasattr(locale, "nl_langinfo"):
        try:
            return locale.nl_langinfo(locale.CODESET) or ""
        except (ValueError, OSError):
            pass
    return locale.getpreferredencoding(False) or ""


def can_show_unicode() -> bool:
    return WIN or "utf" in terminal_codeset().lower()


def autodetect_ascii() -> bool:
    """ASCII symbols unless the terminal is known to cope with Unicode."""
    if WIN:  # Windows Terminal handles Unicode; the legacy console may lack the glyphs
        return not (os.environ.get("WT_SESSION") or os.environ.get("TFX_UNICODE"))
    return not can_show_unicode()


def keyname(k) -> str:
    if isinstance(k, str):
        if k in ("\n", "\r"):
            return "enter"
        if k == "\t":
            return "tab"
        if k == "\x1b":
            return "esc"
        if k in ("\x7f", "\x08"):
            return "backspace"
        if k == " ":
            return "space"
        if len(k) == 1 and ord(k) < 32:
            return "ctrl-" + chr(ord(k) + 96)
        return k
    return INT_KEYS.get(k, f"key{k}")


def scroll(cursor: int, offset: int, h: int, n: int, margin: int = 3) -> int:
    margin = min(margin, max(0, (h - 1) // 2))
    if cursor < offset + margin:
        offset = max(0, cursor - margin)
    elif cursor > offset + h - 1 - margin:
        offset = cursor - (h - 1 - margin)
    return max(0, min(offset, max(0, n - h)))


def clip_left(s: str, width: int, ell: str = "…") -> str:
    if swidth(s) <= width:
        return s
    out, w, limit = [], 0, width - swidth(ell)
    for ch in reversed(s):
        c = cw(ch)
        if w + c > limit:
            break
        out.append(ch)
        w += c
    return ell + "".join(reversed(out))


class Prompt:
    """Single-line editor shown on the status row."""

    def __init__(self, label: str, text: str = "", on_submit: Optional[Callable[[str], None]] = None,
                 on_change: Optional[Callable[[str], None]] = None, on_cancel: Optional[Callable[[], None]] = None,
                 complete: Optional[Callable[[str], Any]] = None, history: Optional[List[str]] = None):
        self.label, self.buf, self.pos = label, list(text), len(text)
        self.on_submit, self.on_change, self.on_cancel = on_submit, on_change, on_cancel
        self.complete, self.history = complete, history
        self.hist_i: Optional[int] = None
        self.hint = ""

    @property
    def text(self) -> str:
        return "".join(self.buf)

    def _hist(self, step: int) -> None:
        if not self.history:
            return
        i = len(self.history) if self.hist_i is None else self.hist_i
        i = max(0, min(len(self.history), i + step))
        self.hist_i = None if i == len(self.history) else i
        self.buf = list(self.history[i]) if i < len(self.history) else []
        self.pos = len(self.buf)

    def _tab(self) -> None:
        if not self.complete:
            return
        start, cands = self.complete(self.text[:self.pos])
        if not cands:
            self.hint = ""
            return
        if len(cands) == 1:
            new = cands[0] + ("" if cands[0].endswith("/") else " ")
            self.hint = ""
        else:
            new = os.path.commonprefix(cands)
            self.hint = "  ".join(cands[:10]) + (" …" if len(cands) > 10 else "")
        self.buf[start:self.pos] = list(new)
        self.pos = start + len(new)

    def key(self, k) -> Optional[str]:
        changed = False
        if isinstance(k, str):
            if k in ("\n", "\r"):
                return "submit"
            if k == "\x1b":
                return "cancel"
            if k in ("\x7f", "\x08"):
                if self.pos:
                    del self.buf[self.pos - 1]
                    self.pos -= 1
                    changed = True
            elif k == "\x15":
                self.buf, self.pos, changed = self.buf[self.pos:], 0, True
            elif k == "\x17":
                i = self.pos
                while i > 0 and self.buf[i - 1] == " ":
                    i -= 1
                while i > 0 and self.buf[i - 1] != " ":
                    i -= 1
                del self.buf[i:self.pos]
                self.pos, changed = i, True
            elif k == "\x01":
                self.pos = 0
            elif k == "\x05":
                self.pos = len(self.buf)
            elif k == "\x0b":
                del self.buf[self.pos:]
                changed = True
            elif k == "\t":
                self._tab()
                changed = True
            elif k.isprintable():
                self.buf.insert(self.pos, k)
                self.pos += 1
                changed = True
                self.hint = ""
        else:
            if k == curses.KEY_LEFT:
                self.pos = max(0, self.pos - 1)
            elif k == curses.KEY_RIGHT:
                self.pos = min(len(self.buf), self.pos + 1)
            elif k == curses.KEY_HOME:
                self.pos = 0
            elif k == curses.KEY_END:
                self.pos = len(self.buf)
            elif k == curses.KEY_DC and self.pos < len(self.buf):
                del self.buf[self.pos]
                changed = True
            elif k == curses.KEY_BACKSPACE and self.pos:
                del self.buf[self.pos - 1]
                self.pos -= 1
                changed = True
            elif k == curses.KEY_UP:
                self._hist(-1)
                changed = True
            elif k == curses.KEY_DOWN:
                self._hist(1)
                changed = True
        if changed and self.on_change:
            self.on_change(self.text)
        return None


class Overlay:
    def __init__(self, title: str, items: List[str], actions: Optional[List[Optional[str]]] = None):
        self.title = title
        self.items = [printable(i) for i in items]
        self.actions = actions or [None] * len(items)
        self.selectable = any(a is not None for a in self.actions)
        self.i = next((n for n, a in enumerate(self.actions) if a is not None), 0)
        self.top = 0


class UI:
    def __init__(self, ex, ascii_mode: Optional[bool] = None):
        self.ex = ex
        self.ascii = ascii_mode
        self.sym = SYM_U
        self.stdscr: Any = None
        self.S: Dict[str, int] = {}
        self.colors = False
        self.h = self.w = 0
        self.prompt: Optional[Prompt] = None
        self.overlay: Optional[Overlay] = None
        self.confirm: Optional[tuple] = None
        self.history: List[str] = []
        self.dirty = True
        self._last_version = -1
        self._last_alive = False
        self._busy_t = 0.0
        self._cursor_vis = False
        self._poff = 0
        self._clip: set = set()
        self._cursor_xy = (0, 0)
        self.unicode_ok = True
        self.crashed = False

    # ── lifecycle ──
    def run(self, on_ready: Optional[Callable[[], None]] = None) -> None:
        os.environ.setdefault("ESCDELAY", "25")
        try:
            locale.setlocale(locale.LC_ALL, "")
        except locale.Error:
            pass
        self.unicode_ok = can_show_unicode()     # may the terminal show non-ASCII file names at all?
        if self.ascii is None:
            self.ascii = autodetect_ascii()
        elif not self.ascii and not self.unicode_ok:
            self.ascii = True                    # --unicode cannot work in a plain C locale
        self.sym = SYM_A if self.ascii else SYM_U
        curses.wrapper(self._main, on_ready)

    def _main(self, stdscr, on_ready) -> None:
        self.stdscr = stdscr
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        try:
            curses.raw()          # Ctrl-C arrives as a key, so Esc/Ctrl-C can cancel and abort
        except (AttributeError, curses.error):
            curses.cbreak()
        stdscr.keypad(True)
        self.init_styles()
        ex = self.ex
        ex.attach_executor()
        ex.busy_hook = self.busy
        ex.suspend = self.suspend
        ex.interactive = True
        if on_ready:
            on_ready()
        try:
            while not ex.quit_requested:
                try:
                    ex.pump()
                    ex.tick()
                    self.maybe_draw()
                except Exception:
                    self.crash()
                k = self.read_key()
                if k is not None:
                    try:
                        self.handle(k)
                    except Exception:
                        self.crash()
        finally:
            ex.shutdown()
            ex.busy_hook = None

    def crash(self) -> None:
        tb = traceback.format_exc()
        try:
            os.makedirs(self.ex.state_dir, exist_ok=True)
            with open(os.path.join(self.ex.state_dir, "crash.log"), "a") as f:
                f.write(f"--- {time.ctime()} tfx {VERSION}\n{tb}\n")
        except OSError:
            pass
        self.ex.say("internal error — details in " + os.path.join(self.ex.state_dir, "crash.log"), "err", ttl=8)

    def _getkey(self):
        """One key as str (characters) or int (special keys); None when nothing is waiting."""
        s = self.stdscr
        try:
            get = getattr(s, "get_wch", None)
            if get is not None:
                return get()
            k = s.getch()                      # curses without wide-character support
            return None if k == -1 else (chr(k) if 0 < k < 256 else k)
        except curses.error:
            return None

    def read_key(self):
        self.stdscr.timeout(30 if self.ex.animating() else 60)
        return self._getkey()

    @contextmanager
    def suspend(self):
        curses.def_prog_mode()
        curses.endwin()
        try:
            yield
        finally:
            curses.reset_prog_mode()
            self.stdscr.refresh()
            self.dirty = True

    def busy(self, label: str, frac: Optional[float]) -> None:
        """Progress hook for long operations: redraw, and let Esc cancel."""
        now = time.monotonic()
        if now - self._busy_t < 0.05:
            return
        self._busy_t = now
        s = self.stdscr
        s.timeout(0)
        try:
            while True:
                k = self._getkey()
                if k is None:
                    break
                if k in ("\x1b", "\x03"):
                    raise Cancelled()
        finally:
            s.timeout(60)
        pct = f" {int(frac * 100)}%" if frac is not None else ""
        self.ex.say(f"{label}{pct}  (Esc cancels)", "step", ttl=1.0, log=False)
        self.draw()

    # ── styles ──
    def init_styles(self) -> None:
        A, S = curses, {}
        self.S = S
        bold, rev, dim = A.A_BOLD, A.A_REVERSE, DIM
        try:
            self.colors = A.has_colors()
            if self.colors:
                A.start_color()
        except A.error:
            self.colors = False
        bg0 = -1
        if self.colors:
            try:
                A.use_default_colors()
            except (AttributeError, A.error):
                bg0 = A.COLOR_BLACK
        n = [0]
        col = {"K": A.COLOR_BLACK, "R": A.COLOR_RED, "G": A.COLOR_GREEN, "Y": A.COLOR_YELLOW, "B": A.COLOR_BLUE,
               "M": A.COLOR_MAGENTA, "C": A.COLOR_CYAN, "W": A.COLOR_WHITE}

        def mk(fg, bg, attr=0, mono=0):
            if not self.colors:
                return mono | attr
            n[0] += 1
            try:
                A.init_pair(n[0], col.get(fg, fg) if isinstance(fg, str) else fg,
                            col.get(bg, bg) if isinstance(bg, str) else bg)
            except A.error:
                return mono | attr
            return A.color_pair(n[0]) | attr

        S.update({
            "text": 0, "dim": mk("K", bg0, bold, dim) if WIN else dim, "bold": bold,   # Windows consoles: bright black
            "dir": mk("B", bg0, bold, bold), "link": mk("C", bg0), "exec": mk("G", bg0, bold, bold),
            "broken": mk("R", bg0, 0, dim), "sel": mk("Y", bg0, bold, bold),
            "head": mk("W", "B", bold, rev), "tab_on": mk("K", "C", bold, rev | bold), "tab_off": mk("W", "B", 0, rev),
            "status": rev, "info": rev, "ok": mk("K", "G", 0, rev), "err": mk("W", "R", bold, rev | bold),
            "warn": mk("K", "Y", 0, rev), "step": mk("W", "M", bold, rev | bold),
            "match": mk("K", "Y", bold, rev), "title": mk("C", bg0, bold, bold), "cmd": mk("C", bg0),
            "okfg": mk("G", bg0), "errfg": mk("R", bg0, bold, bold), "warnfg": mk("Y", bg0),
            "curline": mk("W", "B", bold, rev),
        })
        for kind, (bg, fg) in FX.items():
            S["fxbg_" + kind] = mk(fg, bg, bold, rev | bold)
            S["fxfg_" + kind] = mk(bg, bg0, bold, bold)

    # ── drawing primitives ──
    def put(self, y: int, x: int, s: str, attr: int = 0, w: Optional[int] = None) -> None:
        if y < 0 or y >= self.h or x < 0 or x >= self.w:
            return
        room = self.w - x if w is None else min(w, self.w - x)
        if room <= 0:
            return
        s = printable(s)
        if self.ascii:
            s = s.translate(_FOLD)
        if not self.unicode_ok:                  # e.g. the plain C locale: ncurses would drop these silently
            s = s.encode("ascii", "replace").decode("ascii")
        s = clip(s, room, self.sym["ell"])
        try:
            self.stdscr.addstr(y, x, s, attr)
        except curses.error:
            pass
        except (UnicodeError, ValueError):   # characters this terminal's encoding cannot represent
            enc = getattr(self.stdscr, "encoding", None) or "ascii"
            try:
                self.stdscr.addstr(y, x, s.encode(enc, "replace").decode(enc, "replace"), attr)
            except (curses.error, UnicodeError, ValueError):
                pass

    def fill(self, y: int, x: int, w: int, attr: int = 0) -> None:
        self.put(y, x, " " * max(0, w), attr)

    def vline(self, y: int, x: int, h: int) -> None:
        for r in range(h):
            self.put(y + r, x, self.sym["vbar"], self.S["dim"])

    def flash_style(self, f, frac: float) -> int:
        k = f.kind if ("fxbg_" + f.kind) in self.S else "info"
        if f.armed:
            return self.S["fxbg_" + k] | curses.A_UNDERLINE
        return self.S["fxbg_" + k] if frac < 0.6 else self.S["fxfg_" + k]

    def entry_style(self, e) -> int:
        S = self.S
        st = {"dir": S["dir"], "link": S["link"], "broken": S["broken"], "exec": S["exec"]}.get(e.kind, 0)
        if e.hidden:
            st |= DIM
        return st

    # ── frame ──
    def maybe_draw(self) -> None:
        ex = self.ex
        v, alive = ex.version, ex.status_alive()   # snapshot BEFORE drawing: a script thread may update
        if self.dirty or v != self._last_version or ex.animating() or alive != self._last_alive:
            self.dirty = False                     # state mid-draw, and that must trigger another frame
            self.draw()
            self._last_version, self._last_alive = v, alive

    def draw(self) -> None:
        s, ex = self.stdscr, self.ex
        s.erase()
        self.h, self.w = s.getmaxyx()
        h, w = self.h, self.w
        if h < 8 or w < 36:
            self.put(0, 0, "terminal too small (36x8 minimum)", self.S["err"])
            s.refresh()
            return
        self._clip = set(ex.clip_paths)
        self.draw_header()
        by, bh = 1, h - 2
        mode, mw, mh, rect = ex.options["panel"], w, bh, None
        if mode == "right" and w >= 100:
            pw = max(40, w * 38 // 100)
            mw = w - pw - 1
            rect = (by, mw + 1, bh, pw)
            self.vline(by, mw, bh)
        elif mode == "bottom" and bh >= 16:
            ph = min(max(8, bh * 35 // 100), 14)
            mh = bh - ph
            rect = (by + mh, 0, ph, w)
        ex.page_size = max(1, mh)
        self.draw_main(by, 0, mh, mw)
        if rect:
            self.draw_panel(*rect)
        self.draw_status()
        if self.overlay:
            self.draw_overlay()
        self.place_cursor()
        s.refresh()

    def draw_header(self) -> None:
        ex, S, w, sym = self.ex, self.S, self.w, self.sym
        t = ex.tab
        self.fill(0, 0, w, S["head"])
        x = 1
        if len(ex.tabs) > 1:
            for i, tb in enumerate(ex.tabs):
                label = clip(f" {i + 1}:{os.path.basename(tb.cwd) or '/'} ", 16, sym["ell"])
                self.put(0, x, label, S["tab_on"] if i == ex.ti else S["tab_off"])
                x += swidth(label) + 1
            x += 1
        badge, bstyle = self.badge()
        bw = swidth(badge)
        path = t.cwd
        if path == ex.home or path.startswith(ex.home + os.sep):
            path = "~" + path[len(ex.home):]
        shown = clip_left(path, max(8, w - x - bw - 2), sym["ell"])
        cut = shown.rfind(os.sep) + 1 if os.sep in shown[:-1] else 0
        fl = ex.dir_flash
        hot = fl is not None and fl[0] == t.cwd and time.monotonic() - fl[1] < 0.9
        base = S["fxbg_focus"] if hot else S["head"]
        self.put(0, x, shown[:cut], base)
        self.put(0, x + swidth(shown[:cut]), shown[cut:], base | curses.A_BOLD)
        if badge:
            self.put(0, w - bw - 1, badge, bstyle)

    def badge(self):
        r, sym, S = self.ex.runner, self.sym, self.S
        if r is None:
            return "", 0
        name = os.path.basename(r.program.name)
        return {"running": (f" {sym['run']} {name} ", S["step"]), "paused": (f" {sym['pause']} {name} ", S["warn"]),
                "done": (f" {sym['ok']} {name} ", S["ok"]), "failed": (f" {sym['err']} {name} ", S["err"]),
                "aborted": (f" {sym['err']} {name} aborted ", S["warn"])}.get(r.state, ("", 0))

    # ── columns ──
    def draw_main(self, y: int, x: int, h: int, w: int) -> None:
        ex, t = self.ex, self.ex.tab
        show_parent = os.path.dirname(t.cwd) != t.cwd and w >= 70
        show_prev = ex.options["preview"] and w >= 50
        pw = max(14, w // 5) if show_parent else 0
        rest = w - pw - (1 if show_parent else 0)
        cwid, prw = rest, 0
        if show_prev:
            cwid = max(22, rest * 11 // 20)
            prw = rest - cwid - 1
            if prw < 12:
                show_prev, cwid, prw = False, rest, 0
        cx = x
        if show_parent:
            self.draw_parent(y, cx, h, pw)
            cx += pw
            self.vline(y, cx, h)
            cx += 1
        self.draw_current(y, cx, h, cwid)
        cx += cwid
        if show_prev:
            self.vline(y, cx, h)
            self.draw_preview(y, cx + 1, h, prw)

    def draw_parent(self, y: int, x: int, h: int, w: int) -> None:
        ex, t = self.ex, self.ex.tab
        ents, err = ex.listing(os.path.dirname(t.cwd))
        if err:
            self.put(y, x + 1, err, self.S["errfg"], w - 1)
            return
        idx = next((i for i, e in enumerate(ents) if e.path == t.cwd), 0)
        self._poff = scroll(idx, self._poff, h, len(ents))
        self.draw_rows(y, x, h, w, ents, idx, self._poff, active=False)

    def draw_current(self, y: int, x: int, h: int, w: int) -> None:
        t, S = self.ex.tab, self.S
        if t.error:
            self.put(y, x + 1, t.error, S["errfg"], w - 1)
            return
        if not t.entries:
            self.put(y, x + 1, "(nothing matches the filter)" if t.filter else "(empty)", S["dim"], w - 1)
            return
        t.offset = scroll(t.cursor, t.offset, h, len(t.entries))
        self.draw_rows(y, x, h, w, t.entries, t.cursor, t.offset, active=True)

    def draw_preview(self, y: int, x: int, h: int, w: int) -> None:
        ex, S, t = self.ex, self.S, self.ex.tab
        e = t.cur
        if e is None or w < 4:
            return
        if e.is_dir:
            ents, err = ex.listing(e.path)
            if err:
                self.put(y, x, err, S["errfg"], w)
            elif not ents:
                self.put(y, x, "(empty folder)", S["dim"], w)
            else:
                self.draw_rows(y, x - 1, h, w + 1, ents, -1, 0, active=False)
            return
        kind, lines = ex.preview(e, h)
        st = S["dim"] if kind in ("binary", "special", "empty", "error") else 0
        for r, ln in enumerate(lines[:h]):
            self.put(y + r, x, ln, st, w)

    def draw_rows(self, y, x, h, w, ents, cursor, offset, active) -> None:
        details = self.ex.options["details"] and active and w >= 52
        for r in range(h):
            i = offset + r
            if i >= len(ents):
                break
            self.draw_row(y + r, x, w, ents[i], i == cursor, active, details)

    def draw_row(self, y, x, w, e, is_cur, active, details) -> None:
        ex, t, S, sym = self.ex, self.ex.tab, self.S, self.sym
        fl = ex.flash_of(e.path)
        base = self.entry_style(e)
        attr = self.flash_style(*fl) if fl else base
        if is_cur and not fl:
            attr = base | curses.A_REVERSE | (0 if active else curses.A_BOLD)
        if e.path in self._clip and not fl:
            attr |= curses.A_UNDERLINE if ex.clip_mode == "copy" else DIM
        hot = bool(fl) or is_cur
        if hot:
            self.fill(y, x, w, attr)
        self.put(y, x, sym["cur"] if (is_cur and active) else " ", attr)
        if e.path in t.selection:
            self.put(y, x + 1, sym["sel"], attr if hot else S["sel"])
        name = e.name + ("/" if e.is_dir else "")
        if e.is_link and not e.is_dir and e.target:
            name += f" {sym['arrow']} {e.target}"
        right = "" if e.is_dir else human_size(e.size)
        if details:
            right = f"{stat.filemode(e.mode)} {fmt_time(e.mtime)} {right:>6}"
        rw = swidth(right)
        avail = w - 3 - (rw + 1 if right else 0)
        text = clip(name, avail, sym["ell"])
        s_ = t.search
        if active and s_ and not hot and text_match(e.name, s_):
            if has_glob(s_):
                self.put(y, x + 3, text, S["match"])
            else:
                low = text.lower() if s_ == s_.lower() else text
                i0 = low.find(s_)
                if i0 >= 0:
                    n = len(s_)
                    self.put(y, x + 3, text[:i0], attr)
                    self.put(y, x + 3 + swidth(text[:i0]), text[i0:i0 + n], S["match"])
                    self.put(y, x + 3 + swidth(text[:i0 + n]), text[i0 + n:], attr)
                else:
                    self.put(y, x + 3, text, attr)
        else:
            self.put(y, x + 3, text, attr)
        if right:
            self.put(y, x + w - rw - 1, right, attr if hot else S["dim"])

    # ── live panel ──
    def draw_panel(self, y: int, x: int, h: int, w: int) -> None:
        ex, S, sym = self.ex, self.S, self.sym
        r = ex.runner
        title, right = " Live log ", ""
        if r is not None:
            name = os.path.basename(r.program.name)
            badge = {"running": f"{sym['run']} running", "paused": f"{sym['pause']} paused",
                     "done": f"{sym['ok']} finished", "failed": f"{sym['err']} failed",
                     "aborted": f"{sym['err']} aborted"}.get(r.state, r.state)
            title = f" Script {name} {sym['dot']} {badge} "
            if r.state in ("running", "paused"):
                right = f" Space pause {sym['dot']} Esc abort {sym['dot']} [ ] speed {ex.options['delay']:g}s "
        self.put(y, x, sym["hbar"] * w, S["dim"])
        self.put(y, x + 2, title, S["title"])
        if right and swidth(title) + swidth(right) + 6 < w:
            self.put(y, x + w - swidth(right) - 1, right, S["dim"])
        rows, ry = h - 1, y + 1
        sh = 0
        if r is not None and r.program.lines and rows >= 5:
            sh = min(len(r.program.lines), max(3, rows // 2))
            self.draw_script(ry, x, sh, w, r)
        ly, lrows = ry + sh, rows - sh
        if sh and rows >= 12:
            self.put(ly, x, sym["hbar"] * w, S["dim"])
            self.put(ly, x + 2, " Log ", S["dim"])
            ly, lrows = ly + 1, lrows - 1
        icons = {"ok": "✓ ", "err": "✗ ", "warn": "! ", "info": "· ", "out": "│ "} if not self.ascii else \
            {"ok": "+ ", "err": "x ", "warn": "! ", "info": "- ", "out": "| "}
        styles = {"cmd": "cmd", "ok": "okfg", "err": "errfg", "warn": "warnfg", "out": "dim", "step": "title"}
        for i, (ts, lvl, text) in enumerate(list(ex.events)[-lrows:] if lrows > 0 else []):
            yy = ly + i
            self.put(yy, x + 1, time.strftime("%H:%M:%S", time.localtime(ts)), S["dim"])
            self.put(yy, x + 10, icons.get(lvl, "") + text, S[styles.get(lvl, "text")], w - 11)

    def draw_script(self, y: int, x: int, sh: int, w: int, r) -> None:
        S, sym = self.S, self.sym
        lines, n = r.program.lines, len(r.program.lines)
        cur = r.current or 1
        top = max(1, min(cur - sh // 2, n - sh + 1))
        active = r.state in ("running", "paused")
        for i in range(sh):
            ln = top + i
            if ln > n:
                break
            text = lines[ln - 1]
            st = r.statuses.get(ln)
            is_cur = ln == cur and active
            if is_cur:
                self.fill(y + i, x, w, S["curline"])
            mark, mstyle = {"run": (sym["run"], S["title"]), "ok": (sym["ok"], S["okfg"]),
                            "err": (sym["err"], S["errfg"])}.get(st, (" ", 0))
            base = S["curline"] if is_cur else (S["dim"] if text.lstrip().startswith("#") else 0)
            self.put(y + i, x + 1, mark, base if is_cur else mstyle)
            self.put(y + i, x + 3, f"{ln:>3} ", base if is_cur else S["dim"])
            self.put(y + i, x + 7, text.replace("\t", "    "), base, w - 8)

    # ── status line ──
    def draw_status(self) -> None:
        ex, S, w, y = self.ex, self.S, self.w, self.h - 1
        if self.prompt:
            p = self.prompt
            self.fill(y, 0, w, 0)
            self.put(y, 0, p.label, S["bold"])
            lw = swidth(p.label)
            avail = max(4, w - lw - 1)
            start = max(0, p.pos - avail + 1)
            vis = "".join(p.buf[start:start + avail])
            self.put(y, lw, vis, 0)
            if p.hint:
                self.put(y, lw + swidth(vis) + 2, p.hint, S["dim"], w - lw - swidth(vis) - 3)
            self._cursor_xy = (y, min(w - 1, lw + swidth("".join(p.buf[start:p.pos]))))
            return
        if self.confirm:
            self.fill(y, 0, w, S["warn"])
            self.put(y, 1, self.confirm[0], S["warn"] | curses.A_BOLD, w - 2)
            return
        text, lvl, exp = ex.status
        if exp > time.monotonic():
            st = S.get(lvl, S["status"])
            self.fill(y, 0, w, st)
            self.put(y, 1, text, st, w - 2)
            return
        t, e = ex.tab, ex.tab.cur
        self.fill(y, 0, w, S["status"])
        left = ""
        if e is not None:
            left = f"{t.cursor + 1}/{len(t.entries)}  {e.name}"
            if not e.is_dir:
                left += f"  {human_size(e.size)}"
            left += f"  {stat.filemode(e.mode)}  {fmt_time(e.mtime)}"
        elif t.entries == [] and t.raw:
            left = f"0/{len(t.raw)} shown"
        bits = []
        if t.selection:
            bits.append(f"{len(t.selection)} selected")
        if ex.clip_paths:
            bits.append(f"{ex.clip_mode}: {len(ex.clip_paths)}")
        bits.append(f"sort {t.sort}{' ↑' if t.reverse else ''}" if not self.ascii else f"sort {t.sort}")
        if t.show_hidden:
            bits.append("hidden")
        if t.filter:
            bits.append(f"filter '{t.filter}'")
        right = "  ".join(bits) + "  ? help"
        rw = swidth(right)
        self.put(y, 1, left, S["status"], max(0, w - rw - 4))
        self.put(y, max(1, w - rw - 1), right, S["status"])

    def place_cursor(self) -> None:
        want = self.prompt is not None
        if want != self._cursor_vis:
            try:
                curses.curs_set(1 if want else 0)
            except curses.error:
                pass
            self._cursor_vis = want
        if want:
            try:
                self.stdscr.move(*self._cursor_xy)
            except curses.error:
                pass

    # ── overlay ──
    def draw_overlay(self) -> None:
        o, S, sym = self.overlay, self.S, self.sym
        assert o is not None
        wide = max((swidth(i) for i in o.items), default=0)
        w = min(self.w - 4, max(46, wide + 4, swidth(o.title) + 10))
        h = max(3, min(self.h - 4, len(o.items) + 2))
        x0, y0, inner = (self.w - w) // 2, max(1, (self.h - h) // 2), h - 2
        if o.selectable:
            o.top = min(o.top, o.i)
            if o.i >= o.top + inner:
                o.top = o.i - inner + 1
        o.top = max(0, min(o.top, max(0, len(o.items) - inner)))
        for r in range(h):
            self.fill(y0 + r, x0, w, 0)
        top = sym["tl"] + sym["hbar"] + f" {o.title} " + sym["hbar"] * (w - 5 - swidth(o.title)) + sym["tr"]
        self.put(y0, x0, top, S["title"], w)
        self.put(y0 + h - 1, x0, sym["bl"] + sym["hbar"] * (w - 2) + sym["br"], S["title"], w)
        foot = " Enter select · Esc close " if o.selectable else " j/k scroll · Esc close "
        self.put(y0 + h - 1, x0 + 2, foot, S["dim"])
        for r in range(inner):
            self.put(y0 + 1 + r, x0, sym["vbar"], S["title"])
            self.put(y0 + 1 + r, x0 + w - 1, sym["vbar"], S["title"])
            idx = o.top + r
            if idx >= len(o.items):
                continue
            text = o.items[idx]
            attr = curses.A_REVERSE if (o.selectable and idx == o.i and o.actions[idx] is not None) else 0
            if text.startswith("── "):
                attr = S["title"]
            if attr & curses.A_REVERSE:
                self.fill(y0 + 1 + r, x0 + 1, w - 2, attr)
            self.put(y0 + 1 + r, x0 + 2, text, attr, w - 4)
        if o.top > 0:
            self.put(y0, x0 + w - 4, "↑" if not self.ascii else "^", S["dim"])
        if o.top + inner < len(o.items):
            self.put(y0 + h - 1, x0 + w - 4, "↓" if not self.ascii else "v", S["dim"])

    # ── input ──
    def handle(self, k) -> None:
        ex = self.ex
        self.dirty = True
        if self.overlay:
            return self.overlay_key(k)
        if self.prompt:
            return self.prompt_key(k)
        if self.confirm:
            text, yes = self.confirm
            self.confirm = None
            if k in ("y", "Y"):
                yes()
            return
        name = keyname(k)
        if name == "resize":
            if WIN:               # PDCurses must be told to re-read the console size
                try:
                    curses.resize_term(0, 0)
                except (AttributeError, curses.error):
                    pass
            return
        r = ex.runner
        if ex.busy and r is not None and r.state in ("running", "paused"):
            return self.script_key(name, r)
        action = ex.keymap_user.get(name) or KEYMAP.get(name)
        if action is None:
            return
        if action.startswith("@"):
            self.action(action[1:])
        else:
            self.run_line(action)

    def script_key(self, name: str, r) -> None:
        ex = self.ex
        if name == "space":
            if r.paused.is_set():
                r.paused.clear()
            else:
                r.paused.set()
                r.state = "paused"
        elif name in ("esc", "ctrl-c"):
            r.abort.set()
            ex.say("aborting script…", "warn", ttl=2, log=False)
        elif name in ("[", "]"):
            d = float(ex.options["delay"])
            d = max(0.05, d * 1.5) if name == "[" else d / 1.5
            ex.set_option("delay", 0 if d < 0.04 else round(d, 3))
            ex.say(f"step delay {ex.options['delay']:g}s", "info", ttl=1.5, log=False)
        elif name == "`":
            self.run_line("panel")
        elif name == "?":
            self.action("help")
        elif name == "q":
            r.abort.set()
            ex.quit_requested = True
        else:
            ex.say("script running — Space pause · Esc abort · [ ] speed", "warn", ttl=1.5, log=False)

    def prompt_key(self, k) -> None:
        p = self.prompt
        assert p is not None
        res = p.key(k)
        if res == "submit":
            self.prompt = None
            text = p.text
            if p.history is not None and text.strip() and (not p.history or p.history[-1] != text):
                p.history.append(text)
            if p.on_submit:
                p.on_submit(text)
        elif res == "cancel":
            self.prompt = None
            if p.on_cancel:
                p.on_cancel()

    def overlay_key(self, k) -> None:
        o = self.overlay
        assert o is not None
        name = keyname(k)
        n = len(o.items)
        page = max(1, self.h - 8)
        if name in ("esc", "q", "ctrl-c"):
            self.overlay = None
        elif name in ("j", "down"):
            o.i, o.top = (min(n - 1, o.i + 1), o.top) if o.selectable else (o.i, o.top + 1)
        elif name in ("k", "up"):
            o.i, o.top = (max(0, o.i - 1), o.top) if o.selectable else (o.i, max(0, o.top - 1))
        elif name in ("pgdn", "ctrl-d", "space"):
            o.i, o.top = min(n - 1, o.i + page), o.top + page
        elif name in ("pgup", "ctrl-u"):
            o.i, o.top = max(0, o.i - page), max(0, o.top - page)
        elif name in ("g", "home"):
            o.i = o.top = 0
        elif name in ("G", "end"):
            o.i, o.top = n - 1, n
        elif name == "enter" and o.selectable:
            act = o.actions[o.i]
            if act:
                self.overlay = None
                self.run_line(act)

    # ── running commands from keys / prompt ──
    def run_line(self, line: str) -> None:
        ex = self.ex
        try:
            stmts = split_statements(line)
        except Exception as e:
            ex.say(str(e), "err", ttl=6)
            return
        heads = [s.split(None, 1)[0].lower() for s in stmts if s.split()]
        if not heads:
            return
        if not any(h in BLOCK_WORDS for h in heads):
            try:
                res = ex.run_line(line, source="user")
            except CommandError as e:
                ex.say(str(e), "err", ttl=6)
                return
            self.show_result(heads[-1], res)
            return
        try:  # loops, variables, waits: needs the script engine, off the UI thread
            prog = parse(line, "<prompt>")
        except ScriptError as e:
            ex.say(str(e), "err", ttl=6)
            return
        runner = Runner(ex, prog, live=False, source="user", panel=False)
        threading.Thread(target=runner.run, daemon=True).start()

    def show_result(self, name: str, res: Any) -> None:
        cmd = resolve_command(name)
        if cmd is None or not cmd.show or res is None or res == []:
            return
        lines = format_result(res)
        if not lines:
            return
        if len(lines) == 1 and swidth(lines[0]) < self.w - 6 and not cmd.pick:
            self.ex.say(lines[0], "info", ttl=6)
            return
        acts = None
        if cmd.pick and isinstance(res, (list, tuple)):
            acts = [f"{cmd.pick} {quote(x.value)}" if isinstance(x, Pick) else None for x in res]
        self.overlay = Overlay(cmd.name, lines, acts)

    def open_prompt(self, label: str, text: str = "", submit: Optional[Callable[[str], None]] = None, **kw) -> None:
        self.prompt = Prompt(label, text, on_submit=submit, **kw)

    def quiet(self, name: str, text: str) -> None:
        try:
            self.ex.execute_args(name, [text] if text else [], "user")
        except CommandError:
            pass

    def action(self, name: str) -> None:
        ex, t = self.ex, self.ex.tab
        if name == "cmd":
            self.open_prompt(":", "", self.run_line, complete=ex.complete, history=self.history)
        elif name == "shell":
            self.open_prompt("!", "", lambda s: s.strip() and self.run_line("shell " + s), history=self.history)
        elif name == "rename":
            e = ex.cur
            if e is None:
                ex.say("nothing to rename", "warn")
                return
            self.open_prompt("rename: ", e.name,
                             lambda s: s and s != e.name and self.run_line("rename " + quote(s)))
        elif name == "bulk":
            def second(pat: str) -> None:
                if pat:
                    self.open_prompt(f"replace /{pat}/ with: ", "", lambda r: self.run_line(f"bulk_rename {quote(pat)} {quote(r)}"))
            self.open_prompt("regex: ", "", second)
        elif name == "mkdir":
            self.open_prompt("new folder: ", "", lambda s: s and self.run_line("mkdir " + quote(s)))
        elif name == "touch":
            self.open_prompt("new file: ", "", lambda s: s and self.run_line("touch " + quote(s)))
        elif name in ("search", "filter"):
            old = t.search if name == "search" else t.filter
            self.open_prompt("/" if name == "search" else "filter: ", "" if name == "search" else old,
                             lambda s: None,
                             on_change=lambda s: self.quiet(name, s),
                             on_cancel=lambda: self.quiet(name, old if name == "search" else ""))
        elif name == "info":
            self.run_line("info")
        elif name == "purge":
            n = len(ex.resolve_targets([], allow_empty=True))
            if not n:
                ex.say("nothing to delete", "warn")
                return
            self.confirm = (f"Delete {noun(n, 'item')} permanently? This cannot be undone. [y/N]",
                            lambda: self.run_line("delete --permanent --force"))
        elif name == "help":
            self.overlay = Overlay("Help", KEY_HELP + ex.help_lines())
        elif name == "escape":
            if t.search or t.filter:
                t.search = t.filter = ""
                ex.reload_tab(t)
            elif t.selection:
                t.selection.clear()
                ex.version += 1
            elif ex.runner is not None and ex.runner.state not in ("running", "paused"):
                ex.runner = None
                ex.version += 1

