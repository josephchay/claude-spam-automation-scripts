# Changelog

## 1.1.0

**Windows support**
- A missing `curses` (the usual first failure on Windows) now prints the exact fix — `py -m pip install windows-curses` —
  instead of a traceback; so does running without a real terminal (with the Git Bash `winpty` hint).
- Remote control falls back to a loopback TCP port with a secret token where Unix sockets do not exist.
- Backslash paths (`C:\Users\me`, `\\server\share`) survive the script tokenizer; values inserted into `shell`
  lines are quoted for `cmd.exe`; path comparison ignores case; the Windows *hidden* attribute is honoured.
- Per-user config/state folders (`%APPDATA%`, `%LOCALAPPDATA%`), Notepad/`more` as default editor/pager,
  `taskkill` to cancel a shell command's whole process tree, `winpty`-aware messages.
- Curses compatibility: guards for features PDCurses may lack (`raw`, `use_default_colors`, `get_wch`),
  `resize_term` handling, bright-black "dim" text.

**Fixes (all platforms)**
- Drawing no longer crashes on file names a terminal cannot encode; the plain `C` locale gets ASCII symbols
  and `?` instead of garbled output (the terminal's real codeset is now detected, not Python's default).
- `shell` lines no longer swallow `%d`/`%f` (so `date +%d` works) and leave unknown `$names` to the shell;
  `$NAME` / `$SEL` are inserted quoted. `map`, `echo` and `shell` keep `--flags` in their free text.
- Scripts see files created outside the explorer moments earlier; `waitfor` flashes arriving files.
- Esc cancels a long `shell` command and kills everything it started.
- Fixed a lost-redraw race that could leave a stale status/badge while a script was paused.

**New**: `$TODAY`, `$NOW`, `--unicode`; the demo's symlink step no longer stops the tour where links are not allowed.

## 1.0.0
First release: explorer, `.tfx` scripts, Python `fx` API, remote control, live feedback, demo.
