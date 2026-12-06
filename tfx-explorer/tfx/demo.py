"""`tfx demo`: a throw-away sandbox plus a guided tour driven entirely by an automation script."""
from __future__ import annotations

import os
import random
import time
import zipfile

DEMO_SCRIPT = r'''# tfx demo - a guided tour, driven entirely by this script.
# The explorer you are watching is real; every line below is a command it runs.
# Controls:  Space pause/resume   Esc abort   [ ] slower/faster   ` move the panel

echo "Hello! This explorer is being driven by an automation script."
cd $ROOT/Downloads
sort mtime --reverse
sort name

# -- 1. look around -----------------------------------------------------------
highlight *.pdf --kind=info
search photo
next
search
filter log
filter
hidden on
hidden off

# -- 2. tidy up: group the mess by type ---------------------------------------
mkdir Images Docs Audio Logs
select *.jpg *.png
cut
cd Images
paste
parent
select *.pdf *.txt *.md *.csv
cut
cd Docs
paste
parent
focus song.mp3
cut
cd Audio
paste
parent
select build-*.log
cut
cd Logs
paste

# -- 3. rename in bulk, then pack the logs -------------------------------------
select_all
bulk_rename 'build-(\d+)\.log' 'ci_run_\1.log'
select_all
compress ci_logs.tar.gz
select_none
focus ci_logs.tar.gz
info
extract
cd ci_logs
parent
parent

# -- 4. safe deletes: everything goes to the trash, so undo is always there -----
select *.tmp
delete
wait 0.8
undo
select_none

# -- 5. unpack, tweak, link ----------------------------------------------------
focus setup.zip
extract
focus script.py
chmod +x
duplicate
rename script.py cleanup.py
try symlink latest-report Docs/report-2024.pdf     # (Windows needs a privilege for links; try = carry on)

# -- 6. clipboard across folders, conflict handling ------------------------------
cd Docs
focus notes.txt
copy
cd ..
paste
paste
sort size --reverse

# -- 7. scripts can branch and loop -----------------------------------------------
if exists Docs/todo.md
  echo "todo.md is in Docs"
else
  echo "todo.md is missing?!"
end
cd Images
for f in *.jpg
  focus $f
  highlight $f --kind=focus --ttl=1
end
cd $ROOT
assert exists Downloads/Images/sunset.png
echo "Done - press q to quit, or explore. Every step above was undoable (u)."
'''


def _blob(rnd: random.Random, n: int) -> bytes:
    return rnd.getrandbits(8 * n).to_bytes(n, "little")


def build_sandbox(root: str) -> None:
    """A realistic messy Downloads folder plus a couple of project directories."""
    rnd = random.Random(7)
    now = time.time()

    def put(rel: str, data, age_hours: float = 0.0) -> None:
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode())
        t = now - age_hours * 3600
        os.utime(p, (t, t))

    d = "Downloads/"
    put(d + "report-2024.pdf", b"%PDF-1.4\n" + _blob(rnd, 48_000), 30)
    put(d + "invoice_march.pdf", b"%PDF-1.4\n" + _blob(rnd, 22_000), 200)
    put(d + "photo1.jpg", b"\xff\xd8\xff\xe0" + _blob(rnd, 180_000), 5)
    put(d + "photo2.jpg", b"\xff\xd8\xff\xe0" + _blob(rnd, 95_000), 6)
    put(d + "sunset.png", b"\x89PNG\r\n\x1a\n" + _blob(rnd, 240_000), 52)
    put(d + "notes.txt", "Meeting notes\n=============\n- ship the explorer\n- write the docs\n- celebrate\n", 3)
    put(d + "todo.md", "# TODO\n\n- [x] scripts\n- [x] live feedback\n- [ ] world domination\n", 8)
    put(d + "data.csv", "id,name,score\n" + "\n".join(f"{i},user{i},{rnd.randint(10, 99)}" for i in range(1, 60)) + "\n", 90)
    put(d + "script.py", "#!/usr/bin/env python3\nprint('hello from script.py')\n", 12)
    put(d + "song.mp3", b"ID3" + _blob(rnd, 300_000), 400)
    for i in (1, 2, 3):
        put(d + f"build-{i}.log", "\n".join(f"[{i}] step {n}: ok" for n in range(1, 25)) + "\n", 20 - i)
    put(d + ".secrets.env", "TOKEN=demo\n", 50)
    put(d + "tmp_a.tmp", b"", 1)
    put(d + "tmp_b.tmp", b"", 2)
    zpath = os.path.join(root, d + "setup.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("setup/install.sh", "#!/bin/sh\necho installing\n")
        z.writestr("setup/config.ini", "[main]\nmode = demo\n")
        z.writestr("setup/README", "Unpacked by tfx.\n")
    os.utime(zpath, (now - 100 * 3600,) * 2)
    put("Projects/app/main.py", "from utils import greet\n\nprint(greet('tfx'))\n", 40)
    put("Projects/app/utils.py", "def greet(name):\n    return f'hello {name}'\n", 41)
    put("Projects/app/README.md", "# app\n\nA tiny demo project.\n", 42)
    put("Projects/site/index.html", "<!doctype html>\n<title>demo</title>\n<h1>hello</h1>\n", 60)
    put("Projects/site/style.css", "h1 { color: teal; }\n", 61)
    put("Documents/draft.txt", "first draft\n", 300)
    put("Documents/final.txt", "final version\n", 100)
