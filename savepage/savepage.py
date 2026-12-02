#!/usr/bin/env python3
"""
savepage.py - save complete web pages with a real browser, built to survive flaky networks,
JavaScript-rendered content, lazy loading and one-off failures.

For every URL a folder is written containing (by default):

  page.mhtml          single-file archive produced by Chromium itself (open it in Chrome/Edge)
  mirror/index.html   offline copy: rendered page + every CSS/image/font kept in mirror/assets/
  rendered.html       the DOM after JavaScript ran (links stay online)
  raw.html            the HTML exactly as the server sent it (no JavaScript)
  screenshot.png      full-page screenshot
  page.pdf            PDF rendering
  report.json         status, timings, warnings, failed requests, checksums

Examples
  python savepage.py https://example.com
  python savepage.py -f urls.txt -o archive -j 3 --resume
  python savepage.py --formats mhtml,png https://example.com/some/long/page
  python savepage.py --login-save session.json https://example.com/login      # once
  python savepage.py --storage-state session.json https://example.com/account

Exit status: 0 = everything saved, 1 = at least one URL failed, 2 = some outputs missing.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import logging
import os
import random
import re
import shutil
import struct
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urljoin, urlparse

try:
    from playwright.async_api import Error as PWError
    from playwright.async_api import TimeoutError as PWTimeout
    from playwright.async_api import async_playwright
except ImportError:
    sys.exit("Playwright is not installed. Run:\n  pip install -r requirements.txt && playwright install chromium")

try:
    from bs4 import BeautifulSoup, Comment
except ImportError:  # only the offline "mirror" format needs it
    BeautifulSoup = Comment = None

try:
    from PIL import Image
except ImportError:  # only used to stitch very tall screenshots into one PNG
    Image = None

VERSION = "1.0"
TOOL = f"savepage.py {VERSION}"
log = logging.getLogger("savepage")

# ----------------------------------------------------------------------------------------
# Constants
# ----------------------------------------------------------------------------------------
ALL_FORMATS = ("mhtml", "mirror", "html", "raw", "png", "pdf")
HTML_TYPES = {"text/html", "application/xhtml+xml"}
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
MAX_DIRECT_BYTES = 300 * 1024 * 1024      # largest non-HTML file that is saved as-is
MAX_MIRROR_BYTES = 1024 * 1024 * 1024     # cap for one mirror/assets folder
SHOT_MAX_PIXELS = 100_000_000             # above this, screenshots are saved as separate tiles
TILE_HEIGHT = 8000
PDF_MAX_SINGLE_PX = 19000                 # Chromium's PDF page limit is 200 inches
STORE_TYPES = {"stylesheet", "image", "font", "texttrack", "other"}   # streaming media stays online
SKIP_FETCH_EXT = {".mp4", ".webm", ".m4v", ".mov", ".avi", ".mkv", ".mp3", ".m4a", ".ogg",
                  ".wav", ".m3u8", ".mpd", ".zip", ".pdf"}
PNG_SIG = b"\x89PNG\r\n\x1a\n"

CHALLENGE_TITLE_RE = re.compile(r"just a moment|checking your browser|one moment", re.I)
BLOCK_TITLE_RE = re.compile(
    r"just a moment|attention required|access denied|are you a (robot|human)|verify you are human|"
    r"security check|captcha|request blocked|forbidden", re.I)
BLOCK_TEXT_RE = re.compile(
    r"verify you are (a )?human|unusual traffic|captcha|access denied|request blocked|"
    r"enable javascript and cookies|checking your browser|automated access", re.I)

# Only buttons inside cookie/consent containers are ever clicked (never a bare "Accept").
CONSENT_SELECTORS = [
    "#onetrust-accept-btn-handler",
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
    "#truste-consent-button",
    ".fc-cta-consent",
    "[id*='cookie' i] button:has-text('Accept')",
    "[class*='cookie' i] button:has-text('Accept')",
    "[id*='consent' i] button:has-text('Accept')",
    "[class*='consent' i] button:has-text('Accept')",
    "[id*='cookie' i] button:has-text('Agree')",
    "[class*='cookie' i] button:has-text('Agree')",
]

# ----------------------------------------------------------------------------------------
# In-page JavaScript helpers
# ----------------------------------------------------------------------------------------
JS_PREPARE = """
({expand}) => {
  document.querySelectorAll('img[loading="lazy"], iframe[loading="lazy"]').forEach(el => { el.loading = 'eager'; });
  if (expand) document.querySelectorAll('details:not([open])').forEach(d => { d.open = true; });
  return true;
}
"""

# Scrolls in viewport-sized steps until the bottom stops growing (or the time budget is spent).
# Also copes with apps that scroll an inner container instead of the window.
JS_SCROLL = """
async ({budgetMs, pauseMs, stableRounds}) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const t0 = performance.now();
  const docEl = document.scrollingElement || document.documentElement;
  let scroller = docEl, room = docEl.scrollHeight - docEl.clientHeight;
  if (room < 50) {
    for (const el of document.querySelectorAll('body *')) {
      const oy = getComputedStyle(el).overflowY;
      if (oy !== 'auto' && oy !== 'scroll' && oy !== 'overlay') continue;
      const r = el.scrollHeight - el.clientHeight;
      if (r > room + 50 && el.clientHeight > innerHeight * 0.4) { scroller = el; room = r; }
    }
  }
  const isDoc = scroller === docEl;
  const height = () => scroller.scrollHeight;
  const view = () => isDoc ? window.innerHeight : scroller.clientHeight;
  const pos = () => isDoc ? window.scrollY : scroller.scrollTop;
  const to = y => { if (isDoc) window.scrollTo({top: y, left: 0, behavior: 'instant'}); else scroller.scrollTop = y; };
  let lastH = -1, stable = 0, steps = 0, truncated = false;
  while (true) {
    if (performance.now() - t0 > budgetMs) { truncated = true; break; }
    to(pos() + Math.max(200, Math.floor(view() * 0.8)));
    steps++;
    await sleep(pauseMs);
    const h = height();
    if (pos() + view() >= h - 2) {              // at the bottom: give late content time to appear
      stable = (h === lastH) ? stable + 1 : 0;
      if (stable >= stableRounds) break;
      await sleep(pauseMs * 2);
    } else {
      stable = 0;
    }
    lastH = h;
  }
  to(0);
  if (!isDoc) window.scrollTo({top: 0, left: 0, behavior: 'instant'});
  return {steps, height: height(), truncated, innerScroller: !isDoc};
}
"""

# Fallback for lazy-load libraries that did not fire: promote data-src / data-srcset on unloaded images.
JS_PROMOTE_LAZY = """
() => {
  let n = 0;
  for (const img of document.querySelectorAll('img')) {
    if (img.complete && img.naturalWidth > 2) continue;
    const src = img.getAttribute('data-src') || img.getAttribute('data-original') || img.getAttribute('data-lazy-src');
    const set = img.getAttribute('data-srcset') || img.getAttribute('data-lazy-srcset');
    if (set) { img.setAttribute('srcset', set); n++; }
    if (src) { img.setAttribute('src', src); n++; }
  }
  return n;
}
"""

# Waits (bounded) for pending images and web fonts, then reports how many images are broken.
JS_SETTLE = """
async ({maxMs}) => {
  const cap = new Promise(r => setTimeout(r, maxMs));
  const pending = Array.from(document.images).filter(i => !i.complete);
  await Promise.race([Promise.all(pending.map(i => new Promise(r => {
    i.addEventListener('load', r, {once: true}); i.addEventListener('error', r, {once: true});
  }))), cap]);
  if (document.fonts && document.fonts.ready) await Promise.race([document.fonts.ready, cap]);
  const imgs = Array.from(document.images);
  return {images: imgs.length,
          broken: imgs.filter(i => i.complete && i.naturalWidth === 0 && (i.currentSrc || i.src)).length};
}
"""

# Resolves once the DOM has been quiet for quietMs (or after maxMs, for pages that animate forever).
JS_QUIET = """
({quietMs, maxMs}) => new Promise(resolve => {
  let timer;
  const finish = () => { obs.disconnect(); clearTimeout(timer); clearTimeout(hard); resolve(true); };
  const obs = new MutationObserver(() => { clearTimeout(timer); timer = setTimeout(finish, quietMs); });
  obs.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
  timer = setTimeout(finish, quietMs);
  const hard = setTimeout(finish, maxMs);
})
"""

# Styles injected through the CSSOM (CSS-in-JS "speedy" mode, adoptedStyleSheets) are invisible to
# serialisation; copy them into real <style> text so rendered.html / the mirror keep them.
JS_MATERIALIZE_CSS = """
() => {
  let n = 0;
  for (const el of document.querySelectorAll('style')) {
    try {
      if (!el.textContent.trim() && el.sheet && el.sheet.cssRules.length) {
        el.textContent = Array.from(el.sheet.cssRules).map(r => r.cssText).join('\\n'); n++;
      }
    } catch (e) {}
  }
  try {
    for (const sheet of (document.adoptedStyleSheets || [])) {
      const st = document.createElement('style');
      st.setAttribute('data-adopted', '');
      st.textContent = Array.from(sheet.cssRules).map(r => r.cssText).join('\\n');
      document.head.appendChild(st); n++;
    }
  } catch (e) {}
  return n;
}
"""

# page.content() skips shadow roots. When the page has open ones, serialise them as declarative shadow DOM
# (<template shadowrootmode>), which browsers re-attach when the saved file is opened. null = none present.
JS_DOM_WITH_SHADOW = """
() => {
  try {
    const roots = [];
    const walk = root => { for (const el of root.querySelectorAll('*')) if (el.shadowRoot) { roots.push(el.shadowRoot); walk(el.shadowRoot); } };
    walk(document);
    const de = document.documentElement;
    if (!roots.length || typeof de.getHTML !== 'function') return null;
    const esc = v => v.replace(/&/g, '&amp;').replace(/"/g, '&quot;');
    const attrs = Array.from(de.attributes).map(a => ` ${a.name}="${esc(a.value)}"`).join('');
    const dt = document.doctype ? `<!DOCTYPE ${document.doctype.name}>` : '';
    return `${dt}<html${attrs}>${de.getHTML({serializableShadowRoots: true, shadowRoots: roots})}</html>`;
  } catch (e) { return null; }
}
"""

JS_MEASURE = """
() => {
  const de = document.documentElement, b = document.body;
  const text = b ? (b.innerText || '') : '';
  return {
    title: document.title || '',
    url: location.href,
    width: Math.max(de.scrollWidth, b ? b.scrollWidth : 0, innerWidth),
    height: Math.max(de.scrollHeight, b ? b.scrollHeight : 0),
    textChars: text.trim().length,
    textSample: text.slice(0, 1500),
    media: document.querySelectorAll('img,canvas,svg,video,iframe,picture').length,
  };
}
"""


# ----------------------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------------------
class RetryableError(Exception):
    """Transient problem: wait (optionally for a server-specified delay) and try again."""

    def __init__(self, message: str, delay: Optional[float] = None):
        super().__init__(message)
        self.delay = delay


class PermanentError(Exception):
    """Retrying cannot help."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def short(exc: BaseException, limit: int = 240) -> str:
    """One-line description of an exception (Playwright errors carry long multi-line call logs)."""
    text = f"{type(exc).__name__}: {exc}".strip()
    return (text.splitlines() or [type(exc).__name__])[0][:limit]


def atomic_write(path: Path, data: bytes) -> None:
    """Write to a temp file and rename, so a crash never leaves a half-written output."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def png_size(data: bytes) -> tuple:
    if data[:8] != PNG_SIG:
        raise ValueError("not a PNG")
    return struct.unpack(">II", data[16:24])


def retry_after(headers: Optional[dict]) -> Optional[float]:
    value = {k.lower(): v for k, v in (headers or {}).items()}.get("retry-after")
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except Exception:
            return None
    return max(0.0, min(seconds, 120.0))


def normalize_url(raw: str) -> str:
    url = raw.strip()
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"unsupported or malformed URL: {raw!r}")
    return url


def slug_for(url: str) -> str:
    """Stable, filesystem-safe folder name for a URL (same URL -> same folder, so --resume works)."""
    p = urlparse(url)
    base = (p.hostname or "page") + p.path.rstrip("/")
    if p.query:
        base += "_" + p.query
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")[:70] or "page"
    return f"{base}__{hashlib.sha1(url.encode()).hexdigest()[:8]}"


def verify_artifact(kind: str, path: Path) -> Optional[str]:
    """Return None when an output looks sane, otherwise a short reason. Nothing is trusted blindly."""
    if not path.exists():
        return "file missing"
    if path.is_dir():
        tiles = sorted(path.glob("*.png"))
        ok = bool(tiles)
        for t in tiles:
            with t.open("rb") as fh:
                ok = ok and fh.read(8) == PNG_SIG
        return None if ok else "screenshot tiles missing or corrupt"
    size = path.stat().st_size
    with path.open("rb") as fh:
        head = fh.read(16384)
        fh.seek(max(0, size - 2048))
        tail = fh.read()
    if kind == "mhtml":
        ok = size > 400 and b"MIME-Version" in head and b"multipart/related" in head
    elif kind in ("html", "mirror"):
        ok = size > 100 and b"<body" in path.read_bytes().lower()
    elif kind == "png":
        ok = size > 200 and head.startswith(PNG_SIG)
    elif kind == "pdf":
        ok = size > 500 and head.startswith(b"%PDF-") and b"%%EOF" in tail
    else:  # raw, download
        ok = size > 0
    return None if ok else f"unexpected content ({size} bytes)"


# ----------------------------------------------------------------------------------------
# Offline mirror: resource store + HTML/CSS rewriting (pure functions, no browser needed)
# ----------------------------------------------------------------------------------------
CT_EXT = {
    "text/css": ".css", "image/png": ".png", "image/apng": ".png", "image/jpeg": ".jpg",
    "image/jpg": ".jpg", "image/gif": ".gif", "image/webp": ".webp", "image/avif": ".avif",
    "image/svg+xml": ".svg", "image/x-icon": ".ico", "image/vnd.microsoft.icon": ".ico",
    "image/bmp": ".bmp", "font/woff2": ".woff2", "font/woff": ".woff", "font/ttf": ".ttf",
    "font/otf": ".otf", "application/font-woff2": ".woff2", "application/font-woff": ".woff",
    "application/x-font-woff": ".woff", "application/x-font-ttf": ".ttf",
    "application/x-font-truetype": ".ttf", "application/font-sfnt": ".ttf",
    "application/vnd.ms-fontobject": ".eot", "text/vtt": ".vtt",
    "application/manifest+json": ".webmanifest", "application/pdf": ".pdf", "application/json": ".json",
    "text/plain": ".txt", "application/zip": ".zip", "text/xml": ".xml", "application/xml": ".xml",
}
# The file extension decides how a browser treats a file opened from disk (a stylesheet must end
# in .css), so it is taken from the Content-Type first and from the URL second.


def ext_for(url: str, ctype: str = "") -> str:
    ct = (ctype or "").split(";")[0].strip().lower()
    if ct in CT_EXT:
        return CT_EXT[ct]
    ext = os.path.splitext(unquote(urlparse(url).path))[1].lower()
    return ext if re.fullmatch(r"\.[a-z0-9]{1,6}", ext) else ""


def asset_filename(url: str, ctype: str) -> str:
    stem = os.path.splitext(unquote(os.path.basename(urlparse(url).path)))[0]
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem)[:40].strip("_-") or "file"
    return f"{stem}_{hashlib.sha1(url.encode()).hexdigest()[:10]}{ext_for(url, ctype) or '.bin'}"


@dataclass
class Res:
    url: str      # final URL of the resource (relative references inside it resolve against this)
    file: str     # file name inside assets/
    ctype: str
    size: int


class ResourceStore:
    """Flat folder of downloaded resources, addressable by every URL that leads to them."""

    def __init__(self, directory: Path, max_bytes: int, max_total: int = MAX_MIRROR_BYTES):
        self.dir, self.max, self.max_total = directory, max_bytes, max_total
        self.by_url: dict = {}
        self.total = 0

    @staticmethod
    def key(url: str) -> str:
        return url.split("#", 1)[0]

    def lookup(self, url: str) -> Optional[Res]:
        return self.by_url.get(self.key(url))

    def unique(self) -> list:
        return list({id(r): r for r in self.by_url.values()}.values())

    def add(self, url: str, ctype: str, body: bytes, aliases=()) -> Optional[Res]:
        key = self.key(url)
        res = self.by_url.get(key)
        if res is None:
            if not body or len(body) > self.max or self.total + len(body) > self.max_total:
                return None
            self.dir.mkdir(parents=True, exist_ok=True)
            res = Res(key, asset_filename(key, ctype), ctype or "", len(body))
            (self.dir / res.file).write_bytes(body)
            self.total += len(body)
        for u in (key, *aliases):
            self.by_url.setdefault(self.key(u), res)
        return res


def is_css(res: Res) -> bool:
    return res.file.lower().endswith(".css")


def decode_text(data: bytes, content_type: str = "") -> str:
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    enc = m.group(1) if m else None
    if not enc:
        m2 = re.match(rb'\s*@charset\s+"([\w-]+)"', data[:100])
        enc = m2.group(1).decode("ascii") if m2 else "utf-8"
    if enc.lower().replace("_", "-") in ("utf-8", "utf8"):
        enc = "utf-8-sig"
    try:
        return data.decode(enc)
    except (LookupError, UnicodeDecodeError):
        return data.decode("utf-8", errors="replace")


Resolver = Callable[[str], Optional[str]]
_SKIP_PREFIXES = ("data:", "blob:", "javascript:", "mailto:", "tel:", "about:", "#")
_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)"'\s][^)]*?))\s*\)""", re.I)
_CSS_IMPORT = re.compile(r"""@import\s+(?:"([^"]+)"|'([^']+)')""", re.I)


def make_resolver(store: ResourceStore, prefix: str) -> Resolver:
    """URL -> local path (prefix + file name), or None when the resource is not stored."""
    def resolve(url: str) -> Optional[str]:
        res = store.lookup(url)
        return prefix + res.file if res else None
    return resolve


def make_recorder(store: ResourceStore, missing: set) -> Resolver:
    """Discovery only: notes what is not stored yet and never rewrites anything (always returns None)."""
    def resolve(url: str) -> Optional[str]:
        if store.lookup(url) is None:
            missing.add(ResourceStore.key(url))
        return None
    return resolve


def _abs(base: str, raw: str) -> Optional[str]:
    raw = (raw or "").strip()
    if not raw or raw.lower().startswith(_SKIP_PREFIXES):
        return None
    try:
        url = urljoin(base, raw)
    except ValueError:
        return None
    return url if url.lower().startswith(("http://", "https://")) else None


def _map_ref(base: str, raw: str, resolve: Resolver) -> Optional[str]:
    """Local path if the resource is stored, else the absolute URL; None = leave untouched."""
    url = _abs(base, raw)
    if url is None:
        return None
    local = resolve(url)
    if local:
        frag = urlparse(url).fragment
        return local + ("#" + frag if frag else "")
    return url


def rewrite_css(css: str, base: str, resolve: Resolver) -> str:
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')

    def on_import(m):
        raw = m.group(1) if m.group(1) is not None else m.group(2)
        new = _map_ref(base, raw, resolve)
        return m.group(0) if new is None else '@import "%s"' % esc(new)

    def on_url(m):
        raw = m.group(1) if m.group(1) is not None else (m.group(2) if m.group(2) is not None else m.group(3))
        new = _map_ref(base, raw, resolve)
        return m.group(0) if new is None else 'url("%s")' % esc(new)

    return _CSS_URL.sub(on_url, _CSS_IMPORT.sub(on_import, css))


def parse_srcset(value: str) -> list:
    """Split a srcset attribute into (url, descriptor) pairs; URLs may legitimately contain commas."""
    out, i, n = [], 0, len(value)
    while i < n:
        while i < n and (value[i].isspace() or value[i] == ","):
            i += 1
        if i >= n:
            break
        j = i
        while j < n and not value[j].isspace():
            j += 1
        url, i, desc = value[i:j], j, ""
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            k = value.find(",", i)
            k = n if k == -1 else k
            desc, i = value[i:k].strip(), k
        if url:
            out.append((url, desc))
    return out


# Elements whose resources are copied into the mirror vs. only made absolute (so links keep working).
MIRROR_ATTRS = {
    "img": ("src",), "video": ("poster",), "input": ("src",),
    "image": ("href", "xlink:href"), "use": ("href", "xlink:href"), "feimage": ("href", "xlink:href"),
}
PLAIN_ATTRS = {
    "a": ("href",), "area": ("href",), "form": ("action",), "iframe": ("src",), "frame": ("src",),
    "embed": ("src",), "object": ("data",), "blockquote": ("cite",), "q": ("cite",),
    "video": ("src",), "audio": ("src",), "track": ("src",),
}
LINK_MIRROR_RELS = {"stylesheet", "icon", "shortcut", "apple-touch-icon", "apple-touch-icon-precomposed",
                    "mask-icon", "manifest", "image_src"}
LINK_DROP_RELS = {"preload", "prefetch", "modulepreload", "dns-prefetch", "preconnect", "prerender"}


def _fix_attr(tag, attr: str, base: str, resolve: Resolver, mirror: bool) -> None:
    raw = tag.attrs.get(attr)
    if not isinstance(raw, str):
        return
    url = _abs(base, raw)
    if url is None:
        return
    new = resolve(url) if mirror else None
    if new:
        frag = urlparse(url).fragment
        tag.attrs[attr] = new + ("#" + frag if frag else "")
    else:
        tag.attrs[attr] = url


def process_soup(soup, doc_url: str, resolve: Resolver) -> None:
    """Make a rendered DOM work offline (mutates `soup`).

    Discovery passes (make_recorder) leave absolute URLs behind and may run any number of times; the
    final pass (make_resolver) swaps them for local paths and must run exactly once, last."""
    base = doc_url
    base_tag = soup.find("base", href=True)
    if base_tag is not None:
        base = urljoin(doc_url, base_tag["href"])
        base_tag.decompose()

    for tag in soup.find_all(True):
        name, attrs = tag.name, tag.attrs
        for junk in ("integrity", "crossorigin", "nonce"):    # these break file:// loading
            attrs.pop(junk, None)

        if name == "script":                                    # the DOM is already rendered
            if not str(attrs.get("type", "")).lower().endswith("json"):
                tag.decompose()
            continue
        if name == "meta":
            equiv = str(attrs.get("http-equiv", "")).lower()
            if equiv in ("refresh", "content-security-policy", "content-type") or "charset" in attrs:
                tag.decompose()
            continue
        if name == "link":
            rel = attrs.get("rel", [])
            rels = {r.lower() for r in (rel.split() if isinstance(rel, str) else rel)}
            if rels & LINK_DROP_RELS:
                tag.decompose()
            else:
                _fix_attr(tag, "href", base, resolve, mirror=bool(rels & LINK_MIRROR_RELS))
            continue
        if name == "style":
            css = "".join(str(c) for c in tag.contents)    # get_text() skips strings assigned by an earlier pass
            new = rewrite_css(css, base, resolve)
            if new != css:
                tag.string = new
            continue

        style = attrs.get("style")
        if isinstance(style, str) and "url(" in style.lower():
            attrs["style"] = rewrite_css(style, base, resolve)

        for attr in MIRROR_ATTRS.get(name, ()):
            _fix_attr(tag, attr, base, resolve, True)
        for attr in PLAIN_ATTRS.get(name, ()):
            _fix_attr(tag, attr, base, resolve, False)
        if name == "source":      # <picture> sources are images; <video>/<audio> sources stay online
            parent = tag.parent.name if tag.parent is not None else ""
            _fix_attr(tag, "src", base, resolve, mirror=(parent == "picture"))

        if name in ("img", "source"):
            srcset = attrs.get("srcset")
            if isinstance(srcset, str) and srcset.strip():
                cands = []
                for url, desc in parse_srcset(srcset):
                    absu = _abs(base, url)
                    local = resolve(absu) if absu else None
                    if local:
                        frag = urlparse(absu).fragment
                        cands.append((local + ("#" + frag if frag else ""), desc, True))
                    else:
                        cands.append((absu or url, desc, False))
                if any(c[2] for c in cands):      # offline, only offer candidates that exist locally
                    cands = [c for c in cands if c[2]]
                attrs["srcset"] = ", ".join(u + (" " + d if d else "") for u, d, _ in cands)


def finalize_soup(soup, source_url: str, saved_at: str) -> str:
    head = soup.head
    if head is None:
        head = soup.new_tag("head")
        (soup.html if soup.html is not None else soup).insert(0, head)
    head.insert(0, soup.new_tag("meta", charset="utf-8"))
    head.insert(1, Comment(f" Saved from {source_url.replace('--', '- -')} on {saved_at} by {TOOL} "))
    return str(soup)


def rewrite_css_files(store: ResourceStore) -> int:
    """Point url()/@import inside every stored stylesheet at local files (same folder)."""
    resolve, count = make_resolver(store, ""), 0
    for res in store.unique():
        if not is_css(res):
            continue
        path = store.dir / res.file
        text = re.sub(r'^\s*@charset\s+"[^"]*"\s*;?', "", decode_text(path.read_bytes(), res.ctype), flags=re.I)
        path.write_bytes(rewrite_css(text, res.url, resolve).encode("utf-8"))
        count += 1
    return count


def discover_missing(store: ResourceStore, soup, doc_url: str) -> set:
    """Everything the page (and its stylesheets) reference that is not stored yet."""
    missing: set = set()
    recorder = make_recorder(store, missing)
    process_soup(soup, doc_url, recorder)
    for res in store.unique():
        if is_css(res):
            rewrite_css(decode_text((store.dir / res.file).read_bytes(), res.ctype), res.url, recorder)
    return missing


async def fetch_into_store(ctx, store: ResourceStore, url: str, referer: str) -> bool:
    """Download a resource the browser never requested (e.g. other srcset candidates, unused fonts)."""
    if os.path.splitext(urlparse(url).path)[1].lower() in SKIP_FETCH_EXT:
        return False
    try:
        r = await ctx.request.get(url, headers={"Referer": referer}, timeout=20_000,
                                  fail_on_status_code=False, max_redirects=10)
        if r.status != 200:
            return False
        headers = {k.lower(): v for k, v in r.headers.items()}
        clen = headers.get("content-length", "")
        if clen.isdigit() and int(clen) > store.max:
            return False
        return store.add(url, headers.get("content-type", ""), await r.body(), aliases=(r.url,)) is not None
    except Exception as exc:
        log.debug("gap fetch failed %s: %s", url, short(exc))
        return False


async def fill_gaps(ctx, store: ResourceStore, soup, doc_url: str, limit: int) -> list:
    """Fetch what is referenced but missing; repeat because new stylesheets reference more files."""
    tried: set = set()
    gate = asyncio.Semaphore(8)

    async def one(u: str) -> bool:
        async with gate:
            return await fetch_into_store(ctx, store, u, doc_url)

    for _ in range(4):
        todo = sorted(u for u in discover_missing(store, soup, doc_url) if u not in tried)[:max(limit, 0)]
        if not todo:
            break
        limit -= len(todo)
        tried.update(todo)
        await asyncio.gather(*(one(u) for u in todo))
    return sorted(discover_missing(store, soup, doc_url))      # whatever is still unresolved


# ----------------------------------------------------------------------------------------
# Configuration and per-URL state
# ----------------------------------------------------------------------------------------
@dataclass
class Config:
    out_dir: Path
    formats: tuple = ALL_FORMATS
    retries: int = 3
    timeout: float = 45.0
    idle_timeout: float = 12.0
    scroll: bool = True
    scroll_seconds: float = 30.0
    settle: float = 1.0
    expand: bool = True
    dismiss_popups: bool = False
    viewport: tuple = (1440, 900)
    user_agent: Optional[str] = None
    headers: dict = field(default_factory=dict)
    cookies: list = field(default_factory=list)
    storage_state: Optional[str] = None
    proxy: Optional[dict] = None
    insecure: bool = False
    headful: bool = False
    pdf_single: bool = False
    max_resource_mb: float = 25.0
    max_extra_fetches: int = 300
    concurrency: int = 1
    delay: float = 0.0
    resume: bool = False


@dataclass
class Job:
    url: str
    cfg: Config
    artifacts: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    attempts: list = field(default_factory=list)
    failed_requests: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)       # per-attempt remarks, stored with the attempt
    direct: bool = False                            # URL was a file, not a web page
    compat: bool = False                            # use the HTTP/2-and-QUIC-disabled browser
    status: str = "failed"
    location: Optional[Path] = None
    t0: float = field(default_factory=time.time)

    def __post_init__(self):
        self.name = slug_for(self.url)
        self.final = self.cfg.out_dir / self.name
        self.work = self.cfg.out_dir / (self.name + ".partial")
        p = urlparse(self.url)
        self.tag = (p.netloc + p.path)[:50]

    def required(self) -> list:
        # raw.html is a bonus (some servers refuse non-browser clients) unless it is all that was asked for
        return [f for f in self.cfg.formats if f != "raw"] or ["raw"]

    def missing(self) -> list:
        return [] if self.direct else [f for f in self.required() if f not in self.artifacts]

    def nav_ms(self, attempt: int) -> int:
        return int(self.cfg.timeout * (1 + 0.5 * (attempt - 1)) * 1000)   # patience grows per retry

    @property
    def attempt_timeout(self) -> float:
        c = self.cfg
        return c.timeout * 3 + c.scroll_seconds + c.idle_timeout * 3 + 120

    def info(self, msg: str, *args) -> None:
        log.info("[%s] " + msg, self.tag, *args)

    def note(self, msg: str) -> None:
        self.notes.append(msg)
        log.warning("[%s] %s", self.tag, msg)

    def warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)
            log.warning("[%s] %s", self.tag, msg)

    def record(self, kind: str, rel: str, attempt: int, **extra) -> None:
        path = self.work / rel
        if path.is_dir():
            size, digest = sum(f.stat().st_size for f in path.rglob("*") if f.is_file()), None
        else:
            size, digest = path.stat().st_size, sha256_file(path)
        self.artifacts[kind] = {"file": rel, "bytes": size, "sha256": digest, "attempt": attempt, **extra}


def context_options(cfg: Config) -> dict:
    opts: dict = dict(
        viewport={"width": cfg.viewport[0], "height": cfg.viewport[1]},
        ignore_https_errors=cfg.insecure,
        service_workers="block",       # keeps every response visible to us and the page reproducible
        accept_downloads=True,
    )
    if cfg.user_agent:
        opts["user_agent"] = cfg.user_agent
    if cfg.headers:
        opts["extra_http_headers"] = cfg.headers
    if cfg.storage_state:
        opts["storage_state"] = cfg.storage_state
    return opts


class BrowserHolder:
    """Owns the browser(s); relaunches transparently if Chromium crashed or was killed."""

    def __init__(self, pw, cfg: Config):
        self.pw, self.cfg = pw, cfg
        self.browsers: dict = {}
        self.lock = asyncio.Lock()

    async def get(self, compat: bool = False):
        async with self.lock:
            browser = self.browsers.get(compat)
            if browser is None or not browser.is_connected():
                if browser is not None:
                    log.warning("browser disconnected - relaunching")
                args = ["--disable-dev-shm-usage"]
                if compat:    # remedy for the classic ERR_HTTP2_PROTOCOL_ERROR / ERR_QUIC_* failures
                    args += ["--disable-http2", "--disable-quic"]
                browser = await self.pw.chromium.launch(headless=not self.cfg.headful, args=args,
                                                        proxy=self.cfg.proxy)
                self.browsers[compat] = browser
            return browser

    async def close(self) -> None:
        for browser in self.browsers.values():
            try:
                await browser.close()
            except Exception:
                pass


# ----------------------------------------------------------------------------------------
# Browser helpers
# ----------------------------------------------------------------------------------------
async def _close_quietly(obj) -> None:
    try:
        await obj.close()
    except Exception:
        pass


async def _handle_dialog(dialog) -> None:
    try:
        await (dialog.accept() if dialog.type == "beforeunload" else dialog.dismiss())
    except Exception:
        pass


async def safe_eval(page, js: str, arg=None, default=None):
    """page.evaluate that survives a navigation happening underneath it."""
    for _ in range(2):
        try:
            return await page.evaluate(js, arg)
        except PWError as exc:
            text = str(exc)
            if "context was destroyed" in text or "navigat" in text.lower():
                await asyncio.sleep(1.0)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=5000)
                except PWError:
                    pass
                continue
            log.debug("evaluate failed: %s", short(exc))
            return default
    return default


async def wait_idle(page, seconds: float) -> None:
    """Best-effort 'network idle'. Many pages poll forever, so a timeout is normal, not an error."""
    try:
        await page.wait_for_load_state("networkidle", timeout=int(seconds * 1000))
    except PWError:
        pass


async def wait_out_challenge(page, max_wait: float = 20.0) -> None:
    """Interstitials like 'Just a moment...' usually clear by themselves; give them time."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < max_wait:
        try:
            title = await page.title()
        except PWError:
            title = ""
        if not CHALLENGE_TITLE_RE.search(title or ""):
            return
        await asyncio.sleep(1.0)


async def dismiss_popups(page) -> None:
    for selector in CONSENT_SELECTORS:
        try:
            button = page.locator(selector).first
            if await button.count() and await button.is_visible():
                await button.click(timeout=1500)
                await page.wait_for_timeout(500)
                return
        except PWError:
            continue


async def measure(page, cfg: Config) -> dict:
    dims = {"title": "", "url": page.url, "width": cfg.viewport[0], "height": cfg.viewport[1],
            "textChars": 0, "textSample": "", "media": 0}
    got = await safe_eval(page, JS_MEASURE)
    if isinstance(got, dict):
        dims.update(got)
    return dims


def looks_blocked(dims: dict, status: Optional[int]) -> bool:
    n = dims.get("textChars", 0)
    if BLOCK_TITLE_RE.search(dims.get("title", "")):
        return True
    if n < 3000 and BLOCK_TEXT_RE.search(dims.get("textSample", "")):
        return True
    return status in (401, 403, 429) and n < 1500


# ----------------------------------------------------------------------------------------
# Capture primitives
# ----------------------------------------------------------------------------------------
async def capture_mhtml(ctx, page) -> bytes:
    cdp = await ctx.new_cdp_session(page)
    try:
        snap = await cdp.send("Page.captureSnapshot", {"format": "mhtml"})
    finally:
        try:
            await cdp.detach()
        except Exception:
            pass
    return snap["data"].encode("utf-8")


async def get_dom(page) -> str:
    """The rendered DOM as HTML, including open shadow roots."""
    last: Optional[Exception] = None
    for _ in range(4):
        try:
            html = await page.evaluate(JS_DOM_WITH_SHADOW)
            return html if isinstance(html, str) and html else await page.content()
        except PWError as exc:          # mid-navigation: wait and retry
            last = exc
            await asyncio.sleep(1.0)
    raise last  # type: ignore[misc]


def stitch_tiles(tiles: list, width: int, height: int) -> bytes:
    canvas = Image.new("RGB", (width, height), "white")
    for y, data in tiles:
        with Image.open(io.BytesIO(data)) as im:
            canvas.paste(im.convert("RGB"), (0, y))
    out = io.BytesIO()
    canvas.save(out, "PNG")
    return out.getvalue()


async def capture_screenshot(page, job: Job, dims: dict) -> str:
    cfg = job.cfg
    width = int(min(max(dims["width"], cfg.viewport[0]), 8000))
    height = int(max(dims["height"], 1))
    opts = {"type": "png", "animations": "disabled", "caret": "hide", "timeout": int(cfg.timeout * 2000)}
    dest = job.work / "screenshot.png"

    if width * height <= SHOT_MAX_PIXELS:
        try:
            data = await page.screenshot(full_page=True, **opts)
            if png_size(data)[1] >= height - 4:           # older Chromium builds truncate very tall shots
                atomic_write(dest, data)
                return "screenshot.png"
            job.note("full-page screenshot came out truncated; retaking it in tiles")
        except PWError as exc:
            job.note(f"single-shot screenshot failed ({short(exc)}); retaking it in tiles")

    stitch = Image is not None and width * height <= SHOT_MAX_PIXELS
    tdir = job.work / "screenshot_tiles"
    shutil.rmtree(tdir, ignore_errors=True)
    tiles = []
    for i, y in enumerate(range(0, height, TILE_HEIGHT)):
        clip = {"x": 0, "y": y, "width": width, "height": min(TILE_HEIGHT, height - y)}
        data = await page.screenshot(full_page=True, clip=clip, **opts)
        if stitch:
            tiles.append((y, data))
        else:
            atomic_write(tdir / f"tile_{i:03d}_y{y}.png", data)
    if stitch:
        atomic_write(dest, await asyncio.to_thread(stitch_tiles, tiles, width, height))
        return "screenshot.png"
    job.warn("page is too tall for one PNG; screenshot saved as tiles in screenshot_tiles/")
    return "screenshot_tiles"


async def capture_pdf(page, job: Job, dims: dict) -> str:
    cfg = job.cfg
    width = cfg.viewport[0]          # paper as wide as the viewport => same responsive layout as on screen
    zero = {"top": "0", "right": "0", "bottom": "0", "left": "0"}
    await page.emulate_media(media="screen")
    try:
        if cfg.pdf_single and dims["height"] <= PDF_MAX_SINGLE_PX:
            data = await page.pdf(width=f"{width}px", height=f"{int(dims['height']) + 8}px",
                                  page_ranges="1", print_background=True, margin=zero)
        else:
            if cfg.pdf_single:
                job.warn("page is too tall for a single-page PDF; wrote a paginated PDF instead")
            data = await page.pdf(width=f"{width}px", height=f"{round(width * 1.4142)}px",
                                  print_background=True, margin=zero)
    finally:
        try:
            await page.emulate_media(media="null")
        except PWError:
            pass
    atomic_write(job.work / "page.pdf", data)
    return "page.pdf"


def attach_capture(page, store: ResourceStore, pending: set) -> None:
    """Save every stylesheet / image / font response the page receives, the moment it arrives."""

    async def handle(resp) -> None:
        try:
            req = resp.request
            if req.resource_type not in STORE_TYPES or resp.status != 200:
                return
            headers = resp.headers
            clen = headers.get("content-length", "")
            if clen.isdigit() and int(clen) > store.max:
                return
            body = await resp.body()
            aliases, prev = [], req.redirected_from
            while prev is not None:                 # the DOM may reference the pre-redirect URL
                aliases.append(prev.url)
                prev = prev.redirected_from
            store.add(resp.url, headers.get("content-type", ""), body, aliases)
        except Exception:
            pass        # body gone (aborted / evicted from cache) - fill_gaps() fetches it again later

    def on_response(resp) -> None:
        task = asyncio.ensure_future(handle(resp))
        pending.add(task)
        task.add_done_callback(pending.discard)

    page.on("response", on_response)


async def build_mirror(ctx, page, job: Job, store: Optional[ResourceStore], pending: set) -> str:
    if BeautifulSoup is None or store is None:
        raise RuntimeError("the mirror format needs beautifulsoup4 (pip install beautifulsoup4)")
    await asyncio.gather(*list(pending), return_exceptions=True)     # let in-flight bodies finish saving
    doc_url = page.url
    soup = BeautifulSoup(await get_dom(page), "html.parser")
    unresolved = await fill_gaps(ctx, store, soup, doc_url, job.cfg.max_extra_fetches)
    process_soup(soup, doc_url, make_resolver(store, "assets/"))
    stylesheets = rewrite_css_files(store)
    atomic_write(store.dir.parent / "index.html", finalize_soup(soup, job.url, now_iso()).encode("utf-8"))
    job.meta["mirror"] = {"resources": len(store.unique()), "bytes": store.total, "stylesheets": stylesheets,
                          "unresolved_count": len(unresolved), "unresolved": unresolved[:100]}
    if unresolved:
        job.warn(f"mirror: {len(unresolved)} referenced file(s) could not be downloaded "
                 "(they still point at the live URL)")
    return "mirror/index.html"


async def preflight(job: Job, ctx, n: int) -> None:
    """A plain HTTP request first: spots non-HTML files and gives us raw.html almost for free."""
    cfg = job.cfg
    want_raw = "raw" in cfg.formats and (
        "raw" not in job.artifacts or job.artifacts["raw"].get("http_status", 200) >= 400)
    try:
        r = await ctx.request.get(job.url, timeout=job.nav_ms(n), fail_on_status_code=False, max_redirects=20)
    except Exception as exc:
        job.note(f"plain HTTP request failed ({short(exc)}); relying on the browser")
        return
    headers = {k.lower(): v for k, v in r.headers.items()}
    ctype = headers.get("content-type", "").split(";")[0].strip().lower()
    clen = headers.get("content-length", "")
    if ctype and ctype not in HTML_TYPES and clen.isdigit() and int(clen) > MAX_DIRECT_BYTES:
        raise PermanentError(f"{ctype} file is larger than {MAX_DIRECT_BYTES // 2**20} MB")
    body = await r.body()
    if not ctype:
        sniff = body[:512].lstrip().lower()
        ctype = "text/html" if sniff.startswith((b"<!doctype", b"<html", b"<head", b"<body")) \
            else "application/octet-stream"
    if ctype not in HTML_TYPES and r.status < 400:      # a PDF, image, JSON, archive...: just keep the bytes
        rel = f"download{ext_for(r.url, ctype) or '.bin'}"
        atomic_write(job.work / rel, body)
        job.record("download", rel, n)
        job.direct = True
        job.meta.update(final_url=r.url, http_status=r.status, content_type=ctype)
        job.info("not an HTML page (%s): saved the file as-is", ctype)
        return
    if r.status in RETRY_STATUS and n <= cfg.retries and job.required() == ["raw"]:
        raise RetryableError(f"server answered HTTP {r.status}", retry_after(headers))
    if want_raw and body:
        atomic_write(job.work / "raw.html", body)
        job.record("raw", "raw.html", n, http_status=r.status)     # >= 400 counts as provisional
        if r.status >= 400:
            job.note(f"plain request got HTTP {r.status}")


# ----------------------------------------------------------------------------------------
# One attempt = one fresh browser context: load, stabilise, capture whatever is still missing
# ----------------------------------------------------------------------------------------
async def _attempt(job: Job, ctx, n: int) -> None:
    cfg = job.cfg
    nav_ms = job.nav_ms(n)
    ctx.set_default_timeout(nav_ms)
    ctx.set_default_navigation_timeout(nav_ms)
    rejected = 0
    for cookie in cfg.cookies:               # one by one, so a single bad cookie cannot drop the rest
        try:
            await ctx.add_cookies([cookie])
        except PWError:
            rejected += 1
    if rejected:
        job.warn(f"{rejected} cookie(s) were rejected by the browser")

    todo = job.missing()
    await preflight(job, ctx, n)
    if job.direct or not [k for k in todo if k != "raw"]:
        if "raw" in todo and "raw" not in job.artifacts:
            raise RetryableError("the plain HTTP request produced no body")
        return

    page = await ctx.new_page()
    ctx.on("page", lambda p: asyncio.ensure_future(_close_quietly(p)))          # popups / new tabs
    page.on("dialog", lambda d: asyncio.ensure_future(_handle_dialog(d)))
    page.on("crash", lambda _p: log.warning("[%s] the browser tab crashed", job.tag))

    problems: list = []
    job.failed_requests = problems
    page.on("requestfailed", lambda r: problems.append(
        {"url": r.url, "type": r.resource_type, "error": str(r.failure)}))

    def on_response(resp) -> None:
        if resp.status >= 400:
            problems.append({"url": resp.url, "type": resp.request.resource_type, "error": f"HTTP {resp.status}"})
    page.on("response", on_response)

    store: Optional[ResourceStore] = None
    pending: set = set()
    if "mirror" in todo:
        shutil.rmtree(job.work / "mirror", ignore_errors=True)
        store = ResourceStore(job.work / "mirror" / "assets", int(cfg.max_resource_mb * 1024 * 1024))
        attach_capture(page, store, pending)

    # --- 1. load the page ------------------------------------------------------------------
    wait_until = ("load", "domcontentloaded", "commit")[min(n - 1, 2)]      # less demanding on each retry
    resp = None
    try:
        resp = await page.goto(job.url, wait_until=wait_until, timeout=nav_ms)
    except PWTimeout:
        if page.url in ("", "about:blank"):
            raise
        job.note(f"page had not finished loading after {nav_ms // 1000}s; saving what had loaded")
    status = resp.status if resp is not None else None
    job.meta["http_status"] = status
    if status in RETRY_STATUS and n <= cfg.retries:
        raise RetryableError(f"server answered HTTP {status}", retry_after(resp.headers))
    if status is not None and status >= 400:
        job.warn(f"server answered HTTP {status}")

    # --- 2. let it finish: network, challenges, lazy content, late DOM changes ---------------
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=min(nav_ms, 15_000))
    except PWError:
        pass
    await wait_idle(page, cfg.idle_timeout)
    await wait_out_challenge(page)
    await safe_eval(page, JS_PREPARE, {"expand": cfg.expand})
    if cfg.dismiss_popups:
        await dismiss_popups(page)
    scroll: dict = {}
    if cfg.scroll:
        scroll = await safe_eval(page, JS_SCROLL, {"budgetMs": int(cfg.scroll_seconds * 1000),
                                                    "pauseMs": 300, "stableRounds": 2}, default={}) or {}
        if scroll.get("truncated"):
            job.warn("the page kept growing while scrolling (endless feed?); stopped after --scroll-seconds")
    await safe_eval(page, JS_PROMOTE_LAZY)
    await wait_idle(page, min(cfg.idle_timeout, 8.0))
    settled = await safe_eval(page, JS_SETTLE, {"maxMs": 8000}, default={}) or {}
    await page.wait_for_timeout(int(cfg.settle * 1000))
    await safe_eval(page, JS_QUIET, {"quietMs": 600, "maxMs": 4000})
    dims = await measure(page, cfg)

    # --- 3. sanity checks: did it render, and is it the real page? ---------------------------
    if dims["textChars"] < 5 and dims["media"] == 0:        # essentially empty: a failed render, not a short page
        if n <= cfg.retries:
            raise RetryableError("page rendered blank")
        job.warn("page rendered blank (no text, no images); it may need a login or block automation")
    if looks_blocked(dims, status):
        job.meta["likely_blocked"] = True
        job.warn("this looks like a bot-check / access-denied page, not the real content. savepage.py does "
                 "not bypass bot protection; try --headful, a logged-in --storage-state, or another network")
    if dims["height"] > 150_000:
        job.warn(f"very tall page ({dims['height']} px)")
    if settled.get("broken"):
        job.warn(f"{settled['broken']} image(s) failed to load")
    job.meta.update(final_url=page.url, title=dims["title"], scroll=scroll,
                    page={"width": dims["width"], "height": dims["height"], "text_chars": dims["textChars"],
                          "images": settled.get("images"), "broken_images": settled.get("broken")})

    # --- 4. capture. Each output is independent: one failing never blocks the others ----------
    async def step(kind: str, produce) -> None:
        if kind not in todo:
            return
        try:
            rel = await produce()
            problem = verify_artifact(kind, job.work / rel)
            if problem:
                raise RuntimeError(f"output failed verification: {problem}")
            job.record(kind, rel, n)
            job.info("saved %s", rel)
        except Exception as exc:
            job.note(f"{kind} failed: {short(exc)}")

    async def make_mhtml() -> str:
        atomic_write(job.work / "page.mhtml", await capture_mhtml(ctx, page))
        return "page.mhtml"

    async def make_html() -> str:
        atomic_write(job.work / "rendered.html", (await get_dom(page)).encode("utf-8"))
        return "rendered.html"

    await step("mhtml", make_mhtml)                 # Chromium's own serializer goes first, untouched
    if "html" in todo or "mirror" in todo:
        await safe_eval(page, JS_MATERIALIZE_CSS)
    await step("html", make_html)
    await step("mirror", lambda: build_mirror(ctx, page, job, store, pending))
    if (scroll.get("innerScroller") and scroll.get("height", 0) > cfg.viewport[1] + 100
            and {"png", "pdf"} & set(todo)):        # app scrolls an inner <div>: make the viewport tall enough
        await page.set_viewport_size({"width": cfg.viewport[0], "height": int(min(scroll["height"] + 100, 30_000))})
        await page.wait_for_timeout(600)
        dims.update(await measure(page, cfg))
        job.warn("the page scrolls inside an inner container; the viewport was enlarged for screenshot/PDF")
    await step("png", lambda: capture_screenshot(page, job, dims))
    await step("pdf", lambda: capture_pdf(page, job, dims))


# ----------------------------------------------------------------------------------------
# Retry ladder, bookkeeping, atomic finalisation
# ----------------------------------------------------------------------------------------
async def _run_attempts(job: Job, holder: BrowserHolder) -> None:
    cfg = job.cfg
    total = cfg.retries + 1
    for n in range(1, total + 1):
        t0 = time.time()
        rec: dict = {"attempt": n, "ok": False}
        delay: Optional[float] = None
        give_up = False
        job.notes = []
        job.info("attempt %d/%d%s", n, total, " [compatibility browser]" if job.compat else "")
        try:
            browser = await holder.get(job.compat)
            ctx = await browser.new_context(**context_options(cfg))
            try:
                await asyncio.wait_for(_attempt(job, ctx, n), timeout=job.attempt_timeout)
            finally:
                try:
                    await asyncio.wait_for(ctx.close(), timeout=20)
                except Exception:
                    pass
            rec["ok"] = True
        except RetryableError as exc:
            rec["error"], delay = str(exc), exc.delay
        except PermanentError as exc:
            rec["error"], give_up = str(exc), True
            job.warn(str(exc))
        except asyncio.TimeoutError:
            rec["error"] = f"attempt exceeded {int(job.attempt_timeout)}s and was aborted"
        except Exception as exc:
            rec["error"] = short(exc)
            text = str(exc)
            if re.search(r"ERR_HTTP2|ERR_QUIC|ERR_SPDY", text) and not job.compat:
                job.compat = True               # next attempt uses a browser with HTTP/2 + QUIC disabled
                rec["switch"] = "compatibility browser (HTTP/2 and QUIC disabled)"
            if "ERR_CERT" in text and not cfg.insecure:
                job.warn("TLS certificate error; use --insecure to save pages with invalid certificates")
        rec["seconds"] = round(time.time() - t0, 1)
        rec["notes"] = job.notes
        job.attempts.append(rec)
        if give_up or not job.missing():
            break
        if rec.get("error"):
            job.info("attempt %d failed: %s", n, rec["error"])
        if n < total:
            wait = delay if delay is not None else min(60.0, 2.0 ** n + random.random())   # backoff + jitter
            job.info("retrying in %.0fs", wait)
            await asyncio.sleep(wait)


def build_report(job: Job) -> dict:
    seen, requests = set(), []
    for p in job.failed_requests:
        key = (p["url"], p["error"])
        if key in seen or "ERR_ABORTED" in p["error"]:       # cancelled prefetches etc. are noise
            continue
        seen.add(key)
        requests.append(p)
    return {
        "tool": TOOL,
        "url": job.url,
        "final_url": job.meta.get("final_url"),
        "title": job.meta.get("title"),
        "status": job.status,
        "http_status": job.meta.get("http_status"),
        "likely_blocked": bool(job.meta.get("likely_blocked")),
        "started": datetime.fromtimestamp(job.t0, timezone.utc).isoformat(timespec="seconds"),
        "finished": now_iso(),
        "duration_s": round(time.time() - job.t0, 1),
        "artifacts": job.artifacts,
        "missing": job.missing(),
        "warnings": job.warnings,
        "attempts": job.attempts,
        "page": job.meta.get("page"),
        "scroll": job.meta.get("scroll"),
        "mirror": job.meta.get("mirror"),
        "content_type": job.meta.get("content_type"),
        "failed_requests_count": len(requests),
        "failed_requests": requests[:200],
    }


def _already_ok(directory: Path) -> bool:
    try:
        return json.loads((directory / "report.json").read_text(encoding="utf-8")).get("status") == "ok"
    except Exception:
        return False


def finalize(job: Job) -> None:
    """Publish the work folder atomically; never replace a complete earlier copy with a worse one."""
    if "mirror" not in job.artifacts:
        shutil.rmtree(job.work / "mirror", ignore_errors=True)         # no half-built mirrors
    (job.work / "report.json").write_text(json.dumps(build_report(job), indent=2, ensure_ascii=False),
                                          encoding="utf-8")
    if job.final.exists() and job.status != "ok" and _already_ok(job.final):
        job.location = job.work
        log.warning("[%s] kept the earlier complete copy in %s; this run's incomplete result is in %s",
                    job.tag, job.final, job.work)
        return
    backup = None
    if job.final.exists():
        backup = job.final.with_name(job.final.name + ".old")
        shutil.rmtree(backup, ignore_errors=True)
        os.replace(job.final, backup)
    os.replace(job.work, job.final)
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)
    job.location = job.final


async def run_job(job: Job, holder: BrowserHolder) -> None:
    cfg = job.cfg
    if cfg.resume and _already_ok(job.final):
        job.status, job.location = "skipped", job.final
        job.info("already saved - skipping (--resume)")
        return
    shutil.rmtree(job.work, ignore_errors=True)
    job.work.mkdir(parents=True, exist_ok=True)
    try:
        await _run_attempts(job, holder)
    except Exception as exc:        # a bug or odd page must never take the rest of the batch down
        job.warn(f"unexpected error: {short(exc)}")
        log.debug("traceback", exc_info=True)
    missing = job.missing()
    for kind in missing:
        job.warn(f"could not produce {kind} after {len(job.attempts)} attempt(s) - see report.json")
    if "raw" in cfg.formats and "raw" not in job.artifacts and not job.direct:
        job.warn("raw.html unavailable (the server refused or failed the plain, non-browser request)")
    job.status = "ok" if (job.artifacts and not missing) else ("partial" if job.artifacts else "failed")
    finalize(job)
    job.info("%s -> %s", job.status.upper(), job.location)


# ----------------------------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------------------------
def load_cookies(path: str) -> list:
    """Read cookies from a JSON export (Playwright / browser-extension style) or a Netscape cookies.txt."""
    text = Path(path).read_text(encoding="utf-8", errors="replace").strip()
    cookies: list = []
    if text.startswith(("[", "{")):
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("cookies", [])
        same_site = {"strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None"}
        for c in data:
            if not isinstance(c, dict) or "name" not in c or "value" not in c:
                continue
            ck = {"name": str(c["name"]), "value": str(c["value"]), "path": c.get("path") or "/"}
            if c.get("url"):
                ck["url"] = c["url"]
            elif c.get("domain"):
                ck["domain"] = c["domain"]
            else:
                continue
            exp = c.get("expires", c.get("expirationDate"))
            if isinstance(exp, (int, float)) and exp > 0:
                ck["expires"] = float(exp)
            for flag in ("httpOnly", "secure"):
                if flag in c:
                    ck[flag] = bool(c[flag])
            if str(c.get("sameSite", "")).lower() in same_site:
                ck["sameSite"] = same_site[str(c["sameSite"]).lower()]
            cookies.append(ck)
    else:
        for line in text.splitlines():
            http_only = line.startswith("#HttpOnly_")
            line = line[len("#HttpOnly_"):] if http_only else line
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) != 7:
                continue
            domain, _subdomains, cpath, secure, expires, name, value = parts
            ck = {"name": name, "value": value, "domain": domain, "path": cpath,
                  "secure": secure.upper() == "TRUE", "httpOnly": http_only}
            if expires.isdigit() and int(expires) > 0:
                ck["expires"] = float(expires)
            cookies.append(ck)
    return cookies


def parse_proxy(value: str) -> dict:
    u = urlparse(value if "://" in value else "http://" + value)
    proxy = {"server": f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")}
    if u.username:
        proxy["username"] = unquote(u.username)
    if u.password:
        proxy["password"] = unquote(u.password)
    return proxy


def parse_formats(value: str) -> tuple:
    if value.strip().lower() == "all":
        return ALL_FORMATS
    items = [x.strip().lower() for x in value.split(",") if x.strip()]
    bad = [x for x in items if x not in ALL_FORMATS]
    if bad or not items:
        raise ValueError(f"unknown format(s) {', '.join(bad) or value!r}; choose from: {', '.join(ALL_FORMATS)}")
    return tuple(dict.fromkeys(items))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="savepage.py", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Save complete web pages with a real browser (JavaScript, lazy loading, retries).",
        epilog="Formats: " + ", ".join(ALL_FORMATS) + "\nExit status: 0 all saved, 1 some URL failed, 2 some outputs missing.")
    p.add_argument("urls", nargs="*", help="page URL(s) to save")
    p.add_argument("-f", "--file", metavar="FILE", help="text file with one URL per line (# comments allowed)")
    p.add_argument("-o", "--out", default="saved_pages", metavar="DIR", help="output directory (default: %(default)s)")
    p.add_argument("--formats", default="all", metavar="LIST", help="comma-separated subset of the formats below (default: all)")
    p.add_argument("--retries", type=int, default=3, help="extra attempts per URL after the first (default: %(default)s)")
    p.add_argument("--timeout", type=float, default=45, metavar="SEC", help="navigation timeout; grows 50%% per retry (default: %(default)s)")
    p.add_argument("--idle-timeout", type=float, default=12, metavar="SEC", help="max wait for network idle (default: %(default)s)")
    p.add_argument("--no-scroll", action="store_true", help="do not scroll to trigger lazy loading")
    p.add_argument("--scroll-seconds", type=float, default=30, metavar="SEC", help="scroll time budget, protects against endless feeds (default: %(default)s)")
    p.add_argument("--settle", type=float, default=1.0, metavar="SEC", help="extra pause before capturing (default: %(default)s)")
    p.add_argument("--no-expand", action="store_true", help="do not open <details> elements before capturing")
    p.add_argument("--dismiss-popups", action="store_true", help="click 'Accept' on cookie/consent banners")
    p.add_argument("--viewport", default="1440x900", metavar="WxH", help="browser window size (default: %(default)s)")
    p.add_argument("--user-agent", metavar="UA", help="override the browser's User-Agent")
    p.add_argument("--header", action="append", default=[], metavar="'Name: value'", help="extra HTTP header (repeatable)")
    p.add_argument("--cookies", metavar="FILE", help="cookies from a JSON export or Netscape cookies.txt")
    p.add_argument("--storage-state", metavar="FILE", help="logged-in session created with --login-save")
    p.add_argument("--login-save", metavar="FILE", help="open a visible browser at URL, let you log in, save the session to FILE, exit")
    p.add_argument("--proxy", metavar="URL", help="e.g. http://user:pass@host:3128")
    p.add_argument("--insecure", action="store_true", help="ignore HTTPS certificate errors")
    p.add_argument("--headful", action="store_true", help="show the browser window (PDF export is unavailable)")
    p.add_argument("--pdf-single-page", action="store_true", help="one tall PDF page instead of A4-proportioned pages")
    p.add_argument("--max-resource-mb", type=float, default=25, metavar="MB", help="largest single file kept in the mirror (default: %(default)s)")
    p.add_argument("-j", "--concurrency", type=int, default=1, metavar="N", help="pages saved in parallel (default: %(default)s)")
    p.add_argument("--delay", type=float, default=0, metavar="SEC", help="pause before each page after the first")
    p.add_argument("--resume", action="store_true", help="skip URLs already saved successfully in --out")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p


async def interactive_login(url: str, state_path: str, cfg: Config) -> int:
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(headless=False, proxy=cfg.proxy)
        except PWError as exc:
            print(f"Could not open a visible browser window: {short(exc)}\n"
                  "--login-save needs a desktop session (run it on your own machine, not a headless server).",
                  file=sys.stderr)
            return 1
        try:
            ctx = await browser.new_context(no_viewport=True, ignore_https_errors=cfg.insecure,
                                            user_agent=cfg.user_agent)
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded")
            print("\nA browser window is open. Log in there (including any 2FA), then come back here and press Enter.")
            await asyncio.get_running_loop().run_in_executor(None, sys.stdin.readline)
            await ctx.storage_state(path=state_path)
        except PWError as exc:
            print(f"Could not save the session: {short(exc)}", file=sys.stderr)
            return 1
        finally:
            await browser.close()
    try:
        os.chmod(state_path, 0o600)       # it holds live session cookies
    except OSError:
        pass
    print(f"Session saved to {state_path}  (treat it like a password).\nUse it with:  --storage-state {state_path}")
    return 0


async def run_all(urls: list, cfg: Config) -> list:
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    jobs = [Job(u, cfg) for u in urls]
    gate = asyncio.Semaphore(max(1, cfg.concurrency))
    async with async_playwright() as pw:
        holder = BrowserHolder(pw, cfg)
        try:
            try:
                await holder.get()          # fail fast, once, with an actionable message
            except Exception as exc:
                sys.exit(f"Could not start Chromium: {short(exc)}\n"
                         "Run:  playwright install chromium     (Linux: playwright install --with-deps chromium)")

            async def worker(index: int, job: Job) -> None:
                async with gate:
                    if cfg.delay and index:
                        await asyncio.sleep(cfg.delay)
                    await run_job(job, holder)

            await asyncio.gather(*(worker(i, j) for i, j in enumerate(jobs)))
        finally:
            await holder.close()
    return jobs


def print_summary(jobs: list) -> int:
    labels = {"ok": "OK     ", "partial": "PARTIAL", "failed": "FAILED ", "skipped": "SKIPPED"}
    print("\n" + "=" * 78)
    for j in jobs:
        print(f"{labels.get(j.status, j.status)}  {j.url}")
        if j.location:
            print(f"         -> {j.location}")
        if j.artifacts:
            print(f"         saved: {', '.join(j.artifacts)}")
        if j.missing():
            print(f"         missing: {', '.join(j.missing())}")
        for w in j.warnings[:4]:
            print(f"         ! {w}")
    counts = {s: sum(j.status == s for j in jobs) for s in labels}
    print("=" * 78)
    print("  ".join(f"{counts[s]} {s}" for s in labels if counts[s]))
    if counts["failed"]:
        return 1
    return 2 if counts["partial"] else 0


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("asyncio").setLevel(logging.WARNING)

    raw_urls = list(args.urls)
    if args.file:
        try:
            lines = Path(args.file).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            parser.error(f"cannot read {args.file}: {exc}")
        raw_urls += [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
    urls: list = []
    for raw in raw_urls:
        try:
            url = normalize_url(raw)
        except ValueError as exc:
            parser.error(str(exc))
        if url not in urls:
            urls.append(url)
    if not urls:
        parser.error("give at least one URL, or -f FILE")

    try:
        formats = parse_formats(args.formats)
        m = re.fullmatch(r"(\d{3,5})[xX](\d{3,5})", args.viewport)
        if not m:
            raise ValueError("--viewport must look like 1440x900")
        headers = {}
        for h in args.header:
            name, sep, value = h.partition(":")
            if not sep or not name.strip():
                raise ValueError(f"bad --header {h!r}; use 'Name: value'")
            headers[name.strip()] = value.strip()
        cookies = load_cookies(args.cookies) if args.cookies else []
        proxy = parse_proxy(args.proxy) if args.proxy else None
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.retries < 0 or args.concurrency < 1 or args.timeout <= 0:
        parser.error("--retries must be >= 0, --concurrency >= 1 and --timeout > 0")

    if "mirror" in formats and BeautifulSoup is None:
        log.warning("beautifulsoup4 is not installed: skipping the 'mirror' format (pip install beautifulsoup4)")
        formats = tuple(f for f in formats if f != "mirror")
    if args.headful and "pdf" in formats:
        log.warning("PDF export only works in headless mode: skipping 'pdf' because of --headful")
        formats = tuple(f for f in formats if f != "pdf")
    if not formats:
        parser.error("no usable output formats left")

    cfg = Config(
        out_dir=Path(args.out), formats=formats, retries=args.retries, timeout=args.timeout,
        idle_timeout=args.idle_timeout, scroll=not args.no_scroll, scroll_seconds=args.scroll_seconds,
        settle=args.settle, expand=not args.no_expand, dismiss_popups=args.dismiss_popups,
        viewport=(int(m.group(1)), int(m.group(2))), user_agent=args.user_agent, headers=headers,
        cookies=cookies, storage_state=args.storage_state, proxy=proxy, insecure=args.insecure,
        headful=args.headful, pdf_single=args.pdf_single_page, max_resource_mb=args.max_resource_mb,
        concurrency=args.concurrency, delay=args.delay, resume=args.resume)

    try:
        if args.login_save:
            if len(urls) != 1:
                parser.error("--login-save needs exactly one URL (the login page)")
            return asyncio.run(interactive_login(urls[0], args.login_save, cfg))
        return print_summary(asyncio.run(run_all(urls, cfg)))
    except KeyboardInterrupt:
        print("\ninterrupted - unfinished pages are left in *.partial folders", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
