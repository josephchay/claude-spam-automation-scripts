#!/usr/bin/env python3
"""resume_model.py - the data behind the resume editor.

    import_tex(text)  ->  (doc, preamble, report)     LaTeX  -> editable data
    generate(doc, preamble)  ->  (tex, refs)           data   -> LaTeX

Pure functions: no files, no network. The editor (resume_editor.py) does the I/O.

What the data looks like (resume.json):

    header    name + contact items                (or {"raw": "..."} when it is not in the usual shape)
    sections  [{title, hidden, footnote, note, blocks}]
    blocks    entry  - date / title / subtitle / tech line / bullets   (a job, project, degree, skill group ...)
              text   - paragraphs                                      (a profile / summary)
              list   - bullets only                                    (e.g. references)
              raw    - LaTeX kept exactly as written                   (anything this model does not understand)

Anything you had commented out with % in the .tex is kept as a *hidden* bullet, paragraph, entry or section, so a
tailored resume is a matter of toggling visibility. Other comments are kept as notes. Nothing is dropped.
"""
from __future__ import annotations

import copy
import re
import textwrap
from typing import Any, Dict, List, Optional, Tuple

SCHEMA = 1
IND = "    "  # the indentation your document body already uses
PARAGRAPH_GAP = "0.3cm"  # space between two visible paragraphs of a text block
LABEL = re.compile(r"^[A-Z0-9][A-Z0-9 &,/()'.\-]{2,}$")  # "% INDUSTRIAL EXPERIENCES" style section labels


class Unsupported(Exception):
    """A block that does not fit the data model; it is kept as raw LaTeX instead."""


# ------------------------------------------------------------------ small LaTeX helpers


def comment_start(line: str) -> int:
    """Index of the first unescaped % (start of a LaTeX comment), or -1."""
    i = 0
    while i < len(line):
        if line[i] == "\\":
            i += 2
            continue
        if line[i] == "%":
            return i
        i += 1
    return -1


def split_comment(line: str) -> Tuple[str, Optional[str]]:
    cut = comment_start(line)
    return (line, None) if cut < 0 else (line[:cut], line[cut + 1:].strip())


def uncomment(line: str) -> str:
    """Remove ONE level of '%' (and one space after it). Non-comment lines are returned unchanged."""
    st = line.strip()
    if not st.startswith("%"):
        return line.rstrip()
    st = st[1:]
    return (st[1:] if st.startswith(" ") else st).rstrip()


def closing_brace(s: str, start: int) -> int:
    """Index of the } that closes the { at s[start], or -1."""
    depth, i = 0, start
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == "{":
            depth += 1
        elif s[i] == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def whole_cmd(s: str, cmd: str) -> Optional[str]:
    """Inner text when `s` is exactly \\cmd{...}; otherwise None."""
    s = s.strip()
    head = "\\" + cmd + "{"
    if not s.startswith(head):
        return None
    return s[len(head):-1] if closing_brace(s, len(head) - 1) == len(s) - 1 else None


def is_structural(text: str) -> bool:
    return bool(re.match(r"\\(begin|end|item|vspace|section|footnotetext)\b", text.strip()))


# ------------------------------------------------------------------ import: LaTeX -> data


def _new_entry() -> Dict[str, Any]:
    return {"type": "entry", "hidden": False, "date": "", "title": "", "subtitle": "", "tech": None,
            "bullets": [], "gap": "", "note": ""}


def _bullet(text: str, hidden: bool = False) -> Dict[str, Any]:
    return {"text": text, "hidden": hidden}


def _tokens(lines: List[str]) -> List[Tuple[str, str, Optional[str]]]:
    """(kind, text, inline comment) per line; kind is blank | comment | code."""
    out = []
    for ln in lines:
        st = ln.strip()
        if not st:
            out.append(("blank", "", None))
        elif st.startswith("%"):
            out.append(("comment", uncomment(st), None))
        else:
            code, cm = split_comment(st)
            out.append(("code", code.strip(), cm))
    return out


def _parse_entry(ls: List[str]) -> Dict[str, Any]:
    """Effective lines of one project entry (begin..end inclusive) -> entry dict, or Unsupported."""
    toks = _tokens(ls[1:-1])
    e, notes, pos = _new_entry(), [], 0

    def note(tok):
        if tok[0] == "comment" and tok[1].startswith("\\item"):
            e["bullets"].append(_bullet(tok[1][5:].strip(), True))  # all bullets hidden: the generator keeps them as comments
        elif tok[0] == "comment" and tok[1]:
            notes.append(tok[1])
        if tok[0] == "code" and tok[2]:
            notes.append(tok[2])

    def skip():
        nonlocal pos
        while pos < len(toks) and toks[pos][0] in ("blank", "comment"):
            note(toks[pos])
            pos += 1

    def cur():
        return toks[pos][1] if pos < len(toks) else None

    skip()
    if cur() is not None and cur().startswith("\\begin{twocolentry}"):
        first = cur()
        compact = re.match(r"^\\begin\{twocolentry\}\{(.*)\}$", first)
        if first == "\\begin{twocolentry}{":  # date on its own lines
            note(toks[pos])
            pos += 1
            while cur() != "}":
                if pos >= len(toks):
                    raise Unsupported("unterminated date group")
                if toks[pos][0] == "code":
                    inner = whole_cmd(toks[pos][1], "textit")
                    if inner is None or e["date"]:
                        raise Unsupported("date is not a single \\textit{...}")
                    e["date"] = inner
                    note(toks[pos])
                else:
                    note(toks[pos])
                pos += 1
            pos += 1
        elif compact:
            inner = compact.group(1).strip()
            if inner:
                text = whole_cmd(inner, "textit")
                if text is None:
                    raise Unsupported("date is not a single \\textit{...}")
                e["date"] = text
            note(toks[pos])
            pos += 1
        else:
            raise Unsupported("unexpected \\begin{twocolentry} form")
        while cur() != "\\end{twocolentry}":  # left column
            if pos >= len(toks):
                raise Unsupported("unterminated twocolentry")
            kind, text, _ = toks[pos]
            if kind == "code":
                bold, ital = whole_cmd(text, "textbf"), whole_cmd(text, "textit")
                if bold is not None and not e["title"] and not e["subtitle"]:
                    e["title"] = bold
                elif ital is not None and not e["subtitle"]:
                    e["subtitle"] = ital
                else:
                    raise Unsupported("left column is not  \\textbf{title}  then  \\textit{subtitle}")
                note(toks[pos])
            else:
                note(toks[pos])
            pos += 1
        pos += 1
        skip()
        if cur() is not None and cur().startswith("\\vspace"):
            if whole_cmd(cur(), "vspace") != "0.10cm":
                raise Unsupported("non-standard \\vspace inside the entry")
            pos += 1
            skip()

    if cur() == "\\begin{onecolentry}":
        pos += 1
        while cur() != "\\end{onecolentry}":
            if pos >= len(toks):
                raise Unsupported("unterminated onecolentry")
            kind, text, _ = toks[pos]
            if kind in ("blank", "comment"):
                note(toks[pos])
            elif text == "\\begin{highlights}":
                pos += 1
                while cur() != "\\end{highlights}":
                    if pos >= len(toks):
                        raise Unsupported("unterminated highlights")
                    k, t, cm = toks[pos]
                    if k == "code" and t.startswith("\\item"):
                        e["bullets"].append(_bullet(t[5:].strip()))
                        if cm:
                            notes.append(cm)
                    elif k == "code" and e["bullets"] and not e["bullets"][-1]["hidden"] and not is_structural(t):
                        e["bullets"][-1]["text"] += "\n" + t  # a wrapped bullet
                    elif k == "comment" and t.startswith("\\item"):
                        e["bullets"].append(_bullet(t[5:].strip(), True))
                    elif k in ("blank", "comment"):
                        note(toks[pos])
                    else:
                        raise Unsupported("something other than \\item inside highlights")
                    pos += 1
            else:
                inner = whole_cmd(text, "textit") if kind == "code" else None
                if inner is None or e["tech"] is not None or e["bullets"]:
                    raise Unsupported("unexpected text in the entry body")
                e["tech"] = inner
                note(toks[pos])
            pos += 1
        pos += 1
    skip()
    if pos < len(toks):
        raise Unsupported("unexpected content after the entry body")
    e["note"] = "\n".join(notes)
    return e


def _parse_onecol(ls: List[str]) -> Dict[str, Any]:
    """A bare onecolentry (begin..end inclusive): a text block, or a list block when it only has bullets."""
    toks = _tokens(ls[1:-1])
    notes: List[str] = []
    if any(k == "code" and t in ("\\begin{highlights}", "\\end{highlights}") for k, t, _ in toks):
        bullets, inside = [], False
        for k, t, cm in toks:
            if k == "code" and t == "\\begin{highlights}":
                inside = True
            elif k == "code" and t == "\\end{highlights}":
                inside = False
            elif inside and k == "code" and t.startswith("\\item"):
                bullets.append(_bullet(t[5:].strip()))
            elif inside and k == "comment" and t.startswith("\\item"):
                bullets.append(_bullet(t[5:].strip(), True))
            elif k == "comment" and t:
                notes.append(t)
            elif k == "blank":
                continue
            else:
                raise Unsupported("something other than bullets in this list")
        return {"type": "list", "hidden": False, "bullets": bullets, "note": "\n".join(notes)}

    paras: List[Dict[str, Any]] = []
    run: List[Tuple[str, str]] = []

    def flush():
        if not run:
            return
        if any(k == "code" for k, _ in run):  # visible: commented lines inside it stay real comments
            text = "\n".join(t if k == "code" else "% " + t for k, t in run)
        else:  # hidden: lines exactly as written, one comment level removed
            text = "\n".join(t for _, t in run)
        paras.append({"text": text, "hidden": not any(k == "code" for k, _ in run)})
        run.clear()

    for k, t, cm in toks:
        if k == "blank":
            flush()
        elif k == "comment" and re.match(r"^\\vspace\{[^}]*\}$", t):
            flush()  # paragraph gaps are regenerated
        elif k == "code" and re.match(r"^\\vspace\{[^}]*\}$", t):
            flush()
        elif k in ("comment", "code"):
            if k == "code" and is_structural(t):
                raise Unsupported("LaTeX commands inside a text block")
            run.append((k, t))
    flush()
    return {"type": "text", "hidden": False, "paragraphs": paras, "note": ""}


def _raw_block(effective: List[str], hidden: bool) -> Dict[str, Any]:
    text = textwrap.dedent("\n".join(effective)).strip("\n")
    return {"type": "raw", "hidden": hidden, "text": text, "note": ""}


def _peek(line: str) -> Tuple[str, bool, str]:
    """(kind, hidden, payload) for one body line."""
    st = line.strip()
    if not st:
        return "blank", False, ""
    hidden = st.startswith("%")
    code = uncomment(st).strip() if hidden else split_comment(st)[0].strip()
    if hidden and code.startswith("%"):
        return "comment", True, code.lstrip("%").strip()
    title = whole_cmd(code, "section")
    if title is None:
        title = whole_cmd(code, "section*")
    if title is not None:
        return "section", hidden, title
    m = re.match(r"^\\begin\{(firstprojectentry|projectentry)\}$", code)
    if m:
        return "begin_entry", hidden, m.group(1)
    if code == "\\begin{onecolentry}":
        return "begin_onecol", hidden, "onecolentry"
    gap = whole_cmd(code, "vspace")
    if gap is not None:
        return "vspace", hidden, gap
    foot = whole_cmd(code, "footnotetext")
    if foot is not None and not hidden:
        return "footnotetext", False, foot
    if hidden:
        return "comment", True, code
    return "other", False, code


def _find_end(lines: List[str], start: int, env: str, hidden: bool) -> Optional[int]:
    """Index of the matching \\end{env}. A hidden block may only contain comments and blank lines."""
    for j in range(start + 1, len(lines)):
        st = lines[j].strip()
        if hidden:
            if st and not st.startswith("%"):
                return None
            if st.startswith("%") and uncomment(st).strip() == "\\end{" + env + "}":
                return j
        elif st and not st.startswith("%") and split_comment(st)[0].strip() == "\\end{" + env + "}":
            return j
    return None


class Importer:
    def __init__(self) -> None:
        self.report: Dict[str, Any] = {"raw": [], "hiddenEntries": 0, "hiddenBullets": 0, "notes": 0}

    # -- blocks inside one section
    def blocks(self, lines: List[str], base: int) -> Tuple[List[Dict[str, Any]], List[str]]:
        out: List[Dict[str, Any]] = []
        pending: List[str] = []
        i = 0
        while i < len(lines):
            kind, hidden, data = _peek(lines[i])
            if kind == "blank":
                i += 1
            elif kind in ("begin_entry", "begin_onecol"):
                env = data
                end = _find_end(lines, i, env, hidden)
                if end is None:  # not a real block: treat the line as a plain comment / raw line
                    if hidden:
                        pending.append(uncomment(lines[i]).strip())
                    else:
                        out.append(_raw_block([lines[i]], False))
                    i += 1
                    continue
                eff = [uncomment(l) if hidden else l for l in lines[i:end + 1]]
                try:
                    if kind == "begin_onecol":
                        block = _parse_onecol(eff)
                    else:
                        inner = [t for t in _tokens(eff[1:-1]) if t[0] == "code"]
                        bullets = any(t[1] == "\\begin{highlights}" for t in inner)
                        if inner and inner[0][1] == "\\begin{onecolentry}" and not bullets:
                            block = _parse_onecol(self._unwrap(eff))  # a wrapper around plain text: a text block
                        else:
                            block = _parse_entry(eff)  # including a wrapper around bullets with no heading
                except Unsupported as why:
                    block = _raw_block(eff, hidden)
                    self.report["raw"].append({"line": base + i + 1, "reason": str(why)})
                block["hidden"] = hidden
                if pending:
                    block["note"] = "\n".join(pending + ([block["note"]] if block.get("note") else []))
                    pending = []
                out.append(block)
                i = end + 1
            elif hidden and kind == "vspace" and not pending and out and out[-1]["type"] == "entry" and out[-1]["hidden"] and not out[-1]["gap"]:
                out[-1]["gap"] = data  # a hidden entry keeps its own (commented-out) space after it
                i += 1
            elif hidden and kind in ("vspace", "section"):
                pending.append(uncomment(lines[i]).strip())
                i += 1
            elif kind == "vspace" and not hidden and self._attach_gap(out, data):
                i += 1
            elif kind == "comment":
                pending.append(data)
                i += 1
            else:  # visible content the model does not know: keep it exactly
                j = i
                while j < len(lines) and _peek(lines[j])[0] in ("other", "vspace", "footnotetext") and not _peek(lines[j])[1]:
                    j += 1
                j = max(j, i + 1)
                out.append(_raw_block(lines[i:j], False))
                self.report["raw"].append({"line": base + i + 1, "reason": "LaTeX outside the usual entry shapes"})
                i = j
        return out, pending

    @staticmethod
    def _attach_gap(out: List[Dict[str, Any]], gap: str) -> bool:
        """Space after an entry - but only if that entry is the last thing printed so far."""
        target = next((b for b in reversed(out) if not b["hidden"]), None)
        if target is not None and target["type"] == "entry" and not target["gap"]:
            target["gap"] = gap
            return True
        return False

    @staticmethod
    def _unwrap(eff: List[str]) -> List[str]:
        """projectentry > onecolentry  ->  just the onecolentry lines."""
        body = eff[1:-1]
        first = next(k for k, l in enumerate(body) if l.strip() == "\\begin{onecolentry}")
        last = max(k for k, l in enumerate(body) if l.strip() == "\\end{onecolentry}")
        return body[first:last + 1]


def _parse_header(lines: List[str]) -> Dict[str, Any]:
    text = "\n".join(lines)
    name = re.search(r"\\textbf\{\\fontsize\{([^}]*)\}\{[^}]*\}\\selectfont (.*)\}\s*$", text, re.M)
    plain = re.compile(r"^\\mbox\{\{\\color\{black\}\\footnotesize(\\fa[A-Za-z]+\*?(?:\[[a-z]+\])?)\}\\hspace\*\{0\.13cm\}(.*)\}%?$")
    link = re.compile(r"^\\mbox\{\\hrefWithoutArrow\{([^{}]*)\}\{\\color\{black\}\{\\footnotesize(\\fa[A-Za-z]+\*?(?:\[[a-z]+\])?)\}\\hspace\*\{0\.13cm\}(.*)\}\}%?$")
    items = []
    for ln in lines:
        s = ln.strip()
        if not s.startswith("\\mbox"):
            continue
        a, b = plain.match(s), link.match(s)
        if a:
            items.append({"icon": a.group(1), "text": a.group(2), "url": ""})
        elif b:
            items.append({"icon": b.group(2), "text": b.group(3), "url": b.group(1)})
        else:
            return {"raw": "\n".join(textwrap.dedent("\n".join(lines)).split("\n"))}
    if not name or not items:
        return {"raw": textwrap.dedent("\n".join(lines))}
    return {"name": name.group(2), "nameSize": name.group(1), "items": items, "note": ""}


def import_tex(text: str) -> Tuple[Dict[str, Any], str, Dict[str, Any]]:
    """LaTeX source -> (doc, preamble, report). Raises ValueError if there is no \\begin{document}."""
    eol = "crlf" if "\r\n" in text else "lf"
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")

    def find(pred, start=0, stop=None):
        for k in range(start, len(lines) if stop is None else stop):
            if pred(lines[k].strip()):
                return k
        return None

    doc_start = find(lambda s: s == "\\begin{document}")
    if doc_start is None:
        raise ValueError("no \\begin{document} found - is this a complete LaTeX file?")
    doc_end = None
    for k in range(len(lines) - 1, -1, -1):
        if lines[k].strip() == "\\end{document}":
            doc_end = k
            break
    if doc_end is None:
        raise ValueError("no \\end{document} found")
    hdr = find(lambda s: s == "\\begin{header}", doc_start, doc_end)
    hdr_end = find(lambda s: s == "\\end{header}", hdr, doc_end) if hdr is not None else None

    imp = Importer()
    if hdr is not None and hdr_end is not None:
        preamble = "\n".join(lines[:hdr]).rstrip() + "\n"
        header: Optional[Dict[str, Any]] = _parse_header(lines[hdr:hdr_end + 1])
        body_from = hdr_end + 1
    else:
        preamble = "\n".join(lines[:doc_start + 1]).rstrip() + "\n"
        header, body_from = None, doc_start + 1
    body = lines[body_from:doc_end]

    # -- find sections (visible, or commented-out with only comments below them)
    starts: List[int] = []
    for k, ln in enumerate(body):
        kind, hidden, _ = _peek(ln)
        if kind != "section":
            continue
        if hidden:  # a commented \section only starts a hidden section if nothing visible follows it
            ahead = k + 1
            while ahead < len(body) and _peek(body[ahead])[0] != "section":
                if _peek(body[ahead])[0] in ("other", "begin_entry", "begin_onecol", "vspace", "footnotetext") and not _peek(body[ahead])[1]:
                    ahead = -1
                    break
                ahead += 1
            if ahead == -1:
                continue
        starts.append(k)

    def prefix_start(k: int, floor: int) -> int:  # contiguous comment lines right above a section line
        p = k
        while p - 1 >= floor and body[p - 1].strip().startswith("%") and not is_structural(uncomment(body[p - 1])):
            p -= 1
        return p

    sections: List[Dict[str, Any]] = []
    preface: List[str] = []
    bounds = []
    for n, k in enumerate(starts):
        bounds.append(prefix_start(k, starts[n - 1] + 1 if n else 0))
    if starts:
        preface = [l for l in body[:bounds[0]] if l.strip()]
    for n, k in enumerate(starts):
        stop = bounds[n + 1] if n + 1 < len(starts) else len(body)
        _, hidden, title = _peek(body[k])
        prefix = [uncomment(l).strip() for l in body[bounds[n]:k]]
        if hidden:  # the generator comments a hidden section's note/label one level deeper
            prefix = [uncomment(p).strip() if p.startswith("%") else p for p in prefix]
        notes = [p for p in prefix if p and not LABEL.match(p)]
        chunk = body[k + 1:stop]
        eff = [uncomment(l) if hidden and l.strip().startswith("%") else l for l in chunk]
        footnote = ""
        if title.endswith("\\protect\\footnotemark") or title.endswith("\\texorpdfstring{\\protect\\footnotemark}{}"):
            for q, l in enumerate(eff):
                if not l.strip():
                    continue
                kind, _, payload = _peek(l)
                if kind == "footnotetext":
                    footnote = payload
                    title = re.sub(r"(\\texorpdfstring\{)?\\protect\\footnotemark(\}\{\})?$", "", title)
                    eff = eff[:q] + eff[q + 1:]
                break
        blocks, trailing = imp.blocks(eff, body_from + k + 1)
        notes += [t for t in trailing if not LABEL.match(t)]
        sections.append({"title": title, "hidden": hidden, "footnote": footnote, "note": "\n".join(notes), "blocks": blocks})
    if not starts:
        blocks, trailing = imp.blocks(body, body_from)
        sections.append({"title": "", "hidden": False, "footnote": "", "note": "", "blocks": blocks})

    doc: Dict[str, Any] = {"schema": SCHEMA, "eol": eol, "header": header, "preface": "\n".join(textwrap.dedent("\n".join(preface)).split("\n")).strip(),
                           "sections": sections}
    rep = imp.report
    for s in sections:
        for b in s["blocks"]:
            rep["notes"] += 1 if b.get("note") else 0
            rep["hiddenEntries"] += 1 if b.get("hidden") and b["type"] != "raw" else 0
            for x in b.get("bullets", []) + b.get("paragraphs", []):
                rep["hiddenBullets"] += 1 if x["hidden"] else 0
    rep.update(sections=len(sections), entries=sum(b["type"] == "entry" for s in sections for b in s["blocks"]),
               bullets=sum(len(b.get("bullets", [])) for s in sections for b in s["blocks"]))
    return doc, preamble, rep


# ------------------------------------------------------------------ generate: data -> LaTeX


class _Out:
    def __init__(self) -> None:
        self.lines: List[str] = []
        self.refs: List[str] = []

    def add(self, text: str, ref: str = "") -> None:
        self.lines.append(text)
        self.refs.append(ref)


def _hide(rel: List[Tuple[str, str]], hidden: bool) -> List[Tuple[str, str]]:
    """Comment out every line of a block; relative indentation is kept after the % ."""
    return [(("% " + t) if (hidden and t.strip()) else t, r) for t, r in rel]


def _entry_lines(e: Dict[str, Any], env: str, bid: str) -> List[Tuple[str, str]]:
    rel: List[Tuple[str, str]] = []
    add = lambda t, r="": rel.append((t, r or "b:" + bid))  # noqa: E731
    has_head = bool(e["date"] or e["title"] or e["subtitle"])
    shown = [b for b in e["bullets"] if not b["hidden"]]
    has_body = e["tech"] is not None or bool(shown)
    add(f"\\begin{{{env}}}")
    if has_head:
        add("\\begin{twocolentry}{")
        add(f"{IND}\\textit{{{e['date']}}}", "f:" + bid + ":date")
        add("}")
        if e["title"]:
            add(f"{IND}\\textbf{{{e['title']}}}", "f:" + bid + ":title")
        if e["title"] and e["subtitle"]:
            add("")
        if e["subtitle"]:
            add(f"{IND}\\textit{{{e['subtitle']}}}", "f:" + bid + ":subtitle")
        add("\\end{twocolentry}")
        if has_body:
            add("\\vspace{0.10cm}")
    if has_body:
        add("\\begin{onecolentry}")
        if e["tech"] is not None:
            add(f"{IND}\\textit{{{e['tech']}}}", "f:" + bid + ":tech")
    if e["bullets"] and has_body:
        if shown:
            add(f"{IND}\\begin{{highlights}}")
        for k, b in enumerate(e["bullets"]):
            for n, part in enumerate(b["text"].split("\n")):
                lead = ("\\item " if n == 0 else "") + part
                if b["hidden"]:
                    add(f"{IND}{IND}% {lead}" if shown else f"{IND}% {lead}", "i:" + str(b.get("id", k)))
                else:
                    add(f"{IND}{IND}{lead}", "i:" + str(b.get("id", k)))
        if shown:
            add(f"{IND}\\end{{highlights}}")
    elif e["bullets"] and not has_body:  # every bullet is hidden: keep them as comments
        for b in e["bullets"]:
            add(f"{IND}% \\item {b['text']}", "i:" + str(b.get("id", "")))
    if has_body:
        add("\\end{onecolentry}")
    add(f"\\end{{{env}}}")
    return rel


def _text_lines(b: Dict[str, Any], env: str, bid: str) -> List[Tuple[str, str]]:
    rel: List[Tuple[str, str]] = [(f"\\begin{{{env}}}", "b:" + bid), ("\\begin{onecolentry}", "b:" + bid)]
    paras = b["paragraphs"]
    last_visible = max([k for k, p in enumerate(paras) if not p["hidden"]], default=-1)
    for k, p in enumerate(paras):
        ref = "i:" + str(p.get("id", k))
        for part in p["text"].split("\n"):
            rel.append((f"{IND}{'% ' if p['hidden'] else ''}{part}", ref))
        if k < len(paras) - 1:
            if p["hidden"] or k < last_visible:
                rel.append((f"{IND}{'% ' if p['hidden'] else ''}\\vspace{{{PARAGRAPH_GAP}}}", ref))
            rel.append(("", ref))
    rel += [("\\end{onecolentry}", "b:" + bid), (f"\\end{{{env}}}", "b:" + bid)]
    return rel


def _list_lines(b: Dict[str, Any], bid: str) -> List[Tuple[str, str]]:
    shown = any(not x["hidden"] for x in b["bullets"])
    rel: List[Tuple[str, str]] = [("\\begin{onecolentry}", "b:" + bid)]
    if shown:
        rel.append((f"{IND}\\begin{{highlights}}", "b:" + bid))
    for k, x in enumerate(b["bullets"]):
        mark = "% " if x["hidden"] else ""
        rel.append((f"{IND}{IND if shown else ''}{mark}\\item {x['text']}", "i:" + str(x.get("id", k))))
    if shown:
        rel.append((f"{IND}\\end{{highlights}}", "b:" + bid))
    rel.append(("\\end{onecolentry}", "b:" + bid))
    return rel


def generate(doc: Dict[str, Any], preamble: str) -> Tuple[str, List[str]]:
    """-> (LaTeX text with \\n line endings, one 'ref' per line saying which item produced it)."""
    out = _Out()
    for ln in preamble.rstrip("\n").split("\n"):
        out.add(ln, "preamble")
    out.add("")
    h = doc.get("header")
    if h:
        if "raw" in h:
            for ln in h["raw"].split("\n"):
                out.add(IND + ln if ln.strip() else "", "header")
        else:
            out.add(f"{IND}\\begin{{header}}", "header")
            out.add(f"{IND}{IND}\\textbf{{\\fontsize{{{h['nameSize']}}}{{{h['nameSize']}}}\\selectfont {h['name']}}}", "header")
            out.add("", "header")
            out.add(f"{IND}{IND}\\vspace{{0.3cm}}", "header")
            out.add("", "header")
            out.add(f"{IND}{IND}\\normalsize", "header")
            for k, it in enumerate(h["items"]):
                if k:
                    for glue in ("\\kern 0.25cm%", "\\AND%", "\\kern 0.25cm%"):
                        out.add(f"{IND}{IND}{glue}", "header")
                body = f"{{\\color{{black}}\\footnotesize{it['icon']}}}\\hspace*{{0.13cm}}{it['text']}"
                if it.get("url"):
                    out.add(f"{IND}{IND}\\mbox{{\\hrefWithoutArrow{{{it['url']}}}{{\\color{{black}}{{\\footnotesize{it['icon']}}}\\hspace*{{0.13cm}}{it['text']}}}}}%", "header:" + str(k))
                else:
                    out.add(f"{IND}{IND}\\mbox{{{body}}}%", "header:" + str(k))
            out.add(f"{IND}{IND}\\kern 0.25cm%", "header")
            out.add(f"{IND}\\end{{header}}", "header")
        out.add("", "header")
    if doc.get("preface"):
        for ln in doc["preface"].split("\n"):
            out.add(IND + ln if ln.strip() else "", "preface")
        out.add("")

    for si, sec in enumerate(doc["sections"]):
        sid = str(sec.get("id", si))
        sec_lines: List[Tuple[str, str]] = []
        for ln in (sec.get("note") or "").split("\n"):
            if ln.strip():
                sec_lines.append((f"% {ln}", "s:" + sid))
        if sec["title"]:
            label = sec["title"].replace("\\", "").upper()
            sec_lines.append(("% " + label, "s:" + sid))
            mark = "\\texorpdfstring{\\protect\\footnotemark}{}" if sec.get("footnote") else ""
            sec_lines.append((f"\\section{{{sec['title']}{mark}}}", "s:" + sid))
            if sec.get("footnote"):
                sec_lines.append((f"\\footnotetext{{{sec['footnote']}}}", "s:" + sid))
            sec_lines.append(("", "s:" + sid))
        first_done = False
        body: List[Tuple[str, str]] = []
        for bi, blk in enumerate(sec["blocks"]):
            bid = str(blk.get("id", f"{si}.{bi}"))
            visible = not blk["hidden"] and not sec["hidden"]
            kind = blk["type"]
            env = "firstprojectentry" if (not first_done and visible and kind in ("entry", "text")) else "projectentry"
            if kind == "entry":
                rel = _entry_lines(blk, env, bid)
            elif kind == "text":
                rel = _text_lines(blk, env, bid)
            elif kind == "list":
                rel = _list_lines(blk, bid)
            else:
                rel = [(ln, "b:" + bid) for ln in blk["text"].split("\n")]
            if visible and kind in ("entry", "text"):
                first_done = True
            note = [(f"% {ln}", "b:" + bid) for ln in (blk.get("note") or "").split("\n") if ln.strip()]
            body += note + _hide(rel, blk["hidden"])
            if kind == "entry" and blk.get("gap"):
                body.append((("% " if blk["hidden"] else "") + f"\\vspace{{{blk['gap']}}}", "b:" + bid))
            body.append(("", "b:" + bid))
        sec_lines += body
        if sec["hidden"]:  # comment out the whole section, one more level
            sec_lines = [(("% " + t) if t.strip() else t, r) for t, r in sec_lines]
        for t, r in sec_lines:
            out.add((IND + t) if t.strip() else "", r)
        if not sec_lines or sec_lines[-1][0].strip():
            out.add("")
    out.add("\\end{document}", "")
    return "\n".join(out.lines) + "\n", out.refs


# ------------------------------------------------------------------ ids, validation, summaries


def assign_ids(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Give every section / block / bullet / paragraph a stable id for the UI (not saved to disk)."""
    n = 0

    def nid(prefix: str) -> str:
        nonlocal n
        n += 1
        return f"{prefix}{n}"

    for s in doc["sections"]:
        s["id"] = nid("s")
        for b in s["blocks"]:
            b["id"] = nid("b")
            for x in b.get("bullets", []) + b.get("paragraphs", []):
                x["id"] = nid("i")
    return doc


def strip_ids(doc: Dict[str, Any]) -> Dict[str, Any]:
    d = copy.deepcopy(doc)

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            o.pop("id", None)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(d)
    return d


def validate(doc: Any) -> List[str]:
    """Problems that would make generate() fail; an empty list means it is safe to use."""
    bad: List[str] = []
    if not isinstance(doc, dict) or not isinstance(doc.get("sections"), list):
        return ["document has no 'sections' list"]
    for si, s in enumerate(doc["sections"]):
        for key in ("title", "footnote", "note"):
            if not isinstance(s.get(key, ""), str):
                bad.append(f"section {si + 1}: '{key}' must be text")
        s.setdefault("hidden", False), s.setdefault("footnote", ""), s.setdefault("note", "")
        if not isinstance(s.get("blocks"), list):
            bad.append(f"section {si + 1}: 'blocks' must be a list")
            continue
        for bi, b in enumerate(s["blocks"]):
            where = f"section {si + 1}, block {bi + 1}"
            t = b.get("type")
            b.setdefault("hidden", False), b.setdefault("note", "")
            if t == "entry":
                b.setdefault("tech", None)
                if b["tech"] is not None and not isinstance(b["tech"], str):
                    bad.append(f"{where}: 'tech' must be text or null")
                for key in ("date", "title", "subtitle", "gap"):
                    b.setdefault(key, "")
                    if not isinstance(b[key], str):
                        bad.append(f"{where}: '{key}' must be text")
                b.setdefault("bullets", [])
            elif t == "text":
                b.setdefault("paragraphs", [])
            elif t == "list":
                b.setdefault("bullets", [])
            elif t == "raw":
                b.setdefault("text", "")
            else:
                bad.append(f"{where}: unknown block type {t!r}")
                continue
            for x in b.get("bullets", []) + b.get("paragraphs", []):
                x.setdefault("hidden", False)
                if not isinstance(x.get("text", ""), str):
                    bad.append(f"{where}: bullet text must be text")
    return bad


def new_entry(kind: str = "project") -> Dict[str, Any]:
    """Starting points for the editor's 'Add' menu, matching the entry shapes already in the resume."""
    e = _new_entry()
    if kind == "project":
        e.update(date="Mon YYYY -- Mon YYYY", title="Project name", tech="Tech, Stack, Keywords",
                 bullets=[_bullet("Access: \\hrefWithoutArrow{https://github.com/}{Repo}"), _bullet("What it does")])
    elif kind == "job":
        e.update(date="Mon YYYY -- Mon YYYY", title="Company", subtitle="Role title", bullets=[_bullet("What you achieved")])
    elif kind == "employer":
        e.update(date="Mon YYYY -- Mon YYYY", title="Company or institution")
    elif kind == "role":
        e.update(subtitle="Role or qualification", date="Mon YYYY -- Mon YYYY", bullets=[_bullet("What you achieved")])
    elif kind == "skills":
        e.update(title="Category", bullets=[_bullet("Skill, Skill, Skill")])
    return e
