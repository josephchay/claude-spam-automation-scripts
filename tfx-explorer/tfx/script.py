"""Automation scripts.

Two flavours share one engine:

* ``.tfx`` scripts - one command per line, with ``set``, ``for``, ``if``/``elif``/``else``,
  ``while``, ``repeat``, ``wait``, ``assert`` ...
* ``.py`` scripts - plain Python that receives an ``fx`` object (``fx.cd("~/x")``,
  ``fx.select("*.py")``, ``fx.paste()``).

Every step runs on the explorer's executor thread, so what you watch in the terminal is exactly
what the script does. In live mode each action is announced first (its targets are highlighted),
then applied, then given a moment to settle - that is the live feedback loop.
"""
from __future__ import annotations

import difflib
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .core import REGISTRY, Aborted, CommandError, command, resolve_command
from .util import (RAW_COMMANDS, SyntaxErr, _VAR, expand_path, expand_token, has_glob,
                   parse_statement, quote, split_opts, split_statements, tokenize)

MAX_LOOP = 10000
BUILTIN_VARS = {"CWD", "HOME", "PARENT", "NAME", "CURSOR", "SEL", "SELECTED", "COUNT", "INDEX", "TAB", "CLIP", "TODAY", "NOW", "LAST"}


class ScriptError(Exception):
    def __init__(self, msg: str, line: Optional[int] = None):
        super().__init__(msg)
        self.line = line


class ScriptExit(Exception):
    pass


class LoopBreak(Exception):
    pass


class LoopContinue(Exception):
    pass


# ── AST ─────────────────────────────────────────────────────────────────────
@dataclass
class Node:
    line: int


@dataclass
class CmdNode(Node):
    text: str


@dataclass
class ForNode(Node):
    var: str
    items: str
    body: list


@dataclass
class RepeatNode(Node):
    count: str
    body: list


@dataclass
class WhileNode(Node):
    cond: str
    body: list


@dataclass
class IfNode(Node):
    cond: str
    then: list
    other: list


@dataclass
class Program:
    name: str
    lines: List[str]
    body: List[Node] = field(default_factory=list)
    kind: str = "tfx"          # 'tfx' or 'py'
    code: Any = None


def parse(text: str, name: str = "<script>") -> Program:
    lines = text.splitlines()
    root: list = []
    # stack items: [node, current list, kind ('if'|'else'|block), chained-by-elif]
    stack: List[list] = [[None, root, "root", False]]
    for no, raw in enumerate(lines, 1):
        try:
            stmts = split_statements(raw)
        except Exception as e:
            raise ScriptError(str(e), no)
        for st in stmts:
            parts = st.split(None, 1)
            word, rest = parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")
            cur = stack[-1][1]
            if word == "for":
                m = re.match(r"([A-Za-z_]\w*)\s+in\s+(.*)$", rest)
                if not m:
                    raise ScriptError("expected: for NAME in ITEMS...", no)
                n = ForNode(no, m.group(1), m.group(2), [])
                cur.append(n)
                stack.append([n, n.body, "block", False])
            elif word in ("repeat", "while", "if"):
                if not rest:
                    raise ScriptError(f"'{word}' needs {'a count' if word == 'repeat' else 'a condition'}", no)
                if word == "repeat":
                    n = RepeatNode(no, rest, [])
                    stack.append([n, n.body, "block", False])
                elif word == "while":
                    n = WhileNode(no, rest, [])
                    stack.append([n, n.body, "block", False])
                else:
                    n = IfNode(no, rest, [], [])
                    stack.append([n, n.then, "if", False])
                cur.append(n)
            elif word == "elif":
                top = stack[-1]
                if top[2] != "if":
                    raise ScriptError("'elif' without a matching 'if'", no)
                n = IfNode(no, rest, [], [])
                top[0].other.append(n)
                stack.append([n, n.then, "if", True])
            elif word == "else":
                top = stack[-1]
                if top[2] != "if":
                    raise ScriptError("'else' without a matching 'if'", no)
                top[1], top[2] = top[0].other, "else"
            elif word == "end":
                if len(stack) == 1:
                    raise ScriptError("'end' without a block to close", no)
                while True:
                    if stack.pop()[3] is False:
                        break
            else:
                cur.append(CmdNode(no, st))
    if len(stack) > 1:
        n = stack[-1][0]
        raise ScriptError(f"missing 'end' for the block opened at line {n.line}", n.line)
    return Program(name, lines, root)


def load_program(path: str) -> Program:
    try:
        with open(path, encoding="utf-8") as f:
            src = f.read()
    except OSError as e:
        raise ScriptError(f"cannot read {path}: {e.strerror or e}")
    if path.endswith(".py"):
        try:
            code = compile(src, path, "exec")
        except SyntaxError as e:
            raise ScriptError(f"{os.path.basename(path)}:{e.lineno}: {e.msg}", e.lineno)
        return Program(path, src.splitlines(), [], "py", code)
    return parse(src, path)


# ── script-only commands (registered so help/completion/check know them) ────
def _only_in_scripts(ex, a, o):
    raise CommandError("only available inside scripts")


for _n, _u, _h in [
    ("set", "NAME VALUE...", "Set a script variable: set DEST ~/Backup  (use as $DEST)."),
    ("unset", "NAME", "Remove a script variable."),
    ("incr", "NAME [N]", "Add N (default 1) to a numeric variable."),
    ("wait", "SECONDS", "Pause the script (live playback keeps running)."),
    ("pause", "[MESSAGE]", "Stop until you press Space (interactive runs only)."),
    ("waitfor", "CONDITION... [--timeout=10]", "Wait until e.g. 'exists build.log' becomes true."),
    ("include", "SCRIPT", "Run another .tfx script in place."),
    ("exit", "", "End the script successfully."),
    ("break", "", "Leave the innermost loop."),
    ("continue", "", "Skip to the next loop iteration."),
]:
    command(_n, _u, _h, "script", aliases={"wait": ("sleep",), "exit": ("return",)}.get(_n, ()),
            script_only=True)(_only_in_scripts)


def fmt_cmd(name: str, args: List[str]) -> str:
    if name in RAW_COMMANDS and args:
        return f"{name} {args[0]}"
    return " ".join([name] + [quote(a) for a in args])


# ── runner ──────────────────────────────────────────────────────────────────
class Runner:
    def __init__(self, ex, program: Program, *, live: bool = True, source: str = "script",
                 variables: Optional[Dict[str, str]] = None, panel: bool = True):
        self.ex = ex
        self.program = program
        self.vars: Dict[str, str] = dict(variables or {})
        self.live = live
        self.source = source
        self.panel = panel
        self.abort = threading.Event()
        self.paused = threading.Event()
        self.state = "idle"                      # running | paused | done | failed | aborted
        self.statuses: Dict[int, str] = {}       # line -> run | ok | err
        self.current: Optional[int] = None
        self.error: Optional[str] = None
        self.error_line: Optional[int] = None
        self.message = ""
        self.steps = 0
        self.result: Any = None
        self.ok = False
        self._bv: Dict[str, str] = {}
        self._depth = 0
        p = program.name
        self.base_dir = os.path.dirname(os.path.abspath(p)) if os.path.exists(p) else os.getcwd()

    # ── control ──
    def checkpoint(self) -> None:
        if self.abort.is_set() or self.ex.closed:
            raise Aborted()
        if self.paused.is_set():
            self.state = "paused"
            self.ex.version += 1
            while self.paused.is_set():
                if self.abort.is_set() or self.ex.closed:
                    raise Aborted()
                time.sleep(0.05)
            self.state = "running"
            self.message = ""
            self.ex.version += 1

    def sleep(self, secs: float) -> None:
        end = time.monotonic() + secs
        while True:
            self.checkpoint()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    def delay(self) -> float:
        if not self.live or not self.ex.options["live"]:
            return 0.0
        return float(self.ex.options["delay"])

    def mark(self, line: Optional[int], state: str) -> None:
        if line is not None and self._depth == 0:
            self.statuses[line] = state
            if state == "run":
                self.current = line
            self.ex.version += 1

    # ── variables ──
    def refresh_vars(self) -> None:
        self._bv = self.ex.call(self.ex.builtin_vars)

    def lookup(self, name: str) -> Optional[str]:
        if name in self.vars:
            return self.vars[name]
        if name == "SEL":
            return self.ex.call(self.ex.sel_text)
        if name in self._bv:
            return self._bv[name]
        return os.environ.get(name)

    def words(self, text: str) -> List[str]:
        self.refresh_vars()
        return [expand_token(t, self.lookup) for t in tokenize(text)]

    # ── entry point ──
    def run(self, entry: Optional[Callable[[], Any]] = None) -> bool:
        ex = self.ex
        self.state = "running"
        if self.panel:
            def begin():
                ex.runner = self
                ex.busy += 1
                ex.version += 1
            ex.call(begin)
        try:
            if entry is not None:
                self.result = entry()
            elif self.program.kind == "py":
                self.run_python()
            else:
                self.exec_block(self.program.body)
            self.ok, self.state = True, "done"
        except ScriptExit:
            self.ok, self.state = True, "done"
        except Aborted:
            self.error, self.state = "aborted", "aborted"
        except (CommandError, ScriptError, SyntaxErr) as e:
            self.error, self.state = str(e), "failed"
            self.error_line = self.error_line or getattr(e, "line", None) or self.current or self._tb_line(e)
        except Exception as e:  # python script raised something else
            self.error, self.state = f"{type(e).__name__}: {e}", "failed"
            self.error_line = self.error_line or self._tb_line(e) or self.current
        finally:
            if self.panel:
                def end():
                    ex.busy = max(0, ex.busy - 1)
                    ex.version += 1
                try:
                    ex.call(end)
                except BaseException:
                    pass
        if not self.ok and self.state == "failed" and self.error_line is not None:
            self.statuses[self.error_line] = "err"
        return self.ok

    def _tb_line(self, e: BaseException) -> Optional[int]:
        tb, line = e.__traceback__, None
        while tb is not None:
            if tb.tb_frame.f_code.co_filename == self.program.name:
                line = tb.tb_lineno
            tb = tb.tb_next
        return line

    def run_argv(self, name: str, args: List[str]) -> Any:
        """Run a single command through the live step cycle (used by remote control)."""
        return self.run(lambda: self.dispatch(name, args))

    # ── interpreter ──
    def exec_block(self, nodes: list) -> None:
        for n in nodes:
            self.checkpoint()
            if isinstance(n, CmdNode):
                self.exec_cmd(n)
            elif isinstance(n, ForNode):
                self.exec_for(n)
            elif isinstance(n, RepeatNode):
                self.exec_repeat(n)
            elif isinstance(n, WhileNode):
                self.exec_while(n)
            elif isinstance(n, IfNode):
                self.exec_if(n)

    def exec_cmd(self, node: CmdNode) -> None:
        text, try_ = node.text, False
        parts = text.split(None, 1)
        if len(parts) > 1 and parts[0].lower() == "try":
            try_, text = True, parts[1]
        self.mark(node.line, "run")
        try:
            self.refresh_vars()
            name, args = parse_statement(text, self.lookup)
            self.dispatch(name, args)
            self.mark(node.line, "ok")
        except (CommandError, SyntaxErr, ScriptError) as e:
            self.mark(node.line, "err")
            self.ex.log("err", f"✗ line {node.line}: {e}")
            self.ex.say(str(e), "err", ttl=8, log=False)
            if try_ or self.ex.options["on_error"] == "continue":
                return
            raise

    def header(self, node: Node) -> None:
        self.mark(node.line, "run")

    def cond(self, text: str, node: Node) -> bool:
        self.header(node)
        self.ex.call(self.ex.refresh_if_stale)
        try:
            w = self.words(text)
            res = self.ex.call(lambda: self.ex.eval_cond(w))
        except (CommandError, SyntaxErr) as e:
            self.mark(node.line, "err")
            raise ScriptError(str(e), node.line)
        self.mark(node.line, "ok")
        return res

    def exec_if(self, n: IfNode) -> None:
        self.exec_block(n.then if self.cond(n.cond, n) else n.other)

    def exec_while(self, n: WhileNode) -> None:
        count = 0
        while self.cond(n.cond, n):
            count += 1
            if count > MAX_LOOP:
                raise ScriptError(f"'while' ran more than {MAX_LOOP} times — is the condition ever false?", n.line)
            try:
                self.exec_block(n.body)
            except LoopContinue:
                continue
            except LoopBreak:
                break

    def exec_repeat(self, n: RepeatNode) -> None:
        self.header(n)
        try:
            w = self.words(n.count)
            times = int(w[0])
        except (ValueError, IndexError, SyntaxErr):
            self.mark(n.line, "err")
            raise ScriptError("repeat needs a whole number", n.line)
        self.mark(n.line, "ok")
        for _ in range(times):
            try:
                self.exec_block(n.body)
            except LoopContinue:
                continue
            except LoopBreak:
                break

    def exec_for(self, n: ForNode) -> None:
        self.header(n)
        try:
            items = self.words(n.items)
        except SyntaxErr as e:
            self.mark(n.line, "err")
            raise ScriptError(str(e), n.line)
        names: List[str] = []
        self.ex.call(self.ex.refresh_if_stale)
        for w in items:
            names += self.ex.call(lambda w=w: self.ex.glob_names(w)) if has_glob(w) else [w]
        self.mark(n.line, "ok")
        for v in names:
            self.vars[n.var] = v
            try:
                self.exec_block(n.body)
            except LoopContinue:
                continue
            except LoopBreak:
                break

    # ── commands ──
    def dispatch(self, name: str, args: List[str]) -> Any:
        key = name.lower()
        if key == "break":
            raise LoopBreak()
        if key == "continue":
            raise LoopContinue()
        h = getattr(self, "_b_" + key, None)
        if key == "sleep":
            h = self._b_wait
        if h is not None:
            return h(args)
        return self.step(name, args)

    def step(self, name: str, args: List[str]) -> Any:
        """announce -> pause -> execute -> settle: the live feedback cycle for one command."""
        ex, delay = self.ex, self.delay()
        ex.log("cmd", f"▸ {fmt_cmd(name, args)}")
        armed = 0
        ex.call(ex.refresh_if_stale)
        if delay > 0:
            armed = ex.call(lambda: ex.announce(name, args, delay * 0.55 + 0.3))
            if armed:
                self.sleep(delay * 0.45)
        res = ex.call(lambda: ex.execute_args(name, args, source=self.source))
        self.steps += 1
        self.result = res
        if delay > 0:
            self.sleep(delay * (0.55 if armed else 1.0))
        return res

    # ── builtins ──
    def _b_set(self, a: List[str]) -> None:
        if not a:
            raise ScriptError("usage: set NAME VALUE...")
        name, _, val = a[0].partition("=")
        vals = ([val] if "=" in a[0] else []) + a[1:]
        if not re.fullmatch(r"[A-Za-z_]\w*", name):
            raise ScriptError(f"bad variable name {name!r}")
        self.vars[name] = " ".join(vals)

    def _b_unset(self, a: List[str]) -> None:
        for n in a:
            self.vars.pop(n, None)

    def _b_incr(self, a: List[str]) -> None:
        if not a:
            raise ScriptError("usage: incr NAME [N]")
        try:
            self.vars[a[0]] = str(int(self.vars.get(a[0], "0")) + (int(a[1]) if len(a) > 1 else 1))
        except ValueError:
            raise ScriptError(f"incr needs a whole number (${a[0]} = {self.vars.get(a[0])!r})")

    def _b_wait(self, a: List[str]) -> None:
        try:
            secs = float(a[0])
        except (IndexError, ValueError):
            raise ScriptError("usage: wait SECONDS")
        self.ex.log("cmd", f"▸ wait {secs:g}")
        self.sleep(secs)

    def _b_pause(self, a: List[str]) -> None:
        msg = " ".join(a) or "paused — press Space to continue"
        self.ex.log("cmd", f"▸ pause {msg}")
        if self.panel and self.ex.interactive:
            self.message = msg
            self.ex.say(msg, "warn", ttl=3600, log=False)
            self.paused.set()
            self.checkpoint()
            self.ex.status = ("", "info", 0.0)

    def _b_waitfor(self, a: List[str]) -> bool:
        pos, opts = split_opts(a)
        try:
            timeout = float(opts.get("timeout", 10))
        except ValueError:
            raise ScriptError("--timeout expects seconds")
        self.ex.log("cmd", "▸ waitfor " + " ".join(pos))
        end = time.monotonic() + timeout
        while True:
            self.ex.call(lambda: self.ex.tick(force=True))   # notices outside changes (and flashes them)
            if self.ex.call(lambda: self.ex.eval_cond(list(pos))):
                return True
            if time.monotonic() > end:
                raise CommandError(f"timed out after {timeout:g}s waiting for: {' '.join(pos)}")
            self.sleep(0.25)

    def _b_exit(self, a: List[str]) -> None:
        raise ScriptExit()

    _b_return = _b_exit

    def _b_include(self, a: List[str]) -> None:
        if not a:
            raise ScriptError("usage: include SCRIPT")
        path = expand_path(a[0], self.base_dir)
        prog = load_program(path)
        if prog.kind != "tfx":
            raise ScriptError("include only works with .tfx scripts")
        self._depth += 1
        try:
            self.exec_block(prog.body)
        finally:
            self._depth -= 1

    # ── python scripts ──
    def py_line(self) -> Optional[int]:
        f = sys._getframe(2)
        while f is not None and f.f_code.co_filename != self.program.name:
            f = f.f_back
        return f.f_lineno if f else None

    def run_python(self) -> None:
        ns = {"fx": Fx(self), "__name__": "__tfx__", "__file__": self.program.name}
        exec(self.program.code, ns)


class Fx:
    """The ``fx`` object handed to .py scripts: every explorer command is a method.

        fx.cd("~/Downloads"); fx.select("*.jpg"); fx.cut(); fx.cd("Pictures"); fx.paste()
        fx.sort("size", reverse=True)        # keyword args become --flags
        for name in fx.entries: ...          # live view of the current folder
    """

    def __init__(self, runner: Runner):
        object.__setattr__(self, "_r", runner)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        r: Runner = self._r
        if resolve_command(name) is None and not hasattr(r, "_b_" + name):
            near = difflib.get_close_matches(name, list(REGISTRY), 1)
            raise AttributeError(f"no command '{name}'" + (f" — did you mean '{near[0]}'?" if near else ""))

        def call(*args, **opts):
            argv = [str(a) for a in args]
            for k, v in opts.items():
                flag = "--" + k.replace("_", "-")
                if v is True:
                    argv.append(flag)
                elif v is not False and v is not None:
                    argv.append(f"{flag}={v}")
            line = r.py_line()
            r.mark(line, "run")
            try:
                res = r.dispatch(name, argv)
            except BaseException:
                r.mark(line, "err")
                raise
            r.mark(line, "ok")
            return res
        return call

    def run(self, line: str) -> Any:
        """Run 'cmd args; cmd args' through the live step cycle."""
        r: Runner = self._r
        res = None
        for stmt in split_statements(line):
            r.refresh_vars()
            name, args = parse_statement(stmt, r.lookup)
            res = r.dispatch(name, args)
        return res

    def state(self) -> Dict[str, Any]:
        return self._r.ex.call(self._r.ex.state)

    @property
    def cwd(self) -> str:
        return self.state()["cwd"]

    @property
    def cursor(self) -> Optional[str]:
        return self.state()["cursor"]

    @property
    def selected(self) -> List[str]:
        return self.state()["selected"]

    @property
    def entries(self) -> List[str]:
        return self.state()["entries"]

    @property
    def vars(self) -> Dict[str, str]:
        return self._r.vars


# ── static check ────────────────────────────────────────────────────────────
def check_program(prog: Program, extra_vars=()) -> List[Tuple[int, str]]:
    """Find typos without running anything: unknown commands, bad quoting, undefined $VARs."""
    issues: List[Tuple[int, str]] = []
    if prog.kind == "py":
        return issues
    defined = set(BUILTIN_VARS) | set(os.environ) | set(extra_vars)

    def collect(nodes: list) -> None:
        for n in nodes:
            if isinstance(n, CmdNode):
                w = n.text.split()
                if w and w[0].lower() == "try":
                    w = w[1:]
                if w and w[0].lower() in ("set", "incr", "unset") and len(w) > 1:
                    defined.add(w[1].partition("=")[0])
            elif isinstance(n, ForNode):
                defined.add(n.var)
                collect(n.body)
            elif isinstance(n, (RepeatNode, WhileNode)):
                collect(n.body)
            elif isinstance(n, IfNode):
                collect(n.then)
                collect(n.other)

    def vars_in(text: str, raw: bool, line: int) -> None:
        pieces = [(text, True)] if raw else [p for t in tokenize(text) for p in t]
        for piece, ex_ in pieces:
            if not ex_:
                continue
            for m in _VAR.finditer(piece.replace("\\$", "")):
                name = m.group(1) or m.group(3)
                if name not in defined and m.group(2) is None:
                    issues.append((line, f"undefined variable ${name}"))

    def walk(nodes: list) -> None:
        for n in nodes:
            try:
                if isinstance(n, CmdNode):
                    text = n.text
                    parts = text.split(None, 1)
                    if len(parts) > 1 and parts[0].lower() == "try":
                        text = parts[1]
                    head = text.split(None, 1)[0].lower()
                    raw = head in RAW_COMMANDS
                    if not raw:
                        tokenize(text)
                    if head not in ("break", "continue", "include") and resolve_command(head) is None:
                        near = difflib.get_close_matches(head, list(REGISTRY), 1)
                        issues.append((n.line, f"unknown command '{head}'" + (f" — did you mean '{near[0]}'?" if near else "")))
                    elif not raw:  # shell lines may use the shell's own $variables
                        vars_in(text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else "", raw, n.line)
                elif isinstance(n, ForNode):
                    vars_in(n.items, False, n.line)
                    walk(n.body)
                elif isinstance(n, (RepeatNode, WhileNode)):
                    vars_in(n.count if isinstance(n, RepeatNode) else n.cond, False, n.line)
                    walk(n.body)
                elif isinstance(n, IfNode):
                    vars_in(n.cond, False, n.line)
                    walk(n.then)
                    walk(n.other)
            except SyntaxErr as e:
                issues.append((n.line, str(e)))

    collect(prog.body)
    walk(prog.body)
    return sorted(issues)
