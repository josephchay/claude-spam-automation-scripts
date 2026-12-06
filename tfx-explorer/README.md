Claude AI Chat: https://claude.ai/share/ad4d5956-eae1-48ea-bf93-d0a6cc50d029

# tfx — a scriptable terminal file explorer with live feedback

`tfx` is a real, keyboard-driven file explorer for the terminal (three columns, preview, tabs,
undo, trash, archives, bulk rename…) built around one idea: **everything you can do by hand can be
automated, and you watch the automation happen.**

Scripts, Python code, and other terminals drive the very same explorer you are looking at. Each
scripted action is first *announced* (its targets light up), then *applied*, then fades out, while
a live panel shows the script line that is running and a transcript of what it did.

```
 /tmp/tfx-demo-…/Downloads                                                           ▶ demo.tfx
   Documents/       │   Audio/                                       photo1.jpg                    176K
   Downloads/       │   Docs/                                        photo2.jpg                     93K
   Projects/        │▸  Images/                                      sunset.png                    234K
                    │   Logs/                                     │
                    │   build-1.log                          375B │
                    │ ● data.csv                             763B │
                    │ ● invoice_march.pdf                     21K │
                    │ ● notes.txt                             77B │
                    │ ● report-2024.pdf                       47K │
                    │   script.py                             53B │
                    │   song.mp3                             293K │
── Script demo.tfx · ▶ running ────────────────────────────── Space pause · Esc abort · [ ] speed 0.7s ─
 ✓  27 select *.pdf *.txt *.md *.csv
 ▶  28 cut
    29 cd Docs
 21:12:35 ▸ parent
 21:12:36 ▸ select *.pdf *.txt *.md *.csv
 21:12:36 · Selected 5 items · 5 in total
 21:12:37 ▸ cut
 ▸ cut 5 items                                  ← the 5 targets are highlighted *before* they move
```
*(a real capture of `tfx demo`; in the terminal the colours do the talking)*

## Quick start

Python 3.8+ (developed and tested on 3.12). Linux, macOS and WSL need nothing else; **Windows needs one
extra package, see [Windows](#windows) below**.

```bash
python3 -m tfx demo                  # guided tour in a throw-away sandbox - start here
python3 -m tfx ~/Downloads           # explore (q quits, ? lists every key)
python3 -m tfx run examples/organize_by_type.tfx --cd ~/Downloads     # play a script, live
python3 -m tfx ctl cd /tmp           # from ANOTHER terminal: steer the running explorer
```

or `pip install .` to get a `tfx` command (or run `./bin/tfx`). Shell integration, so that quitting
leaves your shell in the folder you ended up in:

```bash
tfx() { local f; f=$(mktemp); command tfx --cd-file "$f" "$@"; [ -s "$f" ] && cd "$(cat "$f")"; rm -f "$f"; }
```

## Windows

Windows Python ships without `curses`, so install it once, then run from **PowerShell, cmd or
Windows Terminal**:

```powershell
py -m pip install windows-curses      # wheels exist for current Pythons, e.g. 3.13 64-bit
py -m tfx demo
```

Git Bash / mintty is not a Windows console; there use `winpty py -m tfx demo`. Without
`windows-curses`, tfx tells you exactly this instead of crashing, and these still work:
`tfx run SCRIPT --headless`, `tfx check SCRIPT`, `tfx commands`.

What differs on Windows:

* **Remote control** (`tfx ctl`) uses a loopback TCP port protected by a secret token (kept in
  `%LOCALAPPDATA%\tfx\run`) instead of a Unix socket. Everything else about it is identical;
  `TFX_TRANSPORT=tcp` forces this mode on other systems too.
* **Paths**: `cd C:\Users\me\Downloads` and `\\server\share` work as typed. A backslash only escapes
  `' " $ # ;` and a space, so quote paths containing spaces.
* **`shell` lines run in `cmd.exe`**: `ls`, `;` and friends do not exist there (use `dir`, `&`, or a
  `.py` script). `$NAME`, `$SEL`, `$CWD` still expand, quoted for cmd.
* Symlinks need Developer Mode or an elevated prompt; `chmod` only toggles the read-only flag;
  files with the Windows *hidden* attribute count as hidden, like dotfiles.
* Unicode symbols are used in **Windows Terminal**; the legacy console gets ASCII symbols
  (`--unicode` / `--ascii` override). `edit` defaults to Notepad and `view` to `more` unless
  `$EDITOR` / `$PAGER` say otherwise.
* Config is `%APPDATA%\tfx\init.tfx`; trash, bookmarks and `crash.log` live in `%LOCALAPPDATA%\tfx`.

*Status: Windows support arrived in 1.1. The Windows-specific rules are unit-tested by simulation on
Linux, and the curses calls it relies on were checked against what `windows-curses` 2.4.2 exports,
but it has not been run on a real Windows console by its author. If something breaks, the message and
`crash.log` tell us what.*

## Live feedback

| Colour | Meaning |   | Where | What it shows |
|---|---|---|---|---|
| green | created / appeared on disk |   | header | the path (flashes on a directory change) and the script badge ▶ ❚❚ ✓ ✗ |
| cyan | copied |   | columns | parent · current (cursor ▸, selection ●) · preview |
| yellow | moved |   | live panel | script source with the running line, then a transcript (`` ` `` moves it right / hides it) |
| magenta | renamed |   | status line | the announcement `▸ delete 3 items`, results, errors, progress |
| red | deleted (or *about to be*) |   | | |
| blue / white | information, spotlight (`highlight`) |   | | |

**Announce → apply → settle.** While a script plays with a step delay (`--delay`, default 0.5 s),
an action's targets are shown *armed* (coloured and underlined) for a moment, then the action runs,
the result flashes, and the colour fades over ~2 s. Keystrokes you type yourself apply immediately
and flash the result. **Files that change outside the explorer** (a build, another terminal) are
noticed within half a second and flash green (new) or blue (changed). Long operations show progress,
and **Esc cancels** them (a cancelled copy leaves no half-written file; a cancelled shell command
kills its whole process tree).

While a script runs: **Space** pause/resume · **Esc** abort · **[** / **]** slower/faster ·
**`** move the panel. Other keys are ignored so you cannot disturb the script.

## Keys

| | |
|---|---|
| move | `j` `k` `↑` `↓` · `g` `G` top/bottom · `PgUp` `PgDn` `^U` `^D` |
| folders | `h` `←` `⌫` parent · `l` `→` `⏎` enter/open · `H` `L` history back/forward · `~` home |
| select | `Space` mark+next · `a` all · `i` invert · `Esc` clear (also clears search/filter) |
| files | `y` copy · `x` cut · `p` paste · `d` delete → trash · `D` delete forever (asks) · `u` undo · `^R` redo |
| create | `r` rename · `R` regex rename · `m` new folder · `t` new file |
| find | `/` incremental search · `n` `N` next/prev · `F` live filter |
| view | `o` next sort key · `O` reverse · `.` hidden · `P` preview · `z` details · `` ` `` live panel |
| other | `I` info · `e` edit (`$EDITOR`) · `v` view (`$PAGER`) · `!` shell · `:` command line · `?` help · `q` quit |
| tabs | `Tab` `Shift-Tab` switch · `^T` new · `^W` close |

The `:` prompt runs any command (Tab completes names and paths, ↑ recalls history); every key above is
just a binding for a command (`map` rebinds, see below).

## Automation

There are four ways in, all running the same commands (95 of them, listed at the end):

### 1. `.tfx` scripts

One command per line; `#` comments; `;` separates statements on one line.

```bash
# tidy.tfx   -   tfx run tidy.tfx --cd ~/Downloads
set DEST Images
for ext in jpg png gif
  if exists *.$ext
    if missing $DEST
      mkdir $DEST
    end
    select *.$ext
    cut
    paste $DEST            # paste takes a destination, no cd needed
  end
end
assert exists $DEST
echo "moved $COUNT items into $DEST"
```

| Statement | Meaning |
|---|---|
| `set NAME value…` · `unset NAME` · `incr NAME [N]` | variables (`set` accepts `NAME=value` too) |
| `for NAME in ITEMS… … end` | globs (`*.txt`) expand to the names in the current folder; other words are literal |
| `repeat N … end` · `while COND … end` · `break` · `continue` | loops (`while` stops after 10 000 turns) |
| `if COND … elif COND … else … end` | branching |
| `try COMMAND` | run it, ignore a failure |
| `wait SECONDS` · `waitfor COND [--timeout=10]` · `pause [text]` | timing; `waitfor` polls, `pause` waits for Space |
| `assert COND` | fail the script unless true |
| `include FILE` · `exit` | run another `.tfx` in place (path relative to the script) · stop successfully |

**Conditions:** `exists P` · `missing P` (globs allowed) · `dir P` · `file P` · `link P` · `empty [P]` ·
`selected` · `clipboard` · `match GLOB VALUE` · `A == B` `!=` `<` `<=` `>` `>=` (numeric when both are
numbers) · `not COND` · `true` / `false`.

**Variables:** `$CWD $HOME $PARENT $NAME` (entry under the cursor) `$CURSOR` (its full path) `$SEL`
(selection as quoted names) `$SELECTED` (how many) `$COUNT $INDEX $TAB $CLIP` `$TODAY` (2026-12-05)
`$NOW` (2026-12-05_14-30-00) `$LAST` (previous command's result; lists become one line per item) · your own · environment variables · `${X:-default}` ·
`--var NAME=VALUE` on the command line. Quoting is shell-like: `'…'` is literal, `"…"` expands,
`\$` is a literal dollar. An undefined `$VAR` is an error, never a silent empty string.

**Shell lines** hand the rest of the line to `sh` untouched (so `;`, `|`, `&&` just work):
`shell for f in *.log; do gzip "$f"; done`. tfx's own variables (`$NAME`, `$SEL`, `$CWD`, …) are
inserted *shell-quoted*, names tfx does not know are left for the shell, and `TFX_CWD`, `TFX_FILE`,
`TFX_SELECTED`, `TFX_SOCKET` are exported. Output lands in the log and in `$LAST`.

**Errors stop the script** at the failing line (`option on_error continue` changes that, `try` is
per line). `tfx check script.tfx` finds typos before you run anything: unknown commands (with a
"did you mean…?"), bad quoting, undefined variables.

### 2. Python scripts

`tfx run script.py` — plain Python with an `fx` object; every command is a method and keyword
arguments become `--flags`:

```python
import os
fx.sort("size", reverse=True)
big = [n for n in fx.entries if os.path.isfile(os.path.join(fx.cwd, n))][:3]
for name in big:
    fx.focus(name)
    fx.highlight(name, kind="focus", ttl=1.5)
    fx.mark()
fx.compress("biggest.zip")          # acts on the selection
fx.say(f"zipped {fx.size(bytes=True):,} bytes")
```

`fx.run("cd ..; focus x")` runs a line; `fx.cwd`, `fx.cursor`, `fx.selected`, `fx.entries`, `fx.state()`
read the live explorer. Failures raise `tfx.CommandError` (catch it if you want). Aborting a run
(Esc) cannot be swallowed by `except Exception`. The panel follows your Python source lines too.

### 3. Remote control — drive a running explorer from anywhere

Every interactive explorer listens on a private Unix socket (`/tmp/tfx-<uid>/<pid>.sock`, mode 0600
inside a 0700 directory; if that directory is not private, remote control is switched off with a warning;
on Windows a loopback TCP port plus secret token is used instead). In another terminal,
a shell script, or cron:

```bash
tfx ctl --list                          # running explorers
tfx ctl cd ~/Downloads                  # one command, exact arguments (no re-quoting surprises)
tfx ctl select '*.log'                  # prints the result (here: how many matched)
tfx ctl -e 'mkdir old; cut; paste old'  # several statements; or  -s script.tfx  for a file
tfx ctl --state                         # JSON: cwd, cursor, selected, entries, clipboard, options…
tfx ctl --no-live shell 'ls | wc -l'    # skip the highlight/delay playback
tfx ctl --pid 1234 …                    # pick one when several are running
```

Exit status: **0** ok · **1** the command or script failed (message and line on stderr) · **2** no
explorer / bad usage — so shell logic just works. Inside the explorer's own `shell` command,
`TFX_SOCKET` is set, so `tfx ctl` finds the right instance. Requests run one at a time, in order, and
are visible live. [`examples/remote_control.sh`](examples/remote_control.sh) shows a complete script.
`tfx serve [DIR]` starts a *headless* explorer that only listens (handy for CI and tests).
The wire format is one JSON line each way (`{"op": "cmd", "argv": […]}`, `"script"`, `"state"`,
`"ping"`, `"quit"`; see `tfx/remote.py`).

### 4. Headless / CI

```bash
tfx run build.tfx --headless --cd ~/proj     # prints every step, exit 0 / 1 (2 = could not start)
tfx run build.tfx --headless --delay 0.2     # pace it if you like
tfx check build.tfx --var DEST=out           # lint only
```

### Configuration

`~/.config/tfx/init.tfx` (Windows: `%APPDATA%\tfx\init.tfx`, or the file named by `$TFX_CONFIG`) runs at startup, same language:

```bash
option panel right                  # live panel beside the files on wide terminals
map f2 @rename                      # keys: j G space enter esc tab shift-tab f1…f12 ctrl-x …
map ctrl-g shell git status --short
try bookmark dl ~/Downloads         # `try`: a missing folder must not stop the rest
```

`@rename @mkdir @touch @search @filter @purge @info @help @cmd @shell` trigger the built-in prompts.
State lives in `$TFX_HOME` (default `~/.local/share/tfx`): the trash, `bookmarks.json`, `crash.log`.

| Option (`option NAME VALUE`) | Default | Effect |
|---|---|---|
| `conflict` | `rename` | paste onto an existing name: `rename` ("a (1).txt"), `overwrite` (old one goes to the trash), `skip` |
| `on_error` | `stop` | `continue` keeps a script going after a failed command |
| `delay` | `0` (0.5 in `tfx run`) | seconds per scripted step; also `delay SECONDS`, `[` `]` while playing |
| `live` | `on` | announce targets before acting |
| `trash` | `on` | `delete` moves to the trash (undoable); `off` makes `delete` permanent (needs `--force`) |
| `dirs_first` `preview` `details` `panel` `watch` | | folders first · preview column · size/date/mode columns · `bottom` `right` `off` · live refresh |
| `shell_timeout` | `60` | seconds before a `shell` command is killed |

## Safety

Automation is only pleasant if it cannot ruin your day.

* **`delete` goes to a private trash and is undoable**; so are copy, paste, move, rename, bulk
  rename, mkdir, touch, symlink, duplicate, chmod, compress, extract and restore (`undo`, `redo`,
  `journal`; 200 steps). `trash_list` / `restore` reach back into earlier sessions.
* Anything irreversible must be spelled out: `delete --permanent --force`, `empty_trash --force`
  (the `D` key asks first). `/`, your home folder and tfx's own state folder are never deletable.
* Paste never overwrites unless you ask (`--conflict=overwrite` still trashes the old file first).
* Archive extraction refuses entries that would escape the target folder, and skips device files.
* A script stops at its first error, and `tfx check` catches typos beforehand.
* Terminal safety: control characters and undecodable bytes in file names are shown as `?`; FIFOs
  and sockets are never opened for preview or copy.

## How it is built

| File | Role |
|---|---|
| `tfx/core.py` | explorer state (tabs, listing, selection, clipboard), highlights, undo journal, command registry, change watcher |
| `tfx/commands.py` | the 95 commands |
| `tfx/script.py` | `.tfx` parser and `Runner` (pause/abort/speed, announce→apply cycle), the Python `fx` API, `check` |
| `tfx/ui.py` | curses front-end (columns, flash styles, live panel, prompts, overlays) |
| `tfx/remote.py` | socket server inside the explorer + the `tfx ctl` client |
| `tfx/fsops.py` | copy/move with progress and cancel, trash, archives with path-traversal protection |
| `tfx/util.py` · `cli.py` · `demo.py` | tokenizer & helpers · command line · sandbox and guided tour |

**One thread owns all state.** The UI thread (or the main thread when headless) executes every
command; scripts, the Python API and the remote server run on their own threads and hand each step
to it (`Explorer.call`). That is why a script can never race the screen, why keystrokes and scripts
cannot corrupt each other, and why the curses code needs no locks. Embedding is two lines:
`ex = Explorer(path); Runner(ex, parse(text), live=False, panel=False).run()`.

## Tests

```bash
python3 -m unittest discover -s tests -v     # 97 headless tests: commands, scripting, Python API, remote (both transports), CLI, examples, Windows rules
pip install pyte && python3 -m unittest tests.smoke_tui -v   # 10 end-to-end tests of the real UI in a pseudo-terminal
```

`tests/test_examples.py` executes every file in `examples/`, so the examples cannot rot. Tests that need POSIX
tools (`sh`, `chmod` bits, `/proc`, Unix sockets) skip themselves on Windows.

## Notes & limits

* Linux, macOS, WSL, and Windows (see above; the least-tested platform).
* Needs a 36×8 terminal at least. Terminals that cannot show Unicode (plain `C` locale, legacy Windows
  console) get ASCII symbols, with `?` for characters they cannot display; `--ascii` / `--unicode` override.
* Preview shows text, a hex dump for binaries, and archive listings; no images. No mouse support.
* Directories with ~20 000 entries list and sort in about 0.1 s. Live refresh compares everything in
  folders under 4 000 entries; larger ones are re-read only when files are added, removed or renamed.
* `open` uses `xdg-open`/`open` when a desktop is available and falls back to your editor.
* A crash inside the UI is written to `$TFX_HOME/crash.log` and shown in the status line; the explorer keeps running.

## All commands

Generated from the registry with `python3 -m tfx commands --md`. Flags go anywhere after the
command (`--reverse`, `--force`, `--conflict=skip`); `tfx ctl` and `fx.…()` pass them the same way.

### Navigate

| Command | What it does |
|---|---|
| `back` | Go back in directory history. |
| `bookmark NAME [PATH]` | Save a bookmark (default: current directory). |
| `bookmarks` | List bookmarks. |
| `cd [PATH\|-]` | Change directory (no argument: home, '-': previous). *(alias: chdir)* |
| `enter` | Enter the folder under the cursor, or open the file. |
| `forward` | Go forward in directory history. |
| `home` | Go to your home directory. |
| `jump NAME` | Go to a bookmark. *(alias: go)* |
| `parent` | Go up one directory (lands on the folder you came from). *(alias: ..)* |
| `pwd` | Print the current directory. |
| `refresh` | Re-read the directory from disk. *(alias: reload)* |
| `reveal PATH` | Go to a path's folder and put the cursor on it. |
| `root` | Go to the filesystem root. |
| `unbookmark NAME` | Remove a bookmark. |

### Cursor

| Command | What it does |
|---|---|
| `bottom` | Jump to the last entry. |
| `cursor N` | Put the cursor on entry number N (1 = first). |
| `down [N]` | Move the cursor down. *(alias: j)* |
| `focus NAME` | Put the cursor on an entry by exact name, glob or prefix. *(alias: goto)* |
| `pagedown` | Move down one page. |
| `pageup` | Move up one page. |
| `top` | Jump to the first entry. |
| `up [N]` | Move the cursor up. *(alias: k)* |

### Selection

| Command | What it does |
|---|---|
| `invert` | Invert the selection among visible entries. |
| `mark [--down]` | Toggle the selection of the entry under the cursor. *(alias: toggle)* |
| `select PATTERN... [--re] [--dirs\|--files]` | Add matching entries to the selection. |
| `select_all` | Select every visible entry. |
| `select_none` | Clear the selection. *(alias: clear)* |
| `unselect PATTERN... [--re]` | Remove matching entries from the selection. *(alias: deselect)* |

### Files & clipboard

| Command | What it does |
|---|---|
| `chmod MODE [TARGET...] [--recursive]` | Change permissions: octal (755) or symbolic (+x, u+rw,go-w). |
| `clipboard [clear]` | Show or clear the clipboard. |
| `compress ARCHIVE [TARGET...]` | Pack targets into .zip / .tar / .tar.gz / .tar.bz2 / .tar.xz. *(alias: zip)* |
| `copy [TARGET...]` | Copy targets to the clipboard (selection, else the cursor entry). *(alias: yank)* |
| `cut [TARGET...]` | Mark targets to be moved on the next paste. *(alias: move)* |
| `delete [TARGET...] [--permanent --force]` | Move targets to the trash (undo with 'undo'). *(alias: rm, del)* |
| `empty_trash --force` | Permanently remove everything in the trash. |
| `extract [ARCHIVE...] [--here] [--to=DIR]` | Unpack archives into a new folder next to them. *(alias: unzip)* |
| `journal` | Show the undo history, newest first. |
| `paste [DEST] [--conflict=rename\|overwrite\|skip]` | Paste the clipboard here (or into DEST). *(alias: put)* |
| `redo [N]` | Redo what was undone. |
| `restore [NAME\|ID]` | Restore the most recent (or named) item from the trash. |
| `trash_list` | List items in the trash. |
| `undo [N]` | Undo the last file operation(s). *(alias: u)* |

### Create & rename

| Command | What it does |
|---|---|
| `bulk_rename PATTERN REPLACEMENT [--all]` | Regex-rename the selection (or every visible entry with --all). *(alias: rename_re)* |
| `duplicate [TARGET...] [--as=NAME]` | Copy entries next to themselves. *(alias: dup)* |
| `mkdir NAME...` | Create folders (nested paths allowed). *(alias: md)* |
| `rename [OLD] NEW` | Rename the entry under the cursor (or OLD). *(alias: ren)* |
| `rename_seq TEMPLATE [--start=1]` | Rename targets from a template: {n:03d} {stem} {ext} {name}. |
| `symlink LINK [TARGET] [--relative]` | Create a symbolic link (target defaults to the cursor entry). *(alias: ln)* |
| `touch NAME...` | Create empty files (existing files get a fresh timestamp). *(alias: new)* |

### View

| Command | What it does |
|---|---|
| `delay SECONDS` | Seconds per scripted step (live playback speed). |
| `details [on\|off]` | Toggle size/date/permission columns. |
| `filter [TEXT\|GLOB]` | Show only matching entries (no argument: clear). |
| `hidden [on\|off]` | Show or hide dotfiles (no argument: toggle). *(alias: dotfiles)* |
| `next` | Jump to the next search match. *(alias: search_next)* |
| `option [KEY [VALUE]]` | Show or set an option (conflict, delay, live, trash, on_error, ...). |
| `panel [bottom\|right\|off]` | Move or hide the live script/log panel (no argument: cycle). |
| `prev` | Jump to the previous search match. *(alias: search_prev)* |
| `preview [on\|off]` | Toggle the preview column. |
| `reverse` | Reverse the sort order. |
| `search [TEXT\|GLOB]` | Highlight matches and jump to the first one (no argument: clear). *(alias: find_name)* |
| `sort [KEY] [--reverse]` | Sort by name, size, mtime, ext or type (no KEY: next key). |

### Inspect

| Command | What it does |
|---|---|
| `find PATTERN [--limit=500]` | Search below the current directory by name (glob or text). |
| `hash [ALGO] [TARGET...]` | Checksum files (sha256 by default; md5, sha1, ...). |
| `info [TARGET]` | Show details about the entry under the cursor. *(alias: stat)* |
| `size [TARGET...] [--bytes]` | Total size of the targets (folders recursively). *(alias: du)* |

### Open & run

| Command | What it does |
|---|---|
| `edit [TARGET...]` | Edit in $VISUAL / $EDITOR. *(alias: e)* |
| `open [TARGET]` | Open with the default application (folders: enter). |
| `pager [TARGET]` | View a file in $PAGER (less). *(alias: view)* |
| `shell COMMAND...` | Run a shell command here. $NAME $SEL $CWD $CURSOR expand to quoted values. *(alias: sh, !)* |

### Tabs

| Command | What it does |
|---|---|
| `tab N` | Switch to tab number N. |
| `tab_close` | Close the current tab. *(alias: tabclose)* |
| `tab_new [PATH]` | Open a new tab (default: same directory). *(alias: tabnew)* |
| `tab_next` | Switch to the next tab. |
| `tab_prev` | Switch to the previous tab. |

### Scripting

| Command | What it does |
|---|---|
| `assert CONDITION...` | Fail unless true: exists P · missing P · dir P · file P · selected · A == B ... |
| `break` | Leave the innermost loop. |
| `continue` | Skip to the next loop iteration. |
| `echo TEXT...` | Show a message in the status bar and log. *(alias: say)* |
| `exit` | End the script successfully. *(alias: return)* |
| `highlight [PATTERN...] [--kind=info] [--ttl=2]` | Spotlight entries (a visual cue; changes nothing). *(alias: spotlight)* |
| `include SCRIPT` | Run another .tfx script in place. |
| `incr NAME [N]` | Add N (default 1) to a numeric variable. |
| `pause [MESSAGE]` | Stop until you press Space (interactive runs only). |
| `set NAME VALUE...` | Set a script variable: set DEST ~/Backup  (use as $DEST). |
| `source SCRIPT` | Run a script file (.tfx or .py) with live playback. *(alias: run)* |
| `unset NAME` | Remove a script variable. |
| `wait SECONDS` | Pause the script (live playback keeps running). *(alias: sleep)* |
| `waitfor CONDITION... [--timeout=10]` | Wait until e.g. 'exists build.log' becomes true. |

### Other

| Command | What it does |
|---|---|
| `commands` | List every command name. |
| `help [COMMAND]` | List commands, or explain one. *(alias: ?)* |
| `log [N]` | Show the last N log lines. |
| `map KEY COMMAND...` | Bind a key (j, ctrl-g, f5, space, ...) to a command line. |
| `quit` | Leave the explorer. *(alias: q)* |
| `state` | Dump the explorer state (cwd, cursor, selection, ...). |
| `unmap KEY` | Remove a custom key binding. |
