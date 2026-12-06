"""Filesystem operations with progress reporting, cancellation, trash and archives."""
from __future__ import annotations

import errno
import itertools
import json
import os
import shutil
import stat
import tarfile
import time
import zipfile
from typing import Callable, Dict, Iterator, List, Optional

from .util import is_within, split_ext, unique_path

CHUNK = 1 << 20


class Cancelled(Exception):
    """The user pressed Esc during a long operation."""


class OpError(Exception):
    """Expected failure with a user-readable message."""


class Ctl:
    """Progress / cancel hook handed to long-running operations."""

    def __init__(self, progress: Optional[Callable[["Ctl"], None]] = None, total: int = 0):
        self.progress = progress
        self.total = total
        self.done = 0
        self.label = ""
        self.skipped: List[str] = []

    @property
    def frac(self) -> float:
        return min(1.0, self.done / self.total) if self.total else 0.0

    def tick(self, label: Optional[str] = None, n: int = 0) -> None:
        self.done += n
        if label:
            self.label = label
        if self.progress:
            self.progress(self)  # may raise Cancelled


# ── sizes ───────────────────────────────────────────────────────────────────
def tree_size(path: str, ctl: Optional[Ctl] = None):
    """(bytes, file count) below path, without following symlinks."""
    total = count = 0
    stack = [path]
    while stack:
        p = stack.pop()
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode):
            try:
                stack.extend(os.path.join(p, n) for n in os.listdir(p))
            except OSError:
                pass
        else:
            total += st.st_size
            count += 1
        if ctl:
            ctl.tick("measuring " + os.path.basename(path))
    return total, count


# ── copy / move / remove ────────────────────────────────────────────────────
def copy_file(src: str, dst: str, ctl: Ctl) -> None:
    try:
        with open(src, "rb") as fi, open(dst, "xb") as fo:
            while True:
                buf = fi.read(CHUNK)
                if not buf:
                    break
                fo.write(buf)
                ctl.tick(os.path.basename(src), len(buf))
            ctl.tick(os.path.basename(src))
        shutil.copystat(src, dst)
    except BaseException:
        if os.path.exists(dst):
            os.unlink(dst)
        raise


def _copy_any(src: str, dst: str, ctl: Ctl) -> None:
    st = os.lstat(src)
    if stat.S_ISLNK(st.st_mode):
        os.symlink(os.readlink(src), dst)
    elif stat.S_ISDIR(st.st_mode):
        os.mkdir(dst)
        for name in sorted(os.listdir(src)):
            _copy_any(os.path.join(src, name), os.path.join(dst, name), ctl)
        shutil.copystat(src, dst)
    elif stat.S_ISREG(st.st_mode):
        copy_file(src, dst, ctl)
    else:  # fifo, socket, device: never open these
        ctl.skipped.append(src)


def copy_item(src: str, dst: str, ctl: Optional[Ctl] = None) -> None:
    """Copy a file, symlink or whole tree to a path that does not exist yet."""
    ctl = ctl or Ctl()
    if os.path.isdir(src) and not os.path.islink(src) and is_within(dst, src):
        raise OpError("cannot copy a folder into itself")
    try:
        _copy_any(src, dst, ctl)
    except BaseException:
        if os.path.lexists(dst):
            remove_item(dst)
        raise


def remove_item(path: str) -> None:
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
    else:
        shutil.rmtree(path)


def move_item(src: str, dst: str, ctl: Optional[Ctl] = None) -> None:
    """Rename, falling back to copy+delete across devices. Never overwrites."""
    if os.path.lexists(dst):
        raise OpError(f"already exists: {os.path.basename(dst)}")
    try:
        os.rename(src, dst)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        copy_item(src, dst, ctl)
        remove_item(src)


# ── trash ───────────────────────────────────────────────────────────────────
_ids = itertools.count(1)


def protected(path: str, extra: Optional[List[str]] = None) -> bool:
    """Paths that no command may delete or trash."""
    def norm(x: str) -> str:
        return os.path.normcase(os.path.abspath(x))
    p = norm(path)
    bad = {norm(os.sep), norm(os.path.expanduser("~"))}
    bad.update(norm(x) for x in (extra or []))
    return p in bad or os.path.dirname(p) == p


class Trash:
    """A private, undoable trash: <root>/<id>/data/<name> plus <root>/<id>/info.json."""

    def __init__(self, root: str):
        self.root = root

    def contains(self, path: str) -> bool:
        return is_within(path, self.root)

    def note(self, dest: str, orig: str) -> None:
        tid_dir = os.path.dirname(os.path.dirname(dest))
        os.makedirs(tid_dir, exist_ok=True)
        with open(os.path.join(tid_dir, "info.json"), "w") as f:
            json.dump({"orig": orig, "when": time.time()}, f)

    def put(self, path: str, ctl: Optional[Ctl] = None) -> str:
        tid = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{next(_ids)}"
        data = os.path.join(self.root, tid, "data")
        os.makedirs(data)
        dest = os.path.join(data, os.path.basename(path))
        try:
            move_item(path, dest, ctl)
        except BaseException:
            shutil.rmtree(os.path.join(self.root, tid), ignore_errors=True)
            raise
        self.note(dest, os.path.abspath(path))
        return dest

    def items(self) -> List[Dict]:
        out: List[Dict] = []
        try:
            ids = sorted(os.listdir(self.root))
        except OSError:
            return out
        for tid in ids:
            d = os.path.join(self.root, tid)
            data = os.path.join(d, "data")
            try:
                names = os.listdir(data)
            except OSError:
                names = []
            if not names:  # emptied by undo -> garbage collect
                shutil.rmtree(d, ignore_errors=True)
                continue
            try:
                with open(os.path.join(d, "info.json")) as f:
                    info = json.load(f)
            except (OSError, ValueError):
                info = {}
            out.append({"id": tid, "name": names[0], "path": os.path.join(data, names[0]),
                        "orig": info.get("orig"), "when": info.get("when", 0)})
        out.reverse()  # newest first
        return out

    def restore(self, item: Dict) -> str:
        dest = item["orig"] or os.path.join(os.getcwd(), item["name"])
        dest = unique_path(dest)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        move_item(item["path"], dest)
        return dest

    def empty(self) -> int:
        n = len(self.items())
        shutil.rmtree(self.root, ignore_errors=True)
        return n


# ── archives ────────────────────────────────────────────────────────────────
_KINDS = {".zip": "zip", ".tar": "tar", ".tar.gz": "tar:gz", ".tgz": "tar:gz",
          ".tar.bz2": "tar:bz2", ".tbz2": "tar:bz2", ".tar.xz": "tar:xz", ".txz": "tar:xz"}


def archive_kind(name: str) -> Optional[str]:
    low = name.lower()
    for ext, kind in _KINDS.items():
        if low.endswith(ext):
            return kind
    return None


def archive_stem(name: str) -> str:
    low = name.lower()
    for ext in sorted(_KINDS, key=len, reverse=True):
        if low.endswith(ext):
            return name[: -len(ext)] or name
    return split_ext(name)[0]


def _walk(path: str) -> Iterator[str]:
    yield path
    if os.path.isdir(path) and not os.path.islink(path):
        for n in sorted(os.listdir(path)):
            yield from _walk(os.path.join(path, n))


def make_archive(dest: str, paths: List[str], base: str, ctl: Optional[Ctl] = None) -> None:
    ctl = ctl or Ctl()
    kind = archive_kind(dest)
    if kind is None:
        raise OpError("unknown archive type (use .zip, .tar, .tar.gz, .tar.bz2 or .tar.xz)")

    def arc(p: str) -> str:
        rel = os.path.relpath(p, base)
        return os.path.basename(p) if rel.startswith("..") else rel

    try:
        if kind == "zip":
            with zipfile.ZipFile(dest, "x", zipfile.ZIP_DEFLATED) as z:
                for top in paths:
                    for p in _walk(top):
                        try:
                            z.write(p, arc(p))
                        except (FileNotFoundError, PermissionError):
                            ctl.skipped.append(p)
                            continue
                        ctl.tick(os.path.basename(p), os.lstat(p).st_size)
        else:
            mode = "x:" + kind.partition(":")[2] if ":" in kind else "x:"
            with tarfile.open(dest, mode) as t:
                for top in paths:
                    for p in _walk(top):
                        t.add(p, arc(p), recursive=False)
                        ctl.tick(os.path.basename(p), os.lstat(p).st_size)
    except BaseException:
        if os.path.exists(dest):
            os.unlink(dest)
        raise


def _inside(root: str, member: str) -> bool:
    target = os.path.realpath(os.path.join(root, member))
    return target == root or target.startswith(root + os.sep)


def extract_archive(archive: str, dest: str, ctl: Optional[Ctl] = None) -> None:
    """Extract, refusing members that would land outside dest (zip-slip)."""
    ctl = ctl or Ctl()
    kind = archive_kind(archive)
    if kind is None:
        raise OpError("not a supported archive: " + os.path.basename(archive))
    os.makedirs(dest, exist_ok=True)
    root = os.path.realpath(dest)
    if kind == "zip":
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                if not _inside(root, info.filename):
                    raise OpError("unsafe path in archive: " + info.filename)
            for info in z.infolist():
                z.extract(info, dest)
                ctl.tick(os.path.basename(info.filename), info.file_size)
    else:
        with tarfile.open(archive) as t:
            safe = []
            for m in t.getmembers():
                if not _inside(root, m.name):
                    raise OpError("unsafe path in archive: " + m.name)
                if m.isdev() or m.isfifo():
                    ctl.skipped.append(m.name)
                    continue
                if m.issym() or m.islnk():
                    link = m.linkname if m.islnk() else os.path.join(os.path.dirname(m.name), m.linkname)
                    if not _inside(root, link):
                        ctl.skipped.append(m.name)
                        continue
                safe.append(m)
            kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            t.extractall(dest, members=safe, **kw)
            ctl.tick(os.path.basename(archive), os.path.getsize(archive))


def list_archive(path: str, limit: int = 200) -> List[str]:
    kind = archive_kind(path)
    names: List[str] = []
    if kind == "zip":
        with zipfile.ZipFile(path) as z:
            names = [i.filename for i in z.infolist()[:limit]]
    elif kind:
        with tarfile.open(path) as t:
            for i, m in enumerate(t):
                if i >= limit:
                    break
                names.append(m.name + ("/" if m.isdir() else ""))
    return names
