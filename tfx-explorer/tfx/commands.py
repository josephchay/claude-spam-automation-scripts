"""Every explorer command. Keys, the ':' prompt, scripts, the Python API and remote control all
dispatch to the functions below, so anything you can do by hand can be automated verbatim."""
from __future__ import annotations

import bisect
import hashlib
import mimetypes
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from typing import Any, Dict, List

from . import fsops
from .core import (REGISTRY, SORT_KEYS, CommandError, Pick, Step, command, parse_bool)
from .fsops import Cancelled
from .util import (expand_path, fmt_time, has_glob, human_size, is_within, noun, quote, smart_match, text_match,
                   unique_path)

FLASH_KINDS = ("create", "copy", "move", "rename", "delete", "info", "focus")


def need(a: List[str], n: int, usage: str) -> None:
    if len(a) < n:
        raise CommandError(f"usage: {usage}")


def to_int(s: str, what: str = "a number") -> int:
    try:
        return int(s)
    except ValueError:
        raise CommandError(f"expected {what}, got {s!r}")


def tgt(ex, a, o):
    """Default pre-highlight: whatever the command would act on."""
    return ex.resolve_targets(a)


# ═══ navigation ═════════════════════════════════════════════════════════════
@command("pwd", "", "Print the current directory.", "nav")
def c_pwd(ex, a, o):
    return ex.tab.cwd


@command("cd", "[PATH|-]", "Change directory (no argument: home, '-': previous).", "nav", aliases=("chdir",))
def c_cd(ex, a, o):
    t = ex.tab
    if not a:
        ex.chdir(ex.home)
    elif a == ["-"]:
        if not t.prev:
            raise CommandError("no previous directory")
        ex.chdir(t.prev)
    else:
        ex.chdir(" ".join(a))
    return t.cwd


@command("parent", "", "Go up one directory (lands on the folder you came from).", "nav", aliases=("..",))
def c_parent(ex, a, o):
    t = ex.tab
    par = os.path.dirname(t.cwd)
    if par == t.cwd:
        raise CommandError("already at the root")
    ex.chdir(par)
    return t.cwd


@command("enter", "", "Enter the folder under the cursor, or open the file.", "nav")
def c_enter(ex, a, o):
    e = ex.cur
    if e is None:
        raise CommandError("nothing here")
    if e.is_dir:
        ex.chdir(e.path)
        return ex.tab.cwd
    _open_external(ex, e.path)
    return e.path


@command("back", "", "Go back in directory history.", "nav")
def c_back(ex, a, o):
    t = ex.tab
    if t.hpos == 0:
        raise CommandError("no earlier directory")
    t.hpos -= 1
    ex.chdir(t.history[t.hpos], push=False)
    return t.cwd


@command("forward", "", "Go forward in directory history.", "nav")
def c_forward(ex, a, o):
    t = ex.tab
    if t.hpos >= len(t.history) - 1:
        raise CommandError("no later directory")
    t.hpos += 1
    ex.chdir(t.history[t.hpos], push=False)
    return t.cwd


@command("home", "", "Go to your home directory.", "nav")
def c_home(ex, a, o):
    ex.chdir(ex.home)
    return ex.tab.cwd


@command("root", "", "Go to the filesystem root.", "nav")
def c_root(ex, a, o):
    ex.chdir(os.path.abspath(os.sep))
    return ex.tab.cwd


@command("refresh", "", "Re-read the directory from disk.", "nav", aliases=("reload",))
def c_refresh(ex, a, o):
    ex.reload_all()
    return len(ex.tab.entries)


@command("reveal", "PATH", "Go to a path's folder and put the cursor on it.", "nav")
def c_reveal(ex, a, o):
    need(a, 1, "reveal PATH")
    p = expand_path(" ".join(a), ex.tab.cwd)
    if not os.path.lexists(p):
        raise CommandError(f"no such file or folder: {p}")
    name = os.path.basename(p)
    if name.startswith(".") and not ex.tab.show_hidden:
        ex.tab.show_hidden = True
    ex.chdir(os.path.dirname(p), keep=name)
    ex.reload_tab(ex.tab, keep=name)
    ex.flash([p], "focus", 2.0)
    return p


@command("bookmark", "NAME [PATH]", "Save a bookmark (default: current directory).", "nav")
def c_bookmark(ex, a, o):
    need(a, 1, "bookmark NAME [PATH]")
    path = expand_path(a[1], ex.tab.cwd) if len(a) > 1 else ex.tab.cwd
    if not os.path.isdir(path):
        raise CommandError(f"not a directory: {path}")
    ex.bookmarks[a[0]] = path
    ex.save_bookmarks()
    ex.say(f"Bookmarked {a[0]} → {path}", "ok")
    return path


@command("unbookmark", "NAME", "Remove a bookmark.", "nav")
def c_unbookmark(ex, a, o):
    need(a, 1, "unbookmark NAME")
    if a[0] not in ex.bookmarks:
        raise CommandError(f"no bookmark named {a[0]!r}")
    del ex.bookmarks[a[0]]
    ex.save_bookmarks()
    return a[0]


@command("jump", "NAME", "Go to a bookmark.", "nav", aliases=("go",))
def c_jump(ex, a, o):
    need(a, 1, "jump NAME")
    if a[0] not in ex.bookmarks:
        known = ", ".join(sorted(ex.bookmarks)) or "none yet"
        raise CommandError(f"no bookmark named {a[0]!r} (known: {known})")
    ex.chdir(ex.bookmarks[a[0]])
    return ex.tab.cwd


@command("bookmarks", "", "List bookmarks.", "nav", show=True, pick="jump")
def c_bookmarks(ex, a, o):
    return [Pick(f"{n:<14} {p}", n) for n, p in sorted(ex.bookmarks.items())] or ["(no bookmarks — use: bookmark NAME)"]


# ═══ cursor ═════════════════════════════════════════════════════════════════
def _move(ex, delta=None, to=None):
    t = ex.tab
    if not t.entries:
        return None
    t.cursor = max(0, min(len(t.entries) - 1, t.cursor + delta if to is None else to))
    return t.cur.name


@command("down", "[N]", "Move the cursor down.", "cursor", aliases=("j",))
def c_down(ex, a, o):
    return _move(ex, delta=to_int(a[0]) if a else 1)


@command("up", "[N]", "Move the cursor up.", "cursor", aliases=("k",))
def c_up(ex, a, o):
    return _move(ex, delta=-(to_int(a[0]) if a else 1))


@command("top", "", "Jump to the first entry.", "cursor")
def c_top(ex, a, o):
    return _move(ex, to=0)


@command("bottom", "", "Jump to the last entry.", "cursor")
def c_bottom(ex, a, o):
    return _move(ex, to=10 ** 9)


@command("pagedown", "", "Move down one page.", "cursor")
def c_pagedown(ex, a, o):
    return _move(ex, delta=max(1, ex.page_size - 1))


@command("pageup", "", "Move up one page.", "cursor")
def c_pageup(ex, a, o):
    return _move(ex, delta=-max(1, ex.page_size - 1))


@command("cursor", "N", "Put the cursor on entry number N (1 = first).", "cursor")
def c_cursor(ex, a, o):
    need(a, 1, "cursor N")
    return _move(ex, to=to_int(a[0], "an entry number") - 1)


@command("focus", "NAME", "Put the cursor on an entry by exact name, glob or prefix.", "cursor", aliases=("goto",))
def c_focus(ex, a, o):
    need(a, 1, "focus NAME")
    pat = " ".join(a)
    i = ex.find_index(pat)
    if i is None:
        if any(e.name == pat for e in ex.tab.raw):
            raise CommandError(f"{pat!r} is hidden or filtered out here")
        raise CommandError(f"no entry matching {pat!r} in {os.path.basename(ex.tab.cwd) or '/'}")
    ex.tab.cursor = i
    return ex.tab.cur.name


# ═══ selection ══════════════════════════════════════════════════════════════
@command("mark", "[--down]", "Toggle the selection of the entry under the cursor.", "select", aliases=("toggle",))
def c_mark(ex, a, o):
    e = ex.cur
    if e is None:
        raise CommandError("nothing to mark")
    s = ex.tab.selection
    s.discard(e.path) if e.path in s else s.add(e.path)
    if o.get("down"):
        _move(ex, delta=1)
    return len(s)


def _matching(ex, pats: List[str], o: dict):
    ents = ex.tab.entries
    if o.get("dirs"):
        ents = [e for e in ents if e.is_dir]
    if o.get("files"):
        ents = [e for e in ents if not e.is_dir]
    out, seen = [], set()
    for pat in pats:
        if o.get("re"):
            rx = re.compile(pat)
            hit = [e for e in ents if rx.search(e.name)]
        elif has_glob(pat):
            hit = [e for e in ents if smart_match(e.name, pat)]
        else:
            hit = [e for e in ents if e.name == pat]
        for e in hit:
            if e.path not in seen:
                seen.add(e.path)
                out.append(e)
    return out


@command("select", "PATTERN... [--re] [--dirs|--files]", "Add matching entries to the selection.", "select")
def c_select(ex, a, o):
    if not a and (o.get("dirs") or o.get("files")):
        a = ["*"]
    need(a, 1, "select PATTERN...")
    hit = _matching(ex, a, o)
    if not hit:
        raise CommandError(f"nothing matches {' '.join(a)}")
    ex.tab.selection.update(e.path for e in hit)
    ex.say(f"Selected {noun(len(hit), 'item')} · {len(ex.tab.selection)} in total", "info")
    return len(hit)


@command("unselect", "PATTERN... [--re]", "Remove matching entries from the selection.", "select", aliases=("deselect",))
def c_unselect(ex, a, o):
    need(a, 1, "unselect PATTERN...")
    hit = _matching(ex, a, o)
    ex.tab.selection.difference_update(e.path for e in hit)
    return len(hit)


@command("select_all", "", "Select every visible entry.", "select")
def c_select_all(ex, a, o):
    ex.tab.selection.update(e.path for e in ex.tab.entries)
    return len(ex.tab.selection)


@command("select_none", "", "Clear the selection.", "select", aliases=("clear",))
def c_select_none(ex, a, o):
    n = len(ex.tab.selection)
    ex.tab.selection.clear()
    return n


@command("invert", "", "Invert the selection among visible entries.", "select")
def c_invert(ex, a, o):
    t = ex.tab
    vis = {e.path for e in t.entries}
    t.selection = (t.selection - vis) | (vis - t.selection)
    return len(t.selection)


# ═══ clipboard & deleting ═══════════════════════════════════════════════════
@command("copy", "[TARGET...]", "Copy targets to the clipboard (selection, else the cursor entry).", "file",
         aliases=("yank",), fx="copy", targets=tgt)
def c_copy(ex, a, o):
    paths = ex.resolve_targets(a)
    ex.clip_mode, ex.clip_paths = "copy", paths
    ex.flash(paths, "copy", 1.4)
    ex.say(f"Copied {noun(len(paths), 'item')} — paste with p", "ok")
    return len(paths)


@command("cut", "[TARGET...]", "Mark targets to be moved on the next paste.", "file", aliases=("move",), fx="move", targets=tgt)
def c_cut(ex, a, o):
    paths = ex.resolve_targets(a)
    ex.clip_mode, ex.clip_paths = "move", paths
    ex.flash(paths, "move", 1.4)
    ex.say(f"Cut {noun(len(paths), 'item')} — paste with p", "ok")
    return len(paths)


@command("clipboard", "[clear]", "Show or clear the clipboard.", "file", show=True)
def c_clipboard(ex, a, o):
    if a and a[0] == "clear":
        ex.clip_mode, ex.clip_paths = None, []
        return ["(cleared)"]
    if not ex.clip_paths:
        return ["(clipboard is empty)"]
    return [f"{ex.clip_mode}:"] + ["  " + p for p in ex.clip_paths]


@command("paste", "[DEST] [--conflict=rename|overwrite|skip]", "Paste the clipboard here (or into DEST).", "file",
         aliases=("put",), fx="copy")
def c_paste(ex, a, o):
    if not ex.clip_paths:
        raise CommandError("clipboard is empty — copy or cut something first")
    t = ex.tab
    dest = expand_path(" ".join(a), t.cwd) if a else t.cwd
    if not os.path.isdir(dest):
        raise CommandError(f"not a directory: {dest}")
    policy = o.get("conflict", ex.options["conflict"])
    if policy not in ("rename", "overwrite", "skip"):
        raise CommandError("--conflict must be rename, overwrite or skip")
    mode = ex.clip_mode
    srcs = [p for p in ex.clip_paths if os.path.lexists(p)]
    if not srcs:
        raise CommandError("the clipboard items no longer exist")
    total = sum(fsops.tree_size(p)[0] for p in srcs) if mode == "copy" else 0
    ctl = ex.make_ctl(total)
    steps: List[Step] = []
    done: List[str] = []
    skipped = 0
    try:
        for src in srcs:
            dst = os.path.join(dest, os.path.basename(src))
            if os.path.isdir(src) and not os.path.islink(src) and is_within(dest, src):
                raise CommandError("cannot paste a folder into itself")
            if mode == "move" and os.path.dirname(src) == dest:
                skipped += 1
                continue
            if os.path.lexists(dst):
                if policy == "skip":
                    skipped += 1
                    continue
                if policy == "overwrite" and dst != src:
                    if fsops.protected(dst):
                        raise CommandError(f"refusing to overwrite {dst}")
                    steps.append(Step("move", dst, ex.trash.put(dst)))
                else:
                    dst = unique_path(dst)
            if mode == "copy":
                fsops.copy_item(src, dst, ctl)
                steps.append(Step("create", dst))
            else:
                fsops.move_item(src, dst, ctl)
                steps.append(Step("move", src, dst))
            done.append(dst)
    finally:
        ex.record(("Copy" if mode == "copy" else "Move") + f" {noun(len(done), 'item')}", steps)
        ex.reload_all()
    if mode == "move":
        ex.clip_mode, ex.clip_paths = None, []
    ex.reveal_new(done, "copy" if mode == "copy" else "move")
    verb = "Pasted" if mode == "copy" else "Moved"
    extra = f" ({skipped} skipped)" if skipped else ""
    ex.say(f"{verb} {noun(len(done), 'item')}{extra}", "ok" if done else "warn")
    return done


@command("delete", "[TARGET...] [--permanent --force]", "Move targets to the trash (undo with 'undo').", "file",
         aliases=("rm", "del"), fx="delete", targets=tgt)
def c_delete(ex, a, o):
    paths = ex.resolve_targets(a)
    permanent = bool(o.get("permanent")) or not ex.options["trash"]
    if permanent and not o.get("force"):
        raise CommandError("permanent delete cannot be undone — add --force to confirm")
    steps: List[Step] = []
    done: List[str] = []
    errors: List[str] = []
    ctl = ex.make_ctl()
    try:
        for p in paths:
            if fsops.protected(p, [ex.state_dir]) or ex.trash.contains(p):
                errors.append(f"refusing to delete {p}")
                continue
            try:
                if permanent:
                    fsops.remove_item(p)
                else:
                    steps.append(Step("move", p, ex.trash.put(p, ctl)))
                done.append(p)
            except OSError as e:
                errors.append(f"{os.path.basename(p)}: {e.strerror or e}")
    finally:
        ex.record(f"Delete {noun(len(done), 'item')}", steps)
        ex.tab.selection.difference_update(done)
        ex.reload_all()
    if errors and not done:
        raise CommandError(errors[0])
    hint = " permanently" if permanent else " · undo with u"
    ex.say(f"Deleted {noun(len(done), 'item')}{hint}" + (f" — {errors[0]}" if errors else ""),
           "warn" if errors else "ok")
    return len(done)


@command("trash_list", "", "List items in the trash.", "file", show=True, pick="restore")
def c_trash_list(ex, a, o):
    items = ex.trash.items()
    if not items:
        return ["(trash is empty)"]
    return [Pick(f"{i['name']:<28} ← {i['orig'] or '?'}  ({fmt_time(i['when'])})", i["id"]) for i in items]


@command("restore", "[NAME|ID]", "Restore the most recent (or named) item from the trash.", "file")
def c_restore(ex, a, o):
    items = ex.trash.items()
    if not items:
        raise CommandError("trash is empty")
    if a:
        want = " ".join(a)
        hit = [i for i in items if i["id"] == want or i["name"] == want or (has_glob(want) and smart_match(i["name"], want))]
        if not hit:
            raise CommandError(f"nothing named {want!r} in the trash")
        item = hit[0]
    else:
        item = items[0]
    src = item["path"]
    dest = ex.trash.restore(item)
    ex.record(f"Restore {item['name']}", [Step("move", src, dest)])
    ex.reload_all()
    ex.reveal_new([dest], "create")
    ex.say(f"Restored {os.path.basename(dest)}", "ok")
    return dest


@command("empty_trash", "--force", "Permanently remove everything in the trash.", "file")
def c_empty_trash(ex, a, o):
    if not o.get("force"):
        raise CommandError("emptying the trash cannot be undone — add --force")
    n = ex.trash.empty()
    ex.say(f"Trash emptied ({noun(n, 'item')})", "warn")
    return n


@command("undo", "[N]", "Undo the last file operation(s).", "file", aliases=("u",))
def c_undo(ex, a, o):
    label = ""
    for _ in range(to_int(a[0]) if a else 1):
        label = ex.replay(redo=False)
        ex.say(f"Undid: {label}", "info")
    return label


@command("redo", "[N]", "Redo what was undone.", "file")
def c_redo(ex, a, o):
    label = ""
    for _ in range(to_int(a[0]) if a else 1):
        label = ex.replay(redo=True)
        ex.say(f"Redid: {label}", "info")
    return label


@command("journal", "", "Show the undo history, newest first.", "file", show=True)
def c_journal(ex, a, o):
    return [op.label for op in reversed(ex.undo_stack)] or ["(nothing to undo)"]


# ═══ create / rename ════════════════════════════════════════════════════════
@command("mkdir", "NAME...", "Create folders (nested paths allowed).", "create", aliases=("md",), fx="create")
def c_mkdir(ex, a, o):
    need(a, 1, "mkdir NAME...")
    steps: List[Step] = []
    made: List[str] = []
    try:
        for name in a:
            p = expand_path(name, ex.tab.cwd)
            if os.path.lexists(p):
                raise CommandError(f"already exists: {name}")
            first = p
            while not os.path.lexists(os.path.dirname(first)):
                first = os.path.dirname(first)
            os.makedirs(p)
            steps.append(Step("create", first))
            made.append(first)
    finally:
        ex.record(f"Create {noun(len(made), 'folder')}", steps)
        ex.reload_all()
    ex.reveal_new(made, "create")
    ex.say(f"Created {noun(len(made), 'folder')}: " + ", ".join(os.path.basename(m) for m in made), "ok")
    return made


@command("touch", "NAME...", "Create empty files (existing files get a fresh timestamp).", "create", aliases=("new",), fx="create")
def c_touch(ex, a, o):
    need(a, 1, "touch NAME...")
    steps: List[Step] = []
    made: List[str] = []
    try:
        for name in a:
            p = expand_path(name, ex.tab.cwd)
            if os.path.lexists(p):
                os.utime(p)
                continue
            if not os.path.isdir(os.path.dirname(p)):
                raise CommandError(f"no such folder: {os.path.dirname(p)}")
            with open(p, "a"):
                pass
            steps.append(Step("create", p))
            made.append(p)
    finally:
        ex.record(f"Create {noun(len(made), 'file')}", steps)
        ex.reload_all()
    ex.reveal_new(made, "create")
    ex.say(f"Created {noun(len(made), 'file')}: " + ", ".join(os.path.basename(m) for m in made), "ok")
    return made


@command("symlink", "LINK [TARGET] [--relative]", "Create a symbolic link (target defaults to the cursor entry).", "create",
         aliases=("ln",), fx="create")
def c_symlink(ex, a, o):
    need(a, 1, "symlink LINK [TARGET]")
    t = ex.tab
    link = expand_path(a[0], t.cwd)
    if len(a) > 1:
        target = expand_path(a[1], t.cwd)
    elif ex.cur is not None:
        target = ex.cur.path
    else:
        raise CommandError("symlink needs a target")
    if os.path.lexists(link):
        raise CommandError(f"already exists: {a[0]}")
    os.symlink(os.path.relpath(target, os.path.dirname(link)) if o.get("relative") else target, link)
    ex.record("Create link", [Step("create", link)])
    ex.reload_all()
    ex.reveal_new([link], "create")
    ex.say(f"Linked {os.path.basename(link)} → {target}", "ok")
    return link


@command("duplicate", "[TARGET...] [--as=NAME]", "Copy entries next to themselves.", "create", aliases=("dup",),
         fx="copy", targets=tgt)
def c_duplicate(ex, a, o):
    paths = ex.resolve_targets(a)
    if o.get("as") and len(paths) != 1:
        raise CommandError("--as needs exactly one target")
    ctl = ex.make_ctl(sum(fsops.tree_size(p)[0] for p in paths))
    steps: List[Step] = []
    made: List[str] = []
    try:
        for p in paths:
            if o.get("as"):
                dst = os.path.join(os.path.dirname(p), str(o["as"]))
                if os.path.lexists(dst):
                    raise CommandError(f"already exists: {o['as']}")
            else:
                dst = unique_path(p)
            fsops.copy_item(p, dst, ctl)
            steps.append(Step("create", dst))
            made.append(dst)
    finally:
        ex.record(f"Duplicate {noun(len(made), 'item')}", steps)
        ex.reload_all()
    ex.reveal_new(made, "copy")
    ex.say(f"Duplicated {noun(len(made), 'item')}", "ok")
    return made


def _rename_targets(ex, a, o):
    if len(a) >= 2:
        return ex.resolve_targets(a[:-1])[:1]
    return [ex.cur.path] if ex.cur else []


@command("rename", "[OLD] NEW", "Rename the entry under the cursor (or OLD).", "create", aliases=("ren",), fx="rename",
         targets=_rename_targets)
def c_rename(ex, a, o):
    if len(a) == 1:
        if ex.cur is None:
            raise CommandError("nothing to rename")
        src, new = ex.cur.path, a[0]
    elif len(a) == 2:
        src, new = ex.resolve_targets([a[0]])[0], a[1]
    else:
        raise CommandError("usage: rename [OLD] NEW")
    if new == os.path.basename(src):
        raise CommandError("the name is unchanged")
    (dst,) = ex.apply_renames([(src, new)], f"Rename {os.path.basename(src)}")
    ex.reload_all()
    ex.reveal_new([dst], "rename")
    ex.say(f"Renamed {os.path.basename(src)} → {new}", "ok")
    return dst


def _sel_targets(ex, a, o):
    return [e.path for e in ex.tab.entries] if o.get("all") else ex.resolve_targets([])


@command("bulk_rename", "PATTERN REPLACEMENT [--all]", "Regex-rename the selection (or every visible entry with --all).", "create",
         aliases=("rename_re",), fx="rename", targets=_sel_targets)
def c_bulk_rename(ex, a, o):
    need(a, 2, "bulk_rename PATTERN REPLACEMENT")
    rx = re.compile(a[0])
    pairs = []
    for p in _sel_targets(ex, a, o):
        base = os.path.basename(p)
        new = rx.sub(a[1], base)
        if new != base:
            pairs.append((p, new))
    if not pairs:
        raise CommandError("the pattern changes no names")
    dsts = ex.apply_renames(pairs, f"Rename {noun(len(pairs), 'item')}")
    ex.tab.selection.difference_update(p for p, _ in pairs)
    ex.reload_all()
    ex.reveal_new(dsts, "rename")
    ex.say(f"Renamed {noun(len(pairs), 'item')}", "ok")
    return dsts


@command("rename_seq", "TEMPLATE [--start=1]", "Rename targets from a template: {n:03d} {stem} {ext} {name}.", "create",
         fx="rename", targets=_sel_targets)
def c_rename_seq(ex, a, o):
    need(a, 1, "rename_seq TEMPLATE   e.g. photo_{n:03d}{ext}")
    start = to_int(str(o.get("start", 1)))
    pairs = []
    for i, p in enumerate(_sel_targets(ex, a, o)):
        base = os.path.basename(p)
        stem, ext = os.path.splitext(base)
        try:
            new = a[0].format(n=start + i, stem=stem, ext=ext, name=base)
        except (KeyError, IndexError, ValueError) as e:
            raise CommandError(f"bad template: {e}")
        if new != base:
            pairs.append((p, new))
    if not pairs:
        raise CommandError("the template changes no names")
    dsts = ex.apply_renames(pairs, f"Rename {noun(len(pairs), 'item')}")
    ex.tab.selection.difference_update(p for p, _ in pairs)
    ex.reload_all()
    ex.reveal_new(dsts, "rename")
    ex.say(f"Renamed {noun(len(pairs), 'item')}", "ok")
    return dsts


def parse_mode(spec: str, old: int) -> int:
    if re.fullmatch(r"[0-7]{3,4}", spec):
        return int(spec, 8)
    new = stat.S_IMODE(old)
    for clause in spec.split(","):
        m = re.fullmatch(r"([ugoa]*)([-+=])([rwx]*)", clause)
        if not m:
            raise CommandError(f"bad mode {spec!r} (examples: 755, +x, u+rw,go-w)")
        who, op, perms = m.groups()
        who = "ugo" if (not who or "a" in who) else who
        mask = 0
        for w in who:
            shift = {"u": 6, "g": 3, "o": 0}[w]
            for p in perms:
                mask |= {"r": 4, "w": 2, "x": 1}[p] << shift
            if op == "=":
                new &= ~(7 << shift)
        new = (new | mask) if op in "+=" else (new & ~mask)
    return new


@command("chmod", "MODE [TARGET...] [--recursive]", "Change permissions: octal (755) or symbolic (+x, u+rw,go-w).", "file",
         fx="info", targets=lambda ex, a, o: ex.resolve_targets(a[1:]))
def c_chmod(ex, a, o):
    need(a, 1, "chmod MODE [TARGET...]")
    steps: List[Step] = []
    try:
        for p in ex.resolve_targets(a[1:]):
            walk = [p]
            if o.get("recursive") and os.path.isdir(p) and not os.path.islink(p):
                walk = [os.path.join(r, n) for r, ds, fs in os.walk(p) for n in ds + fs] + [p]
            for q in walk:
                if os.path.islink(q):
                    continue
                old = stat.S_IMODE(os.lstat(q).st_mode)
                new = parse_mode(a[0], old)
                if new != old:
                    os.chmod(q, new)
                    steps.append(Step("chmod", q, old, new))
    finally:
        ex.record(f"chmod {a[0]}", steps)
        ex.reload_all()
    ex.say(f"Changed permissions on {noun(len(steps), 'item')}", "ok")
    return len(steps)


@command("compress", "ARCHIVE [TARGET...]", "Pack targets into .zip / .tar / .tar.gz / .tar.bz2 / .tar.xz.", "file",
         aliases=("zip",), fx="create", targets=lambda ex, a, o: ex.resolve_targets(a[1:]))
def c_compress(ex, a, o):
    need(a, 1, "compress ARCHIVE [TARGET...]")
    t = ex.tab
    name = a[0] if fsops.archive_kind(a[0]) else a[0] + ".zip"
    dest = expand_path(name, t.cwd)
    paths = ex.resolve_targets(a[1:])
    if dest in paths:
        raise CommandError("the archive cannot contain itself")
    if os.path.lexists(dest):
        raise CommandError(f"already exists: {os.path.basename(dest)}")
    ctl = ex.make_ctl(sum(fsops.tree_size(p)[0] for p in paths))
    fsops.make_archive(dest, paths, t.cwd, ctl)
    ex.record(f"Compress {os.path.basename(dest)}", [Step("create", dest)])
    ex.reload_all()
    ex.reveal_new([dest], "create")
    ex.say(f"Created {os.path.basename(dest)} ({human_size(os.path.getsize(dest))})", "ok")
    return dest


@command("extract", "[ARCHIVE...] [--here] [--to=DIR]", "Unpack archives into a new folder next to them.", "file",
         aliases=("unzip",), fx="create", targets=tgt)
def c_extract(ex, a, o):
    t = ex.tab
    archives = ex.resolve_targets(a)
    ctl = ex.make_ctl(sum(os.path.getsize(p) for p in archives if os.path.isfile(p)))
    steps: List[Step] = []
    made: List[str] = []
    try:
        for arc in archives:
            if not fsops.archive_kind(arc):
                raise CommandError(f"not a supported archive: {os.path.basename(arc)}")
            if o.get("here") or o.get("to"):
                dest = expand_path(str(o["to"]), t.cwd) if o.get("to") else t.cwd
                before = set(os.listdir(dest)) if os.path.isdir(dest) else set()
                made_dest = not os.path.isdir(dest)
                fsops.extract_archive(arc, dest, ctl)
                if made_dest:
                    steps.append(Step("create", dest))
                    made.append(dest)
                else:
                    for n in sorted(set(os.listdir(dest)) - before):
                        steps.append(Step("create", os.path.join(dest, n)))
                        made.append(os.path.join(dest, n))
            else:
                dest = unique_path(os.path.join(os.path.dirname(arc), fsops.archive_stem(os.path.basename(arc))))
                fsops.extract_archive(arc, dest, ctl)
                steps.append(Step("create", dest))
                made.append(dest)
            if ctl.skipped:
                ex.say(f"skipped {noun(len(ctl.skipped), 'unsafe entry')}", "warn")
    finally:
        ex.record(f"Extract {noun(len(archives), 'archive')}", steps)
        ex.reload_all()
    ex.reveal_new(made, "create")
    ex.say(f"Extracted {noun(len(archives), 'archive')} → " + ", ".join(os.path.basename(m) for m in made), "ok")
    return made


# ═══ view ═══════════════════════════════════════════════════════════════════
@command("sort", "[KEY] [--reverse]", "Sort by name, size, mtime, ext or type (no KEY: next key).", "view")
def c_sort(ex, a, o):
    t = ex.tab
    if a:
        key = a[0].lower()
        if key not in SORT_KEYS:
            raise CommandError(f"sort key must be one of: {', '.join(SORT_KEYS)}")
    else:
        key = SORT_KEYS[(SORT_KEYS.index(t.sort) + 1) % len(SORT_KEYS)]
    t.sort, t.reverse = key, bool(o.get("reverse"))
    ex.reload_tab(t)
    return f"{t.sort}{' (reversed)' if t.reverse else ''}"


@command("reverse", "", "Reverse the sort order.", "view")
def c_reverse(ex, a, o):
    t = ex.tab
    t.reverse = not t.reverse
    ex.reload_tab(t)
    return t.reverse


@command("hidden", "[on|off]", "Show or hide dotfiles (no argument: toggle).", "view", aliases=("dotfiles",))
def c_hidden(ex, a, o):
    t = ex.tab
    t.show_hidden = parse_bool(a[0]) if a else not t.show_hidden
    ex.reload_tab(t)
    return t.show_hidden


@command("filter", "[TEXT|GLOB]", "Show only matching entries (no argument: clear).", "view")
def c_filter(ex, a, o):
    t = ex.tab
    t.filter = " ".join(a)
    ex.reload_tab(t)
    return len(t.entries)


@command("search", "[TEXT|GLOB]", "Highlight matches and jump to the first one (no argument: clear).", "view", aliases=("find_name",))
def c_search(ex, a, o):
    t = ex.tab
    t.search = " ".join(a)
    t.compute_matches()
    if not t.search:
        return 0
    if not t.matches:
        raise CommandError(f"no match for {t.search!r}")
    i = bisect.bisect_left(t.matches, t.cursor)
    t.cursor = t.matches[i % len(t.matches)]
    return len(t.matches)


@command("next", "", "Jump to the next search match.", "view", aliases=("search_next",))
def c_next(ex, a, o):
    t = ex.tab
    if not t.matches:
        raise CommandError("no active search — use: search TEXT")
    i = bisect.bisect_right(t.matches, t.cursor)
    t.cursor = t.matches[i % len(t.matches)]
    return t.cur.name


@command("prev", "", "Jump to the previous search match.", "view", aliases=("search_prev",))
def c_prev(ex, a, o):
    t = ex.tab
    if not t.matches:
        raise CommandError("no active search — use: search TEXT")
    i = bisect.bisect_left(t.matches, t.cursor)
    t.cursor = t.matches[(i - 1) % len(t.matches)]
    return t.cur.name


def _toggle_option(ex, key, a):
    return ex.set_option(key, a[0] if a else not ex.options[key])


@command("preview", "[on|off]", "Toggle the preview column.", "view")
def c_preview(ex, a, o):
    return _toggle_option(ex, "preview", a)


@command("details", "[on|off]", "Toggle size/date/permission columns.", "view")
def c_details(ex, a, o):
    return _toggle_option(ex, "details", a)


@command("panel", "[bottom|right|off]", "Move or hide the live script/log panel (no argument: cycle).", "view")
def c_panel(ex, a, o):
    order = ["bottom", "right", "off"]
    cur = ex.options["panel"]
    return ex.set_option("panel", a[0] if a else order[(order.index(cur) + 1) % 3])


@command("option", "[KEY [VALUE]]", "Show or set an option (conflict, delay, live, trash, on_error, ...).", "view", show=True)
def c_option(ex, a, o):
    if not a:
        return [f"{k} = {v}" for k, v in sorted(ex.options.items())]
    if len(a) == 1:
        if a[0].replace("-", "_") not in ex.options:
            raise CommandError(f"unknown option '{a[0]}'")
        return [f"{a[0]} = {ex.options[a[0].replace('-', '_')]}"]
    return ex.set_option(a[0], a[1])


@command("delay", "SECONDS", "Seconds per scripted step (live playback speed).", "view")
def c_delay(ex, a, o):
    need(a, 1, "delay SECONDS")
    return ex.set_option("delay", a[0])


# ═══ inspect ════════════════════════════════════════════════════════════════
def _owner(st) -> str:
    try:
        import grp
        import pwd
        return f"{pwd.getpwuid(st.st_uid).pw_name}:{grp.getgrgid(st.st_gid).gr_name}"
    except Exception:
        return f"{st.st_uid}:{st.st_gid}"


def _info_lines(path: str) -> List[str]:
    st = os.lstat(path)
    kind = "link" if stat.S_ISLNK(st.st_mode) else "folder" if stat.S_ISDIR(st.st_mode) else \
        "file" if stat.S_ISREG(st.st_mode) else "special"
    rows = [("Name", os.path.basename(path) or path), ("Where", os.path.dirname(path)), ("Type", kind)]
    if kind == "link":
        rows.append(("Target", os.readlink(path)))
    if kind == "folder":
        try:
            rows.append(("Items", str(len(os.listdir(path)))))
        except OSError:
            pass
    else:
        rows.append(("Size", f"{human_size(st.st_size)} ({st.st_size:,} bytes)"))
        mt = mimetypes.guess_type(path)[0]
        if mt:
            rows.append(("MIME", mt))
    rows += [("Mode", f"{stat.filemode(st.st_mode)} ({stat.S_IMODE(st.st_mode):04o})"), ("Owner", _owner(st)),
             ("Modified", fmt_time(st.st_mtime)), ("Changed", fmt_time(st.st_ctime)), ("Accessed", fmt_time(st.st_atime))]
    return [f"{k:<9}{v}" for k, v in rows]


@command("info", "[TARGET]", "Show details about the entry under the cursor.", "info", aliases=("stat",), fx="info", show=True,
         targets=lambda ex, a, o: ex.resolve_targets(a)[:1])
def c_info(ex, a, o):
    return _info_lines(ex.resolve_targets(a)[0])


@command("size", "[TARGET...] [--bytes]", "Total size of the targets (folders recursively).", "info", aliases=("du",),
         fx="info", targets=tgt)
def c_size(ex, a, o):
    paths = ex.resolve_targets(a)
    ctl = ex.make_ctl()
    total = files = 0
    for p in paths:
        b, n = fsops.tree_size(p, ctl)
        total, files = total + b, files + n
    msg = f"{human_size(total)} in {noun(files, 'file')}" + (f" across {noun(len(paths), 'item')}" if len(paths) > 1 else "")
    ex.say(msg, "info")
    return total if o.get("bytes") else msg


@command("hash", "[ALGO] [TARGET...]", "Checksum files (sha256 by default; md5, sha1, ...).", "info", fx="info",
         show=True, targets=lambda ex, a, o: ex.resolve_targets(a[1:] if a and a[0] in hashlib.algorithms_guaranteed else a))
def c_hash(ex, a, o):
    algo = "sha256"
    if a and a[0].lower() in hashlib.algorithms_guaranteed:
        algo, a = a[0].lower(), a[1:]
    paths = [p for p in ex.resolve_targets(a) if os.path.isfile(p)]
    if not paths:
        raise CommandError("hash needs at least one file")
    ctl = ex.make_ctl(sum(os.path.getsize(p) for p in paths))
    out = []
    for p in paths:
        h = hashlib.new(algo)
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
                ctl.tick(os.path.basename(p), len(chunk))
        out.append(f"{h.hexdigest()}  {os.path.basename(p)}")
    return out


@command("find", "PATTERN [--limit=500]", "Search below the current directory by name (glob or text).", "info", show=True,
         pick="reveal")
def c_find(ex, a, o):
    need(a, 1, "find PATTERN")
    t = ex.tab
    pat = " ".join(a)
    limit = to_int(str(o.get("limit", 500)))
    res: List[str] = []
    ctl = ex.make_ctl()
    for root, dirs, files in os.walk(t.cwd):
        if not t.show_hidden:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            files = [f for f in files if not f.startswith(".")]
        dirs.sort()
        for n in dirs + sorted(files):
            if text_match(n, pat):
                rel = os.path.relpath(os.path.join(root, n), t.cwd)
                res.append(Pick(rel, rel))
        ctl.tick("searching")
        if len(res) >= limit:
            break
    ex.say(f"Found {noun(len(res), 'match')} for {pat!r}", "info")
    return res or ["(no matches)"]


# ═══ open / edit / shell ════════════════════════════════════════════════════
def _open_external(ex, path: str) -> None:
    if not ex.interactive:
        raise CommandError("open needs an interactive session")
    opener = None
    if sys.platform == "darwin":
        opener = shutil.which("open")
    elif sys.platform.startswith("win"):
        os.startfile(path)  # type: ignore[attr-defined]
        return
    elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        opener = shutil.which("xdg-open")
    if opener:
        subprocess.Popen([opener, path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        ex.say(f"Opened {os.path.basename(path)}", "ok")
    else:
        _run_external(ex, _editor() + [path])


def _split_command(text: str) -> List[str]:
    if sys.platform == "win32":  # keep backslashes in paths; drop the quotes that protect spaces
        return [t.strip('"') for t in shlex.split(text, posix=False)]
    return shlex.split(text)


def _editor() -> List[str]:
    default = shutil.which("nano") or ("notepad" if sys.platform == "win32" else "vi")
    return _split_command(os.environ.get("VISUAL") or os.environ.get("EDITOR") or default)


def _run_external(ex, argv: List[str]) -> None:
    if not ex.interactive:
        raise CommandError("this needs an interactive terminal")
    with ex.suspend():
        rc = subprocess.call(argv, cwd=ex.tab.cwd)
    ex.reload_all()
    if rc != 0:
        raise CommandError(f"{os.path.basename(argv[0])} exited with status {rc}")


@command("open", "[TARGET]", "Open with the default application (folders: enter).", "exec", fx="info", targets=tgt)
def c_open(ex, a, o):
    paths = ex.resolve_targets(a)
    if len(paths) == 1 and os.path.isdir(paths[0]):
        ex.chdir(paths[0])
        return paths[0]
    for p in paths:
        _open_external(ex, p)
    return paths


@command("edit", "[TARGET...]", "Edit in $VISUAL / $EDITOR.", "exec", aliases=("e",), fx="info", targets=tgt)
def c_edit(ex, a, o):
    paths = [p for p in ex.resolve_targets(a) if not os.path.isdir(p)]
    if not paths:
        raise CommandError("select a file to edit")
    _run_external(ex, _editor() + paths)
    return paths


@command("pager", "[TARGET]", "View a file in $PAGER (less).", "exec", aliases=("view",), fx="info",
         targets=lambda ex, a, o: ex.resolve_targets(a)[:1])
def c_pager(ex, a, o):
    p = ex.resolve_targets(a)[0]
    if os.path.isdir(p):
        raise CommandError("that is a folder")
    _run_external(ex, _split_command(os.environ.get("PAGER") or ("more" if sys.platform == "win32" else "less")) + [p])
    return p


def _kill_tree(proc: "subprocess.Popen") -> None:
    """Kill a shell command and everything it started, then reap it."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        elif sys.platform == "win32":  # kill cmd.exe and everything it started
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.communicate(timeout=2)
    except Exception:
        pass


@command("shell", "COMMAND...", "Run a shell command here. $NAME $SEL $CWD $CURSOR expand to quoted values.", "exec",
         aliases=("sh", "!"), show=True, noopts=True)
def c_shell(ex, a, o):
    cmdline = " ".join(a).strip()
    if not cmdline:
        raise CommandError("usage: shell COMMAND   ($NAME cursor file · $SEL selection · $CWD folder)")
    t = ex.tab
    names = [os.path.basename(p) for p in ex.resolve_targets([], allow_empty=True)]
    env = dict(os.environ, TFX_CWD=t.cwd, TFX_FILE=t.cur.path if t.cur else "", TFX_SELECTED="\n".join(names))
    if getattr(ex, "socket_path", None):
        env["TFX_SOCKET"] = ex.socket_path
    timeout = float(ex.options["shell_timeout"])
    proc = subprocess.Popen(cmdline, shell=True, cwd=t.cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                            encoding="oem" if sys.platform == "win32" else None,   # cmd.exe speaks the OEM code page
                            start_new_session=hasattr(os, "killpg"))  # own process group: cancel kills the whole tree
    ctl = ex.make_ctl()
    t0 = time.monotonic()
    while True:
        try:
            out, _ = proc.communicate(timeout=0.1)
            break
        except subprocess.TimeoutExpired:
            if time.monotonic() - t0 > timeout:
                _kill_tree(proc)
                raise CommandError(f"timed out after {timeout:g}s")
            try:
                ctl.tick("running: " + cmdline[:40])
            except Cancelled:
                _kill_tree(proc)
                raise
    lines = out.splitlines()
    ex.reload_all()
    if proc.returncode != 0:
        raise CommandError(f"exit status {proc.returncode}" + (f": {lines[-1]}" if lines else ""))
    ex.say(f"Ran: {cmdline[:60]}" + (f" ({noun(len(lines), 'line')} of output)" if lines else ""), "ok", log=False)
    return lines


# ═══ tabs ═══════════════════════════════════════════════════════════════════
def _switch(ex, i: int) -> None:
    ex.ti = i % len(ex.tabs)
    ex.reload_tab(ex.tab)
    ex.dir_flash = (ex.tab.cwd, time.monotonic())


@command("tab_new", "[PATH]", "Open a new tab (default: same directory).", "tabs", aliases=("tabnew",))
def c_tab_new(ex, a, o):
    from .core import Tab
    t = ex.tab
    path = expand_path(" ".join(a), t.cwd) if a else t.cwd
    if not os.path.isdir(path):
        raise CommandError(f"not a directory: {path}")
    n = Tab(path)
    n.sort, n.reverse, n.show_hidden = t.sort, t.reverse, t.show_hidden
    ex.tabs.insert(ex.ti + 1, n)
    _switch(ex, ex.ti + 1)
    return len(ex.tabs)


@command("tab_close", "", "Close the current tab.", "tabs", aliases=("tabclose",))
def c_tab_close(ex, a, o):
    if len(ex.tabs) == 1:
        raise CommandError("this is the only tab — use quit to leave")
    del ex.tabs[ex.ti]
    _switch(ex, min(ex.ti, len(ex.tabs) - 1))
    return len(ex.tabs)


@command("tab_next", "", "Switch to the next tab.", "tabs")
def c_tab_next(ex, a, o):
    _switch(ex, ex.ti + 1)
    return ex.ti + 1


@command("tab_prev", "", "Switch to the previous tab.", "tabs")
def c_tab_prev(ex, a, o):
    _switch(ex, ex.ti - 1)
    return ex.ti + 1


@command("tab", "N", "Switch to tab number N.", "tabs")
def c_tab(ex, a, o):
    need(a, 1, "tab N")
    n = to_int(a[0], "a tab number")
    if not 1 <= n <= len(ex.tabs):
        raise CommandError(f"there are {len(ex.tabs)} tab(s)")
    _switch(ex, n - 1)
    return n


# ═══ scripting helpers & misc ═══════════════════════════════════════════════
@command("echo", "TEXT...", "Show a message in the status bar and log.", "script", aliases=("say",), noopts=True)
def c_echo(ex, a, o):
    text = " ".join(a)
    ex.say(text, "info", ttl=5.0)
    return text


@command("highlight", "[PATTERN...] [--kind=info] [--ttl=2]", "Spotlight entries (a visual cue; changes nothing).", "script",
         aliases=("spotlight",))
def c_highlight(ex, a, o):
    t = ex.tab
    if a:
        ents = [e for e in t.entries if any(text_match(e.name, p) for p in a)]
    else:
        ents = [t.cur] if t.cur else []
    kind = str(o.get("kind", "info"))
    if kind not in FLASH_KINDS:
        raise CommandError(f"--kind must be one of: {', '.join(FLASH_KINDS)}")
    try:
        ttl = float(o.get("ttl", 2.0))
    except ValueError:
        raise CommandError("--ttl expects seconds")
    ex.flash([e.path for e in ents], kind, ttl)
    return len(ents)


@command("assert", "CONDITION...", "Fail unless true: exists P · missing P · dir P · file P · selected · A == B ...", "script")
def c_assert(ex, a, o):
    need(a, 1, "assert CONDITION")
    if not ex.eval_cond(a):
        raise CommandError("assertion failed: " + " ".join(a))
    return True


@command("source", "SCRIPT", "Run a script file (.tfx or .py) with live playback.", "script", aliases=("run",))
def c_source(ex, a, o):
    need(a, 1, "source SCRIPT")
    if ex.script_starter is None:
        raise CommandError("scripts cannot be started from here")
    ex.script_starter(expand_path(" ".join(a), ex.tab.cwd))
    return a[0]


@command("help", "[COMMAND]", "List commands, or explain one.", "misc", aliases=("?",), show=True)
def c_help(ex, a, o):
    if not a:
        return ex.help_lines()
    c = ex.lookup(a[0])
    out = [f"{c.name} {c.usage}".rstrip(), f"    {c.help}"]
    if c.aliases:
        out.append("    aliases: " + ", ".join(c.aliases))
    return out


@command("commands", "", "List every command name.", "misc", show=True)
def c_commands(ex, a, o):
    return sorted(REGISTRY)


@command("log", "[N]", "Show the last N log lines.", "misc", show=True)
def c_log(ex, a, o):
    n = to_int(a[0]) if a else 30
    return [f"{time.strftime('%H:%M:%S', time.localtime(ts))} {text}" for ts, _lvl, text in list(ex.events)[-n:]]


@command("state", "", "Dump the explorer state (cwd, cursor, selection, ...).", "misc", show=True)
def c_state(ex, a, o):
    return ex.state()


@command("map", "KEY COMMAND...", "Bind a key (j, ctrl-g, f5, space, ...) to a command line.", "misc", noopts=True)
def c_map(ex, a, o):
    if not a:
        return [f"{k} → {v}" for k, v in sorted(ex.keymap_user.items())] or ["(no custom keys)"]
    need(a, 2, "map KEY COMMAND...")
    ex.keymap_user[a[0].lower() if len(a[0]) > 1 else a[0]] = " ".join(a[1:])
    ex.version += 1
    return a[0]


@command("unmap", "KEY", "Remove a custom key binding.", "misc")
def c_unmap(ex, a, o):
    need(a, 1, "unmap KEY")
    ex.keymap_user.pop(a[0].lower() if len(a[0]) > 1 else a[0], None)
    return a[0]


@command("quit", "", "Leave the explorer.", "misc", aliases=("q",))
def c_quit(ex, a, o):
    ex.quit_requested = True
    return None
