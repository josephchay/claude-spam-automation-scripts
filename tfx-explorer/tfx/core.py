"""Explorer model: directory listing, tabs, live-feedback state, undo journal, command registry.

Threading model
---------------
All explorer state is mutated on ONE thread (the UI thread, or the main thread when headless).
Other threads (script runners, the remote-control server) never touch state directly: they call
``Explorer.call(fn)``, which queues ``fn`` for the executor thread and waits for the result.
That keeps the curses front-end lock-free and every command atomic.
"""
from __future__ import annotations

import difflib
import json
import os
import queue
import re
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from . import fsops
from .fsops import Cancelled, Ctl, Trash
from .util import (Quoted, SyntaxErr, expand_path, format_result, has_glob, is_within, natural_key, noun, parse_statement,
                   shell_quote, smart_match, split_ext, split_opts, split_statements, text_match, unique_path)

VERSION = "1.1.0"


class CommandError(Exception):
    """A command failed in an expected way (bad arguments, missing file, ...)."""


class Aborted(BaseException):
    """Raised inside a script thread when the user aborts the run."""


class Pick(str):
    """A list item that remembers a value (used by overlays: Enter runs a follow-up command)."""
    value: str

    def __new__(cls, label: str, value: Optional[str] = None):
        o = super().__new__(cls, label)
        o.value = label if value is None else value
        return o


# ── options ─────────────────────────────────────────────────────────────────
OPTION_SPECS: Dict[str, Tuple[Any, Any]] = {
    "conflict": ("rename", ("rename", "overwrite", "skip")),   # what paste does when the name exists
    "on_error": ("stop", ("stop", "continue")),                # script behaviour after a failed command
    "delay": (0.0, float),                                     # seconds per script step (live playback)
    "live": (True, bool),                                      # announce targets before acting
    "trash": (True, bool),                                     # delete = move to trash (undoable)
    "dirs_first": (True, bool),
    "preview": (True, bool),
    "details": (False, bool),
    "panel": ("bottom", ("bottom", "right", "off")),
    "watch": (True, bool),                                     # live refresh on external changes
    "shell_timeout": (60.0, float),                            # seconds before a 'shell' command is killed
}


def parse_bool(v: Any) -> bool:
    s = str(v).lower()
    if s in ("1", "on", "yes", "true", "y"):
        return True
    if s in ("0", "off", "no", "false", "n"):
        return False
    raise CommandError(f"expected on/off, got {v!r}")


# ── entries & tabs ──────────────────────────────────────────────────────────
@dataclass
class Entry:
    name: str
    path: str
    is_dir: bool
    is_link: bool = False
    size: int = 0
    mtime: float = 0.0
    mode: int = 0
    target: Optional[str] = None
    broken: bool = False
    hidden: bool = False        # dotfile, or the Windows "hidden" attribute

    @property
    def ext(self) -> str:
        return split_ext(self.name)[1].lower()

    @property
    def kind(self) -> str:
        if self.broken:
            return "broken"
        if self.is_dir:
            return "dir"
        if self.is_link:
            return "link"
        if stat.S_ISREG(self.mode) and self.mode & 0o111:
            return "exec"
        return "file"


def read_entries(path: str) -> List[Entry]:
    out: List[Entry] = []
    with os.scandir(path) as it:
        for de in it:
            try:
                st = de.stat(follow_symlinks=False)
            except OSError:
                continue
            is_link = stat.S_ISLNK(st.st_mode)
            is_dir = stat.S_ISDIR(st.st_mode)
            target, broken = None, False
            if is_link:
                try:
                    target = os.readlink(de.path)
                except OSError:
                    pass
                try:
                    is_dir = stat.S_ISDIR(os.stat(de.path).st_mode)
                except OSError:
                    broken = True
            hidden = de.name.startswith(".") or bool(getattr(st, "st_file_attributes", 0) & 2)
            out.append(Entry(de.name, de.path, is_dir, is_link, 0 if is_dir else st.st_size,
                             st.st_mtime, st.st_mode, target, broken, hidden))
    return out


SORT_KEYS = ("name", "size", "mtime", "ext", "type")


def sort_entries(ents: List[Entry], key: str, reverse: bool, dirs_first: bool) -> List[Entry]:
    if key == "size":
        kf = lambda e: (e.size, natural_key(e.name))
    elif key == "mtime":
        kf = lambda e: (e.mtime, natural_key(e.name))
    elif key == "ext":
        kf = lambda e: (e.ext, natural_key(e.name))
    elif key == "type":
        kf = lambda e: (e.kind, natural_key(e.name))
    else:
        kf = lambda e: natural_key(e.name)
    out = sorted(ents, key=kf, reverse=reverse)
    if dirs_first:
        out.sort(key=lambda e: not e.is_dir)  # stable: folders first, order inside groups kept
    return out


class Tab:
    def __init__(self, cwd: str):
        self.cwd = cwd
        self.raw: List[Entry] = []       # everything in cwd
        self.entries: List[Entry] = []   # after hidden/filter/sort
        self.cursor = 0
        self.offset = 0
        self.selection: set = set()
        self.history = [cwd]
        self.hpos = 0
        self.prev: Optional[str] = None
        self.sort = "name"
        self.reverse = False
        self.show_hidden = False
        self.filter = ""
        self.search = ""
        self.matches: List[int] = []
        self.memory: Dict[str, str] = {}  # dir -> name under the cursor when we left
        self.error: Optional[str] = None
        self.mtime_ns: Optional[int] = None
        self.last_full = 0.0

    @property
    def cur(self) -> Optional[Entry]:
        return self.entries[self.cursor] if 0 <= self.cursor < len(self.entries) else None

    def apply_view(self, dirs_first: bool, keep: Optional[str] = None) -> None:
        ents = self.raw
        if not self.show_hidden:
            ents = [e for e in ents if not e.hidden]
        if self.filter:
            ents = [e for e in ents if text_match(e.name, self.filter)]
        old = self.cursor
        self.entries = sort_entries(ents, self.sort, self.reverse, dirs_first)
        idx = None
        if keep is not None:
            for i, e in enumerate(self.entries):
                if e.name == keep:
                    idx = i
                    break
        self.cursor = idx if idx is not None else min(old, max(0, len(self.entries) - 1))
        self.compute_matches()

    def compute_matches(self) -> None:
        s = self.search
        self.matches = [i for i, e in enumerate(self.entries) if text_match(e.name, s)] if s else []


# ── journal (undo/redo) ─────────────────────────────────────────────────────
@dataclass
class Step:
    op: str          # move | create | trash | chmod
    a: str
    b: Any = None
    c: Any = None


@dataclass
class Op:
    label: str
    steps: List[Step]


@dataclass
class Flash:
    kind: str
    t0: float
    ttl: float
    armed: bool = False  # "about to happen" highlight shown before a scripted action runs


# ── command registry ────────────────────────────────────────────────────────
@dataclass
class Command:
    name: str
    fn: Callable
    usage: str
    help: str
    kind: str
    aliases: Tuple[str, ...] = ()
    fx: Optional[str] = None            # highlight colour used for this command's targets
    targets: Optional[Callable] = None  # (ex, args, opts) -> paths to pre-highlight in live mode
    show: bool = False                  # UI shows the return value in an overlay
    pick: Optional[str] = None          # Enter on an overlay row runs "<pick> <value>"
    script_only: bool = False
    noopts: bool = False                # free-text arguments: do not pull out --flags


REGISTRY: Dict[str, Command] = {}
ALIASES: Dict[str, str] = {}


def command(name: str, usage: str = "", help: str = "", kind: str = "misc", aliases=(), fx=None,
            targets=None, show=False, pick=None, script_only=False, noopts=False):
    def deco(fn):
        REGISTRY[name] = Command(name, fn, usage, help, kind, tuple(aliases), fx, targets, show, pick,
                                 script_only, noopts)
        for a in aliases:
            ALIASES[a] = name
        return fn
    return deco


def resolve_command(name: str) -> Optional[Command]:
    n = name.lower().replace("-", "_") if name not in ("..", "!") else name
    return REGISTRY.get(ALIASES.get(n, n))


class _Call:
    __slots__ = ("fn", "done", "val", "exc")

    def __init__(self, fn):
        self.fn, self.done, self.val, self.exc = fn, threading.Event(), None, None


# ── the explorer ────────────────────────────────────────────────────────────
class Explorer:
    def __init__(self, start: Optional[str] = None, state_dir: Optional[str] = None, hidden: bool = False):
        self.home = os.path.expanduser("~")
        default_state = (os.path.join(os.environ.get("LOCALAPPDATA") or self.home, "tfx") if sys.platform == "win32"
                         else os.path.join(self.home, ".local", "share", "tfx"))
        self.state_dir = state_dir or os.environ.get("TFX_HOME") or default_state
        self.trash = Trash(os.path.join(self.state_dir, "trash"))
        self.options: Dict[str, Any] = {k: v[0] for k, v in OPTION_SPECS.items()}
        start = os.path.abspath(os.path.expanduser(start or os.getcwd()))
        if not os.path.isdir(start):
            raise CommandError(f"not a directory: {start}")
        self.tabs: List[Tab] = [Tab(start)]
        self.ti = 0
        self.tabs[0].show_hidden = hidden
        self.clip_mode: Optional[str] = None     # 'copy' | 'move'
        self.clip_paths: List[str] = []
        self.undo_stack: List[Op] = []
        self.redo_stack: List[Op] = []
        self.bookmarks: Dict[str, str] = {}
        self.keymap_user: Dict[str, str] = {}
        self.flashes: Dict[str, Flash] = {}
        self.dir_flash: Optional[Tuple[str, float]] = None
        self.events: Deque[Tuple[float, str, str]] = deque(maxlen=500)
        self.status: Tuple[str, str, float] = ("", "info", 0.0)
        self.version = 0
        self.last: Any = None
        self.source = "user"
        self.runner: Any = None                 # active/last script Runner (for the live panel)
        self.busy = 0                           # number of script runs currently in progress
        self.socket_path: Optional[str] = None  # set by the remote-control server
        self.quit_requested = False
        self.closed = False
        self.interactive = True                 # False when headless: no editor/pager
        self.page_size = 10
        self.sink: Optional[Callable[[str, str], None]] = None     # headless: print log lines
        self.busy_hook: Optional[Callable[[str, Optional[float]], None]] = None
        self.script_starter: Optional[Callable[[str], None]] = None
        self.suspend: Callable[[], Any] = contextmanager(lambda: (yield))
        self.watch_interval = 0.5
        self._last_poll = 0.0
        self._cache: Dict[Any, Tuple[int, List[Entry]]] = {}
        self._pcache: Dict[Any, Tuple[str, List[str]]] = {}
        self._q: "queue.Queue[_Call]" = queue.Queue()
        self._exec_ident: Optional[int] = None
        self._load_bookmarks()
        self.reload_tab(self.tab)

    # ── basics ──
    @property
    def tab(self) -> Tab:
        return self.tabs[self.ti]

    @property
    def cur(self) -> Optional[Entry]:
        return self.tab.cur

    def lookup(self, name: str) -> Command:
        c = resolve_command(name)
        if c is None:
            near = difflib.get_close_matches(name.lower(), list(REGISTRY) + list(ALIASES), 1, 0.6)
            raise CommandError(f"unknown command '{name}'" + (f" — did you mean '{near[0]}'?" if near else ""))
        return c

    # ── executor / threading ──
    def attach_executor(self) -> None:
        self._exec_ident = threading.get_ident()

    def call(self, fn: Callable[[], Any]) -> Any:
        """Run fn on the executor thread and return its result (re-raising its exception)."""
        if self._exec_ident is None or threading.get_ident() == self._exec_ident:
            return fn()
        item = _Call(fn)
        self._q.put(item)
        while not item.done.wait(0.1):
            if self.closed:
                raise Aborted()
        if item.exc is not None:
            raise item.exc
        return item.val

    def pump(self, limit: int = 200) -> int:
        n = 0
        while n < limit:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            try:
                item.val = item.fn()
            except Exception as e:  # delivered to the waiting thread
                item.exc = e
            item.done.set()
            n += 1
        return n

    def shutdown(self) -> None:
        self.closed = True
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            item.exc = Aborted()
            item.done.set()

    # ── feedback: status, log, highlights ──
    def say(self, text: str, level: str = "info", ttl: float = 4.0, log: bool = True) -> None:
        self.status = (text, level, time.monotonic() + ttl)
        if log:
            self.log(level, text)
        self.version += 1

    def log(self, level: str, text: str) -> None:
        self.events.append((time.time(), level, text))
        self.version += 1
        if self.sink:
            self.sink(level, text)

    def status_alive(self) -> bool:
        return self.status[2] > time.monotonic()

    def flash(self, paths, kind: str, ttl: float = 1.8, armed: bool = False) -> None:
        now = time.monotonic()
        for p in paths:
            self.flashes[p] = Flash(kind, now, ttl, armed)
        self.version += 1

    def flash_of(self, path: str) -> Optional[Tuple[Flash, float]]:
        f = self.flashes.get(path)
        if f is None:
            return None
        age = time.monotonic() - f.t0
        if age > f.ttl:
            self.flashes.pop(path, None)
            return None
        return f, age / f.ttl

    def animating(self) -> bool:
        if self.flashes:
            return True
        return bool(self.dir_flash and time.monotonic() - self.dir_flash[1] < 1.2)

    def make_ctl(self, total: int = 0) -> Ctl:
        def prog(c: Ctl) -> None:
            if self.busy_hook:
                self.busy_hook(c.label, c.frac if c.total else None)
        return Ctl(prog, total)

    # ── listing ──
    def reload_tab(self, t: Tab, keep: Optional[str] = None) -> None:
        if keep is None and t.cur is not None:
            keep = t.cur.name
        try:
            t.raw = read_entries(t.cwd)
            t.error = None
            t.mtime_ns = os.stat(t.cwd).st_mtime_ns
        except OSError as e:
            t.raw, t.error = [], e.strerror or str(e)
        t.apply_view(self.options["dirs_first"], keep)
        t.selection = {p for p in t.selection if os.path.lexists(p)}
        t.last_full = time.monotonic()
        self._cache.clear()
        self.version += 1

    def reload_all(self, keep: Optional[str] = None) -> None:
        for t in self.tabs:
            self.reload_tab(t, keep if t is self.tab else None)

    def listing(self, path: str) -> Tuple[List[Entry], Optional[str]]:
        """Sorted listing of any directory (parent/preview panes), cached by mtime."""
        t = self.tab
        key = (path, t.sort, t.reverse, t.show_hidden, self.options["dirs_first"])
        try:
            m = os.stat(path).st_mtime_ns
        except OSError as e:
            return [], e.strerror or str(e)
        hit = self._cache.get(key)
        if hit and hit[0] == m:
            return hit[1], None
        try:
            ents = read_entries(path)
        except OSError as e:
            return [], e.strerror or str(e)
        if not t.show_hidden:
            ents = [e for e in ents if not e.hidden]
        ents = sort_entries(ents, t.sort, t.reverse, self.options["dirs_first"])
        if len(self._cache) > 64:
            self._cache.clear()
        self._cache[key] = (m, ents)
        return ents, None

    def find_index(self, pat: str) -> Optional[int]:
        ents = self.tab.entries
        for i, e in enumerate(ents):
            if e.name == pat:
                return i
        if has_glob(pat):
            for i, e in enumerate(ents):
                if smart_match(e.name, pat):
                    return i
        low = pat.lower()
        for i, e in enumerate(ents):
            if e.name.lower().startswith(low):
                return i
        for i, e in enumerate(ents):
            if low in e.name.lower():
                return i
        return None

    def glob_names(self, pat: str) -> List[str]:
        """Names in cwd matching a glob (hidden ones only for dotted patterns), in name order."""
        ents = sort_entries(self.tab.raw, "name", False, False)
        return [e.name for e in ents if (not e.hidden or pat.startswith(".")) and smart_match(e.name, pat)]

    def exists_glob(self, pat: str) -> bool:
        if has_glob(pat):
            return bool(self.glob_names(pat))
        return os.path.lexists(expand_path(pat, self.tab.cwd))

    # ── navigation ──
    def chdir(self, path: str, push: bool = True, keep: Optional[str] = None) -> bool:
        t = self.tab
        new = expand_path(path, t.cwd)
        if not os.path.isdir(new):
            raise CommandError(f"not a directory: {path}")
        if not os.access(new, os.R_OK | os.X_OK):
            raise CommandError(f"permission denied: {path}")
        old = t.cwd
        if new == old:
            return False
        if t.cur is not None:
            t.memory[old] = t.cur.name
        if keep is None:
            if is_within(old, new):                              # going up: land on the folder we came from
                keep = os.path.relpath(old, new).split(os.sep)[0]
            else:
                keep = t.memory.get(new)
        t.prev = old
        t.cwd = new
        if push:
            del t.history[t.hpos + 1:]
            t.history.append(new)
            t.hpos = len(t.history) - 1
        t.filter = t.search = ""
        t.cursor = t.offset = 0
        self.reload_tab(t, keep)
        self.dir_flash = (new, time.monotonic())
        return True

    # ── targets ──
    def resolve_targets(self, args: List[str], allow_empty: bool = False) -> List[str]:
        """Explicit names/globs, else the selection, else the entry under the cursor."""
        t = self.tab
        out: List[str] = []
        if args:
            for a in args:
                if has_glob(a):
                    names = self.glob_names(a)
                    if not names:
                        raise CommandError(f"nothing matches {a!r}")
                    out += [os.path.join(t.cwd, n) for n in names]
                else:
                    p = expand_path(a, t.cwd)
                    if not os.path.lexists(p):
                        raise CommandError(f"no such file or folder: {a}")
                    out.append(p)
        elif t.selection:
            order = {e.path: i for i, e in enumerate(t.entries)}
            out = sorted((p for p in t.selection if os.path.lexists(p)),
                         key=lambda p: (order.get(p, len(order)), natural_key(p)))
        elif t.cur is not None:
            out = [t.cur.path]
        if not out and not allow_empty:
            raise CommandError("nothing to act on — select something or move the cursor onto it")
        seen, uniq = set(), []
        for p in out:
            if p not in seen:
                seen.add(p)
                uniq.append(p)
        return uniq

    def reveal_new(self, paths: List[str], kind: str, ttl: float = 2.2) -> None:
        """Flash freshly created/moved items and put the cursor on the first one in view."""
        self.flash(paths, kind, ttl)
        t = self.tab
        for p in paths:
            if os.path.dirname(p) == t.cwd:
                self.reload_tab(t, keep=os.path.basename(p))
                return
        self.reload_tab(t)

    # ── journal ──
    def record(self, label: str, steps: List[Step]) -> None:
        if steps:
            self.undo_stack.append(Op(label, steps))
            del self.undo_stack[:-200]
            self.redo_stack.clear()

    @staticmethod
    def _inverse(s: Step) -> Step:
        if s.op == "move":
            return Step("move", s.b, s.a)
        if s.op == "create":
            return Step("trash", s.a)
        if s.op == "chmod":
            return Step("chmod", s.a, s.c, s.b)
        raise CommandError(f"cannot invert step '{s.op}'")

    def _run_step(self, s: Step) -> Step:
        if s.op == "move":
            src, dst = s.a, s.b
            if not os.path.lexists(src):
                raise CommandError(f"cannot replay: {os.path.basename(src)} no longer exists")
            if os.path.lexists(dst):
                dst = unique_path(dst)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            fsops.move_item(src, dst)
            if self.trash.contains(dst):
                self.trash.note(dst, src)
            return Step("move", src, dst)
        if s.op == "trash":
            if not os.path.lexists(s.a):
                raise CommandError(f"cannot undo: {os.path.basename(s.a)} no longer exists")
            return Step("move", s.a, self.trash.put(s.a))
        if s.op == "chmod":
            os.chmod(s.a, s.c)
            return s
        raise CommandError(f"unknown step '{s.op}'")

    def replay(self, redo: bool) -> str:
        stack = self.redo_stack if redo else self.undo_stack
        if not stack:
            raise CommandError("nothing to redo" if redo else "nothing to undo")
        op = stack.pop()
        done: List[Step] = []
        try:
            if redo:
                for s in op.steps:
                    done.append(self._run_step(s))
                self.undo_stack.append(Op(op.label, done))
                touched = [s.b for s in done if s.op == "move"]
            else:
                for s in reversed(op.steps):
                    done.append(self._run_step(self._inverse(s)))
                self.redo_stack.append(Op(op.label, [self._inverse(s) for s in reversed(done)]))
                touched = [s.b for s in done if s.op == "move"]
        except BaseException:
            if not done:
                stack.append(op)
            raise
        finally:
            self.reload_all()
        self.flash([p for p in touched if not self.trash.contains(p)], "info", 2.0)
        return op.label

    def apply_renames(self, pairs: List[Tuple[str, str]], label: str) -> List[str]:
        """Rename (path, new_name) pairs. Collisions are checked up front; overlapping names
        (a->b, b->a) go through temporary names. Journaled so 'undo' reverses it exactly."""
        plan: List[Tuple[str, str]] = []
        for src, new in pairs:
            if not new or "/" in new or os.sep in new or (os.altsep and os.altsep in new) or new in (".", ".."):
                raise CommandError(f"invalid name {new!r}")
            plan.append((src, os.path.join(os.path.dirname(src), new)))
        srcs = {s for s, _ in plan}
        dsts = [d for _, d in plan]
        if len(set(dsts)) != len(dsts):
            raise CommandError("the rename would give two entries the same name")
        for _, d in plan:
            if os.path.lexists(d) and d not in srcs:
                raise CommandError(f"'{os.path.basename(d)}' already exists")
        steps: List[Step] = []
        try:
            if any(d in srcs for d in dsts):
                temps = []
                for i, (s, d) in enumerate(plan):
                    tmp = os.path.join(os.path.dirname(s), f".tfx-tmp-{os.getpid()}-{i}")
                    os.rename(s, tmp)
                    steps.append(Step("move", s, tmp))
                    temps.append((tmp, d))
                for tmp, d in temps:
                    os.rename(tmp, d)
                    steps.append(Step("move", tmp, d))
            else:
                for s, d in plan:
                    os.rename(s, d)
                    steps.append(Step("move", s, d))
        finally:
            self.record(label, steps)
        return dsts

    # ── options ──
    def set_option(self, key: str, value: Any) -> Any:
        key = key.replace("-", "_")
        if key not in OPTION_SPECS:
            raise CommandError(f"unknown option '{key}' (known: {', '.join(OPTION_SPECS)})")
        _, kind = OPTION_SPECS[key]
        if kind is bool:
            v: Any = parse_bool(value)
        elif kind is float:
            try:
                v = float(value)
            except ValueError:
                raise CommandError(f"{key} expects a number of seconds, got {value!r}")
            if v < 0:
                raise CommandError(f"{key} must be >= 0")
        else:
            if value not in kind:
                raise CommandError(f"{key} must be one of: {', '.join(kind)}")
            v = value
        self.options[key] = v
        if key == "dirs_first":
            self.reload_all()
        self.version += 1
        return v

    # ── running commands ──
    def execute_args(self, name: str, args: List[str], source: str = "user") -> Any:
        cmd = self.lookup(name)
        if cmd.script_only:
            raise CommandError(f"'{cmd.name}' only works inside a script")
        pos, opts = (list(args), {}) if cmd.noopts else split_opts(args)
        self.source = source
        try:
            res = cmd.fn(self, pos, opts)
        except Cancelled:
            raise CommandError("cancelled")
        except CommandError:
            raise
        except fsops.OpError as e:
            raise CommandError(str(e))
        except OSError as e:
            fn = getattr(e, "filename", None)
            raise CommandError(f"{cmd.name}: {e.strerror or e}" + (f" ({os.path.basename(str(fn))})" if fn else ""))
        except (re.error, ValueError) as e:
            raise CommandError(f"{cmd.name}: {e}")
        finally:
            self.flashes = {p: f for p, f in self.flashes.items() if not f.armed}
            self.version += 1
        self.last = res
        if cmd.show and res and source != "user":   # interactive use gets an overlay instead
            for ln in format_result(res)[:14]:
                self.log("out", ln)
        return res

    def refresh_if_stale(self) -> None:
        """Before a scripted step: pick up folder changes made behind our back (one stat call)."""
        if not self.options["watch"]:
            return
        t = self.tab
        try:   # compare names, not timestamps: exact, and cheap (os.listdir does no per-file stat)
            names = os.listdir(t.cwd)
            changed = len(names) != len(t.raw) or set(names) != {e.name for e in t.raw}
        except OSError:
            changed = True
        if changed:
            self.tick(force=True)

    def lookup_var(self, bv: Optional[Dict[str, str]] = None) -> Callable[[str], Optional[str]]:
        bv = bv if bv is not None else self.builtin_vars()

        def look(n: str) -> Optional[str]:
            if n == "SEL":
                return self.sel_text()
            return bv[n] if n in bv else os.environ.get(n)
        return look

    def sel_text(self) -> Quoted:
        """$SEL: the selection (or the cursor entry) as shell-quoted names, ready for `shell` lines."""
        t = self.tab
        names = [os.path.relpath(p, t.cwd) if is_within(p, t.cwd) else p
                 for p in self.resolve_targets([], allow_empty=True)]
        return Quoted(" ".join(shell_quote(n) for n in names))

    def run_line(self, line: str, source: str = "user") -> Any:
        """Run 'cmd args; cmd args' immediately (no script features such as loops)."""
        res = None
        lookup = self.lookup_var()
        for stmt in split_statements(line):
            try:
                name, args = parse_statement(stmt, lookup)
            except SyntaxErr as e:
                raise CommandError(str(e))
            res = self.execute_args(name, args, source)
        return res

    def announce(self, name: str, args: List[str], ttl: float) -> int:
        """Pre-highlight what a command is about to touch (live script playback)."""
        try:
            cmd = self.lookup(name)
            if cmd.targets is None:
                return 0
            pos, opts = split_opts(args)
            paths = cmd.targets(self, pos, opts)
        except Exception:
            return 0
        if not paths:
            return 0
        self.flash(paths, cmd.fx or "info", ttl, armed=True)
        what = os.path.basename(paths[0]) if len(paths) == 1 else noun(len(paths), "item")
        self.say(f"▸ {cmd.name} {what}", "step", ttl=ttl + 0.5, log=False)
        return len(paths)

    def builtin_vars(self) -> Dict[str, str]:
        t, c = self.tab, self.cur
        return {"CWD": t.cwd, "HOME": self.home, "PARENT": os.path.dirname(t.cwd),
                "NAME": c.name if c else "", "CURSOR": c.path if c else "",
                "SELECTED": str(len(t.selection)), "COUNT": str(len(t.entries)),
                "INDEX": str(t.cursor + 1), "TAB": str(self.ti + 1), "CLIP": str(len(self.clip_paths)),
                "TODAY": time.strftime("%Y-%m-%d"), "NOW": time.strftime("%Y-%m-%d_%H-%M-%S"),
                "LAST": self._last_text()}

    def _last_text(self) -> str:
        """$LAST: the previous command's result as plain text (lists become one item per line)."""
        v = self.last
        if v is None:
            return ""
        if isinstance(v, (list, tuple)):
            return "\n".join(str(x) for x in v)
        return v if isinstance(v, str) else str(v)

    def eval_cond(self, w: List[str]) -> bool:
        neg = False
        while w and w[0].lower() == "not":
            neg, w = not neg, w[1:]
        if not w:
            raise CommandError("empty condition")
        return self._cond(w) != neg

    def _cond(self, w: List[str]) -> bool:
        k, t = w[0].lower(), self.tab
        if len(w) == 3 and w[1] in ("==", "!=", "<", "<=", ">", ">="):
            a: Any
            b: Any
            try:
                a, b = float(w[0]), float(w[2])
            except ValueError:
                a, b = w[0], w[2]
            return {"==": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[w[1]]
        if len(w) == 1:
            if k in ("true", "yes"):
                return True
            if k in ("false", "no"):
                return False
            if k == "selected":
                return bool(t.selection)
            if k == "clipboard":
                return bool(self.clip_paths)
            if k == "empty":
                return not t.entries
        elif k == "exists":
            return self.exists_glob(w[1])
        elif k == "missing":
            return not self.exists_glob(w[1])
        elif k == "match" and len(w) == 3:
            return smart_match(w[2], w[1])
        elif len(w) == 2:
            p = expand_path(w[1], t.cwd)
            if k in ("dir", "isdir"):
                return os.path.isdir(p)
            if k in ("file", "isfile"):
                return os.path.isfile(p)
            if k == "link":
                return os.path.islink(p)
            if k == "empty":
                return os.path.isdir(p) and not os.listdir(p)
        raise CommandError(f"cannot evaluate condition: {' '.join(w)}")

    # ── live watching (external changes) ──
    def tick(self, force: bool = False) -> None:
        now = time.monotonic()
        if self.flashes:  # expire finished highlights so the UI can go idle (and redraw once, clean)
            gone = [p for p, f in self.flashes.items() if now - f.t0 > f.ttl]
            for p in gone:
                del self.flashes[p]
            if gone:
                self.version += 1
        if not force and now - self._last_poll < self.watch_interval:
            return
        self._last_poll = now
        if not self.options["watch"] or self.closed:
            return
        t = self.tab
        try:
            m = os.stat(t.cwd).st_mtime_ns
        except OSError:  # directory vanished: step up to the nearest survivor
            p = t.cwd
            while p != os.path.dirname(p) and not os.path.isdir(p):
                p = os.path.dirname(p)
            self.say(f"{os.path.basename(t.cwd) or t.cwd} no longer exists — moved up", "warn")
            self.chdir(p)
            return
        full = force or ((now - t.last_full) > 2.0 and len(t.raw) < 4000)
        if m == t.mtime_ns and not full:
            return
        try:
            fresh = read_entries(t.cwd)
        except OSError:
            return
        old = {e.name: (e.size, e.mtime) for e in t.raw}
        new = {e.name: (e.size, e.mtime) for e in fresh}
        if old == new:
            t.mtime_ns, t.last_full = m, now
            return
        added = [n for n in new if n not in old]
        gone = [n for n in old if n not in new]
        changed = [n for n in new if n in old and new[n] != old[n]]
        self.reload_tab(t)
        self.flash([os.path.join(t.cwd, n) for n in added], "create", 2.5)
        self.flash([os.path.join(t.cwd, n) for n in changed], "info", 2.0)
        parts = [f"+{len(added)}" if added else "", f"−{len(gone)}" if gone else "", f"~{len(changed)}" if changed else ""]
        self.say("changed on disk: " + " ".join(p for p in parts if p), "info")

    # ── previews ──
    def preview(self, e: Entry, max_lines: int = 40) -> Tuple[str, List[str]]:
        """('text'|'binary'|'archive'|'special'|'empty'|'error', lines) for a file."""
        key = (e.path, e.mtime, e.size, max_lines)
        hit = self._pcache.get(key)
        if hit:
            return hit
        res = self._make_preview(e, max_lines)
        if len(self._pcache) > 48:
            self._pcache.clear()
        self._pcache[key] = res
        return res

    @staticmethod
    def _make_preview(e: Entry, max_lines: int) -> Tuple[str, List[str]]:
        if e.broken:
            return "error", [f"broken link → {e.target}"]
        try:
            st = os.stat(e.path)
        except OSError as ex:
            return "error", [ex.strerror or str(ex)]
        if not stat.S_ISREG(st.st_mode):
            return "special", ["(special file)"]
        if fsops.archive_kind(e.name):
            try:
                names = fsops.list_archive(e.path, max_lines)
                return "archive", [f"archive · {len(names)}{'+' if len(names) >= max_lines else ''} entries"] + names
            except Exception as ex:
                return "error", [f"cannot read archive: {ex}"]
        if st.st_size == 0:
            return "empty", ["(empty file)"]
        try:
            with open(e.path, "rb") as f:
                chunk = f.read(16384)
        except OSError as ex:
            return "error", [ex.strerror or str(ex)]
        if b"\0" in chunk:
            lines = []
            for off in range(0, min(len(chunk), 16 * max(1, min(max_lines, 12))), 16):
                part = chunk[off:off + 16]
                hexs = " ".join(f"{b:02x}" for b in part)
                lines.append(f"{off:06x}  {hexs:<47}  " + "".join(chr(b) if 32 <= b < 127 else "." for b in part))
            return "binary", lines
        text = chunk.decode("utf-8", "replace").replace("\t", "    ")
        return "text", text.splitlines()[:max_lines]

    # ── completion for the ':' prompt ──
    def complete(self, line: str) -> Tuple[int, List[str]]:
        m = re.search(r"(\S*)$", line)
        start, frag = m.start(1), m.group(1)
        if not line[:start].strip():
            names = sorted(set(REGISTRY) | set(a for a in ALIASES if a.isalpha()))
            return start, [n for n in names if n.startswith(frag.lower())]
        dirpart, namepart = os.path.split(frag.replace("\\ ", " "))
        base = expand_path(dirpart, self.tab.cwd) if dirpart else self.tab.cwd
        try:
            names = os.listdir(base)
        except OSError:
            return start, []
        low = namepart.lower() == namepart
        out = []
        for n in sorted(names, key=natural_key):
            if (n.lower() if low else n).startswith(namepart) and (namepart or not n.startswith(".")):
                full = os.path.join(dirpart, n) if dirpart else n
                if os.path.isdir(os.path.join(base, n)):
                    full += "/"
                out.append(full.replace(" ", "\\ "))
        return start, out

    # ── introspection ──
    def state(self) -> Dict[str, Any]:
        t, c = self.tab, self.cur
        return {
            "cwd": t.cwd, "cursor": c.name if c else None, "index": t.cursor, "count": len(t.entries),
            "entries": [e.name for e in t.entries],
            "selected": sorted(os.path.relpath(p, t.cwd) for p in t.selection),
            "clipboard": {"mode": self.clip_mode, "paths": list(self.clip_paths)},
            "tab": self.ti, "tabs": [x.cwd for x in self.tabs],
            "sort": t.sort, "reverse": t.reverse, "hidden": t.show_hidden, "filter": t.filter, "search": t.search,
            "undo_depth": len(self.undo_stack), "redo_depth": len(self.redo_stack),
            "options": dict(self.options), "bookmarks": dict(self.bookmarks),
        }

    def help_lines(self) -> List[str]:
        groups: Dict[str, List[Command]] = {}
        for c in REGISTRY.values():
            groups.setdefault(c.kind, []).append(c)
        order = ["nav", "cursor", "select", "file", "create", "view", "info", "exec", "tabs", "script", "misc"]
        titles = {"nav": "Navigate", "cursor": "Cursor", "select": "Selection", "file": "Files",
                  "create": "Create & rename", "view": "View", "info": "Inspect", "exec": "Open & run",
                  "tabs": "Tabs", "script": "Scripting", "misc": "Other"}
        out: List[str] = []
        for k in order:
            if k in groups:
                out.append(f"── {titles[k]} ──")
                for c in sorted(groups[k], key=lambda c: c.name):
                    out.append(f"  {c.name} {c.usage}".rstrip())
                    out.append(f"      {c.help}")
        return out

    # ── persistence ──
    def _bm_file(self) -> str:
        return os.path.join(self.state_dir, "bookmarks.json")

    def _load_bookmarks(self) -> None:
        try:
            with open(self._bm_file()) as f:
                self.bookmarks = {str(k): str(v) for k, v in json.load(f).items()}
        except (OSError, ValueError, AttributeError):
            self.bookmarks = {}

    def save_bookmarks(self) -> None:
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            with open(self._bm_file(), "w") as f:
                json.dump(self.bookmarks, f, indent=1)
        except OSError:
            pass
