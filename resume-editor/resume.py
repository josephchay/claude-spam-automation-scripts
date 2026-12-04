#!/usr/bin/env python3
"""resume.py - build, watch, lint and set up your editor for a LaTeX resume.

One file, standard library only (Python 3.8+). Keep it next to resume.tex.

    python resume.py                 same as `build`
    python resume.py build [FILE]    lint, compile with TeX, copy the PDF next to the source
    python resume.py watch [FILE]    rebuild every time a source file is saved
    python resume.py check [FILE]    lint only (does not need TeX)
    python resume.py doctor [FILE]   verify the TeX install and every package the file loads
    python resume.py setup           write VS Code tasks, settings and snippets to .vscode/
    python resume.py clean [FILE]    delete build/  (--all also removes the PDF and stray aux files)

Problems are printed as  file:line: severity: message  so editors can jump straight to them.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BUILD_DIR = "build"
ENGINES = ("pdflatex", "xelatex", "lualatex")
SCRIPT = Path(__file__).resolve()

# ------------------------------------------------------------------ terminal output


for _stream in (sys.stdout, sys.stderr):  # a legacy Windows code page must not crash on an emoji in your source
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass


def _can_print(text: str) -> bool:
    try:
        text.encode(getattr(sys.stdout, "encoding", None) or "ascii")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
if COLOR and os.name == "nt":
    os.system("")  # makes the Windows console understand ANSI colours
OK = "✓" if _can_print("✓") else "OK"
FAIL = "✗" if _can_print("✗") else "FAIL"
DOT = "·" if _can_print("·") else "-"


def paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if COLOR else text


@dataclass
class Diag:
    """One problem, printed gcc-style so editors can parse it: file:line: severity: message."""

    file: str
    line: int
    severity: str  # "error" | "warning" | "info"
    message: str

    def __str__(self) -> str:
        colour = {"error": "31", "warning": "33", "info": "36"}[self.severity]
        return f"{self.file}:{self.line}: {paint(self.severity, colour)}: {self.message}"


# ------------------------------------------------------------------ source helpers


def read_source(path: Path) -> str:
    # utf-8-sig drops a BOM; read_text() also turns CRLF into \n
    return path.read_text(encoding="utf-8-sig", errors="replace")


def comment_start(line: str) -> int:
    """Index of the first unescaped % (where a LaTeX comment starts), or -1."""
    i = 0
    while i < len(line):
        if line[i] == "\\":
            i += 2  # skips \% and \\ alike
            continue
        if line[i] == "%":
            return i
        i += 1
    return -1


def code_part(line: str) -> str:
    cut = comment_start(line)
    return line if cut < 0 else line[:cut]


def find_source(arg: Optional[str]) -> Path:
    """The file to work on: the argument, else resume.tex (cwd, then script folder), else the only .tex."""
    if arg:
        p = Path(arg).expanduser()
        if not p.suffix and p.with_suffix(".tex").is_file():
            p = p.with_suffix(".tex")
        return p.resolve()
    folders = [Path.cwd(), SCRIPT.parent]
    for folder in folders:
        if (folder / "resume.tex").is_file():
            return (folder / "resume.tex").resolve()
    for folder in folders:
        found = sorted(folder.glob("*.tex"))
        if len(found) == 1:
            return found[0].resolve()
    return Path.cwd() / "resume.tex"


def locate(args: argparse.Namespace) -> Optional[Path]:
    src = find_source(getattr(args, "file", None))
    if not src.is_file():
        print(f"error: {src} not found. Give the path: python {SCRIPT.name} build path/to/file.tex", file=sys.stderr)
        return None
    return src


# ------------------------------------------------------------------ linter
# LaTeX's own messages for hand-editing slips are cryptic ("File ended while scanning use of
# \@xargs") or absent (a "%" silently deletes the rest of the line). These checks point at the line.

VERBATIM = {"verbatim", "verbatim*", "Verbatim", "lstlisting", "minted", "comment"}
MATH = {"equation", "equation*", "displaymath", "math", "align", "align*", "aligned", "gather",
        "gather*", "eqnarray", "eqnarray*", "multline", "multline*", "split", "cases", "array",
        "matrix", "pmatrix", "bmatrix", "vmatrix"}
ALIGN = {"tabular", "tabular*", "tabularx", "tabulary", "array", "longtable", "align", "align*",
         "aligned", "alignat", "alignat*", "eqnarray", "eqnarray*", "matrix", "pmatrix", "bmatrix",
         "vmatrix", "cases", "split", "gather", "gathered", "multline"}

# arguments in which & # _ are legitimate (URLs, labels, file names)
_ARG_STRIP = re.compile(
    r"\\(?:hrefWithoutArrow|href|url|label|ref|eqref|pageref|autoref|cref|Cref|cite\w*|input|include|"
    r"includegraphics|usepackage|documentclass|hypertarget|hyperlink)\s*(?:\[[^\]]*\])?\s*\{[^{}]*\}"
)
_DEFINITION = re.compile(
    r"\\(?:re)?newcommand|\\providecommand|\\def\b|\\(?:re)?newenvironment|\\NewDocumentCommand|\\DeclareRobustCommand"
)
_BOUNDARY = re.compile(r"^\s*(?:\\section\b|\\subsection\b|\\begin\{(?:first)?projectentry\})")
_BEGIN_END = re.compile(r"\\(begin|end)\s*\{([^{}]+)\}")


def lint(text: str, name: str) -> List[Diag]:
    lines = text.split("\n")
    out: List[Diag] = []
    body = next((i + 1 for i, raw in enumerate(lines) if "\\begin{document}" in code_part(raw)), None)
    if body is None:
        return [Diag(name, 1, "error", "no \\begin{document} found")]

    stack: List[Tuple[str, int]] = []  # open environments: (name, line)
    depth = 0  # currently open { groups
    opened_at = body  # line where the current group chain began
    ended = False

    for idx in range(body, len(lines)):
        ln, raw = idx + 1, lines[idx]

        if stack and stack[-1][0] in VERBATIM:  # opaque: only look for its end
            if re.search(r"\\end\s*\{" + re.escape(stack[-1][0]) + r"\}", raw):
                stack.pop()
            continue

        code = code_part(raw)

        # "20%" - the % starts a comment, so the sign and the rest of the line vanish
        cut = comment_start(raw)
        if cut > 0 and raw[cut - 1].isdigit():
            out.append(Diag(name, ln, "warning",
                            "a '%' right after a digit starts a comment and is dropped from the PDF - write \\% for a percent sign"))

        # \begin / \end pairing
        for m in _BEGIN_END.finditer(code):
            kind, env = m.group(1), m.group(2).strip()
            if kind == "begin":
                stack.append((env, ln))
            elif env == "document":
                ended = True
            elif not stack:
                out.append(Diag(name, ln, "error", f"\\end{{{env}}} has no matching \\begin{{{env}}}"))
            elif stack[-1][0] == env:
                stack.pop()
            elif env in [e for e, _ in stack]:
                while stack[-1][0] != env:
                    e, opened = stack.pop()
                    out.append(Diag(name, opened, "error",
                                    f"\\begin{{{e}}} is never closed (\\end{{{env}}} on line {ln} comes first)"))
                stack.pop()
            else:
                e, opened = stack[-1]
                out.append(Diag(name, ln, "error",
                                f"\\end{{{env}}} does not match the open \\begin{{{e}}} from line {opened}"))

        # brace balance, checked at every section / entry start so the report points near the cause
        if depth and _BOUNDARY.match(code):
            out.append(Diag(name, opened_at, "error",
                            f"unbalanced braces: a '{{' opened here is never closed (noticed before line {ln})"))
            depth = 0
        i = 0
        while i < len(code):
            ch = code[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "{":
                if depth == 0:
                    opened_at = ln
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth < 0:
                    out.append(Diag(name, ln, "error", "unmatched '}'"))
                    depth = 0
            i += 1

        # characters that must be escaped in running text
        if _DEFINITION.search(code):
            continue
        plain = re.sub(r"\$[^$]*\$", "", _ARG_STRIP.sub("", code))
        if not any(e in ALIGN for e, _ in stack) and re.search(r"(?<!\\)&", plain):
            out.append(Diag(name, ln, "error", "unescaped '&' - write \\&"))
        if re.search(r"(?<!\\)#", plain):
            out.append(Diag(name, ln, "error", "unescaped '#' - write \\#"))
        if "$" not in plain and not any(e in MATH for e, _ in stack) and re.search(r"(?<!\\)_", plain):
            out.append(Diag(name, ln, "error", "unescaped '_' outside math - write \\_"))

    for env, opened in stack:
        out.append(Diag(name, opened, "error", f"\\begin{{{env}}} is never closed"))
    if depth > 0:
        out.append(Diag(name, opened_at, "error", "unbalanced braces: a '{' opened here is never closed"))
    if not ended:
        out.append(Diag(name, len(lines), "error", "missing \\end{document}"))
    out.sort(key=lambda d: (d.line, d.severity))
    return out


# ------------------------------------------------------------------ TeX toolchain


@dataclass
class Toolchain:
    engine: str
    engine_path: Optional[str]
    engine_info: str
    miktex: bool
    latexmk: Optional[str]  # None when missing *or* broken (MiKTeX's latexmk needs Perl)
    latexmk_version: str
    kpsewhich: Optional[str]


def _run(cmd: List[str], cwd: Optional[str] = None, env: Optional[dict] = None,
         timeout: Optional[float] = None) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")


def detect_toolchain(engine: str) -> Toolchain:
    path, info, miktex = shutil.which(engine), "", False
    if path:
        try:
            out = _run([path, "--version"], timeout=30).stdout.strip()
            info = out.splitlines()[0] if out else ""
            miktex = "miktex" in out.lower()
        except (OSError, subprocess.SubprocessError):
            pass
    latexmk, lm_version = shutil.which("latexmk"), ""
    if latexmk:
        try:
            probe = _run([latexmk, "-v"], timeout=30)
            found = re.search(r"Version\s+([\d.]+)", probe.stdout)
            lm_version = found.group(1) if found else ""
            if probe.returncode != 0:
                latexmk = None
        except (OSError, subprocess.SubprocessError):
            latexmk = None
    return Toolchain(engine, path, info, miktex, latexmk, lm_version, shutil.which("kpsewhich"))


def choose_engine(text: str, requested: Optional[str]) -> str:
    if requested:
        return requested
    # fontspec / unicode-math only work with XeLaTeX or LuaLaTeX
    if re.search(r"\\usepackage(?:\[[^\]]*\])?\{[^}]*\b(?:fontspec|unicode-math)\b", text):
        return "xelatex" if shutil.which("xelatex") else "lualatex"
    return "pdflatex"


_PKG = re.compile(r"\\(?:usepackage|RequirePackage)\s*(?:\[[^\]]*\])?\s*\{([^}]*)\}")


def required_packages(text: str) -> List[str]:
    code = "\n".join(code_part(raw) for raw in text.split("\n"))
    seen: List[str] = []
    for m in _PKG.finditer(code):
        for name in (p.strip() for p in m.group(1).split(",")):
            if name and name not in seen:
                seen.append(name)
    return seen


def package_line(text: str, name: str) -> int:
    """Line of the \\usepackage that names `name` (the closing line, for multi-line options)."""
    for i, raw in enumerate(text.split("\n"), 1):
        code = code_part(raw)
        if re.search(r"[{,]\s*" + re.escape(name) + r"\s*[,}]", code) and ("usepackage" in code or "]{" in code):
            return i
    return 1


def missing_packages(kpsewhich: str, names: List[str], cwd: Path) -> List[str]:
    """Packages TeX cannot find. kpsewhich uses the same search path as the engine itself."""
    if not names:
        return []
    out = _run([kpsewhich] + [f"{n}.sty" for n in names], cwd=str(cwd), timeout=60).stdout
    found = {os.path.basename(line.strip().replace("\\", "/")) for line in out.splitlines() if line.strip()}
    return [n for n in names if f"{n}.sty" not in found]


# Debian/Ubuntu ship most non-core LaTeX packages in texlive-latex-extra; these are the exceptions
DEBIAN_PACKAGE = {"fontawesome5": "texlive-fonts-extra", "lmodern": "lmodern", "xcolor": "texlive-latex-recommended"}


def install_hints(missing: List[str]) -> List[str]:
    debs = sorted({DEBIAN_PACKAGE.get(p, "texlive-latex-extra") for p in missing})
    mpm = " ".join(f"--install={p}" for p in missing)
    return [
        f"TeX Live / MacTeX : sudo tlmgr install {' '.join(missing)}",
        f"Debian / Ubuntu   : sudo apt install {' '.join(debs)}",
        f"MiKTeX (Windows)  : mpm {mpm}   (or MiKTeX Console > Packages)",
    ]


def no_engine_hints(engine: str) -> List[str]:
    return [
        f"'{engine}' was not found on PATH. Install a TeX distribution, then open a new terminal:",
        "  Windows : MiKTeX (https://miktex.org/download) or TeX Live (https://tug.org/texlive/)",
        "  macOS   : brew install --cask mactex-no-gui    (or MacTeX: https://tug.org/mactex/)",
        "  Linux   : sudo apt install latexmk texlive-latex-extra texlive-fonts-extra lmodern",
    ]


# ------------------------------------------------------------------ reading the TeX log

_ERR = re.compile(r"^(?P<file>.+?\.(?:tex|sty|cls|clo|def|cfg|fd|ltx|bbl)):(?P<line>\d+): (?P<msg>.*)$")
_CONTEXT = re.compile(r"^l\.(\d+)\s?(.*)$")
_OVERFULL = re.compile(r"^Overfull \\hbox \(([\d.]+)pt too wide\)(?: in (?:paragraph|alignment) at lines (\d+)--\d+| detected at line (\d+))?")
_WARNING = re.compile(r"^(?P<who>LaTeX(?: Font)?|Class \S+|Package \S+) Warning: (?P<msg>.*)$")
_CONTINUATION = re.compile(r"^\([^)\s]+\)\s+(.*)$")
_INPUT_LINE = re.compile(r"\s*on input line (\d+)\.?\s*$")
_OUTPUT = re.compile(r"Output written on .*? \((\d+) pages?, \d+ bytes\)")
_FOREIGN_SUFFIX = {".sty", ".cls", ".clo", ".def", ".cfg", ".fd", ".ltx"}


def _relative(path_str: str, workdir: Path) -> str:
    p = Path(path_str)
    p = p if p.is_absolute() else workdir / p
    try:
        return os.path.relpath(str(p.resolve()), str(workdir))
    except ValueError:  # different drive on Windows
        return str(p)


def _missing_file_hint(msg: str) -> str:
    found = re.search(r"File `(.+?)' not found", msg)
    if not found:
        return ""
    pkg = Path(found.group(1)).stem
    return f"  -> missing LaTeX file: install the package that provides '{pkg}' (tlmgr install {pkg}, or your OS's texlive-* package)"


def parse_log(log: str, src: Path) -> Tuple[List[Diag], List[Diag], int, Optional[int]]:
    """-> (errors, warnings, count of harmless box warnings, page count)"""
    lines = [ln.rstrip("\r") for ln in log.split("\n")]
    name, errors, warnings, minor = src.name, [], [], 0
    pages = None
    for found in _OUTPUT.finditer(log):
        pages = int(found.group(1))

    for i, s in enumerate(lines):
        m = _ERR.match(s)
        if m and not m.group("msg").lstrip().startswith(("Emergency stop", "==> Fatal")):
            file, line, msg = _relative(m.group("file"), src.parent), int(m.group("line")), m.group("msg").strip()
            for extra in lines[i + 1:i + 4]:  # LaTeX wraps long messages onto indented lines
                if not (extra.startswith(" ") and extra.strip()):
                    break
                msg += " " + extra.strip()
            ctx_line, ctx_text = None, ""
            for j in range(i + 1, min(i + 25, len(lines))):
                c = _CONTEXT.match(lines[j])
                if c:
                    ctx_line, ctx_text = int(c.group(1)), c.group(2).strip()
                    break
            foreign = Path(file).suffix in _FOREIGN_SUFFIX or file.startswith("..") or os.path.isabs(file)
            if foreign and ctx_line:  # blame the line in *your* file, not inside the package
                msg += f" (raised in {Path(file).name})"
                file, line = name, ctx_line
            if ctx_text:
                msg += f"   [near: {ctx_text[:70]}]"
            msg += _missing_file_hint(msg)
            errors.append(Diag(file, line, "error", msg))
            continue

        o = _OVERFULL.match(s)
        if o:
            width = float(o.group(1))
            if width >= 1.0:  # under 1pt is invisible
                line = int(o.group(2) or o.group(3) or 1)
                warnings.append(Diag(name, line, "warning", f"overfull line: text sticks out {width:g}pt past the margin"))
            else:
                minor += 1
            continue
        if s.startswith("Underfull \\hbox"):
            minor += 1
            continue

        w = _WARNING.match(s)
        if w:
            msg = w.group("msg")
            j = i + 1
            while j < len(lines):
                cont = _CONTINUATION.match(lines[j])
                if not cont:
                    break
                msg += " " + cont.group(1)
                j += 1
            if msg.startswith("There were undefined references"):
                continue
            line = 1
            at = _INPUT_LINE.search(msg)
            if at:
                line, msg = int(at.group(1)), msg[:at.start()]
            who = w.group("who")
            if who.startswith("Package "):
                msg = f"{who.split()[1]}: {msg}"
            warnings.append(Diag(name, line, "warning", msg.strip()))

    if not errors:  # fall back to the first "! message" TeX printed
        for i, s in enumerate(lines):
            if s.startswith("! "):
                ctx = next((_CONTEXT.match(x) for x in lines[i + 1:i + 25] if _CONTEXT.match(x)), None)
                msg = s[2:].strip() + _missing_file_hint(s)
                at_eof = src.read_bytes().count(b"\n") + 1 if msg.startswith("File ended") else 1
                errors.append(Diag(name, int(ctx.group(1)) if ctx else at_eof, "error", msg))
                break
    return errors, warnings, minor, pages


# ------------------------------------------------------------------ compiling


@dataclass
class BuildResult:
    ok: bool
    pdf: Optional[Path] = None
    pages: Optional[int] = None
    passes: int = 0
    seconds: float = 0.0
    method: str = ""
    errors: List[Diag] = field(default_factory=list)
    warnings: List[Diag] = field(default_factory=list)
    minor: int = 0
    note: str = ""


def _fingerprint(outdir: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(outdir.iterdir()):
        if p.suffix in {".aux", ".out", ".toc", ".lof", ".lot", ".bbl"}:
            h.update(p.name.encode())
            h.update(p.read_bytes())
    return h.hexdigest()


def compile_tex(src: Path, tc: Toolchain, args: argparse.Namespace) -> BuildResult:
    outdir = src.parent / BUILD_DIR
    outdir.mkdir(exist_ok=True)
    env = dict(os.environ, max_print_line="1000", error_line="254", half_error_line="238")  # no line wrapping
    cwd, started = str(src.parent), time.perf_counter()
    use_latexmk = bool(tc.latexmk) and not args.no_latexmk
    passes, output, rc = 0, "", 0
    try:
        if use_latexmk:
            flag = {"pdflatex": "-pdf", "xelatex": "-pdfxe", "lualatex": "-pdflua"}[tc.engine]
            cmd = [tc.latexmk, flag, "-interaction=nonstopmode", "-file-line-error", "-halt-on-error",
                   f"-outdir={BUILD_DIR}"] + (["-g"] if args.force else []) + (
                       ["-synctex=1"] if getattr(args, "synctex", False) else []) + [src.name]
            method = f"latexmk + {tc.engine}"
            if args.verbose:
                print("$ " + " ".join(cmd))
            r = _run(cmd, cwd=cwd, env=env, timeout=args.timeout)
            rc, output = r.returncode, r.stdout
            runs = [int(n) for n in re.findall(r"Run number (\d+) of rule '\w*latex'", output)]
            passes = max(runs) if runs else 0
        else:
            cmd = [tc.engine_path, "-interaction=nonstopmode", "-file-line-error", "-halt-on-error",
                   f"-output-directory={BUILD_DIR}"] + (["-synctex=1"] if getattr(args, "synctex", False) else []) + [src.name]
            method = tc.engine + " (direct)"
            if args.verbose:
                print("$ " + " ".join(cmd))
            before = ""
            for passes in range(1, 5):  # repeat until the .aux/.out files stop changing (page refs, bookmarks)
                r = _run(cmd, cwd=cwd, env=env, timeout=args.timeout)
                rc, output = r.returncode, r.stdout
                if rc != 0:
                    break
                after = _fingerprint(outdir)
                if after == before:
                    break
                before = after
    except subprocess.TimeoutExpired:
        return BuildResult(False, method="timeout", errors=[Diag(src.name, 1, "error",
                           f"TeX did not finish within {args.timeout}s and was stopped")])
    except OSError as exc:
        return BuildResult(False, errors=[Diag(src.name, 1, "error", f"could not start TeX: {exc}")])

    pdf, log_path = outdir / (src.stem + ".pdf"), outdir / (src.stem + ".log")
    log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else output
    errors, warnings, minor, pages = parse_log(log, src)
    ok = rc == 0 and pdf.is_file()
    if not ok and not errors:
        tail = " | ".join(x for x in output.strip().splitlines()[-4:] if x.strip())
        errors.append(Diag(src.name, 1, "error", f"TeX failed (exit {rc}): {tail[:300]}"))
    return BuildResult(ok, pdf if ok else None, pages, passes, time.perf_counter() - started, method,
                       errors, warnings, minor, "up to date" if (ok and use_latexmk and passes == 0) else "")


def open_file(path: Path) -> None:
    try:
        if sys.platform.startswith("win"):
            getattr(os, "startfile")(str(path))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        print(f"note: could not open {path.name}: {exc}")


def human_size(n: int) -> str:
    return f"{n / 1024:.0f} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


def display_path(path: Path) -> str:
    """Relative to the current directory when it is inside it, otherwise absolute."""
    try:
        rel = os.path.relpath(str(path.resolve()), str(Path.cwd()))
    except ValueError:  # other drive on Windows
        return str(path)
    return str(path) if rel.startswith("..") else rel


def build_once(src: Path, args: argparse.Namespace) -> int:
    """Lint -> preflight -> compile -> copy the PDF. Returns a process exit code."""
    name, text = src.name, read_source(src)

    lint_errors = 0
    if not args.no_check:
        found = lint(text, name)
        for d in found:
            print(d)
        lint_errors = sum(d.severity == "error" for d in found)

    engine = choose_engine(text, args.engine)
    tc = detect_toolchain(engine)
    if not tc.engine_path:
        for line in no_engine_hints(engine):
            print(line)
        return 2

    if tc.kpsewhich:  # catch "File `x.sty' not found" before TeX does, with an install command
        missing = missing_packages(tc.kpsewhich, required_packages(text), src.parent)
        if missing:
            for pkg in missing:
                print(Diag(name, package_line(text, pkg), "warning" if tc.miktex else "error",
                           f"LaTeX package '{pkg}' is not installed"))
            if not tc.miktex:  # MiKTeX installs missing packages on the fly, so carry on there
                for line in install_hints(missing):
                    print("  " + line)
                print(f"{FAIL} not built - install the package(s) above, then run again (check: python {SCRIPT.name} doctor)")
                return 1

    result = compile_tex(src, tc, args)
    for d in result.errors:
        print(d)
    shown = result.warnings if args.verbose else result.warnings[:8]
    for d in shown:
        print(d)
    if len(shown) < len(result.warnings):
        print(f"... and {len(result.warnings) - len(shown)} more warnings (use -v to list them)")
    if args.verbose and result.minor:
        print(f"note: {result.minor} harmless under/overfull box notices hidden")

    if not result.ok:
        extra = f" ({lint_errors} lint error(s) above may explain it)" if lint_errors else ""
        print(f"{FAIL} build failed after {result.seconds:.1f}s{extra}")
        return 1

    dest = Path(args.output).expanduser() if args.output else src.with_suffix(".pdf")
    if dest.suffix.lower() != ".pdf":
        dest = dest.with_suffix(".pdf")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(result.pdf, dest)
        shown_path = display_path(dest)
    except PermissionError:
        shown_path = display_path(result.pdf)
        print(f"warning: could not overwrite {dest.name} - is it open in a viewer that locks files? "
              f"The fresh PDF is {shown_path}")
        dest = result.pdf

    bits = [f"{result.pages} pages" if result.pages else None, human_size(dest.stat().st_size),
            result.note or f"{result.passes} pass{'es' if result.passes != 1 else ''}",
            f"{result.seconds:.1f}s", result.method]
    summary = f" {DOT} ".join(b for b in bits if b)
    flag = f"   {len(result.warnings)} warning(s)" if result.warnings else ""
    print(f"{paint(OK, '32')} {shown_path}   {summary}{flag}")
    if args.open:
        open_file(dest)
    return 0


# ------------------------------------------------------------------ watch

WATCH_EXT = {".tex", ".sty", ".cls", ".clo", ".def", ".cfg", ".bib", ".bst", ".png", ".jpg", ".jpeg", ".svg", ".eps"}
SKIP_DIRS = {BUILD_DIR, ".git", ".vscode", ".idea", "node_modules", "__pycache__", ".venv", "venv"}


def snapshot(folder: Path) -> Dict[str, int]:
    """{path: mtime} of every source file. Our own outputs (build/, the PDF) are not watched."""
    state: Dict[str, int] = {}
    for root, dirs, files in os.walk(str(folder)):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f.startswith((".#", "#", "~")) or Path(f).suffix.lower() not in WATCH_EXT:
                continue  # editor lock / backup files
            path = os.path.join(root, f)
            try:
                state[path] = os.stat(path).st_mtime_ns
            except OSError:
                pass
    return state


def cmd_watch(args: argparse.Namespace) -> int:
    src = locate(args)
    if src is None:
        return 2
    print(f"[watch] watching {src.parent} - save a .tex file to rebuild, Ctrl+C to stop")
    want_open, opened = args.open, False
    state = snapshot(src.parent)  # taken *before* each build, so a save during a build triggers another
    try:
        while True:
            print(f"[watch] building {src.name} ...")
            args.open = want_open and not opened
            code = build_once(src, args)
            opened = opened or (code == 0 and want_open)
            print(f"[watch] {'done' if code == 0 else 'failed'} - waiting for changes")
            while snapshot(src.parent) == state:
                time.sleep(args.interval)
            time.sleep(0.3)  # let the editor finish writing
            state = snapshot(src.parent)
    except KeyboardInterrupt:
        print("\n[watch] stopped")
        return 0


# ------------------------------------------------------------------ VS Code setup
# Entry blocks copy the structure of the entries already in resume.tex.

_ENTRY = r"""\begin{ENV}
\begin{twocolentry}{
    \textit{${1:Mon YYYY -- Mon YYYY}}
}
    \textbf{${2:Title}}
\end{twocolentry}
\vspace{0.10cm}
\begin{onecolentry}
    \textit{${3:Tech, Stack, Keywords}}
    \begin{highlights}
        \item Access: \hrefWithoutArrow{${4:https://github.com/USER/repo}}{${5:Repo}}
        \item ${6:Detail}
    \end{highlights}
\end{onecolentry}
\end{ENV}
$0"""

_SECTION = r"""\section{${1:Section title}}

\begin{firstprojectentry}
\begin{twocolentry}{
    \textit{${2:Mon YYYY -- Mon YYYY}}
}
    \textbf{${3:Title}}
\end{twocolentry}
\vspace{0.10cm}
\begin{onecolentry}
    \begin{highlights}
        \item ${4:Detail}
    \end{highlights}
\end{onecolentry}
\end{firstprojectentry}
$0"""

_ROLE = r"""\begin{projectentry}
\begin{twocolentry}{
    \textit{${1:Mon YYYY -- Mon YYYY}}
}
    \textbf{${2:Company}}
\end{twocolentry}
\end{projectentry}

\begin{projectentry}
\begin{twocolentry}{
    \textit{}
}
    \textit{${3:Role title}}
\end{twocolentry}
\vspace{0.10cm}
\begin{onecolentry}
    \begin{highlights}
        \item ${4:Achievement}
    \end{highlights}
\end{onecolentry}
\end{projectentry}
$0"""

_SKILLS = r"""\begin{projectentry}
\begin{twocolentry}{
    \textit{}
}
    \textbf{${1:Category}}
\end{twocolentry}
\vspace{0.10cm}
\begin{onecolentry}
    \begin{highlights}
        \item ${2:Skill, Skill, Skill}
    \end{highlights}
\end{onecolentry}
\end{projectentry}
$0"""


def vscode_snippets(gh_user: str) -> dict:
    def snip(prefix: str, description: str, body: str) -> dict:
        return {"prefix": prefix, "scope": "latex", "description": description,
                "body": body.replace("USER", gh_user).split("\n")}

    return {
        "Resume: entry": snip("cv_entry", "Project / work entry (projectentry)", _ENTRY.replace("ENV", "projectentry")),
        "Resume: first entry": snip("cv_first", "First entry under a \\section (firstprojectentry)", _ENTRY.replace("ENV", "firstprojectentry")),
        "Resume: section": snip("cv_section", "New section with its first entry", _SECTION),
        "Resume: employer + role": snip("cv_role", "Employer heading followed by a role entry", _ROLE),
        "Resume: skills group": snip("cv_skills", "Skill group without dates", _SKILLS),
        "Resume: access link bullet": snip("cv_access", "Access: bullet with a link", "\\item Access: \\hrefWithoutArrow{${1:https://github.com/USER/repo}}{${2:Repo}}"),
        "Resume: link": snip("cv_link", "Hyperlink without the arrow icon", "\\hrefWithoutArrow{${1:https://}}{${2:label}}"),
        "Resume: link with arrow": snip("cv_linkarrow", "Hyperlink with the arrow icon", "\\href{${1:https://}}{${2:label}}"),
        "Resume: ordinal date": snip("cv_ord", "Date with a superscript ordinal, e.g. 19th Sep 2026", "${1:19}\\textsuperscript{${2:th}} ${3:Sep} ${4:2026}"),
    }


def python_command() -> str:
    """The shortest name that starts *this* interpreter, so tasks.json works on this machine."""
    me = os.path.realpath(sys.executable)
    for name in ("python3", "python", "py"):
        found = shutil.which(name)
        if found and os.path.realpath(found) == me:
            return name
    return sys.executable


def vscode_files(py: str, gh_user: str) -> Dict[str, str]:
    matcher = {  # turns "resume.tex:42: error: ..." lines into entries in the Problems panel
        "owner": "resume-py",
        "fileLocation": ["relative", "${workspaceFolder}"],
        "pattern": {"regexp": r"^(.+?):(\d+): (error|warning|info): (.*)$",
                    "file": 1, "line": 2, "severity": 3, "message": 4},
    }

    def task(label: str, *cli: str, default: bool = False) -> dict:
        t = {"label": label, "type": "process", "command": py, "args": [SCRIPT.name, *cli],
             "options": {"cwd": "${workspaceFolder}"},
             "presentation": {"reveal": "always", "panel": "shared", "clear": True},
             "problemMatcher": matcher}
        if default:
            t["group"] = {"kind": "build", "isDefault": True}
        return t

    tasks = {"version": "2.0.0", "tasks": [
        task("Resume: build PDF", "build", default=True),
        task("Resume: check (lint)", "check"),
        task("Resume: clean", "clean"),
        task("Resume: doctor (TeX setup)", "doctor"),
    ]}
    settings = {  # LaTeX Workshop: build on save, preview in a tab, keep aux files out of the way
        "latex-workshop.latex.outDir": "%DIR%/" + BUILD_DIR,
        "latex-workshop.latex.autoBuild.run": "onSave",
        "latex-workshop.view.pdf.viewer": "tab",
        "latex-workshop.latex.autoClean.run": "never",
        "[latex]": {"editor.tabSize": 4, "editor.insertSpaces": True, "editor.wordWrap": "on"},
    }
    extensions = {"recommendations": ["James-Yu.latex-workshop"]}
    dump = lambda obj: json.dumps(obj, indent=2, ensure_ascii=False) + "\n"  # noqa: E731
    return {
        ".vscode/tasks.json": dump(tasks),
        ".vscode/settings.json": dump(settings),
        ".vscode/extensions.json": dump(extensions),
        ".vscode/resume.code-snippets": dump(vscode_snippets(gh_user)),
    }


def guess_github_user(text: str) -> str:
    users = re.findall(r"github\.com/([A-Za-z0-9-]+)", text)
    return Counter(users).most_common(1)[0][0] if users else "your-username"


def ensure_gitignore(root: Path) -> Optional[str]:
    gi = root / ".gitignore"
    if not gi.exists() and not (root / ".git").exists():
        return None
    current = gi.read_text(encoding="utf-8", errors="replace") if gi.exists() else ""
    if re.search(r"^/?" + BUILD_DIR + r"/?\s*$", current, re.M):
        return None
    with open(str(gi), "a", encoding="utf-8") as fh:
        fh.write(("" if not current or current.endswith("\n") else "\n") + BUILD_DIR + "/\n")
    return ".gitignore"


def cmd_setup(args: argparse.Namespace) -> int:
    root = SCRIPT.parent
    src = find_source(None)
    gh = args.github_user or (guess_github_user(read_source(src)) if src.is_file() else "your-username")
    print(f"Setting up VS Code in {root}")
    for rel, content in vscode_files(python_command(), gh).items():
        path = root / rel
        if path.exists():
            if path.read_text(encoding="utf-8", errors="replace") == content:
                print(f"  = {rel} (already up to date)")
                continue
            if not args.force:
                print(f"  ! {rel} exists and differs - left alone (use --force to replace it; a .bak copy is kept)")
                continue
            shutil.copy2(str(path), str(path) + ".bak")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        print(f"  + {rel}")
    if ensure_gitignore(root):
        print(f"  + .gitignore: added {BUILD_DIR}/")
    print("\nNext: open this folder in VS Code and accept the 'LaTeX Workshop' recommendation.")
    print("  Ctrl+Shift+B     build (lint + compile + copy PDF)     Ctrl+Shift+M  list problems")
    print("  save a .tex file  LaTeX Workshop rebuilds and refreshes the PDF tab")
    print("  type cv_entry, cv_section, cv_role, cv_skills, cv_access ... then Tab to insert a block")
    return 0


# ------------------------------------------------------------------ check / doctor / clean


def cmd_check(args: argparse.Namespace) -> int:
    src = locate(args)
    if src is None:
        return 2
    text = read_source(src)
    found = lint(text, src.name)
    for d in found:
        print(d)
    errors = sum(d.severity == "error" for d in found)
    warnings = len(found) - errors
    if not found:
        print(f"{paint(OK, '32')} {src.name}: no problems found ({text.count(chr(10)) + 1} lines checked)")
    else:
        print(f"{errors} error(s), {warnings} warning(s)")
    return 1 if errors or (args.strict and warnings) else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    src = find_source(getattr(args, "file", None))
    text = read_source(src) if src.is_file() else ""
    tc = detect_toolchain(choose_engine(text, args.engine))
    problems = 0

    def row(good: Optional[bool], label: str, value: str) -> None:
        mark = paint(OK, "32") if good else paint(FAIL, "31") if good is False else "-"
        print(f"  {mark} {label:<12}{value}")

    row(True, "Python", f"{platform.python_version()} ({sys.executable})")
    if tc.engine_path:
        row(True, "TeX engine", f"{tc.engine} - {tc.engine_info or tc.engine_path}")
    else:
        problems += 1
        row(False, "TeX engine", f"'{tc.engine}' not found on PATH")
        for line in no_engine_hints(tc.engine)[1:]:
            print("      " + line.strip())
    if tc.latexmk:
        row(True, "latexmk", f"{tc.latexmk_version} ({tc.latexmk})")
    else:
        row(None, "latexmk", "not usable - builds will run the engine directly (works fine; MiKTeX needs Perl for latexmk)")
    row(bool(tc.kpsewhich) or None, "kpsewhich", tc.kpsewhich or "not found - package check skipped")

    if src.is_file():
        pkgs = required_packages(text)
        row(True, src.name, f"{text.count(chr(10)) + 1} lines, loads {len(pkgs)} packages")
        if tc.kpsewhich:
            missing = missing_packages(tc.kpsewhich, pkgs, src.parent)
            if not missing:
                row(True, "Packages", f"all {len(pkgs)} installed")
            else:
                where = ", ".join(f"{p} (line {package_line(text, p)})" for p in missing)
                row(None if tc.miktex else False, "Packages", f"{len(missing)} missing: {where}")
                for line in install_hints(missing):
                    print("      " + line)
                if tc.miktex:
                    print("      MiKTeX normally installs these automatically on first build.")
                else:
                    problems += 1
    else:
        row(None, "resume.tex", f"not found in {Path.cwd()} - pass a path to check a file")

    print(f"\n{'Ready to build: python ' + SCRIPT.name if not problems else 'Fix the items marked above, then run this again.'}")
    return 1 if problems else 0


_STRAY = (".aux", ".log", ".out", ".fls", ".fdb_latexmk", ".synctex.gz", ".toc", ".lof", ".lot", ".bbl", ".blg", ".xdv")


def cmd_clean(args: argparse.Namespace) -> int:
    src = locate(args)
    if src is None:
        return 2
    removed: List[str] = []
    outdir = src.parent / BUILD_DIR
    if outdir.is_dir():
        ours = (outdir / (src.stem + ".log")).exists() or (outdir / (src.stem + ".aux")).exists() or not any(outdir.iterdir())
        if ours:
            shutil.rmtree(str(outdir))
            removed.append(BUILD_DIR + "/")
        else:
            print(f"note: {BUILD_DIR}/ does not look like a TeX build folder - left alone")
    if args.all:
        for path in [src.with_name(src.stem + ext) for ext in _STRAY] + [src.with_suffix(".pdf")]:
            if path.exists():
                path.unlink()
                removed.append(path.name)
    print(("removed: " + ", ".join(removed)) if removed else "nothing to clean")
    return 0


# ------------------------------------------------------------------ command line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=SCRIPT.name, formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Build, watch, lint and set up an editor for a LaTeX resume.",
        epilog="Running with no command is the same as `build`.\n"
               "Diagnostics are printed as file:line: severity: message.")
    sub = parser.add_subparsers(dest="cmd", metavar="command")

    def add(name: str, func, help_text: str, engine: bool = False, build_opts: bool = False):
        sp = sub.add_parser(name, help=help_text, description=help_text)
        sp.set_defaults(func=func)
        if name != "setup":
            sp.add_argument("file", nargs="?", help="the .tex file (default: resume.tex)")
        if engine:
            sp.add_argument("--engine", choices=ENGINES, help="TeX engine (default pdflatex; xelatex if fontspec is loaded)")
        if build_opts:
            sp.add_argument("-v", "--verbose", action="store_true", help="show the TeX command and every warning")
            sp.add_argument("-o", "--output", metavar="PDF", help="final PDF path (default: next to the .tex)")
            sp.add_argument("--no-check", action="store_true", help="skip the lint step")
            sp.add_argument("--no-latexmk", action="store_true", help="run the engine directly instead of latexmk")
            sp.add_argument("--force", action="store_true", help="rebuild even if nothing changed")
            sp.add_argument("--timeout", type=int, default=300, metavar="SEC", help="stop TeX after SEC seconds (default 300)")
            sp.add_argument("--open", action="store_true", help="open the PDF after a successful build")
        return sp

    add("build", lambda a: _with_source(a, build_once), "lint, compile, copy the PDF next to the source", True, True)
    w = add("watch", cmd_watch, "rebuild whenever a source file is saved", True, True)
    w.add_argument("--interval", type=float, default=0.5, metavar="SEC", help="how often to look for changes (default 0.5)")
    c = add("check", cmd_check, "lint only - finds unclosed environments, stray percent signs and unescaped & # _ (no TeX needed)")
    c.add_argument("--strict", action="store_true", help="exit with an error on warnings too")
    add("doctor", cmd_doctor, "check the TeX install and every package the file loads", engine=True)
    s = add("setup", cmd_setup, "write VS Code tasks, settings and snippets into .vscode/")
    s.add_argument("--force", action="store_true", help="replace existing files (keeps a .bak copy)")
    s.add_argument("--github-user", metavar="NAME", help="GitHub user used in link snippets (default: detected from the resume)")
    k = add("clean", cmd_clean, "delete build/ (and with --all the PDF and stray aux files)")
    k.add_argument("--all", action="store_true", help="also remove the final PDF and aux files next to the source")
    return parser


def _with_source(args: argparse.Namespace, func) -> int:
    src = locate(args)
    return 2 if src is None else func(src, args)


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0].endswith(".tex") or (argv[0].startswith("-") and argv[0] not in ("-h", "--help")):
        argv.insert(0, "build")  # `python resume.py` and `python resume.py my.tex` both build
    args = build_parser().parse_args(argv)
    if not getattr(args, "func", None):
        build_parser().print_help()
        return 0
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    except BrokenPipeError:  # e.g. `python resume.py | head` - stop quietly, no traceback
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1


if __name__ == "__main__":
    sys.exit(main())
