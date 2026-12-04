#!/usr/bin/env python3
"""resume_editor.py - edit your LaTeX resume in the browser; the PDF rebuilds as you type.

    python resume_editor.py              open the editor for resume.tex in this folder
    python resume_editor.py my.tex       ... for another file
    python resume_editor.py --generate   rewrite resume.tex from resume.json, no browser

First run: your existing resume.tex is imported into resume.json (content) and resume.preamble.tex
(fonts, margins, commands). A copy of the original is kept in .resume-editor/. From then on resume.tex is
generated - change things in the editor (or in resume.json), not in resume.tex.

Needs resume.py and resume_model.py in the same folder. Standard library only (Python 3.8+).
The editor listens on 127.0.0.1 only and requires a per-run secret, so other websites cannot drive it.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import resume as rs
    import resume_model as rm
except ImportError as exc:  # pragma: no cover - friendly message instead of a traceback
    sys.exit(f"{exc}\nKeep resume.py, resume_model.py and resume_editor.py in the same folder.")

MAX_BODY = 8 * 1024 * 1024
KEEP_BACKUPS = 40
BACKUP_EVERY = 120  # seconds between automatic backups while you edit


class ProjectError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp-" + secrets.token_hex(4))
    tmp.write_bytes(data)
    os.replace(str(tmp), str(path))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dump_json(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


class Project:
    """Everything about one resume: files on disk, the document in memory, builds."""

    def __init__(self, tex: Path):
        self.tex = tex
        self.dir = tex.parent
        self.json = tex.with_suffix(".json")
        self.pre = tex.with_name(tex.stem + ".preamble.tex")
        self.meta = self.dir / ".resume-editor"
        self.state_file = self.meta / "state.json"
        self.lock = threading.RLock()
        self.build_lock = threading.Lock()
        self.doc: Dict[str, Any] = {}
        self.preamble = ""
        self.refs: List[str] = []
        self.report: Optional[Dict[str, Any]] = None
        self.last_backup = 0.0
        self.session_backup_done = False
        self.rev = 0  # bumped on every save, so a stale browser tab cannot silently overwrite newer edits
        self.json_sha: Optional[str] = None  # what resume.json held when we last read or wrote it
        self.toolchain_cache: Dict[str, Any] = {}
        self.last_build: Optional[Dict[str, Any]] = None
        self.load()

    # ---------------------------------------------------------------- loading and importing
    def load(self) -> None:
        if self.json.exists():
            try:
                doc = json.loads(self.json.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise ProjectError(f"{self.json.name} is not valid JSON ({exc}). Fix it, or restore a copy from "
                                   f"{self.meta.name}/backups/.")
            problems = rm.validate(doc)
            if problems:
                raise ProjectError(f"{self.json.name} has problems: " + "; ".join(problems[:4]))
            if not self.pre.exists():
                raise ProjectError(f"{self.pre.name} is missing. Put it back, or delete {self.json.name} to import "
                                   f"{self.tex.name} again.")
            self.doc = rm.assign_ids(doc)
            self.preamble = self.pre.read_text(encoding="utf-8")
            self.json_sha = sha(self.json.read_bytes())
        elif self.tex.exists():
            self.import_tex(first=True)
        else:
            raise ProjectError(f"Neither {self.tex.name} nor {self.json.name} exists in {self.dir}.")
        self.render()

    def import_tex(self, first: bool = False) -> Dict[str, Any]:
        raw = self.tex.read_bytes()
        try:
            doc, pre, report = rm.import_tex(raw.decode("utf-8-sig", errors="replace"))
        except ValueError as exc:
            raise ProjectError(str(exc))
        self.meta.mkdir(exist_ok=True)
        if first:
            keep = self.meta / ("original-" + self.tex.name)
            if not keep.exists():
                shutil.copy2(str(self.tex), str(keep))
        else:
            self.backup(force=True)
        data = dump_json(rm.strip_ids(doc))
        atomic_write(self.json, data)
        atomic_write(self.pre, pre.encode("utf-8"))
        self.json_sha = sha(data)
        self.write_state(sha(raw))
        self.doc, self.preamble, self.report = rm.assign_ids(doc), pre, report
        self.rev += 1
        self.render()
        return report

    def json_changed_outside(self) -> bool:
        return bool(self.json_sha) and self.json.exists() and sha(self.json.read_bytes()) != self.json_sha

    def refresh_from_disk(self) -> None:
        """Pick up hand edits to resume.json / resume.preamble.tex made while the editor was open."""
        with self.lock:
            if self.json_changed_outside():
                self.load()  # raises ProjectError if the hand-edited JSON is not valid
                self.rev += 1
            elif self.pre.exists():
                self.preamble = self.pre.read_text(encoding="utf-8")

    # ---------------------------------------------------------------- state, conflicts, backups
    def read_state(self) -> Dict[str, Any]:
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def write_state(self, tex_sha: str) -> None:
        self.meta.mkdir(exist_ok=True)
        atomic_write(self.state_file, dump_json({"texSha": tex_sha}))

    def conflict(self) -> bool:
        """True when resume.tex was changed by something other than this editor."""
        known = self.read_state().get("texSha")
        if not self.tex.exists() or not known:
            return False
        return sha(self.tex.read_bytes()) != known

    def backup(self, force: bool = False) -> None:
        now = time.time()
        if not force and self.session_backup_done and now - self.last_backup < BACKUP_EVERY:
            return
        if not self.json.exists():
            return
        folder = self.meta / "backups"
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{self.tex.stem}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
        payload = {"doc": json.loads(self.json.read_text(encoding="utf-8")),
                   "preamble": self.pre.read_text(encoding="utf-8") if self.pre.exists() else self.preamble}
        atomic_write(folder / name, dump_json(payload))
        self.last_backup, self.session_backup_done = now, True
        for old in sorted(folder.glob(self.tex.stem + "-*.json"))[:-KEEP_BACKUPS]:
            old.unlink()

    def list_backups(self) -> List[Dict[str, Any]]:
        out = []
        folder = self.meta / "backups"
        for p in sorted(folder.glob(self.tex.stem + "-*.json"), reverse=True) if folder.exists() else []:
            try:
                d = json.loads(p.read_text(encoding="utf-8"))["doc"]
                entries = sum(1 for s in d["sections"] for b in s["blocks"] if b["type"] == "entry")
                out.append({"name": p.name, "time": p.stat().st_mtime, "sections": len(d["sections"]), "entries": entries})
            except (OSError, ValueError, KeyError):
                continue
        return out

    def restore(self, name: str) -> Dict[str, Any]:
        if not re.fullmatch(re.escape(self.tex.stem) + r"-\d{8}-\d{6}\.json", name):
            raise ProjectError("Unknown backup.")
        path = self.meta / "backups" / name
        if not path.exists():
            raise ProjectError("That backup no longer exists.", 404)
        data = json.loads(path.read_text(encoding="utf-8"))
        problems = rm.validate(data["doc"])
        if problems:
            raise ProjectError("That backup is damaged: " + problems[0])
        return {"doc": rm.assign_ids(data["doc"]), "preamble": data["preamble"]}

    # ---------------------------------------------------------------- saving and generating
    def render(self) -> bytes:
        tex, self.refs = rm.generate(self.doc, self.preamble)
        eol = "\r\n" if self.doc.get("eol") == "crlf" else "\n"
        self.tex_text = tex
        return tex.replace("\n", eol).encode("utf-8")

    def save(self, doc: Dict[str, Any], preamble: Optional[str] = None, force_tex: bool = False,
             base_rev: Optional[int] = None) -> Dict[str, Any]:
        problems = rm.validate(doc)
        if problems:
            raise ProjectError("Not saved: " + "; ".join(problems[:3]))
        with self.lock:
            if (base_rev is not None and base_rev != self.rev) or self.json_changed_outside():
                raise ProjectError("This resume was changed in another tab, window or program.", 409)
            if preamble is None and self.pre.exists():
                self.preamble = self.pre.read_text(encoding="utf-8")  # a hand edit of the preamble file wins
            self.rev += 1
            self.meta.mkdir(exist_ok=True)
            self.backup()
            self.doc = doc
            if preamble is not None:
                self.preamble = preamble
                atomic_write(self.pre, preamble.encode("utf-8"))
            payload = dump_json(rm.strip_ids(doc))
            atomic_write(self.json, payload)
            self.json_sha = sha(payload)
            data = self.render()
            conflict = self.conflict()
            written = False
            if not conflict or force_tex:
                atomic_write(self.tex, data)
                self.write_state(sha(data))
                conflict, written = False, True
            return {"saved": True, "conflict": conflict, "texWritten": written, "lines": len(self.refs), "rev": self.rev}

    def generate_only(self) -> int:
        with self.lock:
            data = self.render()
            atomic_write(self.tex, data)
            self.write_state(sha(data))
            return len(self.refs)

    # ---------------------------------------------------------------- building
    def toolchain(self, engine: str):
        cached = self.toolchain_cache.get(engine)
        if cached is not None and cached.engine_path:
            return cached
        tc = rs.detect_toolchain(engine)  # a missing TeX is looked up again, in case it was installed meanwhile
        self.toolchain_cache[engine] = tc
        return tc

    def _ref(self, line: int) -> str:
        return self.refs[line - 1] if 0 < line <= len(self.refs) else ""

    def build(self) -> Dict[str, Any]:
        with self.build_lock:
            if not self.tex.exists() or not self.conflict():  # keep resume.tex in step with the editor before building it
                if self.pre.exists():
                    self.preamble = self.pre.read_text(encoding="utf-8")
                data = self.render()
                if not self.tex.exists() or sha(self.tex.read_bytes()) != sha(data):
                    atomic_write(self.tex, data)
                    self.write_state(sha(data))
            started = time.perf_counter()
            text = rs.read_source(self.tex)
            # line -> item mapping is only valid when the file on disk is exactly what the editor generated
            matches_editor = sha(self.tex.read_bytes()) == sha(self.render())
            name = self.tex.name
            problems: List[Dict[str, Any]] = []

            def add(d, source):
                problems.append({"file": d.file, "line": d.line, "severity": d.severity, "message": d.message,
                                 "source": source, "ref": self._ref(d.line) if (matches_editor and d.file == name) else ""})

            for d in rs.lint(text, name):
                add(d, "lint")
            engine = rs.choose_engine(text, None)
            tc = self.toolchain(engine)
            if not tc.engine_path:
                return self._finish({"ok": False, "needsTeX": True, "problems": problems, "hints": rs.no_engine_hints(engine),
                                     "seconds": 0})
            if tc.kpsewhich:
                missing = rs.missing_packages(tc.kpsewhich, rs.required_packages(text), self.dir)
                if missing and not tc.miktex:
                    for pkg in missing:
                        problems.append({"file": name, "line": rs.package_line(text, pkg), "severity": "error", "source": "tex",
                                         "message": f"LaTeX package '{pkg}' is not installed", "ref": "preamble"})
                    return self._finish({"ok": False, "problems": problems, "hints": rs.install_hints(missing), "seconds": 0})
            args = SimpleNamespace(no_latexmk=False, force=False, verbose=False, timeout=300, synctex=True)
            res = rs.compile_tex(self.tex, tc, args)
            for d in res.errors + res.warnings:
                add(d, "tex")
            out: Dict[str, Any] = {"ok": res.ok, "pages": res.pages, "passes": res.passes, "method": res.method,
                                   "seconds": round(time.perf_counter() - started, 2), "problems": problems}
            if res.ok:
                dest = self.tex.with_suffix(".pdf")
                try:
                    shutil.copy2(str(res.pdf), str(dest))
                except PermissionError:
                    out["note"] = (f"Could not overwrite {dest.name} (open in a viewer that locks files?). "
                                   f"The preview shows the fresh build.")
                    dest = res.pdf
                out["pageOf"] = self.page_map() if matches_editor else {}
            return self._finish(out)

    def _finish(self, out: Dict[str, Any]) -> Dict[str, Any]:
        out["hasPdf"] = self.final_pdf() is not None
        out["pdfVersion"] = self.pdf_version()
        self.last_build = out
        return out

    def final_pdf(self) -> Optional[Path]:
        for p in (self.tex.with_suffix(".pdf"), self.dir / rs.BUILD_DIR / (self.tex.stem + ".pdf")):
            if p.is_file():
                return p
        return None

    def pdf_version(self) -> int:
        p = self.final_pdf()
        return int(p.stat().st_mtime * 1000) if p else 0

    def page_map(self) -> Dict[str, int]:
        """Which PDF page each section / block starts on, read from SyncTeX (so the preview can follow your edits)."""
        path = self.dir / rs.BUILD_DIR / (self.tex.stem + ".synctex.gz")
        if not path.is_file():
            return {}
        line_page: Dict[int, int] = {}
        sheet, tag = 0, None
        try:
            with gzip.open(str(path), "rt", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    if raw.startswith("Input:"):
                        parts = raw.strip().split(":", 2)
                        if len(parts) == 3 and os.path.basename(parts[2]) == self.tex.name and tag is None:
                            tag = parts[1]
                    elif raw.startswith("{"):
                        sheet = int(raw[1:].strip() or 0)
                    else:
                        m = re.match(r"^[\(\[hvkgx\$](\d+),(\d+):", raw)
                        if m and m.group(1) == tag and sheet:
                            ln = int(m.group(2))
                            if ln not in line_page or sheet < line_page[ln]:
                                line_page[ln] = sheet
        except (OSError, ValueError, EOFError):
            return {}
        pages: Dict[str, int] = {}
        for ln, pg in line_page.items():
            ref = self._ref(ln)
            if ref[:2] in ("s:", "b:"):
                key = ref[2:]  # section / block id
            elif ref[:2] == "f:":
                key = ref.split(":")[1]  # f:<block id>:<field>
            else:
                continue
            if key and (key not in pages or pg < pages[key]):
                pages[key] = pg
        return pages


# ------------------------------------------------------------------ HTTP


class Handler(BaseHTTPRequestHandler):
    server_version = "ResumeEditor/1.0"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> "App":
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.app.verbose:
            sys.stderr.write("  " + (fmt % args) + "\n")

    # -- plumbing
    def send_bytes(self, status: int, body: bytes, ctype: str, extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj: Any, status: int = 200) -> None:
        self.send_bytes(status, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def body_json(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self.close_connection = True
            raise ProjectError("That request is too large.", 413)
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise ProjectError("The request was not valid JSON.")

    def allowed(self, api_token_in_query: bool = False) -> bool:
        self.close_connection = True  # rejected requests never get to read their body; reset below on success
        host = (self.headers.get("Host") or "").lower()
        if host not in self.app.hosts:  # DNS-rebinding guard
            self.send_json({"error": "Unexpected Host header."}, 403)
            return False
        origin = self.headers.get("Origin")
        if origin and origin.lower() not in self.app.origins:
            self.send_json({"error": "Cross-site requests are not allowed."}, 403)
            return False
        if self.path.startswith("/api/"):
            token = self.headers.get("X-Editor-Token") or ""
            if api_token_in_query:
                token = token or (parse_qs(urlparse(self.path).query).get("t") or [""])[0]
            if not hmac.compare_digest(token, self.app.token):
                self.send_json({"error": "Missing or wrong editor token. Reload the page."}, 403)
                return False
        self.close_connection = False
        return True

    def dispatch(self, method: str) -> None:
        path = urlparse(self.path).path
        if not self.allowed(api_token_in_query=(method == "GET" and path == "/api/pdf")):
            return
        try:
            self.route(method, path)
        except ProjectError as exc:
            self.send_json({"error": str(exc)}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001 - report to the UI, log for the terminal
            traceback.print_exc()
            self.send_json({"error": f"Internal error: {exc}"}, 500)

    def do_GET(self) -> None:  # noqa: N802
        self.dispatch("GET")

    def do_PUT(self) -> None:  # noqa: N802
        self.dispatch("PUT")

    def do_POST(self) -> None:  # noqa: N802
        self.dispatch("POST")

    # -- routes
    def route(self, method: str, path: str) -> None:
        app, proj = self.app, self.app.project
        if method == "GET" and path == "/":
            html = app.ui_html.replace("{{TOKEN}}", app.token).replace("{{NAME}}", proj.tex.name)
            return self.send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8",
                                   {"Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                    "script-src 'self' 'unsafe-inline'; frame-src 'self'; object-src 'self'; frame-ancestors 'self'"})
        if method == "GET" and path == "/favicon.ico":
            return self.send_bytes(204, b"", "image/x-icon")
        if method == "GET" and path == "/api/state":
            proj.refresh_from_disk()
            engine = rs.choose_engine(proj.tex.read_text(encoding="utf-8", errors="replace") if proj.tex.exists() else "", None)
            tc = proj.toolchain(engine)
            report, proj.report = proj.report, None  # the import summary is shown once, to the first page that loads
            return self.send_json({
                "doc": proj.doc, "preamble": proj.preamble, "report": report, "conflict": proj.conflict(), "rev": proj.rev,
                "project": {"name": proj.tex.name, "dir": str(proj.dir), "json": proj.json.name, "preamble": proj.pre.name,
                            "original": ".resume-editor/original-" + proj.tex.name},
                "tex": {"engine": engine, "found": bool(tc.engine_path), "info": tc.engine_info, "latexmk": bool(tc.latexmk)},
                "hasPdf": proj.final_pdf() is not None, "pdfVersion": proj.pdf_version(), "lastBuild": proj.last_build})
        if method == "PUT" and path == "/api/doc":
            body = self.body_json()
            return self.send_json(proj.save(body.get("doc"), body.get("preamble"), bool(body.get("forceTex")), body.get("baseRev")))
        if method == "POST" and path == "/api/build":
            return self.send_json(proj.build())
        if method == "GET" and path == "/api/pdf":
            pdf = proj.final_pdf()
            if not pdf:
                raise ProjectError("No PDF yet - build once first.", 404)
            q = parse_qs(urlparse(self.path).query)
            disp = "attachment" if q.get("download") else "inline"
            return self.send_bytes(200, pdf.read_bytes(), "application/pdf", {"Content-Disposition": f'{disp}; filename="{proj.tex.stem}.pdf"'})
        if method == "GET" and path == "/api/tex":
            return self.send_json({"tex": proj.tex_text, "refs": proj.refs})
        if method == "POST" and path == "/api/import":
            report = proj.import_tex()
            return self.send_json({"doc": proj.doc, "preamble": proj.preamble, "report": report, "conflict": False, "rev": proj.rev})
        if method == "POST" and path == "/api/overwrite-tex":
            body = self.body_json()
            return self.send_json(proj.save(body.get("doc"), body.get("preamble"), force_tex=True, base_rev=body.get("baseRev")))
        if method == "GET" and path == "/api/backups":
            return self.send_json({"backups": proj.list_backups()})
        if method == "POST" and path == "/api/restore":
            return self.send_json(proj.restore(str(self.body_json().get("name", ""))))
        if method == "POST" and path == "/api/quit":
            self.send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        raise ProjectError("Not found.", 404)


class App:
    def __init__(self, project: Project, port: int, verbose: bool = False):
        self.project, self.port, self.verbose = project, port, verbose
        self.token = secrets.token_urlsafe(24)
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{h}" for h in self.hosts}
        self.ui_html = UI_HTML


def pick_port(preferred: int) -> int:
    for port in range(preferred, preferred + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise SystemExit(f"No free port between {preferred} and {preferred + 29}. Use --port.")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Edit your LaTeX resume in the browser.")
    ap.add_argument("file", nargs="?", help="the .tex file (default: resume.tex)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    ap.add_argument("--generate", action="store_true", help="rewrite the .tex from the .json and exit")
    ap.add_argument("-v", "--verbose", action="store_true", help="log every request")
    args = ap.parse_args(argv)

    tex = rs.find_source(args.file)
    try:
        project = Project(tex)
    except ProjectError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.generate:
        print(f"{rs.OK} wrote {tex.name} ({project.generate_only()} lines) from {project.json.name}")
        return 0

    port = pick_port(args.port)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.app = App(project, port, args.verbose)  # type: ignore[attr-defined]
    url = f"http://127.0.0.1:{port}/"
    if project.report:
        r = project.report
        print(f"Imported {tex.name}: {r['sections']} sections, {r['entries']} entries, {r['bullets']} bullets "
              f"({r['hiddenBullets']} hidden bullets, {r['hiddenEntries']} hidden entries, {len(r['raw'])} kept as raw LaTeX).")
        print(f"Your original is kept in {project.meta.name}/original-{tex.name}.\n")
    print(f"Resume editor for {tex.name}: {url}\nPress Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
    return 0


# ------------------------------------------------------------------ the browser UI (served at /)

UI_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="token" content="{{TOKEN}}">
<meta name="color-scheme" content="light dark">
<title>{{NAME}} - Resume editor</title>
<style>
:root {
  color-scheme: light dark;
  --ui: "Segoe UI Variable Text", "Segoe UI", system-ui, -apple-system, "Helvetica Neue", Arial, sans-serif;
  --serif: "Latin Modern Roman", "CMU Serif", Cambria, Georgia, "Times New Roman", serif;
  --mono: ui-monospace, "Cascadia Code", "SF Mono", Consolas, Menlo, monospace;
  --bg: #edf0f4; --panel: #ffffff; --panel-2: #f5f7fa; --ink: #161a21; --muted: #566170; --faint: #8791a0;
  --line: #dae0e8; --line-2: #c4ccd7; --accent: #004f90; --accent-hi: #0a67b8; --on-accent: #ffffff; --accent-soft: #e1ecf7;
  --desk: #c7ced8; --ok: #15724a; --ok-soft: #dff3e8; --warn: #8a5200; --warn-soft: #fff0cf; --bad: #b3261e; --bad-soft: #fbe3e0;
  --shadow: 0 1px 2px rgba(20, 30, 50, .1), 0 10px 28px rgba(20, 30, 50, .16);
  --r: 6px;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0e1217; --panel: #161b22; --panel-2: #1b2129; --ink: #e6eaf0; --muted: #9aa5b4; --faint: #6f7a89;
    --line: #262e39; --line-2: #344050; --accent: #6db3f2; --accent-hi: #8cc4f6; --on-accent: #08111b; --accent-soft: #18283a;
    --desk: #0a0d11; --ok: #5cd39a; --ok-soft: #12291f; --warn: #f0b454; --warn-soft: #2b2210; --bad: #ff8a80; --bad-soft: #341a19;
    --shadow: 0 1px 2px rgba(0, 0, 0, .4), 0 12px 34px rgba(0, 0, 0, .55);
  }
}
* { box-sizing: border-box; }
html, body { height: 100%; margin: 0; }
body { background: var(--bg); color: var(--ink); font: 14px/1.45 var(--ui); -webkit-font-smoothing: antialiased; }
button, input, select, textarea { font: inherit; color: inherit; }
button { cursor: pointer; }
svg { width: 16px; height: 16px; fill: none; stroke: currentColor; stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round; flex: none; }
[hidden] { display: none !important; }
:focus-visible { outline: 2px solid var(--accent-hi); outline-offset: 2px; border-radius: 3px; }
::selection { background: var(--accent-soft); }

/* ---------- layout ---------- */
#app { height: 100%; display: grid; grid-template-rows: 52px minmax(0, 1fr); grid-template-columns: 312px minmax(420px, 1fr) minmax(380px, 1.05fr); }
.top { grid-column: 1 / -1; display: flex; align-items: center; gap: 10px; padding: 0 14px; background: var(--panel); border-bottom: 1px solid var(--line); min-width: 0; }
.outline { background: var(--panel-2); border-right: 1px solid var(--line); display: flex; flex-direction: column; min-height: 0; }
.editor { background: var(--panel); min-height: 0; overflow: auto; border-right: 1px solid var(--line); }
.preview { background: var(--desk); display: flex; flex-direction: column; min-height: 0; min-width: 0; }

/* ---------- top bar ---------- */
.brand { font-weight: 650; letter-spacing: .1px; white-space: nowrap; }
.file-chip { color: var(--muted); font-family: var(--mono); font-size: 12.5px; padding: 3px 8px; border: 1px solid var(--line); border-radius: 999px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 22ch; }
.spacer { flex: 1; min-width: 4px; }
.status { display: inline-flex; align-items: center; gap: 7px; color: var(--muted); font-size: 13px; white-space: nowrap; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--faint); }
.status.ok .dot { background: var(--ok); } .status.busy .dot { background: var(--accent-hi); animation: pulse 1s ease-in-out infinite; }
.status.warn .dot { background: var(--warn); } .status.bad .dot { background: var(--bad); }
@keyframes pulse { 50% { opacity: .35; } }
.btn { display: inline-flex; align-items: center; gap: 7px; height: 32px; padding: 0 12px; border: 1px solid var(--line-2); border-radius: var(--r); background: var(--panel); white-space: nowrap; }
.btn:hover { background: var(--panel-2); border-color: var(--faint); }
.btn.primary { background: var(--accent); border-color: var(--accent); color: var(--on-accent); font-weight: 600; }
.btn.primary:hover { background: var(--accent-hi); border-color: var(--accent-hi); }
.btn.small { height: 28px; padding: 0 9px; font-size: 13px; }
.btn.danger { color: var(--bad); }
.btn[disabled] { opacity: .5; cursor: default; }
.icon-btn { display: inline-grid; place-items: center; width: 30px; height: 30px; border: 1px solid transparent; border-radius: var(--r); background: transparent; color: var(--muted); }
.icon-btn:hover:not([disabled]) { background: var(--panel-2); color: var(--ink); border-color: var(--line); }
.icon-btn[disabled] { opacity: .35; cursor: default; }
.icon-btn.on { color: var(--accent); }
.switch { display: inline-flex; align-items: center; gap: 8px; cursor: pointer; user-select: none; font-size: 13px; color: var(--muted); }
.switch input { appearance: none; width: 30px; height: 18px; border-radius: 999px; background: var(--line-2); position: relative; margin: 0; cursor: pointer; transition: background .15s; }
.switch input::after { content: ""; position: absolute; top: 2px; left: 2px; width: 14px; height: 14px; border-radius: 50%; background: #fff; transition: transform .15s; box-shadow: 0 1px 2px rgba(0, 0, 0, .3); }
.switch input:checked { background: var(--accent); } .switch input:checked::after { transform: translateX(12px); }
.pane-switch { display: none; border: 1px solid var(--line-2); border-radius: var(--r); overflow: hidden; }
.pane-switch button { border: 0; background: transparent; height: 30px; padding: 0 11px; color: var(--muted); }
.pane-switch button[aria-pressed="true"] { background: var(--accent); color: var(--on-accent); }

/* ---------- outline ---------- */
.ol-head { padding: 12px 12px 8px; display: grid; gap: 8px; }
.search { position: relative; }
.search svg { position: absolute; left: 9px; top: 8px; color: var(--faint); }
.search input { width: 100%; height: 32px; padding: 0 10px 0 30px; border: 1px solid var(--line-2); border-radius: var(--r); background: var(--panel); }
.tree { overflow: auto; padding: 4px 8px 12px; flex: 1; min-height: 0; }
.row { position: relative; display: flex; align-items: center; gap: 2px; min-height: 30px; border-radius: var(--r); padding: 0 4px 0 2px; }
.row:hover { background: rgba(120, 140, 170, .12); }
.row.sel { background: var(--accent-soft); }
.row.sel::before { content: ""; position: absolute; left: -2px; top: 5px; bottom: 5px; width: 3px; border-radius: 2px; background: var(--accent); }
.row .main { flex: 1; min-width: 0; display: flex; align-items: baseline; gap: 8px; border: 0; background: transparent; text-align: left; padding: 5px 4px; border-radius: 4px; }
.row .lbl { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.row .meta { margin-left: auto; color: var(--faint); font-size: 12px; white-space: nowrap; flex: none; padding-left: 6px; }
.row .acts { display: none; gap: 0; flex: none; }
.row:hover .acts, .row:focus-within .acts { display: flex; }
.row:hover .meta, .row:focus-within .meta { display: none; }
.row.is-hidden .lbl { color: var(--faint); font-style: italic; }
.row.is-hidden .main::after { content: "hidden"; font-size: 11px; color: var(--faint); border: 1px dashed var(--line-2); border-radius: 999px; padding: 0 6px; order: 3; }
.row.is-hidden:hover .main::after, .row.is-hidden:focus-within .main::after { display: none; }
.row .icon-btn { width: 26px; height: 26px; }
.sec-row { margin-top: 6px; font-weight: 600; }
.sec-row .lbl { font-weight: 600; }
.chev { transition: transform .12s; } .chev[aria-expanded="false"] svg { transform: rotate(-90deg); }
.count { color: var(--faint); font-weight: 400; font-size: 12px; }
.indent { padding-left: 18px; }
.grip { color: var(--faint); cursor: grab; display: inline-grid; place-items: center; width: 18px; height: 24px; border: 0; background: transparent; padding: 0; flex: none; }
.row .grip { opacity: 0; } .row:hover .grip, .row:focus-within .grip { opacity: 1; }
.drop-before::after, .drop-after::after { content: ""; position: absolute; left: 6px; right: 6px; height: 2px; background: var(--accent-hi); border-radius: 2px; }
.drop-before::after { top: -1px; } .drop-after::after { bottom: -1px; }
.row.dragging { opacity: .4; }
.ol-foot { padding: 8px 12px 12px; border-top: 1px solid var(--line); display: flex; gap: 8px; }
.empty-note { color: var(--muted); padding: 14px 10px; }

/* ---------- editor ---------- */
.ed-head { position: sticky; top: 0; z-index: 3; display: flex; align-items: center; gap: 8px; padding: 10px 20px; background: var(--panel); border-bottom: 1px solid var(--line); min-height: 52px; }
.ed-head h2 { margin: 0; font-size: 16px; font-weight: 650; flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ed-head .crumb { color: var(--muted); font-size: 12.5px; }
.ed-inner { max-width: 720px; margin: 0 auto; padding: 18px 20px 120px; display: grid; gap: 18px; }
.field { display: grid; gap: 5px; min-width: 0; }
.field > label, .group > .glabel { font-size: 12.5px; font-weight: 600; color: var(--muted); }
.hint { margin: 0; font-size: 12.5px; color: var(--faint); }
.inp { width: 100%; padding: 7px 10px; border: 1px solid var(--line-2); border-radius: var(--r); background: var(--panel); font: 15.5px/1.4 var(--serif); resize: none; display: block; }
.inp:hover { border-color: var(--faint); }
.inp:focus { outline: 2px solid var(--accent-hi); outline-offset: -1px; border-color: transparent; }
.inp.mono { font: 13px/1.5 var(--mono); resize: vertical; }
.inp.ui { font: 14px/1.4 var(--ui); }
select.inp { font: 14px var(--ui); padding-right: 24px; }
.issues { display: grid; gap: 3px; } .issues:empty { display: none; }
.issue { font-size: 12.5px; padding: 3px 8px; border-radius: 4px; }
.issue.error { background: var(--bad-soft); color: var(--bad); } .issue.note { background: var(--warn-soft); color: var(--warn); }
.group { display: grid; gap: 8px; min-width: 0; }
.two { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
.inline { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.blist { display: grid; gap: 6px; }
.brow { position: relative; display: grid; grid-template-columns: 18px minmax(0, 1fr) auto; gap: 4px; align-items: start; padding: 2px 0; border-radius: var(--r); }
.brow .grip { margin-top: 6px; }
.brow .bacts { display: flex; margin-top: 3px; }
.brow.is-hidden .inp { color: var(--faint); font-style: italic; background: var(--panel-2); border-style: dashed; }
.brow.dragging { opacity: .4; }
.bullet-dot { color: var(--faint); }
.banner { display: flex; gap: 10px; align-items: flex-start; padding: 10px 12px; border-radius: var(--r); border: 1px solid var(--line-2); background: var(--panel-2); }
.banner.warn { background: var(--warn-soft); border-color: transparent; color: var(--ink); } .banner.bad { background: var(--bad-soft); border-color: transparent; }
.banner .grow { flex: 1; min-width: 0; } .banner p { margin: 0 0 6px; }
details.fold > summary { cursor: pointer; color: var(--muted); font-size: 12.5px; font-weight: 600; padding: 2px 0; }
details.fold[open] > summary { margin-bottom: 8px; }
.kv { display: flex; gap: 10px; align-items: center; }
.contact-row { display: grid; grid-template-columns: 150px minmax(0, 1fr) auto; gap: 6px 8px; align-items: start; padding-bottom: 12px; border-bottom: 1px solid var(--line); }
.contact-row:last-child { border-bottom: 0; padding-bottom: 0; }
.contact-row > :nth-child(1) { grid-column: 1; grid-row: 1; } .contact-row > :nth-child(2) { grid-column: 2; grid-row: 1; }
.contact-row > :nth-child(3) { grid-column: 2; grid-row: 2; } .contact-row > :nth-child(4) { grid-column: 3; grid-row: 1; }
.contact-row .inp { font-size: 14.5px; }

/* ---------- preview ---------- */
.pv-head { display: flex; align-items: center; gap: 8px; padding: 0 12px; height: 44px; background: var(--panel); border-bottom: 1px solid var(--line); }
.tabs { display: flex; gap: 2px; height: 100%; }
.tab { border: 0; background: transparent; padding: 0 12px; color: var(--muted); border-bottom: 2px solid transparent; height: 100%; display: inline-flex; align-items: center; gap: 6px; }
.tab[aria-selected="true"] { color: var(--ink); border-bottom-color: var(--accent); font-weight: 600; }
.badge { min-width: 18px; height: 18px; padding: 0 5px; border-radius: 9px; background: var(--bad); color: #fff; font-size: 11.5px; display: inline-grid; place-items: center; }
.badge.warn { background: var(--warn); color: #fff; }
.pv-body { flex: 1; min-height: 0; position: relative; display: flex; flex-direction: column; }
.pv-banner { padding: 8px 14px; background: var(--warn-soft); color: var(--ink); font-size: 13px; border-bottom: 1px solid var(--line); display: flex; gap: 10px; align-items: center; }
.pv-banner.bad { background: var(--bad-soft); }
.desk { flex: 1; min-height: 0; padding: 16px 18px; display: flex; }
#pdf { width: 100%; height: 100%; border: 0; background: #fff; box-shadow: var(--shadow); border-radius: 2px; }
.paper-empty { margin: auto; width: min(360px, 88%); aspect-ratio: 8.5 / 11; background: #fff; color: #3b4452; box-shadow: var(--shadow); border-radius: 2px; padding: 8% 9%; display: flex; flex-direction: column; gap: 10px; font: 15px/1.5 var(--serif); }
.paper-empty h3 { margin: 0 0 4px; font: 600 20px/1.2 var(--serif); color: #161a21; }
.paper-empty p { margin: 0; } .paper-empty .btn { align-self: flex-start; font-family: var(--ui); margin-top: 6px; }
.paper-empty pre { margin: 0; white-space: pre-wrap; font: 12px/1.5 var(--mono); background: #f2f4f7; padding: 8px; border-radius: 4px; }
.panel-scroll { flex: 1; min-height: 0; overflow: auto; background: var(--panel); }
.tex { margin: 0; padding: 10px 0; font: 12.5px/1.55 var(--mono); counter-reset: n; }
.tex .ln { display: block; padding: 0 14px 0 0; white-space: pre; cursor: pointer; }
.tex .ln::before { content: attr(data-n); display: inline-block; width: 52px; padding-right: 12px; text-align: right; color: var(--faint); user-select: none; }
.tex .ln:hover { background: var(--panel-2); } .tex .ln.bad { background: var(--bad-soft); } .tex .ln.warn { background: var(--warn-soft); } .tex .ln.cur { outline: 1px solid var(--accent); outline-offset: -1px; }
.problems { padding: 8px; display: grid; gap: 6px; align-content: start; }
.problem { display: grid; grid-template-columns: 20px 1fr; gap: 8px; text-align: left; border: 1px solid var(--line); background: var(--panel); border-radius: var(--r); padding: 9px 10px; width: 100%; }
.problem:hover { border-color: var(--line-2); background: var(--panel-2); }
.problem .sev { width: 8px; height: 8px; border-radius: 50%; margin-top: 7px; background: var(--bad); } .problem.warning .sev { background: var(--warn); } .problem.info .sev { background: var(--accent-hi); }
.problem .where { color: var(--muted); font-size: 12.5px; }
.problem .msg { overflow-wrap: anywhere; }
.hints { margin: 8px 0 0; padding: 8px 10px; background: var(--panel-2); border-radius: var(--r); font: 12.5px/1.6 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere; }

/* ---------- overlays ---------- */
.menu { position: fixed; z-index: 50; min-width: 230px; max-width: 320px; padding: 5px; background: var(--panel); border: 1px solid var(--line-2); border-radius: 8px; box-shadow: var(--shadow); }
.menu-item { display: grid; grid-template-columns: 20px 1fr; column-gap: 8px; row-gap: 0; align-items: center; width: 100%; text-align: left; border: 0; background: transparent; padding: 7px 9px; border-radius: 5px; }
.menu-item:hover, .menu-item:focus-visible { background: var(--accent-soft); outline: none; }
.menu-item small { grid-column: 2; color: var(--muted); }
.menu hr { border: 0; border-top: 1px solid var(--line); margin: 5px 2px; }
dialog { border: 1px solid var(--line-2); border-radius: 10px; padding: 0; background: var(--panel); color: var(--ink); box-shadow: var(--shadow); width: min(560px, calc(100vw - 32px)); max-height: calc(100vh - 48px); }
dialog::backdrop { background: rgba(10, 16, 26, .5); }
.dlg { padding: 20px 22px 16px; display: grid; gap: 14px; max-height: calc(100vh - 56px); overflow: auto; }
.dlg h2 { margin: 0; font-size: 17px; }
.dlg p { margin: 0; color: var(--muted); } .dlg ul { margin: 0; padding-left: 18px; display: grid; gap: 4px; }
.dlg-actions { display: flex; justify-content: flex-end; gap: 8px; }
.hist { display: grid; gap: 6px; max-height: 50vh; overflow: auto; }
.hist-row { display: flex; align-items: center; gap: 10px; padding: 8px 10px; border: 1px solid var(--line); border-radius: var(--r); }
.hist-row .grow { flex: 1; } .hist-row small { color: var(--muted); display: block; }
#toasts { position: fixed; left: 16px; bottom: 16px; z-index: 80; display: grid; gap: 8px; }
.toast { display: flex; gap: 12px; align-items: center; padding: 10px 12px 10px 14px; border-radius: 8px; background: var(--ink); color: var(--bg); box-shadow: var(--shadow); max-width: min(440px, 92vw); }
.toast button { border: 0; background: transparent; color: var(--accent-hi); font-weight: 650; padding: 2px 6px; }
@media (prefers-color-scheme: dark) { .toast button { color: var(--accent); } }
.loading { display: grid; place-items: center; height: 100%; color: var(--muted); }
.stopped { position: fixed; inset: 0; z-index: 100; display: grid; place-items: center; background: var(--bg); text-align: center; padding: 24px; }

/* ---------- responsive ---------- */
@media (max-width: 1180px) {
  #app { grid-template-columns: 280px minmax(0, 1fr); }
  .pane-switch { display: inline-flex; }
  #app[data-pane="edit"] .preview, #app[data-pane="outline"] .preview { display: none; }
  #app[data-pane="preview"] .editor { display: none; }
  #app[data-pane="preview"] .preview { grid-column: 2; }
  .editor { border-right: 0; }
}
@media (max-width: 760px) {
  #app { grid-template-columns: minmax(0, 1fr); }
  #app[data-pane="outline"] .outline { display: flex; } #app[data-pane="edit"] .outline, #app[data-pane="preview"] .outline { display: none; }
  #app[data-pane="outline"] .editor { display: none; } #app[data-pane="preview"] .preview { grid-column: 1; }
  .file-chip, .status.save { display: none; }
  .two, .contact-row { grid-template-columns: 1fr; }
  .contact-row > * { grid-column: 1 !important; grid-row: auto !important; }
}
@media (prefers-reduced-motion: reduce) { * { animation: none !important; transition: none !important; } }
.ic { display: inline-flex; align-items: center; justify-content: center; }
#banners:not(:empty) { display: grid; gap: 8px; padding: 12px 20px 0; max-width: 760px; margin: 0 auto; }
/* keep scrolled-to and focused fields clear of the sticky heading bar */
.editor { scroll-padding-top: 76px; scroll-padding-bottom: 28px; }
.inp, .brow, .contact-row { scroll-margin-top: 76px; scroll-margin-bottom: 28px; }

.editor { display: flex; flex-direction: column; }
#editor-body { flex: 1 0 auto; }
.fmtbar { position: sticky; bottom: 0; z-index: 4; display: flex; align-items: center; gap: 6px; padding: 7px 20px; background: var(--panel); border-top: 1px solid var(--line); flex: none; }
.fmt-label { color: var(--muted); font-size: 12.5px; font-weight: 600; margin-right: 4px; }
.fmtbar button { height: 26px; min-width: 30px; padding: 0 9px; border: 1px solid var(--line-2); border-radius: 5px; background: var(--panel-2); display: inline-flex; align-items: center; justify-content: center; gap: 5px; font-size: 13px; }
.fmtbar button:hover:not([disabled]) { border-color: var(--faint); background: var(--panel); }
.fmtbar button[disabled] { opacity: .45; cursor: default; }
.fmt-msg { margin-left: auto; color: var(--faint); font-size: 12.5px; text-align: right; }
.ed-inner { padding-bottom: 60px; }
/* touch screens cannot hover: always show the row actions */
@media (hover: none) {
  .row .acts { display: flex; } .row .meta { display: none; } .row .grip, .brow .bacts { opacity: 1; }
}

.fmt-label { white-space: nowrap; } .fmt-msg { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.menu-item small { color: var(--muted); } .menu-item { align-items: center; }
@media (max-width: 760px) {
  .brand, .sw-text { display: none; } .top { gap: 6px; padding: 0 8px; } .pane-switch button { padding: 0 9px; }
  .ed-head { padding: 8px 12px; } .ed-inner { padding-left: 14px; padding-right: 14px; } .fmtbar { padding: 7px 12px; }
}
</style>
</head>
<body>
<div id="app" data-pane="edit">
  <header class="top">
    <span class="brand">Resume editor</span>
    <span class="file-chip" id="file-chip">{{NAME}}</span>
    <div class="pane-switch" role="group" aria-label="Show">
      <button type="button" data-pane="outline" aria-pressed="false">Outline</button>
      <button type="button" data-pane="edit" aria-pressed="true">Edit</button>
      <button type="button" data-pane="preview" aria-pressed="false">Preview</button>
    </div>
    <span class="spacer"></span>
    <span class="status save" id="save-status" role="status" aria-live="polite"></span>
    <button type="button" class="icon-btn" id="undo" aria-label="Undo" title="Undo (Ctrl+Z when no field is focused)" disabled></button>
    <button type="button" class="icon-btn" id="redo" aria-label="Redo" title="Redo (Ctrl+Shift+Z)" disabled></button>
    <label class="switch" title="Rebuild the PDF automatically a moment after you stop typing"><input type="checkbox" id="auto" checked> <span class="sw-text">Auto-build</span></label>
    <button type="button" class="btn primary" id="build" title="Save and build (Ctrl+Enter)">Build PDF</button>
    <button type="button" class="icon-btn" id="more" aria-label="More actions" aria-haspopup="menu"></button>
  </header>

  <nav class="outline" aria-label="Resume outline">
    <div class="ol-head">
      <div class="search"><span id="search-ic"></span><input id="search" type="search" placeholder="Search entries  ( / )" aria-label="Search entries" autocomplete="off"></div>
    </div>
    <div class="tree" id="tree" role="tree" aria-label="Sections and entries"></div>
    <div class="ol-foot"><button type="button" class="btn small" id="add-section">Add section</button></div>
  </nav>

  <main class="editor" id="editor" aria-label="Editor"><div id="banners"></div><div id="editor-body"><div class="loading">Loading your resume…</div></div>
    <div class="fmtbar" id="fmtbar"><span class="fmt-label">Format</span>
      <button type="button" id="fmt-link" data-fmt="link" title="Insert a link (Ctrl+K)" disabled>Link</button>
      <button type="button" data-fmt="bold" title="Bold (Ctrl+B)" disabled><strong>B</strong></button>
      <button type="button" data-fmt="italic" title="Italic (Ctrl+I)" disabled><em>I</em></button>
      <span class="fmt-msg" id="fmt-msg"></span></div></main>

  <section class="preview" aria-label="Preview">
    <div class="pv-head">
      <div class="tabs" role="tablist">
        <button type="button" class="tab" role="tab" data-tab="preview" aria-selected="true">Preview</button>
        <button type="button" class="tab" role="tab" data-tab="tex" aria-selected="false">LaTeX</button>
        <button type="button" class="tab" role="tab" data-tab="problems" aria-selected="false">Problems <span class="badge" id="problem-count" hidden></span></button>
      </div>
      <span class="spacer"></span>
      <span class="status" id="build-status" role="status" aria-live="polite"></span>
    </div>
    <div class="pv-body">
      <div id="pv-banner" class="pv-banner" hidden></div>
      <div id="pv-preview" class="desk">
        <iframe id="pdf" title="PDF preview" hidden></iframe>
        <div id="pdf-empty" class="paper-empty"></div>
      </div>
      <div id="pv-tex" class="panel-scroll" hidden><pre class="tex" id="tex"></pre></div>
      <div id="pv-problems" class="panel-scroll" hidden><div class="problems" id="problems"></div></div>
    </div>
  </section>
</div>
<dialog id="dialog"></dialog>
<div id="toasts" role="status" aria-live="polite"></div>
<script>
"use strict";

/* ===================================================================== utilities */
const TOKEN = document.querySelector('meta[name="token"]').content;
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
let UID = 0;
const uid = (p = "x") => `${p}~${Date.now().toString(36)}${(++UID).toString(36)}`;
const clone = (o) => JSON.parse(JSON.stringify(o));
const rafOnce = (fn) => { let q = false; return () => { if (!q) { q = true; requestAnimationFrame(() => { q = false; fn(); }); } }; };
const debounce = (fn, ms) => { let t; const d = (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; d.cancel = () => clearTimeout(t); return d; };

/** Tiny DOM builder. Text is always added as text nodes, so resume content can never become markup. */
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  let value;
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null) continue;
    if (k === "class") { if (v) el.className = v; }
    else if (k === "html") el.innerHTML = v; // only ever static strings (icons)
    else if (k === "value") value = v;
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (typeof v === "boolean" && k in el) el[k] = v;
    else if (typeof v === "boolean") el.setAttribute(k, String(v));
    else if (typeof v === "number" && k in el) el[k] = v;
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : String(kid));
  if (value !== undefined) el.value = value;
  return el;
}

const ICONS = {
  eye: '<path d="M1.5 8S4 3.5 8 3.5 14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8Z"/><circle cx="8" cy="8" r="2"/>',
  eyeOff: '<path d="M2.5 2.5l11 11"/><path d="M6.4 3.9A6.3 6.3 0 0 1 8 3.5C12 3.5 14.5 8 14.5 8a11.3 11.3 0 0 1-2.1 2.7M9.6 12.1c-.5.2-1 .4-1.6.4C4 12.5 1.5 8 1.5 8a11.5 11.5 0 0 1 2.8-3.1"/><path d="M6.7 6.7a2 2 0 0 0 2.6 2.6"/>',
  plus: '<path d="M8 3v10M3 8h10"/>',
  trash: '<path d="M3 4.5h10M6.2 4.5V3h3.6v1.5M4.4 4.5l.6 8.5h6l.6-8.5M6.8 7v3.5M9.2 7v3.5"/>',
  copy: '<rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/><path d="M10.5 5.5V4A1.5 1.5 0 0 0 9 2.5H4A1.5 1.5 0 0 0 2.5 4v5A1.5 1.5 0 0 0 4 10.5h1.5"/>',
  up: '<path d="M8 13V3.5M4 7.5l4-4 4 4"/>',
  down: '<path d="M8 3v9.5M4 8.5l4 4 4-4"/>',
  chevron: '<path d="M4 6l4 4 4-4"/>',
  grip: '<circle cx="6" cy="4" r=".9"/><circle cx="10" cy="4" r=".9"/><circle cx="6" cy="8" r=".9"/><circle cx="10" cy="8" r=".9"/><circle cx="6" cy="12" r=".9"/><circle cx="10" cy="12" r=".9"/>',
  undo: '<path d="M5.5 3.5L2.5 6.5l3 3"/><path d="M3 6.5h6.5a3.5 3.5 0 0 1 0 7H6"/>',
  redo: '<path d="M10.5 3.5l3 3-3 3"/><path d="M13 6.5H6.5a3.5 3.5 0 0 0 0 7H10"/>',
  more: '<circle cx="3.5" cy="8" r="1"/><circle cx="8" cy="8" r="1"/><circle cx="12.5" cy="8" r="1"/>',
  link: '<path d="M6.8 9.2a3 3 0 0 0 4.2 0l2-2a3 3 0 0 0-4.2-4.2l-.8.8"/><path d="M9.2 6.8a3 3 0 0 0-4.2 0l-2 2a3 3 0 0 0 4.2 4.2l.8-.8"/>',
  search: '<circle cx="7" cy="7" r="4.2"/><path d="M10.2 10.2L13.5 13.5"/>',
  download: '<path d="M8 2.5v8M4.8 7.5L8 10.7l3.2-3.2M3 13h10"/>',
  user: '<circle cx="8" cy="5.5" r="2.5"/><path d="M3 13.5c.5-2.6 2.6-4 5-4s4.5 1.4 5 4"/>',
  design: '<path d="M3 5h6M12 5h1M3 11h1M7 11h6"/><circle cx="10.5" cy="5" r="1.5"/><circle cx="5.5" cy="11" r="1.5"/>',
  check: '<path d="M3.5 8.5l3 3 6-7"/>',
  history: '<path d="M2.5 8a5.5 5.5 0 1 0 1.7-4"/><path d="M2.5 3v3h3M8 5v3.2l2 1.3"/>',
  power: '<path d="M8 2.5v5M4.6 4.6a5 5 0 1 0 6.8 0"/>',
  only: '<circle cx="8" cy="8" r="5"/><circle cx="8" cy="8" r="1.8"/>',
};
const ic = (name) => h("span", { class: "ic", html: `<svg viewBox="0 0 16 16" aria-hidden="true">${ICONS[name]}</svg>` });

/* ===================================================================== API */
async function api(method, path, body) {
  let res;
  try {
    res = await fetch(path, {
      method,
      headers: { "X-Editor-Token": TOKEN, ...(body !== undefined ? { "Content-Type": "application/json" } : {}) },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    throw Object.assign(new Error("Can't reach the editor. Is `python resume_editor.py` still running?"), { offline: true });
  }
  let data = null;
  try { data = await res.json(); } catch (e) { /* not JSON */ }
  if (!res.ok) throw Object.assign(new Error((data && data.error) || res.statusText), { status: res.status, data });
  return data;
}

/* ===================================================================== state + history */
const S = {
  doc: null, preamble: "", project: {}, tex: {}, sel: { kind: "header" }, collapsed: {}, filter: "",
  rev: 0, savedRev: 0, saving: false, saveState: "saved", savedAt: null, saveError: "",
  build: { state: "idle", result: null }, autoBuild: true, tab: "preview", conflict: false,
  undo: [], redo: [], snap: "", editKey: "", editAt: 0, pageOf: {}, pdfVersion: 0, hasPdf: false,
  texData: null, problems: [], hints: [], menu: null, serverRev: null, stale: false, preambleDirty: false,
};
const snapshot = () => JSON.stringify({ d: S.doc, p: S.preamble });

function beginEdit(key) {
  const now = Date.now();
  if (key !== S.editKey || now - S.editAt > 1200) { // one undo step per burst of typing in the same field
    S.undo.push(S.snap);
    if (S.undo.length > 150) S.undo.shift();
    S.redo = [];
  }
  S.editKey = key;
  S.editAt = now;
}
function endEdit() { S.snap = snapshot(); S.rev++; markDirty(); }

/** The one way to change the document: records undo, marks it dirty, refreshes what depends on it. */
function touch(key, fn, opts = {}) {
  beginEdit(key);
  fn();
  endEdit();
  renderTop();
  if (opts.editor) renderEditor(opts.focus);
  if (opts.outline !== false) renderOutlineSoon();
}
function applySnapshot(str) {
  const o = JSON.parse(str);
  if (o.p !== S.preamble) S.preambleDirty = true;  // an undo that touches the preamble must be written out
  S.doc = o.d; S.preamble = o.p; S.snap = str; S.editKey = "";
  ensureSelection();
  endEdit();
  renderAll();
}
function undo() { if (S.undo.length) { S.redo.push(S.snap); applySnapshot(S.undo.pop()); } }
function redo() { if (S.redo.length) { S.undo.push(S.snap); applySnapshot(S.redo.pop()); } }

/* ===================================================================== LaTeX-aware field helpers */
const URL_ARG = /\\(?:hrefWithoutArrow|href|url)\s*\{[^{}]*\}/y;
const SPECIAL = new Set(["&", "#", "%", "_"]);

/** Put a backslash in front of & # % _ in running text (never inside URLs, math, escapes or comment lines). */
function escapeSpecials(text) {
  return text.split("\n").map((line) => {
    if (line.trimStart().startsWith("%")) return line; // a comment line you kept on purpose
    let out = "", i = 0, math = false;
    while (i < line.length) {
      URL_ARG.lastIndex = i;
      const m = URL_ARG.exec(line);
      if (m) { out += m[0]; i += m[0].length; continue; }
      const c = line[i];
      if (c === "\\") { out += c + (line[i + 1] ?? ""); i += 2; continue; }
      if (c === "$") { math = !math; out += c; i++; continue; }
      out += !math && SPECIAL.has(c) ? "\\" + c : c;
      i++;
    }
    return out;
  }).join("\n");
}

function braceBalance(text) {
  let depth = 0;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (c === "\\") { i++; continue; }
    if (c === "%" ) { const nl = text.indexOf("\n", i); if (nl < 0) break; i = nl; continue; }
    if (c === "{") depth++;
    else if (c === "}" && --depth < 0) return -1;
  }
  return depth;
}

function lintField(text) {
  const out = [];
  const b = braceBalance(text);
  if (b > 0) out.push({ level: "error", msg: "A { is never closed - LaTeX will fail to build." });
  if (b < 0) out.push({ level: "error", msg: "A } has no matching { - LaTeX will fail to build." });
  if (escapeSpecials(text) !== text) out.push({ level: "note", msg: "& % # _ get a backslash automatically when you leave this field." });
  return out;
}

function wrapSelection(el, before, after, placeholder = "") {
  const s = el.selectionStart, e = el.selectionEnd;
  const sel = el.value.slice(s, e) || placeholder;
  el.setRangeText(before + sel + after, s, e, "end");
  el.focus();
  const start = s + before.length;
  el.setSelectionRange(start, start + sel.length);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

function autosize(el) {
  if (el.tagName !== "TEXTAREA" || el.classList.contains("mono")) return;
  el.style.height = "auto";
  el.style.height = el.scrollHeight + 2 + "px";
}

const strip = (s) => (s || "")
  .replace(/\\hrefWithoutArrow\{[^}]*\}\{([^}]*)\}/g, "$1").replace(/\\href\{[^}]*\}\{([^}]*)\}/g, "$1")
  .replace(/\\textsuperscript\{([^}]*)\}/g, "$1").replace(/\\([&%#_$])/g, "$1").replace(/\\[a-zA-Z]+\*?/g, "")
  .replace(/[{}]/g, "").replace(/\s*--\s*/g, " – ").replace(/\s+/g, " ").trim();

/* ===================================================================== toasts, menus, dialogs */
function toast(message, action) {
  const el = h("div", { class: "toast" }, h("span", {}, message),
    action && h("button", { type: "button", onclick: () => { el.remove(); action.run(); } }, action.label));
  $("#toasts").append(el);
  setTimeout(() => el.remove(), action ? 8000 : 4500);
}

function closeMenu() {
  if (S.menu) { S.menu.remove(); S.menu = null; }
}
function openMenu(anchor, items) {
  closeMenu();
  const m = h("div", { class: "menu", role: "menu" }, items.map((it) => it.sep ? h("hr") :
    h("button", { type: "button", class: "menu-item", role: "menuitem", onclick: () => { closeMenu(); it.run(); } },
      it.icon ? ic(it.icon) : h("span"), h("span", {}, it.label), it.hint && h("small", {}, it.hint))));
  document.body.append(m);
  const r = anchor.getBoundingClientRect(), mw = m.offsetWidth, mh = m.offsetHeight;
  m.style.left = Math.max(8, Math.min(r.left, innerWidth - mw - 8)) + "px";
  m.style.top = (r.bottom + mh + 12 > innerHeight ? Math.max(8, r.top - mh - 4) : r.bottom + 4) + "px";
  S.menu = m;
  $(".menu-item", m)?.focus();
  const off = (e) => { if (!m.contains(e.target)) { closeMenu(); document.removeEventListener("pointerdown", off, true); } };
  setTimeout(() => document.addEventListener("pointerdown", off, true));
  m.addEventListener("keydown", (e) => {
    const items = $$(".menu-item", m), i = items.indexOf(document.activeElement);
    if (e.key === "ArrowDown") { e.preventDefault(); items[(i + 1) % items.length].focus(); }
    if (e.key === "ArrowUp") { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
    if (e.key === "Escape") { closeMenu(); anchor.focus(); }
  });
}

function openDialog({ title, body, actions }) {
  const d = $("#dialog");
  d.replaceChildren(h("div", { class: "dlg" }, h("h2", {}, title), body, h("div", { class: "dlg-actions" }, actions)));
  if (!d.open) d.showModal();
  return d;
}
const closeDialog = () => { const d = $("#dialog"); if (d.open) d.close(); };

/* ===================================================================== model helpers */
const findSection = (id) => S.doc.sections.find((s) => s.id === id) || null;
function findBlock(id) {
  for (const sec of S.doc.sections) {
    const idx = sec.blocks.findIndex((b) => b.id === id);
    if (idx >= 0) return { sec, blk: sec.blocks[idx], idx };
  }
  return null;
}
function findItem(id) { // a bullet or a paragraph, anywhere
  for (const sec of S.doc.sections) for (const blk of sec.blocks) for (const key of ["bullets", "paragraphs"]) {
    const arr = blk[key];
    const idx = arr ? arr.findIndex((x) => x.id === id) : -1;
    if (idx >= 0) return { sec, blk, arr, idx };
  }
  return null;
}
function defaultSelection() {
  return S.doc.header ? { kind: "header" } : S.doc.sections[0] ? { kind: "section", id: S.doc.sections[0].id } : { kind: "preamble" };
}
function ensureSelection() {
  const s = S.sel;
  if ((s.kind === "section" && !findSection(s.id)) || (s.kind === "block" && !findBlock(s.id)) || (s.kind === "header" && !S.doc.header)) S.sel = defaultSelection();
}

function blockLabel(b) {
  if (b.type === "entry") return strip(b.title) || strip(b.subtitle) || strip(b.tech || "") || strip(b.date) || "Empty entry";
  return { text: "Text block", list: "Bullet list", raw: "Raw LaTeX" }[b.type] || "Block";
}
function shortDate(d) { // "Sep 2023 -- Jul 2025" -> "2023–2025", so the title keeps the room
  const text = strip(d), years = text.match(/\b(?:19|20)\d{2}\b/g);
  if (!years) return text.length > 10 ? text.slice(0, 9) + "…" : text;
  return years[0] === years[years.length - 1] ? years[0] : `${years[0]}–${years[years.length - 1]}`;
}
function blockMeta(b) {
  if (b.type === "entry") return shortDate(b.date);
  if (b.type === "text") return `${b.paragraphs.length} paragraph${b.paragraphs.length === 1 ? "" : "s"}`;
  if (b.type === "list") return `${b.bullets.length} item${b.bullets.length === 1 ? "" : "s"}`;
  return "";
}
function blockSearchText(b) {
  const parts = [b.type === "entry" ? [b.date, b.title, b.subtitle, b.tech, b.note] : [b.text, b.note]];
  for (const x of [...(b.bullets || []), ...(b.paragraphs || [])]) parts.push(x.text);
  return strip(parts.flat(Infinity).filter(Boolean).join(" \n ")).toLowerCase();
}

/* ===================================================================== operations */
const mkBullet = (text) => ({ id: uid("i"), text, hidden: false });

function newBlocks(kind) {
  const entry = (o) => Object.assign({ id: uid("b"), type: "entry", hidden: false, note: "", date: "", title: "", subtitle: "", tech: null, bullets: [], gap: "" }, o);
  switch (kind) {
    case "project": return [entry({ date: "Mon YYYY -- Mon YYYY", title: "Project name", tech: "Tech, Stack, Keywords",
      bullets: [mkBullet("Access: \\hrefWithoutArrow{https://github.com/}{Repo}"), mkBullet("What it does")] })];
    case "job": return [entry({ date: "Mon YYYY -- Mon YYYY", title: "Company", subtitle: "Role title", bullets: [mkBullet("What you achieved")] })];
    case "pair": return [entry({ date: "Mon YYYY -- Mon YYYY", title: "Company" }), entry({ subtitle: "Role title", bullets: [mkBullet("What you achieved")] })];
    case "skills": return [entry({ title: "Category", bullets: [mkBullet("Skill, Skill, Skill")] })];
    case "list": return [{ id: uid("b"), type: "list", hidden: false, note: "", bullets: [mkBullet("First item")] }];
    case "text": return [{ id: uid("b"), type: "text", hidden: false, note: "", paragraphs: [{ id: uid("i"), text: "Write a short paragraph here.", hidden: false }] }];
    default: return [{ id: uid("b"), type: "raw", hidden: false, note: "", text: "% LaTeX goes here" }];
  }
}
const ADD_KINDS = [
  { kind: "project", label: "Project", hint: "date, title, keywords, link and bullets" },
  { kind: "job", label: "Job or degree", hint: "company or school, with the role under it" },
  { kind: "pair", label: "Employer, then role", hint: "two entries, like your IPS Software one" },
  { kind: "skills", label: "Skills group", hint: "a category with its skills" },
  { kind: "list", label: "Bullet list", hint: "bullets without a heading" },
  { kind: "text", label: "Text block", hint: "paragraphs, like the profile" },
  { kind: "raw", label: "Raw LaTeX", hint: "anything else, typed by hand" },
];

function addBlocks(secId, kind, afterId) {
  const sec = findSection(secId);
  if (!sec) return;
  const blocks = newBlocks(kind);
  let at = sec.blocks.length;
  const after = afterId && findBlock(afterId);
  if (after && after.sec === sec) at = after.idx + 1;
  touch("add", () => sec.blocks.splice(at, 0, ...blocks), { outline: false });
  select({ kind: "block", id: blocks[0].id }, { f: blocks[0].type === "entry" ? "title" : undefined });
}
function addMenu(anchor, secId, afterId) {
  openMenu(anchor, ADD_KINDS.map((k) => ({ label: k.label, hint: k.hint, icon: "plus", run: () => addBlocks(secId, k.kind, afterId) })));
}
function removeBlock(id) {
  const f = findBlock(id);
  if (!f) return;
  const label = blockLabel(f.blk);
  const next = f.sec.blocks[f.idx + 1] || f.sec.blocks[f.idx - 1];
  touch("delete", () => f.sec.blocks.splice(f.idx, 1), { outline: false });
  select(next ? { kind: "block", id: next.id } : { kind: "section", id: f.sec.id });
  toast(`Deleted “${label}”`, { label: "Undo", run: undo });
}
function duplicateBlock(id) {
  const f = findBlock(id);
  if (!f) return;
  const c = clone(f.blk);
  c.id = uid("b");
  for (const k of ["bullets", "paragraphs"]) (c[k] || []).forEach((x) => { x.id = uid("i"); });
  touch("duplicate", () => f.sec.blocks.splice(f.idx + 1, 0, c), { outline: false });
  select({ kind: "block", id: c.id });
}
function moveBlock(id, dir) {
  const f = findBlock(id);
  if (!f) return;
  const j = f.idx + dir;
  if (j >= 0 && j < f.sec.blocks.length) {
    touch("move", () => { const [b] = f.sec.blocks.splice(f.idx, 1); f.sec.blocks.splice(j, 0, b); }, { editor: true });
    return;
  }
  const si = S.doc.sections.indexOf(f.sec), other = S.doc.sections[si + dir]; // step across into the neighbouring section
  if (other) touch("move", () => { const [b] = f.sec.blocks.splice(f.idx, 1); other.blocks.splice(dir < 0 ? other.blocks.length : 0, 0, b); }, { editor: true });
}
function moveBlockToSection(id, secId) {
  const f = findBlock(id), dest = findSection(secId);
  if (!f || !dest || dest === f.sec) return;
  touch("move", () => { const [b] = f.sec.blocks.splice(f.idx, 1); dest.blocks.push(b); }, { editor: true });
}
function toggleHidden(obj) { touch("hide:" + obj.id, () => { obj.hidden = !obj.hidden; }, { editor: true }); }

function addSection() {
  const blocks = newBlocks("project");
  const sec = { id: uid("s"), title: "New section", hidden: false, footnote: "", note: "", blocks };
  const sel = S.sel, cur = sel.kind === "section" ? findSection(sel.id) : sel.kind === "block" ? findBlock(sel.id)?.sec : null;
  const at = cur ? S.doc.sections.indexOf(cur) + 1 : S.doc.sections.length;
  touch("add-section", () => S.doc.sections.splice(at, 0, sec), { outline: false });
  select({ kind: "section", id: sec.id }, { f: "title" });
}
function removeSection(id) {
  const i = S.doc.sections.findIndex((s) => s.id === id);
  if (i < 0) return;
  const title = S.doc.sections[i].title;
  touch("delete-section", () => S.doc.sections.splice(i, 1), { outline: false });
  const nxt = S.doc.sections[i] || S.doc.sections[i - 1];
  select(nxt ? { kind: "section", id: nxt.id } : defaultSelection());
  toast(`Deleted section “${strip(title)}”`, { label: "Undo", run: undo });
}
function moveSection(id, dir) {
  const i = S.doc.sections.findIndex((s) => s.id === id), j = i + dir;
  if (i < 0 || j < 0 || j >= S.doc.sections.length) return;
  touch("move-section", () => { const [s] = S.doc.sections.splice(i, 1); S.doc.sections.splice(j, 0, s); }, { editor: true });
}

/* ===================================================================== selection */
function select(sel, focus) {
  S.sel = sel;
  const sec = sel.kind === "block" ? findBlock(sel.id)?.sec : sel.kind === "section" ? findSection(sel.id) : null;
  if (sec) delete S.collapsed[sec.id];
  renderOutline();
  renderEditor(focus);
  followPage();
  if (matchMedia("(max-width: 760px)").matches) setPane("edit");
}

/* ===================================================================== outline */
const renderOutlineSoon = rafOnce(() => renderOutline());

function fixedRow(kind, label, icon) {
  const on = S.sel.kind === kind;
  return h("div", { class: "row" + (on ? " sel" : ""), role: "treeitem", "aria-selected": String(on) },
    h("button", { type: "button", class: "main", onclick: () => select({ kind }) }, ic(icon), h("span", { class: "lbl" }, label)));
}

function renderOutline() {
  if (!S.doc) return;
  const tree = $("#tree"), keep = tree.scrollTop;
  const q = S.filter.trim().toLowerCase();
  const out = [];
  if (S.doc.header && !q) out.push(fixedRow("header", "Header and contact", "user"));
  let shown = 0;
  for (const sec of S.doc.sections) {
    const titleHit = q && strip(sec.title).toLowerCase().includes(q);
    const blocks = q ? sec.blocks.filter((b) => titleHit || blockSearchText(b).includes(q)) : sec.blocks;
    if (q && !blocks.length && !titleHit) continue;
    shown++;
    const open = q ? true : !S.collapsed[sec.id];
    const on = S.sel.kind === "section" && S.sel.id === sec.id;
    const visible = sec.blocks.filter((b) => !b.hidden).length;
    const row = h("div", { class: "row sec-row" + (on ? " sel" : "") + (sec.hidden ? " is-hidden" : ""), role: "treeitem", "aria-expanded": String(open), "aria-selected": String(on), dataset: { kind: "section", id: sec.id } },
      h("span", { class: "grip", title: "Drag to reorder sections", html: `<svg viewBox="0 0 16 16" aria-hidden="true">${ICONS.grip}</svg>` }),
      h("button", { type: "button", class: "icon-btn chev", "aria-expanded": String(open), "aria-label": open ? "Collapse section" : "Expand section", onclick: () => { S.collapsed[sec.id] = open; renderOutline(); } }, ic("chevron")),
      h("button", { type: "button", class: "main", onclick: () => select({ kind: "section", id: sec.id }) },
        h("span", { class: "lbl" }, strip(sec.title) || "Untitled section"), h("span", { class: "count" }, String(visible))),
      h("span", { class: "acts" },
        h("button", { type: "button", class: "icon-btn", "aria-label": sec.hidden ? "Show section" : "Hide section", title: sec.hidden ? "Show section" : "Hide section", onclick: () => toggleHidden(sec) }, ic(sec.hidden ? "eyeOff" : "eye")),
        h("button", { type: "button", class: "icon-btn", "aria-label": "Add to this section", title: "Add to this section", onclick: (e) => addMenu(e.currentTarget, sec.id) }, ic("plus"))));
    wireDrag(row, { kind: "section", id: sec.id });
    out.push(row);
    if (!open) continue;
    for (const b of blocks) {
      const sel = S.sel.kind === "block" && S.sel.id === b.id;
      const meta = blockMeta(b);
      const r = h("div", { class: "row indent" + (sel ? " sel" : "") + (b.hidden ? " is-hidden" : ""), role: "treeitem", "aria-selected": String(sel), dataset: { kind: "block", id: b.id } },
        h("span", { class: "grip", title: "Drag to reorder", html: `<svg viewBox="0 0 16 16" aria-hidden="true">${ICONS.grip}</svg>` }),
        h("button", { type: "button", class: "main", onclick: () => select({ kind: "block", id: b.id }) },
          h("span", { class: "lbl", title: b.type === "entry" && b.date ? `${blockLabel(b)} - ${strip(b.date)}` : blockLabel(b) }, blockLabel(b)), meta && h("span", { class: "meta" }, meta)),
        h("span", { class: "acts" },
          h("button", { type: "button", class: "icon-btn", "aria-label": b.hidden ? "Show in resume" : "Hide from resume", title: b.hidden ? "Show in resume" : "Hide from resume", onclick: () => toggleHidden(b) }, ic(b.hidden ? "eyeOff" : "eye"))));
      wireDrag(r, { kind: "block", id: b.id });
      out.push(r);
    }
  }
  if (q && !shown) out.push(h("p", { class: "empty-note" }, `Nothing matches “${S.filter.trim()}”.`));
  if (!q) out.push(fixedRow("preamble", "Page design (fonts, margins)", "design"));
  tree.replaceChildren(...out);
  tree.scrollTop = keep;
}

/* -------------------------------------------------- drag and drop (grip handles) */
let DRAG = null;
const clearDrop = () => $$(".drop-before, .drop-after").forEach((e) => e.classList.remove("drop-before", "drop-after"));
function canDrop(target) { return DRAG && DRAG.id !== target.id && (DRAG.kind === "block" || target.kind === "section"); }

function wireDrag(row, info) {
  const grip = $(".grip", row);
  grip.addEventListener("mousedown", () => { row.draggable = true; });
  grip.addEventListener("mouseup", () => { if (!DRAG) row.draggable = false; });
  row.addEventListener("dragstart", (e) => {
    if (!row.draggable) { e.preventDefault(); return; }
    DRAG = info;
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", info.id);
    row.classList.add("dragging");
  });
  row.addEventListener("dragend", () => { DRAG = null; row.draggable = false; row.classList.remove("dragging"); clearDrop(); });
  row.addEventListener("dragover", (e) => {
    if (!canDrop(info)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    clearDrop();
    row.classList.add(e.clientY - row.getBoundingClientRect().top > row.offsetHeight / 2 ? "drop-after" : "drop-before");
  });
  row.addEventListener("dragleave", (e) => { if (!row.contains(e.relatedTarget)) row.classList.remove("drop-before", "drop-after"); });
  row.addEventListener("drop", (e) => {
    if (!canDrop(info)) return;
    e.preventDefault();
    const after = e.clientY - row.getBoundingClientRect().top > row.offsetHeight / 2;
    clearDrop();
    dropOn(info, after);
  });
}

function dropOn(target, after) {
  const drag = DRAG;
  DRAG = null;
  if (!drag) return;
  if (drag.kind === "section") {
    const from = S.doc.sections.findIndex((s) => s.id === drag.id);
    let to = S.doc.sections.findIndex((s) => s.id === target.id) + (after ? 1 : 0);
    if (from < 0 || to < 0) return;
    if (from < to) to--;
    if (from === to) return;
    touch("drag", () => { const [s] = S.doc.sections.splice(from, 1); S.doc.sections.splice(to, 0, s); }, { editor: true });
    return;
  }
  const src = findBlock(drag.id);
  if (!src) return;
  touch("drag", () => {
    const [b] = src.sec.blocks.splice(src.idx, 1);
    if (target.kind === "section") { findSection(target.id).blocks.unshift(b); return; }
    const dest = findBlock(target.id);
    dest.sec.blocks.splice(dest.idx + (after ? 1 : 0), 0, b);
  }, { editor: true });
}

/* -------------------------------------------------- keyboard in the tree */
function wireOutlineKeys() {
  const tree = $("#tree");
  tree.addEventListener("keydown", (e) => {
    const mains = $$(".main", tree), i = mains.indexOf(document.activeElement);
    if (i < 0) return;
    if (e.altKey && (e.key === "ArrowUp" || e.key === "ArrowDown")) {
      e.preventDefault();
      const row = document.activeElement.closest(".row"), dir = e.key === "ArrowUp" ? -1 : 1;
      if (row && row.dataset.kind === "block") moveBlock(row.dataset.id, dir);
      if (row && row.dataset.kind === "section") moveSection(row.dataset.id, dir);
      if (row) requestAnimationFrame(() => $(`.row[data-id="${row.dataset.id}"] .main`)?.focus());
    } else if (e.key === "ArrowDown") { e.preventDefault(); mains[Math.min(i + 1, mains.length - 1)].focus(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); mains[Math.max(i - 1, 0)].focus(); }
  });
}

/* ===================================================================== field components */
function insertText(el, text, s, e) {
  el.setRangeText(text, s, e, "end");
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.focus();
}

function linkDialog(el) {
  const s = el.selectionStart, e = el.selectionEnd, picked = el.value.slice(s, e);
  const url = h("input", { class: "inp ui", type: "text", placeholder: "https://github.com/you/project", autocomplete: "off", "aria-label": "Link address" });
  const label = h("input", { class: "inp ui", type: "text", value: picked || "Repo", autocomplete: "off", "aria-label": "Link text" });
  const insert = () => {
    let u = url.value.trim();
    if (!u) { url.focus(); return; }
    if (!/^[a-z][a-z0-9+.-]*:/i.test(u)) u = u.includes("@") && !u.includes("/") ? "mailto:" + u : "https://" + u;
    closeDialog();
    insertText(el, `\\hrefWithoutArrow{${u}}{${label.value.trim() || u}}`, s, e);
  };
  for (const input of [url, label]) input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); insert(); } });
  openDialog({
    title: "Add a link",
    body: h("div", { class: "group" },
      h("div", { class: "field" }, h("label", {}, "Address"), url),
      h("div", { class: "field" }, h("label", {}, "Text shown in the resume"), label)),
    actions: [h("button", { type: "button", class: "btn", onclick: closeDialog }, "Cancel"), h("button", { type: "button", class: "btn primary", onclick: insert }, "Add link")],
  });
  url.focus();
}

/** A labelled input bound to obj[key]. LaTeX text gets live checks and automatic escaping. */
function textField({ label, hint, obj, key, f, scope, multi = false, rows = 2, mono = false, ui = false, placeholder = "", tools = true, disabled = false }) {
  const id = uid("fld"), track = `${scope || obj.id || "doc"}:${key}`;
  const el = h(multi ? "textarea" : "input", {
    id, class: "inp" + (mono ? " mono" : "") + (ui ? " ui" : ""), value: obj[key] ?? "", placeholder, spellcheck: !mono, autocomplete: "off",
    ...(multi ? { rows } : { type: "text" }), dataset: { ...(f ? { f } : {}), ...(tools ? { tools: "1" } : {}) }, disabled,
  });
  const issues = h("div", { class: "issues", "aria-live": "polite" });
  // only real errors show inline: notices that vanish on blur would shift the layout under a click
  const refresh = () => issues.replaceChildren(...(tools ? lintField(el.value) : []).filter((i) => i.level === "error").map((i) => h("div", { class: "issue error" }, i.msg)));
  el.addEventListener("input", () => { touch(track, () => { obj[key] = el.value; }); autosize(el); refresh(); });
  if (tools) el.addEventListener("blur", () => {
    const fixed = escapeSpecials(el.value);
    if (fixed !== el.value) { el.value = fixed; touch(track, () => { obj[key] = fixed; }); toast("Added a backslash before & % # _ so LaTeX accepts them."); }
    refresh(); autosize(el);
  });
  refresh();
  return h("div", { class: "field" }, label && h("label", { for: id }, label), hint && h("p", { class: "hint" }, hint), el, issues);
}

function head(title, crumb, actions) {
  return h("div", { class: "ed-head" }, h("h2", { title }, title), crumb && h("span", { class: "crumb" }, crumb), h("div", { class: "kv" }, actions));
}
const iconBtn = (icon, label, onclick, o = {}) => h("button", { type: "button", class: "icon-btn" + (o.on ? " on" : ""), "aria-label": label, title: label, onclick, disabled: !!o.disabled }, ic(icon));
const note = (text) => h("p", { class: "hint" }, text);

/* -------------------------------------------------- lists of bullets / paragraphs */
function insertItem(owner, key, at, focusId) {
  const item = { id: uid("i"), text: "", hidden: false };
  touch("item-add", () => owner[key].splice(at, 0, item), { editor: true, focus: { item: item.id } });
}
function removeItem(owner, key, i) {
  const prev = owner[key][i - 1] || owner[key][i + 1];
  touch("item-del", () => owner[key].splice(i, 1), { editor: true, focus: prev ? { item: prev.id, end: true } : undefined });
}
function moveItem(owner, key, i, dir, id) {
  const j = i + dir;
  if (j < 0 || j >= owner[key].length) return;
  touch("item-move", () => { const [x] = owner[key].splice(i, 1); owner[key].splice(j, 0, x); }, { editor: true, focus: { item: id, end: true } });
}
let IDRAG = null;

function itemRow(owner, key, b, i, noun, multi) {
  const arr = owner[key];
  const ta = h("textarea", { class: "inp", rows: 1, value: b.text, spellcheck: true, autocomplete: "off", "aria-label": `${noun} ${i + 1}`, dataset: { item: b.id, tools: "1" } });
  const issues = h("div", { class: "issues" });
  const refresh = () => issues.replaceChildren(...lintField(ta.value).filter((x) => x.level === "error").map((x) => h("div", { class: "issue error" }, x.msg)));
  ta.addEventListener("input", () => { touch("item:" + b.id, () => { b.text = ta.value; }); autosize(ta); refresh(); });
  ta.addEventListener("blur", () => {
    const fixed = escapeSpecials(ta.value);
    if (fixed !== ta.value) { ta.value = fixed; touch("item:" + b.id, () => { b.text = fixed; }); toast("Added a backslash before & % # _ so LaTeX accepts them."); }
    refresh(); autosize(ta);
  });
  ta.addEventListener("keydown", (e) => {
    if (e.isComposing) return;
    if (e.key === "Enter" && !e.shiftKey && !multi) { e.preventDefault(); insertItem(owner, key, i + 1); }
    else if (e.key === "Backspace" && ta.value === "" && arr.length > 1) { e.preventDefault(); removeItem(owner, key, i); }
    else if (e.altKey && e.key === "ArrowUp") { e.preventDefault(); moveItem(owner, key, i, -1, b.id); }
    else if (e.altKey && e.key === "ArrowDown") { e.preventDefault(); moveItem(owner, key, i, 1, b.id); }
  });
  refresh();
  const more = h("button", { type: "button", class: "icon-btn", title: "More actions", "aria-label": `More actions for this ${noun}`, "aria-haspopup": "menu",
    onclick: (e) => openMenu(e.currentTarget, [
      multi && { label: "Show only this paragraph", icon: "only", run: () => touch("only", () => arr.forEach((x) => { x.hidden = x !== b; }), { editor: true }) },
      i > 0 && { label: "Move up", icon: "up", hint: "Alt+↑", run: () => moveItem(owner, key, i, -1, b.id) },
      i < arr.length - 1 && { label: "Move down", icon: "down", hint: "Alt+↓", run: () => moveItem(owner, key, i, 1, b.id) },
      { label: `Delete this ${noun}`, icon: "trash", run: () => removeItem(owner, key, i) },
    ].filter(Boolean)) }, ic("more"));
  const row = h("div", { class: "brow" + (b.hidden ? " is-hidden" : ""), role: "listitem" },
    h("span", { class: "grip", title: "Drag to reorder", html: `<svg viewBox="0 0 16 16" aria-hidden="true">${ICONS.grip}</svg>` }),
    h("div", { class: "field" }, ta, issues),
    h("div", { class: "bacts" },
      iconBtn(b.hidden ? "eyeOff" : "eye", b.hidden ? `Show this ${noun}` : `Hide this ${noun}`, () => touch("hide:" + b.id, () => { b.hidden = !b.hidden; }, { editor: true }), { on: b.hidden }),
      more));
  // drag the grip to reorder inside this list
  const grip = $(".grip", row);
  grip.addEventListener("mousedown", () => { row.draggable = true; });
  row.addEventListener("dragstart", (e) => { if (!row.draggable) { e.preventDefault(); return; } e.stopPropagation(); IDRAG = { arr, id: b.id }; e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", b.id); row.classList.add("dragging"); });
  row.addEventListener("dragend", () => { IDRAG = null; row.draggable = false; row.classList.remove("dragging"); clearDrop(); });
  row.addEventListener("dragover", (e) => {
    if (!IDRAG || IDRAG.arr !== arr || IDRAG.id === b.id) return;
    e.preventDefault(); clearDrop();
    row.classList.add(e.clientY - row.getBoundingClientRect().top > row.offsetHeight / 2 ? "drop-after" : "drop-before");
  });
  row.addEventListener("drop", (e) => {
    if (!IDRAG || IDRAG.arr !== arr) return;
    e.preventDefault();
    const after = e.clientY - row.getBoundingClientRect().top > row.offsetHeight / 2, moving = IDRAG.id;
    clearDrop(); IDRAG = null;
    touch("item-drag", () => {
      const from = arr.findIndex((x) => x.id === moving), [x] = arr.splice(from, 1);
      arr.splice(arr.findIndex((y) => y.id === b.id) + (after ? 1 : 0), 0, x);
    }, { editor: true });
  });
  return row;
}

function itemList({ owner, key, noun, multi = false, addLabel, extra }) {
  const list = h("div", { class: "blist", role: "list" }, owner[key].map((b, i) => itemRow(owner, key, b, i, noun, multi)));
  return h("div", { class: "group" }, list,
    h("div", { class: "inline" },
      h("button", { type: "button", class: "btn small", onclick: () => insertItem(owner, key, owner[key].length) }, ic("plus"), addLabel || `Add ${noun}`), extra));
}

/* ===================================================================== panels */
const GAPS = [["", "None"], ["0.2cm", "Small (0.2 cm)"], ["0.4cm", "Medium (0.4 cm)"], ["0.8cm", "Large (0.8 cm)"]];

function hiddenBanner(what, onShow) {
  return h("div", { class: "banner" }, h("div", { class: "grow" }, h("p", {}, `This ${what} is hidden, so it is not printed.`),
    note("It stays in resume.tex as comments, so you can bring it back any time.")),
  h("button", { type: "button", class: "btn small", onclick: onShow }, ic("eye"), "Show it"));
}

function entryPanel({ sec, blk: e, idx }) {
  const wrap = h("div", { class: "ed-inner" });
  if (e.hidden) wrap.append(hiddenBanner("entry", () => toggleHidden(e)));
  wrap.append(
    textField({ label: "Title", hint: "Bold, top left. Leave empty for a line that only has a role.", obj: e, key: "title", f: "title" }),
    textField({ label: "Subtitle", hint: "Italic, under the title - a role, degree or place.", obj: e, key: "subtitle", f: "subtitle" }),
    textField({ label: "Date", hint: "Right-aligned. Type -- for a dash: Sep 2023 -- Jul 2025.", obj: e, key: "date", f: "date" }));

  const techOn = e.tech !== null;
  const check = h("input", { type: "checkbox", checked: techOn, onchange: (ev) => touch("tech-toggle", () => { e.tech = ev.target.checked ? "" : null; }, { editor: true, focus: ev.target.checked ? { f: "tech" } : undefined }) });
  wrap.append(h("div", { class: "group" },
    h("label", { class: "switch" }, check, "Keywords line above the bullets"),
    techOn && textField({ obj: e, key: "tech", f: "tech", hint: "Italic, e.g. the tech stack. Left empty it still takes up one blank line, as in your current resume." })));

  const bl = itemList({
    owner: e, key: "bullets", noun: "bullet", addLabel: "Add bullet",
    extra: h("button", { type: "button", class: "btn small", onclick: () => {
      const it = mkBullet("Access: \\hrefWithoutArrow{https://github.com/}{Repo}");
      touch("item-add", () => e.bullets.push(it), { editor: true, focus: { item: it.id } });
    } }, ic("link"), "Add link bullet"),
  });
  wrap.append(h("div", { class: "group" }, h("div", { class: "glabel" }, "Bullets"),
    e.bullets.length ? note("Press Enter for a new bullet. Hide a bullet to keep it without printing it.") : note("No bullets: this entry prints only its heading, like an employer line."), bl));

  const gap = h("select", { class: "inp ui", "aria-label": "Space after this entry", onchange: (ev) => touch("gap", () => { e.gap = ev.target.value; }) },
    GAPS.map(([v, t]) => h("option", { value: v, selected: v === e.gap }, t)), !GAPS.some(([v]) => v === e.gap) && h("option", { value: e.gap, selected: true }, e.gap));
  const moveTo = h("select", { class: "inp ui", "aria-label": "Move to section", onchange: (ev) => moveBlockToSection(e.id, ev.target.value) },
    S.doc.sections.map((s) => h("option", { value: s.id, selected: s === sec }, strip(s.title) || "Untitled section")));
  wrap.append(h("div", { class: "two" },
    h("div", { class: "field" }, h("label", {}, "Extra space after this entry"), gap),
    h("div", { class: "field" }, h("label", {}, "Section"), moveTo)));
  wrap.append(h("details", { class: "fold", open: !!e.note }, h("summary", {}, "Private notes"),
    textField({ obj: e, key: "note", multi: true, rows: 2, tools: false, ui: true, hint: "Never printed. Saved as comments in resume.tex." })));
  const last = sec.blocks.length - 1;
  return h("div", {}, head(blockLabel(e), strip(sec.title), [
    iconBtn(e.hidden ? "eyeOff" : "eye", e.hidden ? "Show in resume" : "Hide from resume", () => toggleHidden(e), { on: e.hidden }),
    iconBtn("copy", "Duplicate", () => duplicateBlock(e.id)),
    iconBtn("up", "Move up", () => moveBlock(e.id, -1), { disabled: idx === 0 && S.doc.sections.indexOf(sec) === 0 }),
    iconBtn("down", "Move down", () => moveBlock(e.id, 1), { disabled: idx === last && S.doc.sections.indexOf(sec) === S.doc.sections.length - 1 }),
    iconBtn("trash", "Delete", () => removeBlock(e.id))]), wrap);
}

function textBlockPanel({ sec, blk: b, idx }) {
  const wrap = h("div", { class: "ed-inner" });
  if (b.hidden) wrap.append(hiddenBanner("text block", () => toggleHidden(b)));
  wrap.append(h("div", { class: "group" },
    note("Each paragraph can be shown or hidden. “Show only this paragraph” is a quick way to switch between versions of your profile."),
    itemList({ owner: b, key: "paragraphs", noun: "paragraph", multi: true, addLabel: "Add paragraph" })));
  wrap.append(h("details", { class: "fold", open: !!b.note }, h("summary", {}, "Private notes"), textField({ obj: b, key: "note", multi: true, rows: 2, tools: false, ui: true })));
  return h("div", {}, head("Text block", strip(sec.title), [
    iconBtn(b.hidden ? "eyeOff" : "eye", b.hidden ? "Show in resume" : "Hide from resume", () => toggleHidden(b), { on: b.hidden }),
    iconBtn("copy", "Duplicate", () => duplicateBlock(b.id)), iconBtn("up", "Move up", () => moveBlock(b.id, -1)), iconBtn("down", "Move down", () => moveBlock(b.id, 1)),
    iconBtn("trash", "Delete", () => removeBlock(b.id))]), wrap);
}

function listBlockPanel({ sec, blk: b }) {
  const wrap = h("div", { class: "ed-inner" });
  if (b.hidden) wrap.append(hiddenBanner("list", () => toggleHidden(b)));
  wrap.append(itemList({ owner: b, key: "bullets", noun: "item", addLabel: "Add item" }));
  wrap.append(h("details", { class: "fold", open: !!b.note }, h("summary", {}, "Private notes"), textField({ obj: b, key: "note", multi: true, rows: 2, tools: false, ui: true })));
  return h("div", {}, head("Bullet list", strip(sec.title), [
    iconBtn(b.hidden ? "eyeOff" : "eye", b.hidden ? "Show in resume" : "Hide from resume", () => toggleHidden(b), { on: b.hidden }),
    iconBtn("copy", "Duplicate", () => duplicateBlock(b.id)), iconBtn("up", "Move up", () => moveBlock(b.id, -1)), iconBtn("down", "Move down", () => moveBlock(b.id, 1)),
    iconBtn("trash", "Delete", () => removeBlock(b.id))]), wrap);
}

function rawBlockPanel({ sec, blk: b }) {
  const wrap = h("div", { class: "ed-inner" });
  if (b.hidden) wrap.append(hiddenBanner("block", () => toggleHidden(b)));
  wrap.append(h("div", { class: "banner" }, h("div", { class: "grow" }, h("p", {}, "This block is kept exactly as you wrote it."),
    note("The editor does not recognise its LaTeX shape, so it cannot offer fields for it. You can still edit it here, hide it, or move it."))),
  textField({ label: "LaTeX", obj: b, key: "text", multi: true, rows: 14, mono: true, tools: false }));
  return h("div", {}, head("Raw LaTeX", strip(sec.title), [
    iconBtn(b.hidden ? "eyeOff" : "eye", b.hidden ? "Show in resume" : "Hide from resume", () => toggleHidden(b), { on: b.hidden }),
    iconBtn("up", "Move up", () => moveBlock(b.id, -1)), iconBtn("down", "Move down", () => moveBlock(b.id, 1)), iconBtn("trash", "Delete", () => removeBlock(b.id))]), wrap);
}

function sectionPanel(sec) {
  const wrap = h("div", { class: "ed-inner" });
  if (sec.hidden) wrap.append(hiddenBanner("section", () => toggleHidden(sec)));
  wrap.append(textField({ label: "Section title", obj: sec, key: "title", f: "title", hint: "Printed as the section heading." }));
  const hasNote = !!sec.footnote;
  const check = h("input", { type: "checkbox", checked: hasNote, onchange: (ev) => touch("footnote-toggle", () => { sec.footnote = ev.target.checked ? "Footnote text" : ""; }, { editor: true, focus: ev.target.checked ? { f: "footnote" } : undefined }) });
  wrap.append(h("div", { class: "group" }, h("label", { class: "switch" }, check, "Footnote on the heading"),
    hasNote && textField({ obj: sec, key: "footnote", f: "footnote", multi: true, rows: 2, hint: "Printed at the bottom of the page, with a mark next to the heading." })));
  wrap.append(h("div", { class: "group" }, h("div", { class: "glabel" }, "Add to this section"),
    h("div", { class: "inline" }, ADD_KINDS.slice(0, 4).map((k) => h("button", { type: "button", class: "btn small", title: k.hint, onclick: () => addBlocks(sec.id, k.kind) }, ic("plus"), k.label)),
      h("button", { type: "button", class: "btn small", onclick: (e) => addMenu(e.currentTarget, sec.id) }, "More…"))));
  wrap.append(h("details", { class: "fold", open: !!sec.note }, h("summary", {}, "Private notes"), textField({ obj: sec, key: "note", multi: true, rows: 2, tools: false, ui: true, hint: "Never printed. Saved as comments in resume.tex." })));
  const i = S.doc.sections.indexOf(sec);
  return h("div", {}, head(strip(sec.title) || "Untitled section", "Section", [
    iconBtn(sec.hidden ? "eyeOff" : "eye", sec.hidden ? "Show section" : "Hide section", () => toggleHidden(sec), { on: sec.hidden }),
    iconBtn("up", "Move section up", () => moveSection(sec.id, -1), { disabled: i === 0 }),
    iconBtn("down", "Move section down", () => moveSection(sec.id, 1), { disabled: i === S.doc.sections.length - 1 }),
    iconBtn("trash", "Delete section", () => removeSection(sec.id))]), wrap);
}

const CONTACT_ICONS = [
  ["\\faPhone*", "Phone"], ["\\faEnvelope[regular]", "Email"], ["\\faLinkedinIn", "LinkedIn"], ["\\faGithub", "GitHub"], ["\\faGlobe", "Website"],
  ["\\faMapMarker*", "Location"], ["\\faGoogle", "Google Scholar"], ["\\faOrcid", "ORCID"], ["\\faKaggle", "Kaggle"], ["\\faResearchgate", "ResearchGate"],
  ["\\faGitlab", "GitLab"], ["\\faTwitter", "Twitter"], ["\\faYoutube", "YouTube"], ["\\faMedium", "Medium"], ["\\faStackOverflow", "Stack Overflow"],
  ["\\faTelegram", "Telegram"], ["\\faWhatsapp", "WhatsApp"], ["\\faInstagram", "Instagram"], ["\\faDiscord", "Discord"],
];

function contactRow(hd, it, i) {
  const known = CONTACT_ICONS.some(([m]) => m === it.icon);
  const pick = h("select", { class: "inp ui", "aria-label": "Icon", onchange: (ev) => touch("contact-icon:" + i, () => { it.icon = ev.target.value; }, { editor: true }) },
    CONTACT_ICONS.map(([m, t]) => h("option", { value: m, selected: m === it.icon }, t)), !known && h("option", { value: it.icon, selected: true }, `Custom: ${it.icon}`));
  const text = h("input", { class: "inp", type: "text", value: it.text, "aria-label": "Text shown", placeholder: "Text shown", spellcheck: false, dataset: { contact: String(i) } });
  const url = h("input", { class: "inp ui", type: "text", value: it.url || "", "aria-label": "Link", placeholder: "Link, so the text is clickable (optional)", spellcheck: false });
  text.addEventListener("input", () => touch("contact-text:" + i, () => { it.text = text.value; }));
  text.addEventListener("blur", () => { const f = escapeSpecials(text.value); if (f !== text.value) { text.value = f; touch("contact-text:" + i, () => { it.text = f; }); } });
  url.addEventListener("input", () => touch("contact-url:" + i, () => { it.url = url.value.trim(); }));
  const n = hd.items.length;
  return h("div", { class: "contact-row" }, pick, text, url, h("div", { class: "bacts", style: "opacity:1" },
    iconBtn("up", "Move up", () => touch("contact-move", () => { const [x] = hd.items.splice(i, 1); hd.items.splice(i - 1, 0, x); }, { editor: true }), { disabled: i === 0 }),
    iconBtn("down", "Move down", () => touch("contact-move", () => { const [x] = hd.items.splice(i, 1); hd.items.splice(i + 1, 0, x); }, { editor: true }), { disabled: i === n - 1 }),
    iconBtn("trash", "Remove", () => touch("contact-del", () => hd.items.splice(i, 1), { editor: true }))));
}

function headerPanel() {
  const hd = S.doc.header, wrap = h("div", { class: "ed-inner" });
  if (hd.raw !== undefined) {
    wrap.append(h("div", { class: "banner" }, h("div", { class: "grow" }, h("p", {}, "Your header is kept exactly as written."), note("It does not follow the usual name-and-contacts shape, so it is edited as LaTeX."))),
      textField({ label: "Header LaTeX", obj: hd, key: "raw", multi: true, rows: 16, mono: true, tools: false, scope: "header" }));
    return h("div", {}, head("Header and contact", "", []), wrap);
  }
  const sizes = ["20 pt", "22 pt", "24 pt", "26 pt", "28 pt", "32 pt"];
  if (!sizes.includes(hd.nameSize)) sizes.push(hd.nameSize);
  wrap.append(h("div", { class: "two" },
    textField({ label: "Name", obj: hd, key: "name", f: "name", scope: "header" }),
    h("div", { class: "field" }, h("label", {}, "Name size"), h("select", { class: "inp ui", "aria-label": "Name size", onchange: (ev) => touch("name-size", () => { hd.nameSize = ev.target.value; }) },
      sizes.map((s) => h("option", { value: s, selected: s === hd.nameSize }, s))))));
  wrap.append(h("div", { class: "group" }, h("div", { class: "glabel" }, "Contact details"),
    note("Printed in a row under your name. Add a link to make the text clickable."),
    h("div", { class: "blist" }, hd.items.map((it, i) => contactRow(hd, it, i))),
    h("div", { class: "inline" }, h("button", { type: "button", class: "btn small", onclick: () => touch("contact-add", () => hd.items.push({ icon: "\\faGlobe", text: "example.com", url: "https://example.com" }), { editor: true, focus: { contact: String(hd.items.length) } }) }, ic("plus"), "Add contact detail"))));
  return h("div", {}, head("Header and contact", "", []), wrap);
}

function preamblePanel() {
  const wrap = h("div", { class: "ed-inner" });
  const box = { id: "preamble", text: S.preamble };
  const ta = h("textarea", { class: "inp mono", rows: 30, spellcheck: false, value: S.preamble, "aria-label": "Page design LaTeX", style: "min-height:60vh" });
  ta.addEventListener("input", () => touch("preamble", () => { S.preamble = ta.value; S.preambleDirty = true; box.text = ta.value; }, { outline: false }));
  wrap.append(h("div", { class: "banner warn" }, h("div", { class: "grow" }, h("p", {}, "This is the part of your LaTeX file above the content: page size, margins, fonts, colours and the commands your entries use."),
    note("Change it carefully - a mistake here breaks the whole build. Keep \\begin{document} and the commands after it.") )), ta);
  return h("div", {}, head("Page design", "resume.preamble.tex", []), wrap);
}

function emptyPanel() { return h("div", { class: "ed-inner" }, h("p", { class: "empty-note" }, "Pick something from the outline to edit it.")); }

function blockPanel(f) {
  return { entry: entryPanel, text: textBlockPanel, list: listBlockPanel, raw: rawBlockPanel }[f.blk.type](f);
}

/* ===================================================================== editor shell */
function banners() {
  const out = [];
  if (S.stale) {
    out.push(h("div", { class: "banner bad", role: "alert" }, h("div", { class: "grow" },
      h("p", {}, h("strong", {}, "This resume was changed in another tab or window.")),
      note("To avoid overwriting those changes, saving here has stopped. Reload to see the latest version - edits made in this tab since then will be lost."),
      h("div", { class: "inline", style: "margin-top:8px" }, h("button", { type: "button", class: "btn small primary", onclick: () => location.reload() }, "Reload")))));
  }
  if (S.conflict) {
    out.push(h("div", { class: "banner warn", role: "alert" }, h("div", { class: "grow" },
      h("p", {}, h("strong", {}, `${S.project.name} was changed outside the editor.`)),
      note("To protect your work the editor stopped overwriting it. Your edits here are still being saved to " + S.project.json + "."),
      h("div", { class: "inline", style: "margin-top:8px" },
        h("button", { type: "button", class: "btn small", onclick: importFromTex }, "Use the changes from the file"),
        h("button", { type: "button", class: "btn small", onclick: overwriteTex }, "Replace the file with this version")))));
  }
  if (S.tex.found === false) {
    out.push(h("div", { class: "banner", role: "status" }, h("div", { class: "grow" }, h("p", {}, h("strong", {}, "TeX is not installed on this computer, so the PDF can't be built yet.")),
      note("You can keep editing. Install a TeX distribution (see the Problems tab for commands), then press Build PDF."))));
  }
  return out;
}

let lastEditorKey = "";
function renderEditor(focus) {
  if (!S.doc) return;
  const sel = S.sel, key = sel.kind + ":" + (sel.id || ""), host = $("#editor-body"), scroller = $("#editor");
  const keep = key === lastEditorKey ? scroller.scrollTop : 0;
  let panel;
  if (sel.kind === "header") panel = S.doc.header ? headerPanel() : emptyPanel();
  else if (sel.kind === "preamble") panel = preamblePanel();
  else if (sel.kind === "section") { const s = findSection(sel.id); panel = s ? sectionPanel(s) : emptyPanel(); }
  else { const f = findBlock(sel.id); panel = f ? blockPanel(f) : emptyPanel(); }
  host.replaceChildren(panel);
  lastEditorKey = key;
  $$("textarea.inp:not(.mono)", host).forEach(autosize);
  scroller.scrollTop = keep;
  if (focus) applyFocus(focus);
}

function applyFocus(focus) {
  let el = null;
  if (focus.item) el = $(`[data-item="${CSS.escape(focus.item)}"]`);
  else if (focus.f) el = $(`[data-f="${focus.f}"]`);
  else if (focus.contact) el = $(`[data-contact="${focus.contact}"]`);
  if (!el) return;
  el.focus({ preventScroll: false });
  if (focus.end) el.setSelectionRange(el.value.length, el.value.length); else el.select();
  el.scrollIntoView({ block: "nearest" });
}

/* ===================================================================== top bar */
const clock = (d) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
function setStatus(el, cls, text) {
  el.className = "status " + (el.dataset.base || "") + " " + cls;
  el.replaceChildren(h("span", { class: "dot" }), text);
}

function renderTop() {
  const save = $("#save-status");
  save.dataset.base = "save";
  const text = S.stale ? "Not saved - this tab is out of date"
    : { saved: S.savedAt ? `Saved ${clock(S.savedAt)}` : "Saved", dirty: "Unsaved changes", saving: "Saving…", error: "Couldn't save - retrying" }[S.saveState];
  setStatus(save, { saved: "ok", dirty: "warn", saving: "busy", error: "bad" }[S.saveState], text);
  save.title = S.saveError || "";
  $("#undo").disabled = !S.undo.length;
  $("#redo").disabled = !S.redo.length;
}

function renderBuild() {
  const b = S.build, st = $("#build-status"), btn = $("#build");
  btn.disabled = b.state === "building";
  btn.textContent = b.state === "building" ? "Building…" : "Build PDF";
  const r = b.result || {};
  const errors = (S.problems || []).filter((p) => p.severity === "error").length;
  if (b.state === "building") setStatus(st, "busy", "Building…");
  else if (b.state === "ok") setStatus(st, "ok", `${r.pages ? r.pages + (r.pages === 1 ? " page" : " pages") + " - " : ""}built in ${r.seconds ?? "?"} s`);
  else if (b.state === "failed") setStatus(st, "bad", `Build failed - ${errors || "see"} ${errors === 1 ? "problem" : "problems"}`);
  else setStatus(st, S.hasPdf ? "" : "warn", S.hasPdf ? "Showing the last build" : "Not built yet");
  const warn = (S.problems || []).filter((p) => p.severity === "warning").length;
  const badge = $("#problem-count");
  badge.hidden = !(errors || warn);
  badge.textContent = String(errors || warn);
  badge.classList.toggle("warn", !errors);
}

/* ===================================================================== save + build pipeline */
const scheduleSave = debounce(() => saveNow(), 700);
const scheduleBuild = debounce(() => buildNow(), 900);

function markDirty() {
  if (S.saveState !== "saving") S.saveState = "dirty";
  scheduleSave();
}

function saveNow() {
  scheduleSave.cancel();
  if (S.saving) return S.savePromise;
  S.saving = true;
  const rev = S.rev;
  S.saveState = "saving";
  renderTop();
  S.savePromise = (async () => {
    try {
      const sentPreamble = S.preambleDirty ? S.preamble : undefined;  // otherwise a hand edit of the preamble file is left alone
      const r = await api("PUT", "/api/doc", { doc: S.doc, preamble: sentPreamble, baseRev: S.serverRev });
      S.serverRev = r.rev;
      if (sentPreamble !== undefined && sentPreamble === S.preamble) S.preambleDirty = false;
      const was = S.conflict;
      S.conflict = r.conflict;
      S.savedRev = rev;
      S.savedAt = new Date();
      S.saveError = "";
      S.saveState = S.rev === rev ? "saved" : "dirty";
      if (was !== S.conflict) renderBanners();
    } catch (e) {
      S.saveState = "error";
      S.saveError = e.message;
      if (e.status === 409) { S.stale = true; renderBanners(); }  // another tab saved first: stop, do not overwrite it
      else setTimeout(() => { if (S.saveState === "error") scheduleSave(); }, 3000);
    }
    S.saving = false;
    renderTop();
    if (S.saveState === "dirty" && !S.stale) scheduleSave();
    else if (S.saveState === "saved" && S.autoBuild && !S.conflict && S.build.state !== "building") scheduleBuild();
    return S.saveState === "saved";
  })();
  return S.savePromise;
}

async function flush() {
  scheduleSave.cancel();
  for (let guard = 0; guard < 20; guard++) {
    if (S.saving) { await S.savePromise; continue; }
    if (S.rev === S.savedRev && S.saveState === "saved") return true;
    if (!(await saveNow())) return false;
  }
  return S.saveState === "saved";
}

async function buildNow() {
  scheduleBuild.cancel();
  if (S.build.state === "building") { S.buildAgain = true; return; }
  S.build = { state: "building", result: S.build.result };
  renderBuild();
  const rev = S.rev;
  let result;
  try {
    if (!(await flush())) throw new Error("The latest changes could not be saved, so the PDF was not rebuilt.");
    result = await api("POST", "/api/build");
  } catch (e) {
    result = { ok: false, problems: [{ severity: "error", message: e.message, line: 0, ref: "" }], seconds: 0 };
  }
  S.build = { state: result.ok ? "ok" : "failed", result };
  S.problems = result.problems || [];
  S.hints = result.hints || [];
  if (result.needsTeX) S.tex.found = false;
  if (result.pageOf) S.pageOf = result.pageOf;
  if (result.pdfVersion) { S.pdfVersion = result.pdfVersion; S.hasPdf = !!result.hasPdf; }
  renderBuild(); renderProblems(); renderBanners(); showPdf();
  if (S.tab === "tex") loadTex();
  if (!result.ok && S.problems.some((p) => p.severity === "error") && S.tab === "preview" && !S.hasPdf) setTab("problems");
  if (S.buildAgain || (S.autoBuild && S.rev !== rev && S.saveState !== "error")) { S.buildAgain = false; scheduleBuild(); }
}

/* ===================================================================== preview */
function pageForSelection() {
  const s = S.sel;
  if (s.kind === "block") return S.pageOf[s.id];
  if (s.kind === "section") return S.pageOf[s.id];
  return s.kind === "header" ? 1 : undefined;
}
function pdfUrl() { return `/api/pdf?t=${encodeURIComponent(TOKEN)}&v=${S.pdfVersion}`; }

function showPdf() {
  const frame = $("#pdf"), empty = $("#pdf-empty"), banner = $("#pv-banner");
  const failed = S.build.state === "failed";
  banner.hidden = !(failed && S.hasPdf);
  if (!banner.hidden) { banner.className = "pv-banner bad"; banner.replaceChildren("The last build failed, so this is the previous PDF. ", h("button", { type: "button", class: "btn small", onclick: () => setTab("problems") }, "See what went wrong")); }
  if (!S.hasPdf) {
    frame.hidden = true; empty.hidden = false;
    renderEmptyPaper(empty);
    return;
  }
  empty.hidden = true; frame.hidden = false;
  const page = pageForSelection();
  const hash = "#toolbar=0&navpanes=0&view=FitH" + (page ? `&page=${page}` : "");
  const base = pdfUrl();
  if (frame.dataset.base !== base) { frame.dataset.base = base; frame.dataset.hash = hash; frame.src = base + hash; }
  else if (frame.dataset.hash !== hash) { frame.dataset.hash = hash; frame.src = base + hash; }
}
const followPage = debounce(() => { if (S.hasPdf && S.tab === "preview") showPdf(); }, 250);

function renderEmptyPaper(el) {
  const r = S.build.result || {};
  if (S.tex.found === false || r.needsTeX) {
    el.replaceChildren(h("h3", {}, "TeX isn't installed"), h("p", {}, "The editor needs a TeX distribution to build your PDF. You can keep editing meanwhile."),
      h("pre", {}, (S.hints.length ? S.hints : ["Windows: install MiKTeX (miktex.org)", "macOS: brew install --cask mactex-no-gui", "Linux: sudo apt install latexmk texlive-latex-extra texlive-fonts-extra"]).join("\n")));
  } else if (S.build.state === "failed") {
    el.replaceChildren(h("h3", {}, "The build didn't finish"), h("p", {}, "Your PDF will show up here as soon as the problems are fixed."),
      h("button", { type: "button", class: "btn", onclick: () => setTab("problems") }, "See problems"));
  } else {
    el.replaceChildren(h("h3", {}, "Your resume appears here"), h("p", {}, "Build it once to see the PDF. After that it rebuilds a moment after you stop typing."),
      h("button", { type: "button", class: "btn primary", onclick: buildNow }, "Build PDF"));
  }
}

function setTab(name) {
  S.tab = name;
  $$(".tab").forEach((t) => t.setAttribute("aria-selected", String(t.dataset.tab === name)));
  $("#pv-preview").hidden = name !== "preview";
  $("#pv-banner").hidden = name !== "preview" || $("#pv-banner").hidden;
  $("#pv-tex").hidden = name !== "tex";
  $("#pv-problems").hidden = name !== "problems";
  if (name === "preview") showPdf();
  if (name === "tex") loadTex();
  if (name === "problems") renderProblems();
}

/* -------------------------------------------------- problems */
function refLabel(ref) {
  if (!ref) return "";
  const [kind, a, b] = ref.split(":");
  if (kind === "preamble") return "Page design";
  if (kind.startsWith("header")) return "Header and contact";
  if (kind === "s") { const s = findSection(a); return s ? `Section “${strip(s.title)}”` : ""; }
  if (kind === "b" || kind === "f") { const f = findBlock(a); return f ? `${blockLabel(f.blk)}${b ? " - " + b : ""}` : ""; }
  if (kind === "i") { const f = findItem(a); return f ? `${blockLabel(f.blk)} - ${f.blk.type === "text" ? "paragraph" : "bullet"} ${f.idx + 1}` : ""; }
  return "";
}
function gotoRef(ref) {
  if (!ref) return;
  const [kind, a, b] = ref.split(":");
  if (kind === "s" && findSection(a)) select({ kind: "section", id: a });
  else if (kind === "b" && findBlock(a)) select({ kind: "block", id: a });
  else if (kind === "f" && findBlock(a)) select({ kind: "block", id: a }, { f: b });
  else if (kind === "i") { const f = findItem(a); if (f) select({ kind: "block", id: f.blk.id }, { item: a }); }
  else if (kind.startsWith("header") && S.doc.header) select({ kind: "header" });
  else if (kind === "preamble") select({ kind: "preamble" });
}

function renderProblems() {
  const host = $("#problems"), list = S.problems || [];
  const nodes = list.map((p) => {
    const where = refLabel(p.ref);
    return h("button", { type: "button", class: "problem " + p.severity, onclick: () => { gotoRef(p.ref); if (matchMedia("(max-width:1180px)").matches) setPane("edit"); } },
      h("span", { class: "sev" }),
      h("span", {}, h("span", { class: "msg" }, p.message), h("span", { class: "where", style: "display:block" },
        [where, p.line ? `${p.file || "resume.tex"}:${p.line}` : "", p.source === "lint" ? "check" : ""].filter(Boolean).join("  ·  "))));
  });
  if (!nodes.length) nodes.push(h("p", { class: "empty-note" }, S.build.state === "idle" ? "Nothing yet - problems from the last build appear here." : "No problems. 🎉"));
  if (S.hints.length) nodes.push(h("div", { class: "hints" }, S.hints.join("\n")));
  host.replaceChildren(...nodes);
}

/* -------------------------------------------------- generated LaTeX */
async function loadTex() {
  const pre = $("#tex");
  try { S.texData = await api("GET", "/api/tex"); } catch (e) { pre.textContent = e.message; return; }
  const bad = new Map();
  for (const p of S.problems) if (p.file === S.project.name && p.line && !bad.has(p.line)) bad.set(p.line, p.severity);
  const lines = S.texData.tex.split("\n");
  if (lines[lines.length - 1] === "") lines.pop();
  const frag = document.createDocumentFragment();
  lines.forEach((t, i) => {
    const sev = bad.get(i + 1);
    frag.append(h("span", { class: "ln" + (sev === "error" ? " bad" : sev ? " warn" : ""), dataset: { n: String(i + 1) }, onclick: (e) => {
      $$(".ln.cur", pre).forEach((x) => x.classList.remove("cur")); e.currentTarget.classList.add("cur");
      gotoRef(S.texData.refs[i]);
    } }, t || " "));
  });
  pre.replaceChildren(frag);
  const first = $(".ln.bad, .ln.warn", pre);
  if (first) first.scrollIntoView({ block: "center" });
}

/* ===================================================================== banners, panes */
function renderBanners() { $("#banners").replaceChildren(...banners()); }
function setPane(name) {
  $("#app").dataset.pane = name;
  $$(".pane-switch button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.pane === name)));
  if (name === "preview") showPdf();
}
function renderAll() { renderTop(); renderOutline(); renderBanners(); renderEditor(); renderBuild(); renderProblems(); showPdf(); }

/* ===================================================================== import, conflict, history */
async function importFromTex() {
  openDialog({
    title: `Use the changes from ${S.project.name}?`,
    body: h("p", {}, "The editor will be replaced with what is in the file. Your current version is saved to history first, so you can come back to it."),
    actions: [h("button", { type: "button", class: "btn", onclick: closeDialog }, "Cancel"),
      h("button", { type: "button", class: "btn primary", onclick: async () => {
        closeDialog();
        try {
          await flush();
          const r = await api("POST", "/api/import");
          S.serverRev = r.rev; S.doc = r.doc; S.preamble = r.preamble; S.conflict = false; S.undo = []; S.redo = []; S.snap = snapshot(); S.rev++; S.savedRev = S.rev;
          S.saveState = "saved"; S.sel = defaultSelection(); renderAll(); showImportReport(r.report);
        } catch (e) { toast(e.message); }
      } }, "Use the file's changes")],
  });
}
async function overwriteTex() {
  try {
    const r = await api("POST", "/api/overwrite-tex", { doc: S.doc, preamble: S.preambleDirty ? S.preamble : undefined, baseRev: S.serverRev });
    S.serverRev = r.rev;
    S.conflict = false; renderBanners(); toast(`${S.project.name} now matches the editor.`);
    if (S.autoBuild) scheduleBuild();
  } catch (e) { toast(e.message); }
}

function showImportReport(r) {
  if (!r) return;
  const bits = [`${r.sections} sections, ${r.entries} entries and ${r.bullets} bullets were found.`];
  if (r.hiddenBullets || r.hiddenEntries) bits.push(`${r.hiddenBullets} bullets and ${r.hiddenEntries} entries you had commented out are kept as hidden items, ready to show again.`);
  openDialog({
    title: `Imported ${S.project.name}`,
    body: h("div", { class: "group" }, h("ul", {}, bits.map((b) => h("li", {}, b)),
      r.raw && r.raw.length ? h("li", {}, `${r.raw.length} block${r.raw.length === 1 ? "" : "s"} used LaTeX the editor doesn't know. They are kept exactly as written, as “Raw LaTeX” blocks.`) : null),
    h("p", {}, "From now on the file is generated from your edits. Your original is kept at " + (S.project.original || ".resume-editor/") + ".")),
    actions: [h("button", { type: "button", class: "btn primary", onclick: closeDialog }, "Start editing")],
  });
}

async function showHistory() {
  const list = h("div", { class: "hist" }, h("p", {}, "Loading…"));
  openDialog({ title: "Version history", body: h("div", { class: "group" }, h("p", {}, "The editor keeps a snapshot every couple of minutes while you edit."), list), actions: [h("button", { type: "button", class: "btn", onclick: closeDialog }, "Close")] });
  try {
    const { backups } = await api("GET", "/api/backups");
    list.replaceChildren(...(backups.length ? backups.map((b) => h("div", { class: "hist-row" },
      h("div", { class: "grow" }, new Date(b.time * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }), h("small", {}, `${b.sections} sections, ${b.entries} entries`)),
      h("button", { type: "button", class: "btn small", onclick: async () => {
        try {
          const r = await api("POST", "/api/restore", { name: b.name });
          closeDialog(); beginEdit("restore"); S.doc = r.doc; S.preamble = r.preamble; S.preambleDirty = true; endEdit(); ensureSelection(); renderAll();
          toast("Restored that version.", { label: "Undo", run: undo });
        } catch (e) { toast(e.message); }
      } }, "Restore"))) : [h("p", {}, "No snapshots yet.")]));
  } catch (e) { list.replaceChildren(h("p", {}, e.message)); }
}

function showShortcuts() {
  const rows = [["Ctrl+S or Ctrl+Enter", "Save and build"], ["Ctrl+Z / Ctrl+Shift+Z", "Undo / redo (outside a text field)"], ["Enter in a bullet", "New bullet below"],
    ["Backspace in an empty bullet", "Delete it"], ["Alt+↑ / Alt+↓", "Move the bullet or outline item"], ["/", "Search the outline"]];
  openDialog({ title: "Keyboard shortcuts", body: h("div", { class: "hist" }, rows.map(([k, v]) => h("div", { class: "hist-row" }, h("div", { class: "grow" }, v), h("small", {}, k)))),
    actions: [h("button", { type: "button", class: "btn primary", onclick: closeDialog }, "Close")] });
}

async function downloadTex() {
  await flush();
  const { tex } = await api("GET", "/api/tex");
  const a = h("a", { href: URL.createObjectURL(new Blob([tex], { type: "text/plain" })), download: S.project.name });
  document.body.append(a); a.click(); a.remove();
}
function downloadPdf() {
  if (!S.hasPdf) { toast("Build the PDF first."); return; }
  const a = h("a", { href: pdfUrl() + "&download=1" });
  document.body.append(a); a.click(); a.remove();
}

function moreMenu(anchor) {
  openMenu(anchor, [
    { label: "Download PDF", icon: "download", run: downloadPdf },
    { label: "Download LaTeX", icon: "download", hint: S.project.name, run: downloadTex },
    { sep: true },
    { label: "Version history…", icon: "history", run: showHistory },
    { label: `Re-import ${S.project.name}…`, icon: "copy", hint: "after editing the file by hand", run: importFromTex },
    { label: "Keyboard shortcuts", icon: "check", run: showShortcuts },
    { sep: true },
    { label: "Quit the editor", icon: "power", run: quit },
  ]);
}
async function quit() {
  await flush();
  try { await api("POST", "/api/quit"); } catch (e) { /* the server may close the connection */ }
  document.body.append(h("div", { class: "stopped" }, h("div", {}, h("h2", {}, "The editor has stopped"), h("p", {}, "Your changes are saved. You can close this tab."))));
}

/* ===================================================================== format bar (one bar, so nothing shifts under the mouse) */
const activeField = () => { const a = document.activeElement; return a && a.dataset && a.dataset.tools ? a : null; };
function fmt(kind) {
  const el = activeField();
  if (!el) return;
  if (kind === "link") linkDialog(el);
  else wrapSelection(el, kind === "bold" ? "\\textbf{" : "\\textit{", "}", "text");
}
function updateFormatBar() {
  const el = activeField();
  $$("#fmtbar button").forEach((b) => { b.disabled = !el; });
  $("#fmt-msg").textContent = el && escapeSpecials(el.value) !== el.value
    ? "& % # _ get a backslash when you leave this field."
    : "-- makes a dash. & % # _ are escaped for you.";
}

/* ===================================================================== startup */
function wire() {
  $("#undo").append(ic("undo")); $("#redo").append(ic("redo")); $("#more").append(ic("more")); $("#search-ic").append(ic("search"));
  $("#undo").addEventListener("click", undo); $("#redo").addEventListener("click", redo);
  $("#build").addEventListener("click", buildNow);
  $("#more").addEventListener("click", (e) => moreMenu(e.currentTarget));
  $("#add-section").addEventListener("click", addSection);
  const auto = $("#auto");
  try { S.autoBuild = localStorage.getItem("resumeEditor.autoBuild") !== "0"; } catch (e) { /* storage blocked */ }
  auto.checked = S.autoBuild;
  auto.addEventListener("change", () => {
    S.autoBuild = auto.checked;
    try { localStorage.setItem("resumeEditor.autoBuild", auto.checked ? "1" : "0"); } catch (e) { /* ignore */ }
    if (S.autoBuild && S.saveState === "saved" && !S.conflict) scheduleBuild();
  });
  $("#search").addEventListener("input", (e) => { S.filter = e.target.value; renderOutline(); });
  $$(".tab").forEach((t) => t.addEventListener("click", () => setTab(t.dataset.tab)));
  $$(".pane-switch button").forEach((b) => b.addEventListener("click", () => setPane(b.dataset.pane)));
  $("#dialog").addEventListener("click", (e) => { if (e.target === e.currentTarget) closeDialog(); });
  const bar = $("#fmtbar");
  $("#fmt-link").prepend(ic("link"));
  $$("#fmtbar button").forEach((b) => { b.addEventListener("mousedown", (e) => e.preventDefault()); b.addEventListener("click", () => fmt(b.dataset.fmt)); });
  for (const t of ["focusin", "input"]) document.addEventListener(t, updateFormatBar);
  document.addEventListener("focusout", () => setTimeout(updateFormatBar, 0));
  updateFormatBar();
  wireOutlineKeys();
  addEventListener("keydown", (e) => {
    const mod = e.ctrlKey || e.metaKey, a = document.activeElement;
    const typing = a && (/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName) || a.isContentEditable);
    if (mod && e.key.toLowerCase() === "s") { e.preventDefault(); buildNow(); }
    else if (mod && e.key === "Enter") { e.preventDefault(); buildNow(); }
    else if (mod && activeField() && ["b", "i", "k"].includes(e.key.toLowerCase())) { e.preventDefault(); fmt({ b: "bold", i: "italic", k: "link" }[e.key.toLowerCase()]); }
    else if (mod && !typing && e.key.toLowerCase() === "z") { e.preventDefault(); e.shiftKey ? redo() : undo(); }
    else if (mod && !typing && e.key.toLowerCase() === "y") { e.preventDefault(); redo(); }
    else if (!mod && !typing && e.key === "/") { e.preventDefault(); $("#search").focus(); }
    else if (e.key === "Escape") closeMenu();
  });
  addEventListener("beforeunload", (e) => { if (S.saveState !== "saved") { e.preventDefault(); e.returnValue = ""; } });
}

async function init() {
  wire();
  let st;
  try { st = await api("GET", "/api/state"); } catch (e) {
    $("#editor-body").replaceChildren(h("div", { class: "ed-inner" }, h("div", { class: "banner bad" }, h("div", { class: "grow" }, h("p", {}, h("strong", {}, "The editor couldn't start.")), h("p", {}, e.message)))));
    return;
  }
  Object.assign(S, { doc: st.doc, preamble: st.preamble, project: st.project, tex: st.tex, conflict: st.conflict, hasPdf: st.hasPdf, pdfVersion: st.pdfVersion, serverRev: st.rev });
  if (st.lastBuild) { S.build = { state: st.lastBuild.ok ? "ok" : "failed", result: st.lastBuild }; S.problems = st.lastBuild.problems || []; S.pageOf = st.lastBuild.pageOf || {}; }
  S.snap = snapshot();
  S.sel = defaultSelection();
  document.title = `${st.project.name} - Resume editor`;
  $("#file-chip").textContent = st.project.name;
  $("#file-chip").title = st.project.dir;
  renderAll();
  if (st.report) showImportReport(st.report);
}
init();
</script>
</body>
</html>
'''


if __name__ == "__main__":
    sys.exit(main())
