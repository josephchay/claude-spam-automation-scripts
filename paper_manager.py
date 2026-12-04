#!/usr/bin/env python3
"""paper_manager - keep folders of research papers tidy, and grow them.

    python paper_manager.py scan ~/papers ~/old-papers      index PDFs (incremental, safe to re-run)
    python paper_manager.py list --missing                  what still lacks a title / DOI / arXiv id
    python paper_manager.py dupes                           preview duplicates (add --apply to move extras)
    python paper_manager.py enrich                          fill titles/authors/years from arXiv + OpenAlex
    python paper_manager.py organize --dest ~/papers        preview a tidy layout (add --apply to move)
    python paper_manager.py fetch --search "graph neural network" --category cs.LG --dest ~/papers
    python paper_manager.py related --dest ~/papers         open-access papers your library cites
    python paper_manager.py export --format bibtex          BibTeX / CSV / JSON of the index
    python paper_manager.py undo                            revert the last --apply
    python paper_manager.py sync --config papers.toml       the whole pipeline, for cron / Task Scheduler

Safety: nothing is ever deleted. Duplicates are moved to <folder>/_duplicates, every move is
journaled so `undo` can reverse it, and dupes/organize only preview until you pass --apply.

Downloads come only from arXiv and from the open-access copies OpenAlex lists. arXiv is contacted
one request at a time, at most one per 3 seconds, and the script stops at the first 403. For
hundreds of arXiv PDFs use arXiv's bulk-data service instead (https://info.arxiv.org/help/bulk_data.html).
OpenAlex needs a free API key for real use: create one at https://openalex.org/settings/api and
`export OPENALEX_API_KEY=...` (without a key the daily allowance is tiny).

Optional extras improve metadata extraction: `pip install pypdf` and/or poppler's `pdftotext`.
Without them a small built-in PDF reader is used. State lives in ~/.paper_manager (override with
PAPER_MANAGER_HOME or --db). Python 3.8+, standard library only.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
import difflib
import email.utils
import hashlib
import html
import http.client
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import string
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

VERSION = "1.0"
HOME = Path(os.environ.get("PAPER_MANAGER_HOME") or "~/.paper_manager").expanduser()
SKIP_DIRS = {"_duplicates", "_unsorted", "__pycache__", "node_modules"}
DEFAULT_TEMPLATE = "{year}/{first_author}_{year}_{title}"
TEMPLATE_FIELDS = {"year", "first_author", "title", "doi", "arxiv", "venue"}
MAX_ARXIV_PER_RUN = 100

log = logging.getLogger("paper_manager")


def die(msg):
    raise SystemExit(f"error: {msg}")


# ----------------------------------------------------------------------------- identifiers & text

def norm_doi(s):
    """Canonical lowercase DOI (no URL prefix, no trailing punctuation) or None."""
    if not s:
        return None
    s = re.sub(r"^\s*(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", s.strip(), flags=re.I)
    s = s.rstrip(".,;:)]}>\"'").lower()
    return s if re.fullmatch(r"10\.\d{4,9}/\S+", s) else None


_NEW_ID = r"\d{4}\.\d{4,5}"
_OLD_ID = r"[A-Za-z\-]+(?:\.[A-Za-z]{2})?/\d{7}"
_ID_FULL = re.compile(
    rf"\s*(?:arxiv\s*[:\-_ ]\s*|https?://(?:export\.)?arxiv\.org/(?:abs|pdf)/)?({_NEW_ID}|{_OLD_ID})(?:v(\d+))?(?:\.pdf)?\s*",
    re.I)
ARXIV_STAMP = re.compile(rf"arXiv:\s*({_NEW_ID}|{_OLD_ID})(?:v(\d+))?\s*\[", re.I)


def _valid_new_id(i):
    yy, mm, num = int(i[:2]), int(i[2:4]), i.split(".")[1]
    return 1 <= mm <= 12 and yy >= 7 and len(num) == (4 if (yy, mm) < (15, 1) else 5)


def parse_arxiv_id(s):
    """'arXiv:2301.12345v2', an arxiv.org URL or a bare id -> ('2301.12345', 2); else None."""
    m = _ID_FULL.fullmatch(s or "")
    if not m or ("/" not in m.group(1) and not _valid_new_id(m.group(1))):
        return None
    return m.group(1), (int(m.group(2)) if m.group(2) else None)


def norm_title(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def similar(a, b):
    return difflib.SequenceMatcher(None, norm_title(a), norm_title(b)).ratio()


def last_name(author):
    a = (author or "").strip()
    if "," in a:
        return a.split(",")[0].strip()
    return a.split()[-1] if a.split() else ""


def split_authors(s):
    """Split a PDF-metadata author string ('A B; C D', 'A B and C D', 'Smith, J.') into names."""
    s = (s or "").strip()
    if not s:
        return []
    if ";" in s:
        parts = s.split(";")
    elif re.search(r"\sand\s|&", s):
        parts = []
        for chunk in re.split(r"\s+and\s+|\s*&\s*", s):
            bits = chunk.split(",")
            parts += bits if len(bits) > 1 and all(len(b.split()) >= 2 for b in bits) else [chunk]
    elif "," in s and all(len(p.split()) >= 2 for p in s.split(",")):
        parts = s.split(",")
    else:
        parts = [s]
    return [re.sub(r"\s+", " ", p).strip() for p in parts if p.strip()]


# ----------------------------------------------------------------------------- file names

_WIN_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}


def safe_part(s, max_bytes=150):
    """One path component that is valid on Windows/macOS/Linux and never escapes its folder."""
    s = unicodedata.normalize("NFC", s or "")
    s = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    if len(s.encode("utf-8")) > max_bytes:
        while len(s.encode("utf-8")) > max_bytes:
            s = s[:-1]
        cut = s.rsplit(" ", 1)[0]
        s = cut if len(cut) >= len(s) * 0.6 else s
        s = s.rstrip(" .-_,;:")
    if s.split(".")[0].lower() in _WIN_RESERVED:
        s = "_" + s
    return s or "untitled"


def check_template(t):
    parts = t.replace("\\", "/").split("/")
    if t.startswith(("/", "\\")) or ".." in parts or "" in parts:
        die(f"bad template {t!r}: use relative folders like '{{year}}/{{first_author}}_{{title}}'")
    names = {f for _, f, _, _ in string.Formatter().parse(t) if f}
    if names - TEMPLATE_FIELDS:
        die(f"unknown field(s) {sorted(names - TEMPLATE_FIELDS)} in template; allowed: {sorted(TEMPLATE_FIELDS)}")
    return t


def render_template(template, meta):
    """Relative Path (ending in .pdf) for a paper; meta needs title/authors/year/doi/arxiv_id/venue."""
    authors = meta.get("authors") or []
    fields = {
        "year": str(meta.get("year") or "undated"),
        "first_author": safe_part(last_name(authors[0]), 40) if authors else "Unknown",
        "title": safe_part(meta.get("title") or "", 100),
        "doi": safe_part((meta.get("doi") or "").replace("/", "_"), 60),
        "arxiv": safe_part((meta.get("arxiv_id") or "").replace("/", "_"), 30),
        "venue": safe_part(meta.get("venue") or "", 40),
    }
    parts = [safe_part(p.format(**fields), 180) for p in template.replace("\\", "/").split("/")]
    parts[-1] = safe_part(parts[-1], 180) + ".pdf"
    return Path(*parts)


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def clip(s, w):
    s = "" if s is None else str(s)
    return s if len(s) <= w else s[: max(w - 1, 1)] + "…"


def table(rows, headers, maxw=60):
    rows = [["" if c is None else str(c) for c in r] for r in rows]
    widths = [min(maxw, max([len(h)] + [len(r[i]) for r in rows])) for i, h in enumerate(headers)]
    for r in [headers] + rows:
        print("  ".join(clip(c, w).ljust(w) for c, w in zip(r, widths)).rstrip())


# ----------------------------------------------------------------------------- HTTP

class HttpError(Exception):
    def __init__(self, status, url, msg=""):
        super().__init__(f"HTTP {status}: {msg} ({url.split('?')[0]})" if status else f"{msg} ({url.split('?')[0]})")
        self.status, self.url = status, url


class BudgetExhausted(HttpError):
    pass


class AccessDenied(HttpError):
    pass


def _build_opener():
    """http/https only (no file:, ftp:, data:), honours HTTPS_PROXY and the system CA settings."""
    d = urllib.request.OpenerDirector()
    for h in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(), urllib.request.HTTPHandler(),
              urllib.request.HTTPSHandler(), urllib.request.HTTPDefaultErrorHandler(),
              urllib.request.HTTPRedirectHandler(), urllib.request.HTTPErrorProcessor()):
        d.add_handler(h)
    return d


class Http:
    """Sequential, polite client: per-host spacing, retry/backoff, size limits, PDF validation.

    arXiv hosts share one 3-second budget (their terms: one request every 3 s, one connection),
    and a 403 from arXiv blocks all further arXiv requests in this run.
    """
    GAPS = {"arxiv": 3.0, "api.openalex.org": 0.15}
    DEFAULT_GAP = 1.0

    def __init__(self, contact=None, openalex_key=None, retries=4, timeout=30, opener=None,
                 sleep=time.sleep, clock=time.monotonic, wall=time.time, stamp_dir=None):
        self.ua = f"paper_manager/{VERSION}" + (f" (mailto:{contact})" if contact else "")
        self.key, self.retries, self.timeout = openalex_key, retries, timeout
        self._opener = opener or _build_opener()
        self._sleep, self._clock, self._wall = sleep, clock, wall
        # arXiv's limit is per client, not per process: remember the last request time across runs
        self._stamp = Path(stamp_dir if stamp_dir is not None else HOME) / "arxiv.last"
        self._last, self._blocked, self._down = {}, set(), set()
        self.oa_cost, self._warned_keyless = 0.0, False

    @staticmethod
    def group(url):
        host = urllib.parse.urlparse(url).hostname or ""
        return "arxiv" if host == "arxiv.org" or host.endswith(".arxiv.org") else host

    def _mark(self, grp):
        self._last[grp] = self._clock()
        if grp == "arxiv":
            try:
                self._stamp.parent.mkdir(parents=True, exist_ok=True)
                self._stamp.write_text(repr(self._wall()))
            except OSError:
                pass

    def _throttle(self, grp):
        gap = self.GAPS.get(grp, self.DEFAULT_GAP)
        wait = self._last.get(grp, -1e9) + gap - self._clock()
        if grp == "arxiv":
            try:
                wait = max(wait, min(float(self._stamp.read_text()) + gap - self._wall(), gap))
            except (OSError, ValueError):
                pass
        if wait > 0:
            self._sleep(wait)
        self._mark(grp)

    @staticmethod
    def _retry_after(headers):
        v = (headers.get("Retry-After") if headers else None) or ""
        try:
            return min(float(v), 120.0)
        except ValueError:
            pass
        try:
            when = email.utils.parsedate_to_datetime(v)
            return max(0.0, min((when - dt.datetime.now(when.tzinfo)).total_seconds(), 120.0))
        except Exception:
            return None

    @staticmethod
    def _budget_gone(headers, body):
        rem = (headers.get("X-RateLimit-Remaining") or "").strip() if headers else ""
        return rem in ("0", "0.0") or b"not_enough_credits" in body or b"budget" in body.lower()

    def _open(self, url, accept):
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HttpError(0, url, "unsupported URL")
        grp = self.group(url)
        if grp in self._blocked:
            raise AccessDenied(403, url, "access was denied earlier in this run; not trying again")
        if grp in self._down:
            raise HttpError(0, url, f"skipped: {grp} kept failing earlier in this run")
        req = urllib.request.Request(url, headers={"User-Agent": self.ua, "Accept": accept})
        if parsed.hostname == "api.openalex.org":
            if self.key:
                req.add_unredirected_header("Authorization", "Bearer " + self.key)
            elif not self._warned_keyless:
                self._warned_keyless = True
                log.warning("OPENALEX_API_KEY is not set: the keyless OpenAlex allowance is tiny. "
                            "Get a free key at https://openalex.org/settings/api")
        base = 5.0 if grp == "arxiv" else 2.0
        err = "unknown error"
        for attempt in range(self.retries + 1):
            self._throttle(grp)
            try:
                return self._opener.open(req, timeout=self.timeout)
            except urllib.error.HTTPError as e:
                try:
                    body = e.read(2000)
                except Exception:
                    body = b""
                finally:
                    e.close()
                code = e.code
                if code == 403 and grp == "arxiv":
                    self._blocked.add(grp)
                    raise AccessDenied(code, url, "arXiv denied access; stopping all arXiv requests for this run")
                if code == 429 and grp == "api.openalex.org" and self._budget_gone(e.headers, body):
                    raise BudgetExhausted(code, url, "OpenAlex daily budget used up (resets 00:00 UTC); "
                                                     "a free key gives 10x more: https://openalex.org/settings/api")
                if code == 429 or 500 <= code < 600:
                    err, delay = f"HTTP {code}", self._retry_after(e.headers) or base * 2 ** attempt
                else:
                    raise HttpError(code, url, body[:200].decode("utf-8", "replace").strip())
            except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                err, delay = str(getattr(e, "reason", None) or e), base * 2 ** attempt
            if attempt == self.retries:
                break
            log.warning("%s: %s; retry %d/%d in %.0fs", url.split("?")[0], err, attempt + 1, self.retries, delay)
            self._sleep(delay)
        self._down.add(grp)  # don't make every later request wait through the whole retry cycle again
        raise HttpError(0, url, f"gave up after {self.retries + 1} attempts ({err})")

    def get(self, url, accept="*/*", max_bytes=25_000_000):
        grp = self.group(url)
        resp = self._open(url, accept)
        try:
            data = resp.read(max_bytes + 1)
        except (OSError, http.client.HTTPException) as e:
            raise HttpError(0, url, f"read failed: {e}")
        finally:
            resp.close()
            self._mark(grp)
        if len(data) > max_bytes:
            raise HttpError(0, url, "response too large")
        if grp == "api.openalex.org":
            self._note_openalex_cost(data)
        return data

    def get_json(self, url):
        data = self.get(url, "application/json")
        try:
            return json.loads(data)
        except ValueError:
            raise HttpError(0, url, "response was not JSON")

    def _note_openalex_cost(self, data):
        try:
            self.oa_cost += float((json.loads(data).get("meta") or {}).get("cost_usd") or 0)
        except Exception:
            pass

    def download(self, url, dest, max_bytes):
        """Stream a PDF to `dest`; delete it and raise HttpError unless it is a complete PDF."""
        grp = self.group(url)
        resp = self._open(url, "application/pdf,*/*;q=0.5")
        size, first = 0, True
        try:
            if "text/html" in (resp.headers.get("Content-Type") or "").lower():
                raise HttpError(0, url, "got a web page, not a PDF (landing page or paywall)")
            expected = (resp.headers.get("Content-Length") or "").strip()
            with open(dest, "wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    if first:
                        first = False
                        if b"%PDF-" not in chunk[:1024]:
                            raise HttpError(0, url, "response is not a PDF")
                    size += len(chunk)
                    if size > max_bytes:
                        raise HttpError(0, url, f"larger than the {max_bytes // 2 ** 20} MB limit")
                    fh.write(chunk)
            if expected.isdigit() and int(expected) != size:
                raise HttpError(0, url, "incomplete download")
            if size < 1024:
                raise HttpError(0, url, "response too small to be a paper")
            with open(dest, "rb") as fh:
                fh.seek(max(0, size - 4096))
                if b"%%EOF" not in fh.read():
                    raise HttpError(0, url, "truncated PDF (no %%EOF marker)")
        except (OSError, http.client.HTTPException) as e:
            Path(dest).unlink(missing_ok=True)
            raise HttpError(0, url, f"download failed: {e}")
        except BaseException:
            Path(dest).unlink(missing_ok=True)
            raise
        finally:
            resp.close()
            self._mark(grp)
        return size


def make_http(cfg):
    return Http(contact=os.environ.get("PAPERS_CONTACT_EMAIL") or cfg.get("contact_email"),
                openalex_key=os.environ.get("OPENALEX_API_KEY") or cfg.get("openalex_api_key"))


# ----------------------------------------------------------------------------- config & locking

def load_config(path=None):
    p = Path(path).expanduser() if path else next((c for c in (HOME / "config.toml", HOME / "config.json") if c.exists()), None)
    if p is None:
        return {}
    if not p.exists():
        die(f"config file not found: {p}")
    try:
        if p.suffix.lower() == ".toml":
            try:
                import tomllib
            except ImportError:
                die("TOML config needs Python 3.11+; use a .json config instead")
            return tomllib.loads(p.read_text(encoding="utf-8"))
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        die(f"cannot read config {p}: {e}")


def _pid_alive(pid):
    if os.name == "nt":  # os.kill would terminate the process on Windows
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


@contextlib.contextmanager
def run_lock(name="network"):
    """Only one network-using run at a time (arXiv allows a single connection)."""
    HOME.mkdir(parents=True, exist_ok=True)
    path = HOME / f"{name}.lock"
    for attempt in (1, 2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                pid = int(path.read_text().strip() or 0)
                age = time.time() - path.stat().st_mtime
            except (OSError, ValueError):
                pid, age = 0, 1e9
            alive = _pid_alive(pid) if pid else False
            if alive is None:
                alive = age < 6 * 3600
            if alive or attempt == 2:
                die(f"another paper_manager run is active (lock {path}); if it crashed, delete that file")
            path.unlink(missing_ok=True)
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


# ----------------------------------------------------------------------------- PDF reading
# Layers: pdftotext (poppler) -> pypdf -> a small built-in reader. Each one is optional.

_NUM = re.compile(rb"[-+]?(?:\d+\.?\d*|\.\d+)")
_NAME = re.compile(rb"/[^\s/<>\[\]()%]*")
_OP = re.compile(rb"[A-Za-z'\"*]+")
_ESC = {ord("n"): b"\n", ord("r"): b"\r", ord("t"): b"\t", ord("b"): b"\b", ord("f"): b"\f"}
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>{}|\\^`\[\]]+)")


def _decode_pdf_text(raw):
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", "replace")
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", "replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "replace")
    return raw.decode("latin-1")


def _pdf_literal(buf, i):
    """buf[i] == '(' -> (raw bytes, index after the closing paren)."""
    out, depth, n = bytearray(), 0, len(buf)
    while i < n:
        c = buf[i]
        if c == 0x5C:  # backslash escape
            i += 1
            if i >= n:
                break
            c = buf[i]
            if c in _ESC:
                out += _ESC[c]
                i += 1
            elif 0x30 <= c <= 0x37:
                j, val = i, 0
                while j < n and j < i + 3 and 0x30 <= buf[j] <= 0x37:
                    val, j = val * 8 + buf[j] - 0x30, j + 1
                out.append(val & 0xFF)
                i = j
            elif c in (0x0D, 0x0A):  # line continuation
                i += 1
                if c == 0x0D and i < n and buf[i] == 0x0A:
                    i += 1
            else:
                out.append(c)
                i += 1
            continue
        if c == 0x28:
            depth += 1
            if depth > 1:
                out.append(c)
        elif c == 0x29:
            depth -= 1
            if depth == 0:
                return bytes(out), i + 1
            out.append(c)
        else:
            out.append(c)
        i += 1
    return bytes(out), n


def _pdf_hex(buf, i):
    j = buf.find(b">", i)
    j = len(buf) if j < 0 else j
    digits = re.sub(rb"[^0-9A-Fa-f]", b"", buf[i + 1:j])
    if len(digits) % 2:
        digits += b"0"
    return bytes.fromhex(digits.decode()), j + 1


def _pdf_array(buf, i):
    items, i, n = [], i + 1, len(buf)
    while i < n and buf[i] != 0x5D:
        c = buf[i]
        if c == 0x28:
            raw, i = _pdf_literal(buf, i)
            items.append(raw)
        elif c == 0x3C and buf[i + 1:i + 2] != b"<":
            raw, i = _pdf_hex(buf, i)
            items.append(raw)
        else:
            m = _NUM.match(buf, i)
            if m:
                items.append(float(m.group(0)))
                i = m.end()
            else:
                i += 1
    return items, i + 1


def _show(raw):
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", raw.decode("latin-1"))


def _content_text(buf, budget):
    """Text of one page-content stream: Tj/TJ/'/" strings, new line on vertical moves."""
    out, line, stack = [], [], []
    last_y, total, i, n = None, 0, 0, len(buf)

    def flush():
        s = "".join(line).strip()
        line.clear()
        if s:
            out.append(s)

    while i < n and total < budget:
        c = buf[i]
        if c in b" \t\r\n\x0c\x00":
            i += 1
        elif c == 0x28:
            raw, i = _pdf_literal(buf, i)
            stack.append(raw)
        elif c == 0x3C:
            if buf[i + 1:i + 2] == b"<":
                i += 2
            else:
                raw, i = _pdf_hex(buf, i)
                stack.append(raw)
        elif c == 0x5B:
            arr, i = _pdf_array(buf, i)
            stack.append(arr)
        elif c == 0x2F:
            i = _NAME.match(buf, i).end()
            stack.append(None)
        elif c == 0x25:
            j = buf.find(b"\n", i)
            i = n if j < 0 else j + 1
        else:
            m = _NUM.match(buf, i)
            if m:
                stack.append(float(m.group(0)))
                i = m.end()
                continue
            m = _OP.match(buf, i)
            if not m:
                i += 1
                continue
            op, i = m.group(0), m.end()
            top = stack[-1] if stack else None
            if op in (b"Tj", b"'", b'"') and isinstance(top, bytes):
                if op != b"Tj":
                    flush()
                line.append(_show(top))
                total += len(top)
            elif op == b"TJ" and isinstance(top, list):
                for it in top:
                    if isinstance(it, bytes):
                        line.append(_show(it))
                        total += len(it)
                    elif it < -180:
                        line.append(" ")
            elif op in (b"Td", b"TD") and len(stack) >= 2 and all(isinstance(x, float) for x in stack[-2:]):
                flush() if abs(stack[-1]) > 0.5 else line.append(" ")
            elif op == b"Tm" and len(stack) >= 6 and isinstance(top, float):
                flush() if last_y is None or abs(top - last_y) > 1.0 else line.append(" ")
                last_y = top
            elif op in (b"T*", b"ET"):
                flush()
            stack.clear()
    flush()
    return "\n".join(out)


def _looks_like_text(s):
    s = s.strip()
    if len(s) < 40:
        return False
    ok = sum(ch.isalnum() or ch in " \n.,;:()-'\"/" for ch in s)
    return ok / len(s) > 0.85 and sum(ch.isalpha() for ch in s) / len(s) > 0.5


_SKIP_STREAM = (b"/Image", b"/FontFile", b"/ObjStm", b"/XRef", b"/Metadata", b"/Length1", b"/DCTDecode",
                b"/JPXDecode", b"/CCITT", b"/JBIG2")


def _stdlib_text(data, limit=6000):
    """Best-effort text of the first pages: Flate/plain content streams with simple fonts only."""
    texts, total, pos = [], 0, 0
    while total < limit:
        k = data.find(b"stream", pos)
        if k < 0:
            break
        pos = k + 6
        if data[k - 3:k] == b"end":
            continue
        s = k + 6
        s += 2 if data[s:s + 2] == b"\r\n" else 1 if data[s:s + 1] in (b"\n", b"\r") else 0
        e = data.find(b"endstream", s)
        if e < 0:
            break
        pos = e + 9
        head = data[max(0, k - 600):k].rsplit(b"obj", 1)[-1]
        raw = data[s:e]
        if any(t in head for t in _SKIP_STREAM) or len(raw) > 3_000_000:
            continue
        if b"/FlateDecode" in head:
            try:
                raw = zlib.decompressobj().decompress(raw, 4_000_000)
            except zlib.error:
                continue
        elif b"/Filter" in head:
            continue
        if b"BT" not in raw or b"ET" not in raw:
            continue
        t = _content_text(raw, limit - total)
        if t:
            texts.append(t)
            total += len(t)
    text = "\n".join(texts)
    return text if _looks_like_text(text) else ""


def _info_dict(data):
    """Title/Author/Subject/Keywords of the Info object the (last) trailer points to."""
    refs = re.findall(rb"/Info\s+(\d+)\s+(\d+)\s+R", data)
    if not refs:
        return {}
    num, gen = refs[-1]
    objs = list(re.finditer(rb"(?<![0-9])" + num + rb"\s+" + gen + rb"\s+obj\b", data))
    if not objs:
        return {}
    start = objs[-1].end()
    end = data.find(b"endobj", start)
    body = data[start:end if end > 0 else start + 20000]
    out = {}
    for m in re.finditer(rb"/(Title|Author|Subject|Keywords)\s*([(<])", body):
        pos = m.end() - 1
        raw, _ = _pdf_literal(body, pos) if m.group(2) == b"(" else _pdf_hex(body, pos)
        out[m.group(1).decode()] = _decode_pdf_text(raw).strip()
    return out


def _xmp(data):
    m = re.search(rb"<x:xmpmeta.*?</x:xmpmeta>", data, re.S)
    if not m:
        return {}
    x = m.group(0).decode("utf-8", "replace")

    def li(block):
        return [html.unescape(re.sub(r"<[^>]+>", "", v)).strip() for v in re.findall(r"<rdf:li[^>]*>(.*?)</rdf:li>", block, re.S)]

    title = re.search(r"<dc:title>(.*?)</dc:title>", x, re.S)
    creators = re.search(r"<dc:creator>(.*?)</dc:creator>", x, re.S)
    doi = DOI_RE.search(html.unescape(x))
    return {"title": (li(title.group(1)) or [None])[0] if title else None,
            "authors": li(creators.group(1)) if creators else [],
            "doi": norm_doi(doi.group(1)) if doi else None}


def _pdftotext(path, pages=2):
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-q", "-l", str(pages), "-enc", "UTF-8", str(path), "-"],
                           capture_output=True, timeout=45)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def _pypdf(path, want_text=True, pages=2):
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    try:
        r = PdfReader(str(path))
        if r.is_encrypted:
            r.decrypt("")
        md = r.metadata
        info = {"Title": md.title, "Author": md.author, "Subject": md.subject} if md else {}
        text = "\f".join((r.pages[i].extract_text() or "") for i in range(min(pages, len(r.pages)))) if want_text else ""
        return text, {k: str(v) for k, v in info.items() if v}
    except Exception as e:  # pypdf raises many kinds of errors on damaged files
        log.debug("pypdf failed on %s: %s", path, e)
        return None


def _read_head_tail(path):
    size = path.stat().st_size
    with open(path, "rb") as fh:
        if size <= 36 << 20:
            return fh.read()
        head = fh.read(32 << 20)
        fh.seek(size - (4 << 20))
        return head + fh.read()


_BAD_TITLE = re.compile(r"^(?:microsoft word|untitled|document\d*|<unknown>|none|title)\b|\.(?:docx?|tex|pdf|dvi|ps|indd|qxd)\b", re.I)
_NOISE = re.compile(r"arxiv|preprint|submitted|under review|accepted|published|proceedings|conference|workshop|journal|"
                    r"transactions|vol\.|volume|issn|isbn|copyright|©|license|http|www\.|@|doi|^page \d|^\d+$|"
                    r"^(?:january|february|march|april|may|june|july|august|september|october|november|december)\b", re.I)
_AFFIL = re.compile(r"universit|institut|department|laborator|school of|college|corporation|\binc\b|\bltd\b|\bgmbh\b", re.I)
_JUNK_AUTHORS = {"administrator", "admin", "user", "unknown", "owner", "author", "pc", "microsoft", "default"}


def sane_title(t):
    t = re.sub(r"\s+", " ", t or "").strip()
    if not (8 <= len(t) <= 300) or _BAD_TITLE.search(t) or len(t.split()) < 2 or ("_" in t and " " not in t):
        return None
    return t


def _title_like(line):
    return (4 <= len(line) <= 150 and not line.endswith(".") and line.count(",") <= 1 and not _AFFIL.search(line)
            and not re.match(r"^\W*[\d∗*†‡]", line) and sum(c.isalpha() for c in line) / len(line) >= 0.7)


_NAME_TOKEN = re.compile(r"^(?:[A-Z][\w'’\-]*\.?|van|von|de|der|den|la|le|da|di|bin|ibn|al)$")


def _author_like(line):
    """'Alice Smith, Bob Jones' / 'Carol White*' -> True (every piece is 2-4 capitalised name tokens)."""
    pieces = [p.strip() for p in re.split(r",|\band\b|&", line) if p.strip()]
    for p in pieces:
        toks = p.split()
        if not 2 <= len(toks) <= 4 or not all(_NAME_TOKEN.match(t.strip("∗*†‡0123456789")) for t in toks):
            return False
    return bool(pieces)


def guess_title(page1):
    """Heuristic: the first run (max 3) of title-looking lines at the top of page 1."""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in page1.splitlines()]
    run = []
    for ln in [x for x in lines if x][:40]:
        if ln.lower().startswith(("abstract", "keywords")):
            break
        if run and _author_like(ln):
            break
        if _NOISE.search(ln) or not _title_like(ln):
            if run:
                break
            continue
        run.append(ln)
        if len(run) == 3:
            break
    title = ""
    for ln in run:
        title = title[:-1] + ln if title.endswith("-") and ln[:1].islower() else (title + " " + ln).strip()
    return sane_title(title)


def year_from_arxiv_id(i):
    yy = int(i[:2]) if "/" not in i else int(i.split("/")[1][:2])
    return 1900 + yy if "/" in i and yy >= 91 else 2000 + yy


def guess_year(page1):
    m = re.search(r"(?:©|\(c\)|copyright|published|accepted|received|submitted)\D{0,40}?((?:19[5-9]|20[0-3])\d)", page1, re.I)
    year = int(m.group(1)) if m else None
    return year if year and year <= dt.date.today().year + 1 else None


def read_pdf(path):
    """Metadata dict for one PDF: title, authors, year, doi, arxiv_id, arxiv_ver, title_src, status."""
    path = Path(path)
    res = dict(title=None, authors=[], year=None, doi=None, arxiv_id=None, arxiv_ver=None, venue=None,
               title_src=None, status="ok")
    try:
        data = _read_head_tail(path)
    except OSError as e:
        log.debug("cannot read %s: %s", path, e)
        res["status"] = "unreadable"
        return res
    if b"%PDF-" not in data[:1024]:
        res["status"] = "unreadable"
    encrypted = b"/Encrypt" in data[-8192:]
    info = {} if encrypted else _info_dict(data)
    xmp = {} if encrypted else _xmp(data)
    text = _pdftotext(path) or ""
    pyinfo = {}
    if res["status"] == "ok" and (not text.strip() or not (info or xmp)):
        got = _pypdf(path, want_text=not text.strip())
        if got:
            text, pyinfo = text or got[0], got[1]
    if not text.strip() and not encrypted and res["status"] == "ok":
        text = _stdlib_text(data)
    info = {k: v for k, v in {**pyinfo, **info}.items() if v}
    if encrypted and not text.strip() and not info:
        res["status"] = "encrypted"
    page1 = text.split("\f")[0] if text else ""

    title = sane_title(info.get("Title") or xmp.get("title"))
    if title:
        res["title"], res["title_src"] = title, "pdfmeta"
    elif page1 and (g := guess_title(page1)):
        res["title"], res["title_src"] = g, "text"
    authors = split_authors(info.get("Author")) or xmp.get("authors") or []
    res["authors"] = [] if any(a.lower() in _JUNK_AUTHORS for a in authors) else authors

    doi = xmp.get("doi") or norm_doi(next(iter(DOI_RE.findall(info.get("Subject", "") + " " + info.get("Keywords", ""))), ""))
    if not doi and page1:
        found = DOI_RE.findall(page1)
        labelled = [d for d in found if re.search(r"doi\W{0,4}$", page1[max(0, page1.find(d) - 8):page1.find(d)], re.I)]
        doi = norm_doi((labelled or found or [None])[0])
    res["doi"] = doi

    stamp = ARXIV_STAMP.search(text[:6000]) if text else None
    aid = (stamp.group(1), int(stamp.group(2)) if stamp.group(2) else None) if stamp else None
    aid = aid or parse_arxiv_id(path.stem)
    if not aid and doi and doi.startswith("10.48550/arxiv."):
        aid = parse_arxiv_id(doi[len("10.48550/arxiv."):])
    if aid:
        res["arxiv_id"], res["arxiv_ver"] = aid
        res["year"] = year_from_arxiv_id(aid[0])
    else:
        res["year"] = guess_year(page1) if page1 else None
    return res


# ----------------------------------------------------------------------------- index (SQLite)

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
  path TEXT PRIMARY KEY, root TEXT NOT NULL, size INTEGER, mtime REAL, sha256 TEXT,
  title TEXT, authors TEXT, year INTEGER, doi TEXT, arxiv_id TEXT, arxiv_ver INTEGER,
  openalex_id TEXT, venue TEXT, title_src TEXT, status TEXT DEFAULT 'ok', enriched INTEGER DEFAULT 0,
  scanned_at REAL);
CREATE INDEX IF NOT EXISTS papers_sha ON papers(sha256);
CREATE INDEX IF NOT EXISTS papers_doi ON papers(doi);
CREATE INDEX IF NOT EXISTS papers_arxiv ON papers(arxiv_id);
CREATE TABLE IF NOT EXISTS roots (path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS downloads (key TEXT PRIMARY KEY, path TEXT, url TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS journal (id INTEGER PRIMARY KEY AUTOINCREMENT, batch INTEGER NOT NULL, ts REAL,
  op TEXT, src TEXT, dst TEXT, undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, body TEXT, ts REAL);
"""
META_COLS = ("title", "authors", "year", "doi", "arxiv_id", "arxiv_ver", "openalex_id", "venue", "title_src",
             "status", "enriched")
ALL_COLS = ("path", "root", "size", "mtime", "sha256", "scanned_at") + META_COLS
RELIABLE = ("pdfmeta", "arxiv", "openalex")  # title sources we trust for naming files


def open_db(path=None):
    path = Path(path).expanduser() if path else HOME / "index.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path))
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def put_row(db, row):
    r = {c: row.get(c) for c in ALL_COLS}
    r["enriched"], r["status"] = r["enriched"] or 0, r["status"] or "ok"
    db.execute(f"INSERT OR REPLACE INTO papers ({','.join(ALL_COLS)}) VALUES ({','.join(':' + c for c in ALL_COLS)})", r)


def update_meta(db, path, **fields):
    if "authors" in fields and not isinstance(fields["authors"], str):
        fields["authors"] = json.dumps(fields["authors"])
    sets = ", ".join(f"{k}=:{k}" for k in fields)  # column names come from our own code
    db.execute(f"UPDATE papers SET {sets} WHERE path=:_path", {**fields, "_path": path})


def row_meta(r):
    d = dict(r)
    try:
        d["authors"] = json.loads(d.get("authors") or "[]")
    except ValueError:
        d["authors"] = []
    return d


def short(p):
    p, home = str(p), str(Path.home())
    return "~" + p[len(home):] if p.startswith(home + os.sep) else p


def resolve_roots(db, cfg, folders):
    """Absolute existing folders to work on: CLI folders, else config 'folders', else previously scanned ones."""
    given = list(folders or cfg.get("folders") or []) or [r["path"] for r in db.execute("SELECT path FROM roots ORDER BY rowid")]
    if not given:
        die("no folders given: pass FOLDER arguments or set 'folders' in the config file")
    roots = []
    for f in given:
        p = Path(f).expanduser().resolve()
        if not p.is_dir():
            die(f"not a folder: {p}")
        if str(p) not in roots:
            roots.append(str(p))
    return [r for r in roots if not any(r != o and r.startswith(o + os.sep) for o in roots)]  # drop nested folders


def rows_for(db, roots):
    seen, out = set(), []
    for r in roots:
        prefix = r.rstrip(os.sep) + os.sep
        for row in db.execute("SELECT * FROM papers WHERE substr(path, 1, ?) = ? ORDER BY path", (len(prefix), prefix)):
            if row["path"] not in seen:
                seen.add(row["path"])
                out.append(row)
    return out


def iter_pdfs(root):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for fn in sorted(filenames):
            p = os.path.join(dirpath, fn)
            if fn.lower().endswith(".pdf") and not fn.startswith(".") and not os.path.islink(p):
                yield p


def scan(db, roots, force=False):
    """Incremental index of every PDF under roots. Unchanged files (size+mtime) are skipped."""
    stats = dict(new=0, changed=0, unchanged=0, removed=0, unreadable=0)
    for root in roots:
        db.execute("INSERT OR IGNORE INTO roots(path) VALUES (?)", (root,))
        seen = set()
        for p in iter_pdfs(root):
            seen.add(p)
            try:
                st = os.stat(p)
                row = db.execute("SELECT * FROM papers WHERE path=?", (p,)).fetchone()
                if row and not force and row["size"] == st.st_size and abs(row["mtime"] - st.st_mtime) < 0.01:
                    stats["unchanged"] += 1
                    continue
                digest = sha256_file(p)
            except OSError as e:
                log.warning("skipping %s: %s", p, e)
                continue
            if row and row["sha256"] == digest and not force:
                db.execute("UPDATE papers SET size=?, mtime=?, root=? WHERE path=?", (st.st_size, st.st_mtime, root, p))
                stats["unchanged"] += 1
                continue
            twin = None if force else db.execute(
                "SELECT * FROM papers WHERE sha256=? AND path!=? AND status='ok' LIMIT 1", (digest, p)).fetchone()
            if twin:  # same bytes already indexed (a copy or a moved file): reuse its metadata
                new = {c: twin[c] for c in META_COLS}
            else:
                m = read_pdf(p)
                new = dict(title=m["title"], authors=json.dumps(m["authors"]), year=m["year"], doi=m["doi"],
                           arxiv_id=m["arxiv_id"], arxiv_ver=m["arxiv_ver"], venue=m["venue"],
                           title_src=m["title_src"], status=m["status"], enriched=0)
            put_row(db, dict(new, path=p, root=root, size=st.st_size, mtime=st.st_mtime, sha256=digest,
                             scanned_at=time.time()))
            stats["changed" if row else "new"] += 1
            stats["unreadable"] += new["status"] != "ok"
            if (stats["new"] + stats["changed"]) % 100 == 0:
                log.info("  ... %d files indexed", stats["new"] + stats["changed"])
        prefix = root + os.sep
        for (p,) in db.execute("SELECT path FROM papers WHERE substr(path, 1, ?) = ?", (len(prefix), prefix)).fetchall():
            if p not in seen:
                db.execute("DELETE FROM papers WHERE path=?", (p,))
                stats["removed"] += 1
    db.commit()
    return stats


def ensure_scanned(db, roots):
    s = scan(db, roots)
    if s["new"] or s["changed"] or s["removed"]:
        log.info("index updated: %d new, %d changed, %d removed", s["new"], s["changed"], s["removed"])


def run_scan(db, roots, force=False):
    s = scan(db, roots, force)
    print(f"{s['new'] + s['changed'] + s['unchanged']} PDFs in {len(roots)} folder(s): {s['new']} new, {s['changed']} changed, "
          f"{s['unchanged']} unchanged, {s['removed']} removed from index"
          + (f"; {s['unreadable']} unreadable or encrypted" if s["unreadable"] else ""))


def run_list(db, roots, missing=False, grep=None):
    ensure_scanned(db, roots)
    rows = [row_meta(r) for r in rows_for(db, roots)]
    if grep:
        g = grep.lower()
        rows = [m for m in rows if g in " ".join([m["title"] or "", " ".join(m["authors"]), m["path"], m["doi"] or "",
                                                  m["arxiv_id"] or ""]).lower()]
    if missing:
        rows = [m for m in rows if m["status"] != "ok" or m["title_src"] not in RELIABLE or not m["year"] or not m["authors"]]
    table([(m["year"] or "", last_name(m["authors"][0]) if m["authors"] else "", m["title"] or "(no title)",
            m["doi"] or m["arxiv_id"] or "", m["status"] if m["status"] != "ok" else (m["title_src"] or "-"), short(m["path"]))
           for m in rows], ("YEAR", "AUTHOR", "TITLE", "ID", "SRC", "PATH"), maxw=48)
    print(f"{len(rows)} paper(s)")


# ----------------------------------------------------------------------------- moves, journal, undo

def new_batch(db):
    return (db.execute("SELECT COALESCE(MAX(batch), 0) FROM journal").fetchone()[0] or 0) + 1


def unique_path(p):
    p = Path(p)
    cand, n = p, 2
    while cand.exists():
        cand = p.with_name(f"{p.stem} ({n}){p.suffix}")
        n += 1
    return cand


def move_file(src, dst):
    if os.path.exists(dst):
        raise FileExistsError(dst)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(str(src), str(dst))


def prune_empty_dirs(start, stop):
    d = Path(start)
    while str(d).startswith(str(stop) + os.sep):
        try:
            d.rmdir()
        except OSError:
            break
        d = d.parent


def root_of(db, path):
    roots = [r["path"] for r in db.execute("SELECT path FROM roots")]
    best = max((r for r in roots if path.startswith(r + os.sep)), key=len, default=None)
    return best or os.path.dirname(path)


def run_undo(db, batch=None):
    b = batch or db.execute("SELECT MAX(batch) FROM journal WHERE undone=0").fetchone()[0]
    if not b:
        print("nothing to undo")
        return
    n = 0
    for e in db.execute("SELECT * FROM journal WHERE batch=? AND undone=0 ORDER BY id DESC", (b,)).fetchall():
        src, dst = e["src"], e["dst"]
        if not os.path.exists(dst):
            log.warning("cannot restore %s: %s is gone", short(src), short(dst))
            continue
        if os.path.exists(src):
            log.warning("cannot restore %s: something else is there now", short(src))
            continue
        move_file(dst, src)
        root = root_of(db, src)
        if db.execute("SELECT 1 FROM papers WHERE path=?", (dst,)).fetchone():
            db.execute("UPDATE papers SET path=?, root=? WHERE path=?", (src, root, dst))
        else:  # row was dropped when the file went to _duplicates: index it again (metadata comes from its twin)
            scan(db, [root])
        db.execute("UPDATE journal SET undone=1 WHERE id=?", (e["id"],))
        prune_empty_dirs(os.path.dirname(dst), root_of(db, dst) if os.path.dirname(dst) != root else root)
        n += 1
    db.commit()
    print(f"restored {n} file(s) from batch {b}")


# ----------------------------------------------------------------------------- duplicates

def keeper_key(r, roots):
    """Smaller sorts first = better copy to keep: earlier folder, tidy name, descriptive name, older."""
    name = os.path.splitext(os.path.basename(r["path"]))[0]
    rank = next((i for i, root in enumerate(roots) if r["path"].startswith(root + os.sep)), len(roots))
    messy = bool(re.search(r"\(\d+\)|\bcopy\b|~\d|^download|^[0-9a-f]{16,}$", name, re.I))
    return rank, messy, -sum(c.isalpha() for c in name), r["mtime"], r["path"]


def work_keys(r):
    keys = []
    if r["doi"]:
        keys.append("doi:" + r["doi"])
        if r["doi"].startswith("10.48550/arxiv."):
            keys.append("arxiv:" + r["doi"][len("10.48550/arxiv."):])
    if r["arxiv_id"]:
        keys.append("arxiv:" + r["arxiv_id"])
    if r["title"] and r["title_src"] in RELIABLE and len(norm_title(r["title"])) >= 20:
        keys.append("title:" + norm_title(r["title"]))
    return keys


def variant_groups(rows, skip):
    """Different files that are probably the same paper (shared DOI / arXiv id / title)."""
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    keyed = []
    for r in rows:
        keys = work_keys(r) if r["path"] not in skip else []
        for k in keys:
            parent[find("p:" + r["path"])] = find("k:" + k)
        if keys:
            keyed.append(r)
    groups = {}
    for r in keyed:
        groups.setdefault(find("p:" + r["path"]), []).append(r)
    return [g for g in groups.values() if len({x["sha256"] for x in g}) > 1]


def run_dupes(db, roots, apply=False, old_versions=False):
    ensure_scanned(db, roots)
    rows = rows_for(db, roots)
    by_hash = {}
    for r in rows:
        if r["sha256"]:
            by_hash.setdefault(r["sha256"], []).append(r)
    movers = []  # (copy to keep, file to move to _duplicates)
    for g in by_hash.values():
        g.sort(key=lambda r: keeper_key(r, roots))
        movers += [(g[0], x) for x in g[1:]]
    skip = {x["path"] for _, x in movers}
    if old_versions:
        by_id = {}
        for r in rows:
            if r["arxiv_id"] and r["arxiv_ver"] and r["path"] not in skip:
                by_id.setdefault(r["arxiv_id"], []).append(r)
        for g in by_id.values():
            top = max(g, key=lambda r: r["arxiv_ver"])
            movers += [(top, r) for r in g if r["arxiv_ver"] < top["arxiv_ver"]]
        skip = {x["path"] for _, x in movers}
    saved = sum(x["size"] or 0 for _, x in movers)
    if movers:
        print(f"{len(movers)} file(s) to move to _duplicates ({human_size(saved)}):")
    batch = new_batch(db) if apply else None
    done = 0
    for keep, extra in movers:
        root = extra["root"]
        rel = os.path.relpath(extra["path"], root) if extra["path"].startswith(root + os.sep) else os.path.basename(extra["path"])
        target = unique_path(Path(root) / "_duplicates" / rel)
        print(f"  keep  {short(keep['path'])}\n  move  {short(extra['path'])}\n    ->  {short(target)}")
        if not apply:
            continue
        try:
            st = os.stat(extra["path"])
            if st.st_size != extra["size"] or abs(st.st_mtime - extra["mtime"]) > 0.01 or not os.path.exists(keep["path"]):
                log.warning("skipped %s: it (or the copy to keep) changed since the scan; re-run", short(extra["path"]))
                continue
            move_file(extra["path"], target)
        except OSError as e:
            log.warning("could not move %s: %s", short(extra["path"]), e)
            continue
        db.execute("INSERT INTO journal(batch, ts, op, src, dst) VALUES (?,?,?,?,?)",
                   (batch, time.time(), "dup", extra["path"], str(target)))
        db.execute("DELETE FROM papers WHERE path=?", (extra["path"],))
        prune_empty_dirs(os.path.dirname(extra["path"]), root)
        done += 1
    if not movers:
        print("no exact duplicates")
    elif apply:
        db.commit()
        print(f"moved {done} file(s); `undo` reverses it")
    else:
        print("preview only; add --apply to move them")
    groups = variant_groups([r for r in rows if r["path"] not in skip], skip)
    if groups:
        print(f"\n{len(groups)} paper(s) exist as different files (versions/preprint vs. published); nothing is moved for these:")
        for g in groups:
            print(f"  {g[0]['title'] or work_keys(g[0])[0]}")
            for x in sorted(g, key=lambda r: r["path"]):
                print(f"      {short(x['path'])}" + (f"  (arXiv v{x['arxiv_ver']})" if x["arxiv_ver"] else ""))
        print("  (use --old-versions to move older arXiv versions)")
    db.commit()


# ----------------------------------------------------------------------------- organize

def run_organize(db, roots, dest=None, template=DEFAULT_TEMPLATE, apply=False, guess=False):
    check_template(template)
    ensure_scanned(db, roots)
    dest = str(Path(dest).expanduser().resolve()) if dest else None
    plan, skipped, claimed = [], {}, set()
    for r in rows_for(db, roots):
        m = row_meta(r)
        trusted = m["title_src"] in RELIABLE or (guess and m["title_src"] == "text")
        if "{title}" in template and not (m["title"] and trusted):
            key = "no trusted title (run `enrich`, or pass --guess to use titles read from page 1)"
            skipped[key] = skipped.get(key, 0) + 1
            continue
        src = Path(r["path"])
        base = Path(dest or r["root"])
        want = base / render_template(template, m)
        cand, n = want, 2
        while True:
            if cand == src or (cand.exists() and os.path.samefile(cand, src)):
                cand = src
                break
            if not cand.exists() and str(cand) not in claimed:
                break
            if cand.exists() and sha256_file(cand) == r["sha256"] and str(cand) not in claimed:
                cand = None  # an identical file is already at the destination
                break
            cand, n = want.with_name(f"{want.stem} ({n}){want.suffix}"), n + 1
        if cand is None:
            skipped["identical file already at destination (see `dupes`)"] = skipped.get("identical file already at destination (see `dupes`)", 0) + 1
        elif cand == src:
            skipped["already in place"] = skipped.get("already in place", 0) + 1
        else:
            claimed.add(str(cand))
            plan.append((r, src, cand, str(base)))
    for r, src, cand, base in plan:
        print(f"  {short(src)}\n    -> {short(cand)}")
    for why, n in skipped.items():
        print(f"  skipped {n}: {why}")
    if not plan:
        print("nothing to move")
        return
    if not apply:
        print(f"{len(plan)} file(s) would move; preview only, add --apply to do it")
        return
    batch, done = new_batch(db), 0
    for r, src, cand, base in plan:
        try:
            move_file(src, cand)
        except OSError as e:
            log.warning("could not move %s: %s", short(src), e)
            continue
        db.execute("INSERT INTO journal(batch, ts, op, src, dst) VALUES (?,?,?,?,?)", (batch, time.time(), "move", str(src), str(cand)))
        db.execute("UPDATE papers SET path=?, root=? WHERE path=?", (str(cand), base, str(src)))
        if dest:
            db.execute("INSERT OR IGNORE INTO roots(path) VALUES (?)", (dest,))
        prune_empty_dirs(src.parent, r["root"])
        done += 1
    db.commit()
    print(f"moved {done} file(s); `undo` reverses it")


# ----------------------------------------------------------------------------- export

_TEX = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}"}
_STOP = {"a", "an", "the", "on", "of", "for", "and", "in", "to", "with", "from", "by", "at", "is"}


def tex_escape(s):
    return "".join(_TEX.get(c, c) for c in s)


def bib_name(a):
    if "," in a:
        return a.strip()
    parts = a.split()
    return f"{parts[-1]}, {' '.join(parts[:-1])}" if len(parts) > 1 else a


def bib_entries(rows):
    used, out = set(), []
    for m in rows:
        first = re.sub(r"[^a-z0-9]", "", norm_title(last_name(m["authors"][0])).replace(" ", "")) if m["authors"] else "anon"
        word = next((w for w in norm_title(m["title"] or "").split() if w not in _STOP), "paper")
        key = base = f"{first or 'anon'}{m['year'] or ''}{word}"
        n = 0
        while key in used:
            n += 1
            key = base + chr(96 + n) if n <= 26 else f"{base}{n}"
        used.add(key)
        f = [("title", "{" + tex_escape(m["title"] or "") + "}"), ("author", " and ".join(bib_name(a) for a in m["authors"])),
             ("year", str(m["year"] or "")), ("doi", m["doi"] or ""), ("eprint", m["arxiv_id"] or ""),
             ("archivePrefix", "arXiv" if m["arxiv_id"] else ""), ("file", m["path"])]
        body = ",\n".join(f"  {k} = {{{v}}}" for k, v in f if v and v != "{}")
        out.append(f"@{'article' if m['doi'] and not m['arxiv_id'] else 'misc'}{{{key},\n{body}\n}}")
    return "\n\n".join(out) + "\n"


def run_export(db, roots, fmt="bibtex", output=None):
    ensure_scanned(db, roots)
    rows = [row_meta(r) for r in rows_for(db, roots)]
    rows = [m for m in rows if m["title"]]
    buf = io.StringIO()
    if fmt == "bibtex":
        buf.write(bib_entries(rows))
    elif fmt == "csv":
        w = csv.writer(buf)
        w.writerow(["path", "title", "authors", "year", "doi", "arxiv_id", "openalex_id", "sha256", "title_source"])
        for m in rows:
            w.writerow([m["path"], m["title"], "; ".join(m["authors"]), m["year"] or "", m["doi"] or "", m["arxiv_id"] or "",
                        m["openalex_id"] or "", m["sha256"], m["title_src"] or ""])
    else:
        json.dump([{k: m[k] for k in ("path", "title", "authors", "year", "doi", "arxiv_id", "openalex_id", "sha256", "title_src")}
                   for m in rows], buf, indent=2, ensure_ascii=False)
        buf.write("\n")
    if output:
        Path(output).expanduser().write_text(buf.getvalue(), encoding="utf-8")
        print(f"wrote {len(rows)} entries to {output}")
    else:
        sys.stdout.write(buf.getvalue())


# ----------------------------------------------------------------------------- arXiv & OpenAlex clients
# Both sources are normalised to one "record" dict:
#   title, authors[], year, doi, arxiv_id, arxiv_ver, openalex_id, venue, pdf_urls[], cited_by_count,
#   refs[] / related[] (OpenAlex ids, OpenAlex only), source ("arxiv" | "openalex")

ATOM = "{http://www.w3.org/2005/Atom}"
ARX = "{http://arxiv.org/schemas/atom}"
OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
OA_BASE = "https://api.openalex.org"
# select= only accepts root-level fields
OA_FIELDS = ("id,doi,title,publication_year,authorships,primary_location,best_oa_location,locations,open_access,"
             "referenced_works,related_works,cited_by_count,type")
DAY = 86400


def cache_get(db, key, ttl):
    r = db.execute("SELECT body, ts FROM cache WHERE key=?", (key,)).fetchone()
    if not r:
        return False, None
    obj = json.loads(r["body"])
    if time.time() - r["ts"] < (ttl if obj is not None else min(ttl, 3 * DAY)):  # misses expire sooner
        return True, obj
    return False, None


def cache_put(db, key, obj):
    db.execute("INSERT OR REPLACE INTO cache(key, body, ts) VALUES (?,?,?)", (key, json.dumps(obj), time.time()))


def _clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", s or ""))).strip()


# ---- arXiv

def build_arxiv_query(search=None, title=None, authors=(), categories=(), raw=None, since=None):
    """AND of: keywords (quote a phrase to keep it together), title, authors, categories (OR), raw query, date."""
    parts = []
    if raw:
        parts.append(f"({raw})")
    for phrase, word in re.findall(r'"([^"]+)"|(\S+)', search or ""):
        tok = (phrase or word).replace('"', "").replace("\\", "")
        if tok:
            parts.append(f'all:"{tok}"' if " " in tok else f"all:{tok}")
    if title:
        parts.append('ti:"%s"' % title.replace('"', ""))
    parts += ['au:"%s"' % a.replace('"', "") for a in authors]
    if categories:
        parts.append("(" + " OR ".join(f"cat:{c}" for c in categories) + ")")
    if since:
        parts.append("submittedDate:[%s0000 TO %s0000]" % (since.strftime("%Y%m%d"), (dt.date.today() + dt.timedelta(days=1)).strftime("%Y%m%d")))
    if not parts:
        die("give at least one of --search, --title, --author, --category, --query, --since")
    return " AND ".join(parts)


def arxiv_url(search_query=None, id_list=None, start=0, max_results=25, sort="relevance"):
    p = {"start": start, "max_results": max_results}
    if search_query:
        p["search_query"] = search_query
    if id_list:
        p["id_list"] = ",".join(id_list)
    if sort in ("submitted", "updated"):
        p.update(sortBy="submittedDate" if sort == "submitted" else "lastUpdatedDate", sortOrder="descending")
    return "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(p)


def parse_atom(data):
    """arXiv Atom feed -> (records, total results). Error entries are skipped."""
    if b"<!ENTITY" in data or b"<!DOCTYPE" in data:
        raise HttpError(0, "arxiv", "refusing an XML document that declares entities")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise HttpError(0, "arxiv", f"unreadable response from arXiv ({e})")
    total = root.findtext(OPENSEARCH + "totalResults")
    out = []
    for e in root.findall(ATOM + "entry"):
        eid = e.findtext(ATOM + "id") or ""
        parsed = None if "/api/errors" in eid else parse_arxiv_id(eid)
        if not parsed:
            continue
        base, ver = parsed
        published = e.findtext(ATOM + "published") or ""
        out.append(dict(
            title=_clean(e.findtext(ATOM + "title")),
            authors=[_clean(a.findtext(ATOM + "name")) for a in e.findall(ATOM + "author")],
            year=int(published[:4]) if published[:4].isdigit() else year_from_arxiv_id(base),
            doi=norm_doi(e.findtext(ARX + "doi")), arxiv_id=base, arxiv_ver=ver, openalex_id=None,
            venue=_clean(e.findtext(ARX + "journal_ref")) or None,
            pdf_urls=[f"https://arxiv.org/pdf/{base}" + (f"v{ver}" if ver else "")],
            cited_by_count=0, source="arxiv"))
    return out, int(total) if total and total.isdigit() else None


def arxiv_lookup(http, ids):
    """{arxiv base id: record}, 40 ids per request."""
    found = {}
    for i in range(0, len(ids), 40):
        chunk = ids[i:i + 40]
        recs, _ = parse_atom(http.get(arxiv_url(id_list=chunk, max_results=len(chunk)), "application/atom+xml"))
        found.update({r["arxiv_id"]: r for r in recs})
    return found


def arxiv_search(http, query, sort, want, is_known, page=50, max_scan=300):
    """(new records, number skipped as already known): up to `want` records for `query`; stops after max_scan results."""
    out, skipped, start = [], 0, 0
    while len(out) < want and start < max_scan:
        recs, total = parse_atom(http.get(arxiv_url(search_query=query, start=start, max_results=page, sort=sort),
                                          "application/atom+xml"))
        if not recs:
            break
        for r in recs:
            if len(out) >= want:
                break
            if is_known(r):
                skipped += 1
            elif all(r["arxiv_id"] != o["arxiv_id"] for o in out):
                out.append(r)
        start += page
        if total is not None and start >= total:
            break
    return out, skipped


# ---- OpenAlex

def oa_record(w):
    """One OpenAlex work object -> record (None if it has no id)."""
    if not w or not w.get("id"):
        return None
    arxiv, urls = None, []
    for loc in [w.get("best_oa_location")] + list(w.get("locations") or []) + [w.get("primary_location")]:
        if not loc:
            continue
        for u in (loc.get("pdf_url"), loc.get("landing_page_url")):
            if u and "arxiv.org" in u and not arxiv:
                arxiv = parse_arxiv_id(u)
        pdf = loc.get("pdf_url")
        if pdf and loc.get("is_oa") is not False and pdf not in urls:
            urls.append(pdf)
    oa_url = (w.get("open_access") or {}).get("oa_url")
    if oa_url and oa_url not in urls and urllib.parse.urlparse(oa_url).path.lower().endswith(".pdf"):
        urls.append(oa_url)
    ids = lambda key: [x.rsplit("/", 1)[-1] for x in w.get(key) or []]
    return dict(
        title=_clean(w.get("title") or w.get("display_name")),
        authors=[a["author"]["display_name"] for a in w.get("authorships") or []
                 if (a.get("author") or {}).get("display_name")][:100],
        year=w.get("publication_year"), doi=norm_doi(w.get("doi")),
        arxiv_id=arxiv[0] if arxiv else None, arxiv_ver=None, openalex_id=w["id"].rsplit("/", 1)[-1],
        venue=_clean(((w.get("primary_location") or {}).get("source") or {}).get("display_name")) or None,
        pdf_urls=urls, cited_by_count=w.get("cited_by_count") or 0, refs=ids("referenced_works"),
        related=ids("related_works"), source="openalex")


def oa_url(path, **params):
    return OA_BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")


def oa_lookup_dois(http, db, dois, ttl=14 * DAY):
    """{doi: record} using the cheap list endpoint (100 DOIs per call); answers are cached, misses for 3 days."""
    out, todo = {}, []
    for d in dict.fromkeys(dois):
        hit, rec = cache_get(db, "oa:doi:" + d, ttl)
        if hit and rec is not None:
            out[d] = rec
        elif not hit and "," not in d and "|" not in d:  # (a cached miss is not asked again for 3 days)
            todo.append(d)
    for i in range(0, len(todo), 100):
        chunk = todo[i:i + 100]
        data = http.get_json(oa_url("/works", filter="doi:" + "|".join("https://doi.org/" + d for d in chunk),
                                    per_page=100, select=OA_FIELDS))
        got = {}
        for w in data.get("results", []):
            rec = oa_record(w)
            if rec and rec["doi"]:
                got[rec["doi"]] = rec
        for d in chunk:
            cache_put(db, "oa:doi:" + d, got.get(d))
            if d in got:
                out[d] = got[d]
        db.commit()
    return out


def oa_work(http, db, oid, ttl=14 * DAY):
    """Single work by OpenAlex id (W123...); single lookups are free."""
    hit, rec = cache_get(db, "oa:id:" + oid, ttl)
    if hit and rec:
        return rec
    rec = oa_record(http.get_json(oa_url("/works/" + oid)))
    if rec:
        cache_put(db, "oa:id:" + oid, rec)
        db.commit()
    return rec


def oa_search_title(http, title):
    data = http.get_json(oa_url("/works", **{"search.title": title, "per_page": 5, "select": OA_FIELDS}))
    return [r for r in map(oa_record, data.get("results", [])) if r]


# ----------------------------------------------------------------------------- what the library already has

def record_keys(rec):
    keys = []
    if rec.get("arxiv_id"):
        keys.append("arxiv:" + rec["arxiv_id"])
    if rec.get("doi"):
        keys.append("doi:" + rec["doi"])
        if rec["doi"].startswith("10.48550/arxiv."):
            keys.append("arxiv:" + rec["doi"][len("10.48550/arxiv."):])
    if rec.get("openalex_id"):
        keys.append("oa:" + rec["openalex_id"])
    nt = norm_title(rec.get("title") or "")
    if len(nt) >= 20:
        keys.append("title:" + nt)
    return keys


class Known:
    """Identifiers of every paper in the index plus everything ever downloaded (so deleted ones stay deleted)."""

    def __init__(self, db):
        self.keys = {r[0] for r in db.execute("SELECT key FROM downloads")}
        for r in db.execute("SELECT * FROM papers"):
            self.keys.update(work_keys(r))
            if r["openalex_id"]:
                self.keys.add("oa:" + r["openalex_id"])

    def has(self, rec):
        return any(k in self.keys for k in record_keys(rec))

    def add(self, rec):
        self.keys.update(record_keys(rec))


# ----------------------------------------------------------------------------- enrich

def run_enrich(db, roots, http, title_search=True, max_searches=100, redo=False, dry_run=False):
    """Fill in title/authors/year (and ids) from arXiv (by arXiv id) and OpenAlex (by DOI, else by title)."""
    ensure_scanned(db, roots)
    rows = [row_meta(r) for r in rows_for(db, roots) if r["status"] == "ok"]
    todo = [m for m in rows if redo or not m["enriched"]]
    stats = dict(arxiv=0, openalex=0, unmatched=0)
    done, searched = set(), set()

    def apply(m, rec, src):
        new = dict(title=rec["title"] or m["title"], authors=rec["authors"] or m["authors"], year=rec["year"] or m["year"],
                   doi=m["doi"] or rec["doi"], arxiv_id=m["arxiv_id"] or rec.get("arxiv_id"),
                   openalex_id=rec.get("openalex_id") or m["openalex_id"], venue=rec["venue"] or m["venue"],
                   title_src=src, enriched=1)
        if dry_run:
            print(f"  {short(m['path'])}\n    {m['title'] or '(no title)'}  ->  {new['title']} ({new['year']})")
        else:
            update_meta(db, m["path"], **new)
        stats[src] += 1
        done.add(m["path"])

    try:
        ids = sorted({m["arxiv_id"] for m in todo if m["arxiv_id"]})
        if ids:
            log.info("asking arXiv about %d id(s) (3 s between requests)...", len(ids))
            found = arxiv_lookup(http, ids)
            for m in todo:
                if m["arxiv_id"] in found:
                    apply(m, found[m["arxiv_id"]], "arxiv")
    except HttpError as e:
        log.error("arXiv lookup stopped: %s", e)
    try:
        want ={m["path"]: m["doi"] for m in todo if m["path"] not in done and m["doi"]}
        if want:
            log.info("asking OpenAlex about %d DOI(s)...", len(set(want.values())))
            found = oa_lookup_dois(http, db, list(want.values()))
            for m in todo:
                if m["path"] in want and want[m["path"]] in found:
                    apply(m, found[want[m["path"]]], "openalex")
        if title_search:
            n = 0
            for m in todo:
                if m["path"] in done or m["doi"] or m["arxiv_id"] or not m["title"] or m["title_src"] not in ("pdfmeta", "text"):
                    continue
                if n >= max_searches:
                    log.info("title search limit reached (%d); raise --max-searches to continue", max_searches)
                    break
                n += 1
                searched.add(m["path"])
                best = max(oa_search_title(http, m["title"]), key=lambda r: similar(m["title"], r["title"]), default=None)
                ok = best and similar(m["title"], best["title"]) >= 0.9
                if ok and m["authors"] and best["authors"]:
                    ok = norm_title(last_name(m["authors"][0])) == norm_title(last_name(best["authors"][0]))
                if ok:
                    apply(m, best, "openalex")
    except HttpError as e:
        log.error("OpenAlex lookup stopped: %s", e)
    for m in todo:
        if m["path"] not in done and (m["arxiv_id"] or m["doi"] or m["title"]):
            stats["unmatched"] += 1
            if not dry_run and (m["arxiv_id"] or m["doi"] or m["path"] in searched):
                update_meta(db, m["path"], enriched=2)  # looked up, nothing found: don't ask again unless --redo
    db.commit()
    print(f"{'would update' if dry_run else 'updated'} {stats['arxiv']} via arXiv, {stats['openalex']} via OpenAlex; "
          f"{stats['unmatched']} not matched" + (f"; OpenAlex spend ~${http.oa_cost:.4f}" if http.oa_cost else ""))


# ----------------------------------------------------------------------------- downloading: fetch & related

def save_candidate(db, http, rec, dest, template, max_bytes, known):
    """Download one record's PDF into dest, named by the template. Returns (status, detail):
    ('saved', path) | ('duplicate', path of the identical file already indexed) | ('failed', reason)."""
    target = unique_path(Path(dest) / render_template(template, rec))
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    err, used = "no open-access PDF link", None
    for url in rec["pdf_urls"]:
        try:
            http.download(url, str(part), max_bytes)
            used = url
            break
        except AccessDenied:
            raise
        except HttpError as e:
            err = str(e)
            log.debug("download failed: %s", e)
    if not used:
        return "failed", err
    digest = sha256_file(part)
    twin = db.execute("SELECT path FROM papers WHERE sha256=? LIMIT 1", (digest,)).fetchone()
    if twin and os.path.exists(twin["path"]):
        part.unlink()
        status, detail = "duplicate", twin["path"]
    else:
        os.replace(part, target)
        st = os.stat(target)
        put_row(db, dict(path=str(target), root=str(dest), size=st.st_size, mtime=st.st_mtime, sha256=digest,
                         scanned_at=time.time(), title=rec["title"], authors=json.dumps(rec["authors"]),
                         year=rec["year"], doi=rec["doi"], arxiv_id=rec["arxiv_id"], arxiv_ver=rec["arxiv_ver"],
                         openalex_id=rec["openalex_id"], venue=rec["venue"], title_src=rec["source"],
                         status="ok", enriched=1))
        db.execute("INSERT OR IGNORE INTO roots(path) VALUES (?)", (str(dest),))
        status, detail = "saved", str(target)
    for k in record_keys(rec):
        db.execute("INSERT OR REPLACE INTO downloads(key, path, url, ts) VALUES (?,?,?,?)", (k, detail, used, time.time()))
    known.add(rec)
    db.commit()
    return status, detail


def download_all(db, http, recs, dest, template, max_mb, limit):
    """Download recs in order until `limit` files were saved; a 403 from arXiv stops everything."""
    tally = dict(saved=0, duplicate=0, failed=0)
    known = Known(db)
    for rec in recs:
        if tally["saved"] >= limit:
            break
        try:
            status, detail = save_candidate(db, http, rec, dest, template, max_mb * 2 ** 20, known)
        except AccessDenied as e:
            log.error("%s", e)
            break
        tally[status] += 1
        print(f"  {status:9} {clip(rec['title'], 64)}  {short(detail) if status != 'failed' else '(' + detail + ')'}")
    return tally


def _rec_row(r, extra=""):
    return (r["year"] or "", last_name(r["authors"][0]) if r["authors"] else "", r["title"],
            r.get("arxiv_id") or r.get("doi") or r.get("openalex_id") or "", extra or ("PDF" if r["pdf_urls"] else "no PDF"))


def run_fetch(db, http, dest, ids=(), search=None, title=None, authors=(), categories=(), raw=None, since=None,
              sort="submitted", max_new=10, dry_run=False, template=DEFAULT_TEMPLATE, max_mb=150):
    """Download new papers: explicit ids/DOIs and/or an arXiv search. Papers you already have are skipped."""
    check_template(template)
    if not dest:
        die("--dest is required (or set 'library' in the config file)")
    if max_new > MAX_ARXIV_PER_RUN:
        die(f"--max above {MAX_ARXIV_PER_RUN} is refused; for bulk downloads use arXiv's bulk-data service "
            "(https://info.arxiv.org/help/bulk_data.html)")
    dest = str(Path(dest).expanduser().resolve())
    known, recs, skipped_known = Known(db), [], 0
    arx, dois, oas = [], [], []
    for s in ids:
        a, d = parse_arxiv_id(s), norm_doi(s)
        if a:
            arx.append(a[0])
        elif d:
            dois.append(d)
        elif re.fullmatch(r"(?:https?://openalex\.org/)?W\d+", s.strip()):
            oas.append(s.strip().rsplit("/", 1)[-1])
        else:
            die(f"don't know what {s!r} is: expected an arXiv id, a DOI or an OpenAlex W-id")
    try:
        if arx:
            got = arxiv_lookup(http, arx)
            recs += [got[a] for a in arx if a in got]
            for a in arx:
                if a not in got:
                    print(f"  not found on arXiv: {a}")
        if dois:
            got = oa_lookup_dois(http, db, dois)
            recs += [got[d] for d in dois if d in got]
            for d in dois:
                if d not in got:
                    print(f"  not found in OpenAlex: {d}")
        recs += [r for r in (oa_work(http, db, o) for o in oas) if r]
        if any((search, title, authors, categories, raw, since)):
            query = build_arxiv_query(search, title, authors, categories, raw, since)
            log.info("arXiv query: %s", query)
            found, skipped_known = arxiv_search(http, query, sort, max_new, known.has)
            recs += found
    except HttpError as e:
        log.error("stopped early: %s", e)
    seen, new, have = set(), [], skipped_known
    for r in recs:
        keys = record_keys(r)
        if any(k in seen for k in keys):
            continue
        seen.update(keys)
        if known.has(r):
            have += 1
        else:
            new.append(r)
    if new:
        table([_rec_row(r) for r in new], ("YEAR", "AUTHOR", "TITLE", "ID", "PDF"), maxw=60)
    print(f"{len(new)} new paper(s), {have} already in your library")
    if dry_run or not new:
        print("preview only (--dry-run)" if dry_run else "")
        return
    t = download_all(db, http, [r for r in new if r["pdf_urls"]], dest, template, max_mb, max_new)
    nolink = sum(not r["pdf_urls"] for r in new)
    print(f"saved {t['saved']}, duplicate {t['duplicate']}, failed {t['failed']}" + (f", {nolink} without an open PDF" if nolink else "")
          + (f"; OpenAlex spend ~${http.oa_cost:.4f}" if http.oa_cost else ""))


def run_related(db, roots, http, dest=None, max_new=10, min_links=2, include_related=False, dry_run=False,
                template=DEFAULT_TEMPLATE, max_mb=150, max_lookups=150):
    """Papers that several of your papers cite (and, with include_related, OpenAlex 'related works'),
    ranked by how many of your papers point at them. Downloads the open-access ones you don't have."""
    check_template(template)
    ensure_scanned(db, roots)
    dest = str(Path(dest).expanduser().resolve()) if dest else roots[0]
    rows = [row_meta(r) for r in rows_for(db, roots) if r["status"] == "ok"]
    known, counts, library = Known(db), {}, {}
    found, closed, looked = [], [], 0
    try:
        want = {}
        for m in rows:
            d = m["doi"] or ("10.48550/arxiv." + m["arxiv_id"].lower() if m["arxiv_id"] else None)
            if d:
                want.setdefault(d, []).append(m)
        log.info("resolving %d library paper(s) in OpenAlex...", len(want))
        for d, rec in oa_lookup_dois(http, db, list(want)).items():
            library[rec["openalex_id"]] = rec
            for m in want[d]:
                if not dry_run and m["openalex_id"] != rec["openalex_id"]:
                    update_meta(db, m["path"], openalex_id=rec["openalex_id"])
        for m in rows:  # papers with an OpenAlex id but no DOI: single lookups are free
            if m["openalex_id"] and m["openalex_id"] not in library and not m["doi"]:
                rec = oa_work(http, db, m["openalex_id"])
                if rec:
                    library[rec["openalex_id"]] = rec
        for rec in library.values():
            for c in set(rec["refs"]) | (set(rec["related"]) if include_related else set()):
                counts[c] = counts.get(c, 0) + 1
        ranked = [c for c, n in sorted(counts.items(), key=lambda x: -x[1]) if c not in library and n >= min_links]
        print(f"{len(library)} of {len(rows)} library paper(s) found in OpenAlex; "
              f"{len(ranked)} paper(s) are linked from at least {min_links} of them")
        for cid in ranked:
            if len(found) >= max_new or looked >= max_lookups:
                break
            looked += 1
            rec = oa_work(http, db, cid)
            if not rec or known.has(rec):
                continue
            rec["links"] = counts[cid]
            (found if rec["pdf_urls"] else closed).append(rec)
    except HttpError as e:
        log.error("stopped early: %s", e)
    db.commit()
    if found:
        table([_rec_row(r, f"{r['links']} links, {r['cited_by_count']} cites") for r in found],
              ("YEAR", "AUTHOR", "TITLE", "ID", "SUPPORT"), maxw=60)
    if closed:
        print(f"{len(closed)} more are relevant but have no open-access PDF (get them via your library):")
        for r in closed[:10]:
            print(f"  {r['links']} links  {clip(r['title'], 70)}  {('doi:' + r['doi']) if r['doi'] else r['openalex_id']}")
    if not found:
        print("nothing new to download")
        return
    if dry_run:
        print("preview only (--dry-run)")
        return
    t = download_all(db, http, found, dest, template, max_mb, max_new)
    print(f"saved {t['saved']}, duplicate {t['duplicate']}, failed {t['failed']}"
          + (f"; OpenAlex spend ~${http.oa_cost:.4f}" if http.oa_cost else ""))


# ----------------------------------------------------------------------------- sync (the cron entry point)

SAMPLE_CONFIG = '''\
# paper_manager config: save as ~/.paper_manager/config.toml, or pass --config PATH.
# Command-line options override these values.
folders = ["~/papers"]          # folders to manage (every PDF below them, recursively)
library = "~/papers"            # where downloaded papers are saved
template = "{year}/{first_author}_{year}_{title}"   # fields: year first_author title doi arxiv venue
# organize_dest = "~/papers"    # optional: `sync --apply` moves everything here (default: tidy in place)
contact_email = ""              # optional; goes into the User-Agent so arXiv/OpenAlex can reach you
max_download_mb = 150
# OpenAlex key: set the OPENALEX_API_KEY environment variable (free: https://openalex.org/settings/api)

[dedupe]
old_versions = false            # also move older arXiv versions of a paper you have in a newer version

[fetch]
max = 10                        # per query and run (arXiv asks for modest use: never more than 100)

[[fetch.queries]]               # `sync` runs every query; papers you already have are skipped
search = "graph neural network"
categories = ["cs.LG"]
since_days = 14
max = 5

[related]
enabled = true                  # download open-access papers that several of your papers cite
max = 5
min_links = 2
'''


def run_sync(db, cfg, folders, apply=False, no_network=False):
    """scan -> duplicates -> enrich -> fetch saved queries -> related -> organize. Returns an exit code."""
    roots = resolve_roots(db, cfg, folders)
    library = cfg.get("library")
    if library:
        lib = Path(library).expanduser()
        lib.mkdir(parents=True, exist_ok=True)
        roots = resolve_roots(db, {}, roots + [str(lib.resolve())])
    template = check_template(cfg.get("template") or DEFAULT_TEMPLATE)
    max_mb = cfg.get("max_download_mb") or 150
    failed = []

    def step(name, fn, *a, **k):
        print(f"\n== {name}")
        try:
            fn(*a, **k)
        except SystemExit as e:
            failed.append(name)
            log.error("%s", e)
        except Exception as e:  # keep the rest of an unattended run going
            failed.append(name)
            log.error("%s failed: %s", name, e)
            log.debug("details", exc_info=True)

    step("scan", run_scan, db, roots)
    step("duplicates", run_dupes, db, roots, apply=apply, old_versions=bool((cfg.get("dedupe") or {}).get("old_versions")))
    if not no_network:
        with run_lock():
            http = make_http(cfg)
            step("enrich", run_enrich, db, roots, http)
            fcfg = cfg.get("fetch") or {}
            for q in fcfg.get("queries") or []:
                since = dt.date.today() - dt.timedelta(days=int(q["since_days"])) if q.get("since_days") else None
                authors = list(q.get("authors") or ([q["author"]] if q.get("author") else []))
                step(f"fetch: {q.get('name') or q.get('search') or q.get('query') or 'query'}", run_fetch, db, http, library,
                     search=q.get("search"), title=q.get("title"), authors=authors, categories=list(q.get("categories") or []),
                     raw=q.get("query"), since=since, sort=q.get("sort", "submitted"), max_new=int(q.get("max") or fcfg.get("max") or 10),
                     template=template, max_mb=max_mb)
            rcfg = cfg.get("related") or {}
            if rcfg.get("enabled"):
                step("related", run_related, db, roots, http, library, max_new=int(rcfg.get("max") or 5),
                     min_links=int(rcfg.get("min_links") or 2), include_related=bool(rcfg.get("include_related")),
                     template=template, max_mb=max_mb)
        roots = resolve_roots(db, {}, roots)
    step("organize", run_organize, db, roots, dest=cfg.get("organize_dest"), template=template, apply=apply)
    if not apply:
        print("\n(dupes/organize only previewed; run `sync --apply` to move files)")
    return 1 if failed else 0


# ----------------------------------------------------------------------------- command line

def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="index file (default ~/.paper_manager/index.sqlite3)")
    common.add_argument("--config", default=argparse.SUPPRESS, help="config file (.toml or .json)")
    common.add_argument("-v", "--verbose", action="count", default=argparse.SUPPRESS, help="debug output")
    ap = argparse.ArgumentParser(prog="paper_manager", description="Manage folders of research papers and download more.")
    ap.add_argument("--db", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--config", default=None, help=argparse.SUPPRESS)
    ap.add_argument("-v", "--verbose", action="count", default=0, help=argparse.SUPPRESS)
    ap.add_argument("--version", action="version", version=f"paper_manager {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add(name, help_, folders=True):
        p = sub.add_parser(name, help=help_, description=help_, parents=[common])
        if folders:
            p.add_argument("folders", nargs="*", metavar="FOLDER", help="folders to work on (default: config 'folders', else those scanned before)")
        return p

    p = add("scan", "index the PDFs in the folders (incremental)")
    p.add_argument("--force", action="store_true", help="re-read every file, even unchanged ones")
    p = add("list", "show indexed papers")
    p.add_argument("--missing", action="store_true", help="only papers with unverified title/authors/year")
    p.add_argument("--grep", metavar="TEXT", help="filter by title, author, id or path")
    p = add("dupes", "find duplicate files; --apply moves extras to <folder>/_duplicates (never deletes)")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--old-versions", action="store_true", help="also move older arXiv versions of the same paper")
    p = add("organize", "rename/move papers to a tidy layout (preview unless --apply)")
    p.add_argument("--dest", help="move everything into this folder (default: tidy each file inside its own folder)")
    p.add_argument("--template", help=f"default {DEFAULT_TEMPLATE!r}; fields: {', '.join(sorted(TEMPLATE_FIELDS))}")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--guess", action="store_true", help="also use titles guessed from page 1 (can be wrong)")
    p = add("undo", "reverse the last --apply (dupes/organize)", folders=False)
    p.add_argument("--batch", type=int, help="batch number (default: the latest)")
    p = add("enrich", "fill in title/authors/year from arXiv (by arXiv id) and OpenAlex (by DOI, else title)")
    p.add_argument("--no-title-search", action="store_true", help="only look up papers that already have an arXiv id or DOI")
    p.add_argument("--max-searches", type=int, default=100, help="cap on OpenAlex title searches (default 100)")
    p.add_argument("--redo", action="store_true", help="ask again about papers already enriched or unmatched")
    p.add_argument("--dry-run", action="store_true")
    p = add("fetch", "download papers: arXiv ids / DOIs and/or an arXiv search", folders=False)
    p.add_argument("ids", nargs="*", metavar="ID", help="arXiv id or URL, DOI, or OpenAlex W-id")
    p.add_argument("--search", help='keywords; quote phrases: --search \'"graph neural network" molecules\'')
    p.add_argument("--title", help="words in the title")
    p.add_argument("--author", action="append", default=[], help="author (repeatable)")
    p.add_argument("--category", action="append", default=[], help="arXiv category such as cs.LG (repeatable, OR)")
    p.add_argument("--query", help="raw arXiv query, e.g. 'abs:transformer AND cat:cs.CL'")
    p.add_argument("--since", metavar="YYYY-MM-DD", help="submitted on or after this date")
    p.add_argument("--days", type=int, help="submitted in the last N days")
    p.add_argument("--sort", choices=("relevance", "submitted", "updated"), default="submitted")
    p.add_argument("--max", type=int, default=10, help="how many new papers to download (default 10, at most 100)")
    p.add_argument("--dest", help="where to save (default: config 'library')")
    p.add_argument("--template")
    p.add_argument("--max-mb", type=int, help="skip files larger than this (default 150)")
    p.add_argument("--dry-run", action="store_true", help="list what would be downloaded")
    p = add("related", "download open-access papers that several of your papers cite")
    p.add_argument("--dest", help="where to save (default: config 'library', else the first folder)")
    p.add_argument("--max", type=int, default=10)
    p.add_argument("--min-links", type=int, default=2, help="at least this many of your papers must point at it")
    p.add_argument("--include-related", action="store_true", help="also count OpenAlex 'related works'")
    p.add_argument("--template")
    p.add_argument("--max-mb", type=int)
    p.add_argument("--dry-run", action="store_true")
    p = add("export", "write the index as BibTeX, CSV or JSON")
    p.add_argument("--format", choices=("bibtex", "csv", "json"), default="bibtex")
    p.add_argument("-o", "--output", help="file to write (default: stdout)")
    p = add("sync", "scan -> dupes -> enrich -> fetch saved queries -> related -> organize (for cron)")
    p.add_argument("--apply", action="store_true", help="really move duplicates and reorganize (default: preview)")
    p.add_argument("--no-network", action="store_true", help="local housekeeping only")
    p = add("init", "write a sample config file", folders=False)
    p.add_argument("path", nargs="?", default=str(HOME / "config.toml"))
    p.add_argument("--force", action="store_true")
    return ap


class _ErrorCount(logging.Handler):
    """Counts logged errors so an unattended run can exit non-zero when something went wrong."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.count = 0

    def emit(self, record):
        self.count += 1


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s", stream=sys.stderr)
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(errors="replace")
    if args.cmd == "init":
        p = Path(args.path).expanduser()
        if p.exists() and not args.force:
            die(f"{p} exists (use --force to overwrite)")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(SAMPLE_CONFIG, encoding="utf-8")
        print(f"wrote {p}; edit it, then run: paper_manager.py sync --config {p}")
        return 0
    cfg = load_config(args.config)
    db = open_db(args.db or cfg.get("db"))
    template = check_template(getattr(args, "template", None) or cfg.get("template") or DEFAULT_TEMPLATE)
    max_mb = getattr(args, "max_mb", None) or cfg.get("max_download_mb") or 150
    errors, rc = _ErrorCount(), 0
    log.addHandler(errors)
    try:
        if args.cmd == "undo":
            run_undo(db, args.batch)
        elif args.cmd == "fetch":
            since = dt.date.today() - dt.timedelta(days=args.days) if args.days else None
            if args.since:
                try:
                    since = dt.date.fromisoformat(args.since)
                except ValueError:
                    die("--since must look like 2026-01-31")
            with run_lock():
                run_fetch(db, make_http(cfg), args.dest or cfg.get("library"), args.ids, args.search, args.title, args.author,
                          args.category, args.query, since, args.sort, args.max, args.dry_run, template, max_mb)
        else:
            roots = resolve_roots(db, cfg, args.folders)
            if args.cmd == "scan":
                run_scan(db, roots, args.force)
            elif args.cmd == "list":
                run_list(db, roots, args.missing, args.grep)
            elif args.cmd == "dupes":
                run_dupes(db, roots, args.apply, args.old_versions)
            elif args.cmd == "organize":
                run_organize(db, roots, args.dest or cfg.get("organize_dest"), template, args.apply, args.guess)
            elif args.cmd == "export":
                run_export(db, roots, args.format, args.output)
            elif args.cmd == "enrich":
                with run_lock():
                    run_enrich(db, roots, make_http(cfg), not args.no_title_search, args.max_searches, args.redo, args.dry_run)
            elif args.cmd == "related":
                with run_lock():
                    run_related(db, roots, make_http(cfg), args.dest or cfg.get("library"), args.max, args.min_links,
                                args.include_related, args.dry_run, template, max_mb)
            elif args.cmd == "sync":
                rc = run_sync(db, cfg, args.folders, args.apply, args.no_network)
    except KeyboardInterrupt:
        db.commit()
        print("\ninterrupted; progress so far is saved", file=sys.stderr)
        return 130
    finally:
        db.commit()
        db.close()
        log.removeHandler(errors)
    return rc or (1 if errors.count else 0)


if __name__ == "__main__":
    sys.exit(main())
