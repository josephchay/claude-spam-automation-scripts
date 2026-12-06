"""Command-line interface:  tfx [PATH] | run | demo | ctl | serve | check | commands"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from typing import Dict, List, Optional

from . import remote
from .core import REGISTRY, CommandError, Explorer, VERSION
from .script import Runner, ScriptError, check_program, load_program, parse
from .util import format_result

USAGE = f"""tfx {VERSION} - a scriptable terminal file explorer with live feedback

  tfx [PATH]                    explore (q quits, ? shows every key)
  tfx run SCRIPT [options]      play a .tfx / .py automation script live
  tfx demo                      guided tour in a throw-away sandbox
  tfx ctl COMMAND [ARGS...]     drive a running explorer from another terminal
  tfx serve [PATH]              headless explorer that only listens for `tfx ctl`
  tfx check SCRIPT              lint a script without running it
  tfx commands [--md]           list every command

Run `tfx SUBCOMMAND --help` for the options of each."""


NO_CURSES_WINDOWS = """tfx: the terminal UI needs Python's 'curses' module, which Windows Python does not include.

  Install it once:   py -m pip install windows-curses
  then run tfx again from PowerShell, cmd or Windows Terminal.
  (Git Bash / mintty is not a Windows console: use  winpty py -m tfx ...  there.)

  Without a UI these already work:  tfx run SCRIPT --headless   tfx check SCRIPT   tfx commands"""

NO_CURSES_OTHER = """tfx: this Python was built without curses ({err}).
  Use a Python with curses support (on Debian/Ubuntu: sudo apt install python3 libncursesw6) or run
  inside WSL. Without a UI these still work:  tfx run SCRIPT --headless   tfx check SCRIPT   tfx commands"""

NO_TTY = """tfx: the interactive UI needs a real terminal, but stdin/stdout are not one.
  {hint}"""


def _ascii_arg(a) -> Optional[bool]:
    """--ascii / --unicode override; None = decide from the terminal."""
    return True if getattr(a, "ascii", False) else (False if getattr(a, "unicode", False) else None)


def _init_path() -> str:
    env = os.environ.get("TFX_CONFIG")
    if env:
        return env
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "tfx", "init.tfx")
    return os.path.join(os.path.expanduser("~"), ".config", "tfx", "init.tfx")


def _icons():
    utf = "utf" in (getattr(sys.stdout, "encoding", "") or "").lower()
    return {"ok": "✓" if utf else "+", "err": "✗" if utf else "x", "warn": "!", "info": "·" if utf else "-",
            "out": "│" if utf else "|"}


def _printer():
    icons = _icons()

    def emit(level: str, text: str) -> None:
        print(text if level == "cmd" else f"    {icons.get(level, ' ')} {text}", flush=True)
    return emit


def _parse_vars(items: List[str]) -> Dict[str, str]:
    out = {}
    for it in items:
        k, eq, v = it.partition("=")
        if not eq or not k:
            raise SystemExit(f"tfx: --var expects NAME=VALUE, got {it!r}")
        out[k] = v
    return out


def _load_init(ex: Explorer) -> None:
    path = _init_path()
    if not os.path.exists(path):
        return
    try:
        r = Runner(ex, load_program(path), live=False, source="init", panel=False)
        r.run()
        if not r.ok:
            print(f"tfx: {path}:{r.error_line or '?'}: {r.error}", file=sys.stderr)
    except ScriptError as e:
        print(f"tfx: {path}: {e}", file=sys.stderr)


def _script_starter(ex: Explorer):
    def start(path: str) -> None:
        try:
            prog = load_program(path)
        except ScriptError as e:
            raise CommandError(str(e))
        runner = Runner(ex, prog, live=True, source="script")
        threading.Thread(target=runner.run, daemon=True, name="tfx-script").start()
    return start


def _run_ui(ex: Explorer, *, ascii_mode: Optional[bool], remote_on: bool = True, on_ready=None,
            cd_file: Optional[str] = None) -> None:
    try:
        from . import ui as ui_mod  # imported late so headless use never needs curses
    except ImportError as e:
        print((NO_CURSES_WINDOWS if sys.platform == "win32" else NO_CURSES_OTHER.format(err=e)), file=sys.stderr)
        raise SystemExit(2)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        hint = ("In Git Bash/mintty run it as  winpty py -m tfx ...  or use PowerShell / Windows Terminal."
                if sys.platform == "win32" else
                "Run it in a terminal. For scripts without a terminal use:  tfx run SCRIPT --headless")
        print(NO_TTY.format(hint=hint), file=sys.stderr)
        raise SystemExit(2)
    srv = None
    if remote_on:
        try:
            srv = remote.ControlServer(ex)
            srv.start()
        except Exception as e:  # remote control is a bonus: never stop the explorer for it
            print(f"tfx: remote control disabled ({e})", file=sys.stderr)
            srv = None
    ex.script_starter = _script_starter(ex)
    ex.log("info", "Ready · ? keys · : commands" + (f" · automate me: tfx ctl --pid {os.getpid()} …" if srv else ""))
    _load_init(ex)
    try:
        ui_mod.UI(ex, ascii_mode=ascii_mode).run(on_ready=on_ready)
    except ui_mod.curses.error as e:
        print(f"tfx: could not start the terminal UI: {e}\n  (TERM={os.environ.get('TERM')!r}; try a larger window, "
              f"or --ascii)", file=sys.stderr)
        raise SystemExit(2)
    finally:
        if srv:
            srv.stop()
        if cd_file:
            try:
                with open(cd_file, "w") as f:
                    f.write(ex.tab.cwd)
            except OSError:
                pass


# ── subcommands ─────────────────────────────────────────────────────────────
def cmd_explore(argv: List[str]) -> int:
    p = argparse.ArgumentParser(prog="tfx", description="Scriptable terminal file explorer.")
    p.add_argument("path", nargs="?", default=None)
    p.add_argument("--hidden", action="store_true", help="show dotfiles")
    p.add_argument("--ascii", action="store_true", help="ASCII-only symbols")
    p.add_argument("--unicode", action="store_true", help="force Unicode symbols")
    p.add_argument("--no-remote", action="store_true", help="do not open the remote-control socket")
    p.add_argument("--cd-file", metavar="FILE", help="on exit write the final directory here (for shell integration)")
    p.add_argument("--version", action="version", version=f"tfx {VERSION}")
    a = p.parse_args(argv)
    try:
        ex = Explorer(a.path, hidden=a.hidden)
    except CommandError as e:
        print(f"tfx: {e}", file=sys.stderr)
        return 2
    _run_ui(ex, ascii_mode=_ascii_arg(a), remote_on=not a.no_remote, cd_file=a.cd_file)
    return 0


def _finish_message(r: Runner) -> str:
    if r.ok:
        return f"script finished: {r.steps} command(s) ran"
    where = f" at line {r.error_line}" if r.error_line else ""
    return f"script {r.state}{where}: {r.error}"


def _run_script(ex: Explorer, prog, variables, *, headless: bool, delay: float, exit_when_done: bool,
                ascii_mode: Optional[bool], remote_on: bool, cd_file: Optional[str] = None) -> int:
    ex.set_option("delay", delay)
    runner = Runner(ex, prog, live=delay > 0, source="script", variables=variables, panel=not headless)
    if headless:
        ex.interactive = False
        ex.attach_executor()
        ex.sink = _printer()
        runner.run()
        print(("✓ " if runner.ok else "✗ ") + _finish_message(runner))
        return 0 if runner.ok else 1

    def ready() -> None:
        def go() -> None:
            runner.run()
            if exit_when_done:
                time.sleep(1.5)
                ex.quit_requested = True
        threading.Thread(target=go, daemon=True, name="tfx-script").start()

    _run_ui(ex, ascii_mode=ascii_mode, remote_on=remote_on, on_ready=ready, cd_file=cd_file)
    if runner.state in ("running", "paused", "idle"):
        return 0
    print(_finish_message(runner))
    return {"done": 0, "failed": 1}.get(runner.state, 2)


def cmd_run(argv: List[str]) -> int:
    p = argparse.ArgumentParser(prog="tfx run", description="Play an automation script (.tfx or .py).")
    p.add_argument("script")
    p.add_argument("--cd", metavar="DIR", help="start directory (default: current)")
    p.add_argument("--delay", type=float, default=None, metavar="SEC",
                   help="seconds per step: default 0.5 live, 0 with --headless")
    p.add_argument("--headless", action="store_true", help="no UI: print each step, exit 0/1 (for CI and cron)")
    p.add_argument("--exit", dest="exit_when_done", action="store_true", help="close the explorer when the script ends")
    p.add_argument("--var", action="append", default=[], metavar="NAME=VALUE", help="set a script variable")
    p.add_argument("--check", action="store_true", help="only lint the script")
    p.add_argument("--ascii", action="store_true")
    p.add_argument("--unicode", action="store_true")
    p.add_argument("--no-remote", action="store_true")
    a = p.parse_args(argv)
    variables = _parse_vars(a.var)
    try:
        prog = load_program(a.script)
    except ScriptError as e:
        print(f"tfx: {e}", file=sys.stderr)
        return 2
    if a.check:
        return _report_issues(a.script, prog, variables)
    try:
        ex = Explorer(a.cd or os.getcwd())
    except CommandError as e:
        print(f"tfx: {e}", file=sys.stderr)
        return 2
    delay = a.delay if a.delay is not None else (0.0 if a.headless else 0.5)
    return _run_script(ex, prog, variables, headless=a.headless, delay=delay, exit_when_done=a.exit_when_done,
                       ascii_mode=_ascii_arg(a), remote_on=not a.no_remote)


def _report_issues(path: str, prog, variables) -> int:
    issues = check_program(prog, variables)
    for line, msg in issues:
        print(f"{path}:{line}: {msg}")
    if not issues:
        print(f"{path}: ok")
    return 1 if issues else 0


def cmd_check(argv: List[str]) -> int:
    p = argparse.ArgumentParser(prog="tfx check", description="Lint a script: unknown commands, quoting, undefined $VARs.")
    p.add_argument("script")
    p.add_argument("--var", action="append", default=[], metavar="NAME=VALUE")
    a = p.parse_args(argv)
    try:
        prog = load_program(a.script)
    except ScriptError as e:
        print(f"{a.script}: {e}")
        return 1
    return _report_issues(a.script, prog, _parse_vars(a.var))


def cmd_demo(argv: List[str]) -> int:
    from .demo import DEMO_SCRIPT, build_sandbox
    p = argparse.ArgumentParser(prog="tfx demo", description="Guided tour in a throw-away sandbox.")
    p.add_argument("--delay", type=float, default=0.55, metavar="SEC")
    p.add_argument("--keep", action="store_true", help="keep the sandbox folder afterwards")
    p.add_argument("--headless", action="store_true", help="run without a UI (self-test)")
    p.add_argument("--exit", dest="exit_when_done", action="store_true")
    p.add_argument("--ascii", action="store_true")
    p.add_argument("--unicode", action="store_true")
    a = p.parse_args(argv)
    root = os.path.realpath(tempfile.mkdtemp(prefix="tfx-demo-"))
    build_sandbox(root)
    state = os.path.join(root, ".tfx-state")
    ex = Explorer(os.path.join(root, "Downloads"), state_dir=state)
    prog = parse(DEMO_SCRIPT, "demo.tfx")
    try:
        rc = _run_script(ex, prog, {"ROOT": root}, headless=a.headless, delay=0.0 if a.headless else a.delay,
                         exit_when_done=a.exit_when_done, ascii_mode=_ascii_arg(a), remote_on=not a.headless)
    finally:
        if a.keep:
            print(f"sandbox kept at {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)
    return rc


def cmd_ctl(argv: List[str]) -> int:
    p = argparse.ArgumentParser(
        prog="tfx ctl", description="Drive a running explorer. Examples: tfx ctl cd ~/Downloads | "
        "tfx ctl select '*.log' | tfx ctl -e 'cd /tmp; down 3' | tfx ctl -s tidy.tfx | tfx ctl --state")
    p.add_argument("--pid", type=int, help="target a specific explorer (see --list)")
    p.add_argument("--list", action="store_true", help="list running explorers")
    p.add_argument("--state", action="store_true", help="print the explorer state as JSON")
    p.add_argument("-s", "--script", metavar="FILE", help="run a .tfx script file in the explorer")
    p.add_argument("-e", "--eval", metavar="TEXT", help="run script text (use ; or newlines between statements)")
    p.add_argument("--no-live", action="store_true", help="skip highlight/delay playback")
    p.add_argument("--timeout", type=float, default=600.0)
    p.add_argument("words", nargs=argparse.REMAINDER, help="one command and its arguments")
    a = p.parse_args(argv)
    try:
        if a.list:
            found = remote.instances()
            for i in found:
                print(f"{i['pid']}\t{i['cwd']}\t{i['path']}")
            if not found:
                print("no running explorers", file=sys.stderr)
            return 0 if found else 1
        if a.state:
            resp = remote.request({"op": "state"}, a.pid, a.timeout)
            print(json.dumps(resp.get("result"), indent=2))
            return 0 if resp.get("ok") else 1
        live = not a.no_live
        if a.script:
            with open(a.script, encoding="utf-8") as f:
                req = {"op": "script", "text": f.read(), "name": os.path.abspath(a.script), "live": live}
        elif a.eval:
            req = {"op": "script", "text": a.eval.replace("\\n", "\n"), "name": "<ctl>", "live": live}
        elif a.words:
            req = {"op": "cmd", "argv": a.words[1:] if a.words[0] == "--" else a.words, "live": live}
        else:
            p.print_usage(sys.stderr)
            return 2
        resp = remote.request(req, a.pid, a.timeout)
    except (OSError, ValueError) as e:
        print(f"tfx ctl: {e}", file=sys.stderr)
        return 2
    if not resp.get("ok"):
        where = f" (line {resp['line']})" if resp.get("line") else ""
        print(f"tfx ctl: {resp.get('error')}{where}", file=sys.stderr)
        return 1
    for line in format_result(resp.get("result")):
        print(line)
    return 0


def cmd_serve(argv: List[str]) -> int:
    p = argparse.ArgumentParser(prog="tfx serve", description="Headless explorer that listens for `tfx ctl`.")
    p.add_argument("path", nargs="?", default=None)
    a = p.parse_args(argv)
    try:
        ex = Explorer(a.path)
    except CommandError as e:
        print(f"tfx: {e}", file=sys.stderr)
        return 2
    ex.interactive = False
    ex.attach_executor()
    ex.sink = _printer()
    srv = remote.ControlServer(ex)
    print(f"listening on {srv.start()}  (stop with: tfx ctl quit)", flush=True)
    try:
        while not ex.quit_requested:
            ex.pump()
            ex.tick()
            time.sleep(0.02)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
        ex.shutdown()
    return 0


def cmd_commands(argv: List[str]) -> int:
    md = "--md" in argv
    order = ["nav", "cursor", "select", "file", "create", "view", "info", "exec", "tabs", "script", "misc"]
    titles = {"nav": "Navigate", "cursor": "Cursor", "select": "Selection", "file": "Files & clipboard",
              "create": "Create & rename", "view": "View", "info": "Inspect", "exec": "Open & run",
              "tabs": "Tabs", "script": "Scripting", "misc": "Other"}
    for kind in order:
        cmds = sorted((c for c in REGISTRY.values() if c.kind == kind), key=lambda c: c.name)
        if not cmds:
            continue
        if md:
            print(f"\n### {titles[kind]}\n\n| Command | What it does |\n|---|---|")
            for c in cmds:
                al = f" *(alias: {', '.join(c.aliases)})*" if c.aliases else ""
                sig = (c.name + " " + c.usage).strip().replace("|", "\\|")
                print(f"| `{sig}` | {c.help}{al} |")
        else:
            print(f"\n{titles[kind]}")
            for c in cmds:
                print(f"  {(c.name + ' ' + c.usage).strip():<46} {c.help}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # a legacy console must not crash us on '→' or '✓'
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass
    try:
        return _main(argv)
    except BrokenPipeError:  # `tfx commands | head` is fine: leave quietly
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        return 0
    except KeyboardInterrupt:
        return 130


def _main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    subs = {"run": cmd_run, "demo": cmd_demo, "ctl": cmd_ctl, "serve": cmd_serve, "check": cmd_check,
            "commands": cmd_commands}
    if argv and argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    if argv and argv[0] in subs:
        return subs[argv[0]](argv[1:])
    return cmd_explore(argv)


if __name__ == "__main__":
    sys.exit(main())
