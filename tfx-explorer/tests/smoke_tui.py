"""End-to-end test of the real curses UI inside a pseudo-terminal.

    pip install pyte
    python -m unittest tests.smoke_tui -v

Assertions stick to text and colours of regions that terminal emulators render reliably.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))

try:
    from tui_harness import Term
    HAVE_PYTE = True
except ImportError:  # pragma: no cover
    HAVE_PYTE = False


@unittest.skipUnless(HAVE_PYTE and sys.platform != "win32", "needs `pip install pyte` and a POSIX pty")
class TuiSmoke(unittest.TestCase):
    ROWS, COLS = 28, 110

    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="tfx-ui-"))
        self.work = os.path.join(self.root, "work")
        os.makedirs(os.path.join(self.work, "src"))
        os.makedirs(os.path.join(self.work, "docs"))
        for rel, text in {"src/main.py": "print('hi')\n", "README.md": "# readme\n", "docs/a.txt": "notes\n"}.items():
            with open(os.path.join(self.work, rel), "w") as f:
                f.write(text)
        self.env = {"TFX_HOME": os.path.join(self.root, "state"), "TFX_RUNTIME": os.path.join(self.root, "run")}
        os.makedirs(self.env["TFX_RUNTIME"], mode=0o700)
        self.terms = []

    def tearDown(self):
        for t in self.terms:
            t.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def start(self, *args, **kw):
        t = Term(list(args), rows=self.ROWS, cols=self.COLS, env=self.env, **kw)
        self.terms.append(t)
        return t

    def status(self, t):
        return t.row(self.ROWS - 1).strip()

    def crash_log(self):
        p = os.path.join(self.env["TFX_HOME"], "crash.log")
        return open(p).read() if os.path.exists(p) else ""

    # ── tests ──
    def test_navigate_and_quit(self):
        t = self.start("--no-remote", self.work)
        self.assertTrue(t.wait_for("README.md", 8))
        self.assertIn(self.work, t.row(0))
        y, x = t.find("docs/")
        cell = t.cell(y, x)
        self.assertTrue(cell.reverse and cell.bold, "cursor row is highlighted")
        t.send("j"); t.send("l")
        self.assertTrue(t.wait_for(os.path.join(self.work, "src"), 3))
        t.send("h")
        self.assertTrue(t.wait_for(self.work + " ", 3) or self.work in t.row(0))
        t.send("q", 0.3)
        self.assertFalse(t.alive())
        self.assertEqual(self.crash_log(), "")

    def test_create_flash_fade_undo(self):
        t = self.start("--no-remote", self.work)
        t.wait_for("README.md", 8)
        t.send("m"); t.send("newdir"); t.send("\r", 0.12)
        y, x = t.find("newdir/")
        c = t.cell(y, x + 1)
        self.assertEqual((c.bg, c.fg), ("green", "black"), "fresh items flash green")
        t.pump(3.0)
        y, x = t.find("newdir/")
        self.assertEqual(t.cell(y, x + 1).bg, "default", "the highlight fades away")
        self.assertTrue(os.path.isdir(os.path.join(self.work, "newdir")))
        t.send("u", 0.4)
        self.assertFalse(os.path.exists(os.path.join(self.work, "newdir")))
        self.assertIn("Undid", self.status(t))

    def test_command_prompt_completion_and_hints(self):
        t = self.start("--no-remote", self.work)
        t.wait_for("README.md", 8)
        t.send(":"); t.send("cd s"); t.send("\t")
        self.assertIn("cd src/", self.status(t))
        t.send("\r", 0.4)
        self.assertIn(os.path.join(self.work, "src"), t.row(0))
        t.send(":"); t.send("selct *.py"); t.send("\r", 0.4)
        self.assertIn("did you mean 'select'", self.status(t))

    def test_help_overlay_search_and_info(self):
        t = self.start("--no-remote", self.work)
        t.wait_for("README.md", 8)
        t.send("?", 0.4)
        self.assertIn("Keys", t.text())
        t.send("\x1b", 0.3)
        self.assertNotIn("Keys", t.text())
        t.send("/"); t.send("read", 0.3)
        y = [i for i, l in enumerate(t.screen.display) if "README.md" in l][0]
        self.assertIn("▸", t.row(y), "incremental search moves the cursor onto the match")
        t.send("\r"); t.send("I", 0.4)
        self.assertIn("Size", t.text())
        t.send("\x1b", 0.2)

    def test_scripted_delete_is_armed_then_applied_and_pause_updates_the_header(self):
        for n in ("a.txt", "b.txt"):
            with open(os.path.join(self.work, n), "w") as f:
                f.write(n)
        arm = os.path.join(self.root, "arm.tfx")
        with open(arm, "w") as f:
            f.write("select a.txt b.txt\ndelete\nwait 0.5\nundo\npause look around\necho resumed\n")
        t = self.start("run", arm, "--delay", "1.2", "--cd", self.work, "--no-remote")
        self.assertTrue(t.wait_for("▸ delete 2 items", 10), "targets are announced first")   # status bar text
        t.pump(0.05)
        def in_list(name):  # current column only: the preview column and the live panel also mention names
            for y in range(1, 15):
                x = t.row(y)[:70].find(name, 23)
                if x >= 0:
                    return y, x
            self.fail(f"{name} not found in the file list")
        y, x = in_list("a.txt")
        c = t.cell(y, x + 4)
        self.assertEqual((c.bg, c.underscore), ("red", True), "armed targets are red + underlined")
        y, x = in_list("README.md")
        self.assertEqual(t.cell(y, x + 4).underscore, False, "untouched files stay plain")
        self.assertTrue(t.wait_for("Deleted 2 items", 6))
        self.assertFalse(os.path.exists(os.path.join(self.work, "a.txt")), "the action ran after the announcement")
        self.assertTrue(t.wait_for("▸ pause look around", 20), "transcript line, not the source line")
        t.pump(0.8)
        self.assertIn("❚❚", t.row(0), "a scripted pause shows in the header")
        self.assertIn("look around", self.status(t))
        t.send(" ", 0.6)
        self.assertTrue(t.wait_for("▸ echo resumed", 6))
        self.assertTrue(os.path.exists(os.path.join(self.work, "a.txt")), "undo brought the files back")
        t.send("q", 0.3)
        self.assertEqual(self.crash_log(), "")

    def test_space_pauses_and_escape_aborts(self):
        script = os.path.join(self.root, "slow.tfx")
        with open(script, "w") as f:
            f.write("mkdir one\nwait 30\nmkdir never\n")
        t = self.start("run", script, "--delay", "0.1", "--cd", self.work, "--no-remote")
        self.assertTrue(t.wait_for("▸ wait", 10))
        t.send(" ", 0.4)
        self.assertIn("paused", t.text())
        t.send(" ", 0.3)
        t.send("\x1b", 0.8)
        self.assertIn("aborted", t.row(0))
        self.assertFalse(os.path.exists(os.path.join(self.work, "never")))
        t.send("q", 0.3)

    def test_remote_control_drives_the_live_ui(self):
        t = self.start(self.work)
        t.wait_for("README.md", 8)
        env = dict(os.environ, PYTHONPATH=ROOT, **self.env)
        env.pop("TFX_SOCKET", None)

        def ctl(*args):
            r = subprocess.run([sys.executable, "-m", "tfx", "ctl", *args], capture_output=True, text=True, env=env, timeout=30)
            return r.returncode, (r.stdout + r.stderr).strip()

        self.assertEqual(ctl("cd", "docs")[0], 0)
        t.pump(0.4)
        self.assertIn(os.path.join(self.work, "docs"), t.row(0))
        self.assertEqual(ctl("select", "*.txt"), (0, "1"))
        state = json.loads(ctl("--state")[1])
        self.assertEqual((state["selected"], state["cwd"]), (["a.txt"], os.path.join(self.work, "docs")))
        rc, out = ctl("-e", "mkdir made_remotely; assert exists made_remotely")
        self.assertEqual(rc, 0, out)
        t.pump(0.3)
        self.assertIsNotNone(t.find("made_remotely"))
        rc, out = ctl("-e", "assert exists nope")
        self.assertEqual(rc, 1)
        self.assertIn("(line 1)", out)
        self.assertEqual(ctl("quit")[0], 0)
        t.pump(0.5)
        self.assertFalse(t.alive())
        self.assertFalse([f for f in os.listdir(self.env["TFX_RUNTIME"]) if f.endswith(".sock")])

    def test_escape_cancels_a_long_shell_command(self):
        t = self.start("--no-remote", self.work)
        t.wait_for("README.md", 8)
        t.send(":"); t.send("shell sleep 40"); t.send("\r", 0.7)
        self.assertIn("Esc cancels", self.status(t))
        t0 = time.time()
        os.write(t.fd, b"\x1b")
        self.assertTrue(t.wait_for("cancelled", 4))
        self.assertLess(time.time() - t0, 3)
        t.send("j"); t.send("q", 0.3)
        self.assertFalse(t.alive(), "the UI is responsive again and quits")

    def test_resize_survives_tiny_terminals(self):
        t = self.start("--no-remote", self.work)
        t.wait_for("README.md", 8)
        t.resize(6, 28)
        self.assertIn("too small", t.text())
        t.resize(self.ROWS, self.COLS)
        self.assertTrue(t.wait_for("README.md", 3))
        t.send("q", 0.3)
        self.assertEqual(self.crash_log(), "")

    def test_demo_plays_to_the_end(self):
        t = self.start("demo", "--delay", "0.04")
        self.assertTrue(t.wait_for("✓ demo.tfx", 60), "the guided tour finishes without errors")
        self.assertIn("Done - press q", t.text())
        t.send("q", 0.4)
        self.assertFalse(t.alive())


if __name__ == "__main__":
    unittest.main()
