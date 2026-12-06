"""Remote control: drive a running explorer from another terminal, a shell script or cron.

The explorer listens on a private Unix socket (``$TFX_RUNTIME`` or ``/tmp/tfx-<uid>/<pid>.sock``,
mode 0600). Where Unix sockets do not exist (Windows) - or when ``TFX_TRANSPORT=tcp`` - it listens on
127.0.0.1 instead and writes ``<pid>.tcp`` (port + secret token) into a per-user folder; requests
without the token are rejected. Each request is one line of JSON; each reply is one line of JSON.
Requests run through the same live step cycle as local scripts, so you watch them happen.

    {"op": "cmd",    "argv": ["cd", "~/Downloads"]}       one command, exact arguments
    {"op": "script", "text": "cd ~\\nselect *.log"}        a whole .tfx script
    {"op": "state"}   {"op": "ping"}   {"op": "quit"}
"""
from __future__ import annotations

import glob
import hmac
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
from typing import Any, Dict, List, Optional

from .script import Program, Runner, ScriptError, parse
from .util import SyntaxErr

MAX_REQUEST = 8 << 20


def runtime_dir() -> str:
    d = os.environ.get("TFX_RUNTIME")
    if d:
        return d
    if sys.platform == "win32":  # per-user profile folder: other accounts cannot read it
        return os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(), "tfx", "run")
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"/tmp/tfx-{uid}"


def use_unix_sockets() -> bool:
    return hasattr(socket, "AF_UNIX") and os.environ.get("TFX_TRANSPORT", "").lower() != "tcp"


def _private_dir(d: str) -> None:
    os.makedirs(d, mode=0o700, exist_ok=True)
    if hasattr(os, "getuid"):
        st = os.stat(d)
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise PermissionError(f"{d} must be owned by you and not accessible by others (chmod 700)")


class ControlServer:
    def __init__(self, ex):
        self.ex = ex
        self.path: Optional[str] = None
        self.token: Optional[str] = None   # set in TCP mode: every request must carry it
        self._sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()  # one remote script at a time

    def start(self) -> str:
        d = runtime_dir()
        _private_dir(d)
        if use_unix_sockets():
            path = os.path.join(d, f"{os.getpid()}.sock")
            if os.path.exists(path):
                os.unlink(path)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(path)
            os.chmod(path, 0o600)
        else:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))  # loopback only; the token below keeps other local users out
            self.token = secrets.token_hex(16)
            path = os.path.join(d, f"{os.getpid()}.tcp")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"pid": os.getpid(), "port": s.getsockname()[1], "token": self.token}, f)
        s.listen(8)
        s.settimeout(0.2)
        self._sock, self.path = s, path
        self.ex.socket_path = path
        threading.Thread(target=self._serve, daemon=True, name="tfx-remote").start()
        return path

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        if self.path and os.path.exists(self.path):
            try:
                os.unlink(self.path)
            except OSError:
                pass
        self.ex.socket_path = None

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()  # type: ignore[union-attr]
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(10)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_REQUEST:
                    raise ValueError("request too large")
            conn.settimeout(None)
            req = json.loads(buf.decode("utf-8"))
            if self.token is not None and not hmac.compare_digest(str(req.get("token", "")), self.token):
                resp = {"ok": False, "error": "bad or missing token"}
            else:
                resp = self.dispatch(req)
        except Exception as e:
            resp = {"ok": False, "error": f"bad request: {e}"}
        try:
            conn.sendall((json.dumps(resp, default=str) + "\n").encode("utf-8"))
        except OSError:
            pass
        finally:
            conn.close()

    def dispatch(self, req: Dict[str, Any]) -> Dict[str, Any]:
        ex, op = self.ex, req.get("op")
        if op == "ping":  # must answer even while a long operation runs
            return {"ok": True, "result": "pong", "pid": os.getpid(), "cwd": ex.tabs[ex.ti].cwd}
        if op == "state":
            return {"ok": True, "result": ex.call(ex.state)}
        if op == "quit":
            ex.call(lambda: setattr(ex, "quit_requested", True))
            return {"ok": True, "result": "bye"}
        if op not in ("cmd", "script"):
            return {"ok": False, "error": f"unknown op {op!r}"}
        live = bool(req.get("live", True))
        if not self._lock.acquire(timeout=float(req.get("wait", 60))):
            return {"ok": False, "error": "the explorer is busy with another remote request"}
        try:
            if op == "cmd":
                argv = [str(x) for x in req.get("argv", [])]
                if not argv:
                    return {"ok": False, "error": "empty command"}
                r = Runner(ex, Program("<remote>", [" ".join(argv)]), live=live, source="remote", panel=False)
                r.run_argv(argv[0], argv[1:])
            else:
                prog = parse(str(req.get("text", "")), str(req.get("name") or "<remote>"))
                r = Runner(ex, prog, live=live, source="remote", variables=req.get("vars"), panel=True)
                r.run()
        except (ScriptError, SyntaxErr) as e:
            return {"ok": False, "error": str(e), "line": getattr(e, "line", None)}
        finally:
            self._lock.release()
        return {"ok": r.ok, "result": r.result, "error": r.error, "line": r.error_line, "steps": r.steps}


# ── client side ─────────────────────────────────────────────────────────────
def _connect(path: str, timeout: float):
    """Open a connection to the endpoint file `path` (.sock = Unix socket, .tcp = loopback + token)."""
    if path.endswith(".tcp"):
        with open(path) as f:
            info = json.load(f)
        s = socket.create_connection(("127.0.0.1", int(info["port"])), timeout=timeout)
        return s, info.get("token")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined]
    s.settimeout(timeout)
    try:
        s.connect(path)
    except BaseException:
        s.close()
        raise
    return s, None


def _roundtrip(path: str, req: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    s, token = _connect(path, timeout)
    if token is not None:
        req = dict(req, token=token)
    try:
        s.settimeout(timeout)
        s.sendall((json.dumps(req) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    if not buf:
        raise OSError("explorer closed the connection")
    return json.loads(buf.decode("utf-8"))


def instances() -> List[Dict[str, Any]]:
    """Running explorers, oldest first. Endpoints left behind by crashed ones are removed."""
    out: List[Dict[str, Any]] = []
    d = runtime_dir()
    paths = glob.glob(os.path.join(d, "*.sock")) + glob.glob(os.path.join(d, "*.tcp"))
    for p in sorted(paths, key=os.path.getmtime):
        try:
            r = _roundtrip(p, {"op": "ping"}, 2.0)
            out.append({"pid": r["pid"], "path": p, "cwd": r.get("cwd", "")})
        except (ConnectionRefusedError, FileNotFoundError):
            try:
                os.unlink(p)
            except OSError:
                pass
        except (OSError, ValueError, KeyError):
            continue
    return out


def find_socket(pid: Optional[int] = None) -> str:
    if pid is not None:
        for ext in ("sock", "tcp"):
            p = os.path.join(runtime_dir(), f"{pid}.{ext}")
            if os.path.exists(p):
                return p
        raise OSError(f"no explorer with pid {pid}")
    env = os.environ.get("TFX_SOCKET")
    if env and os.path.exists(env):
        return env
    found = instances()
    if not found:
        raise OSError("no running explorer found — start one with: tfx")
    return found[-1]["path"]


def request(req: Dict[str, Any], pid: Optional[int] = None, timeout: float = 600.0) -> Dict[str, Any]:
    return _roundtrip(find_socket(pid), req, timeout)
