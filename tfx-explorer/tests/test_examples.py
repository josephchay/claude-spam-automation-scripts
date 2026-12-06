"""Every shipped example must keep working: python -m unittest tests.test_examples -v"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EX = os.path.join(ROOT, "examples")
sys.path.insert(0, ROOT)

from tfx import Explorer, Runner, check_program, load_program  # noqa: E402


class ExampleBase(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="tfx-ex-"))
        self.work = os.path.join(self.root, "work")
        os.mkdir(self.work)
        self.ex = Explorer(self.work, state_dir=os.path.join(self.root, "state"))
        self.ex.interactive = False

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def touch(self, *names, size=0, base=None):
        for n in names:
            with open(os.path.join(base or self.work, n), "wb") as f:
                f.write(b"x" * size)

    def play(self, name, variables=None, ex=None):
        r = Runner(ex or self.ex, load_program(os.path.join(EX, name)), live=False, panel=False, variables=variables)
        r.run()
        self.assertTrue(r.ok, f"{name}: line {r.error_line}: {r.error}")
        return r

    def ls(self, sub=""):
        return sorted(os.listdir(os.path.join(self.work, sub)))


class TestExamples(ExampleBase):
    def test_all_tfx_examples_pass_the_static_check(self):
        scripts = glob.glob(os.path.join(EX, "*.tfx")) + glob.glob(os.path.join(EX, "lib", "*.tfx"))
        self.assertGreaterEqual(len(scripts), 6)
        for path in scripts:
            issues = check_program(load_program(path), extra_vars=("EXT", "DEST"))   # the lib file is `include`d with these set
            self.assertEqual(issues, [], f"{path}: {issues}")

    def test_organize_by_type_and_full_undo(self):
        files = ["a.jpg", "b.PNG", "c.pdf", "d.txt", "e.mp3", "f.zip", "g.unknown", "h.jpg"]
        self.touch(*files)
        os.mkdir(os.path.join(self.work, "keepme"))
        self.ex.reload_all()
        before = self.ls()
        self.play("organize_by_type.tfx")
        self.assertEqual(self.ls("Images"), ["a.jpg", "b.PNG", "h.jpg"])
        self.assertEqual(self.ls("Documents"), ["c.pdf", "d.txt"])
        self.assertEqual(self.ls("Audio"), ["e.mp3"])
        self.assertEqual(self.ls("Archives"), ["f.zip"])
        self.assertEqual(self.ls(), ["Archives", "Audio", "Documents", "Images", "g.unknown", "keepme"])
        while self.ex.undo_stack:                      # every move was journaled
            self.ex.run_line("undo")
        self.assertEqual(self.ls(), before)

    def test_backup_and_prune(self):
        self.touch("a.log", "b.log", "keep.txt", size=100)
        keep = os.path.join(self.root, "backups")
        self.play("backup_and_prune.tfx", variables={"KEEP": keep})
        archives = [n for n in self.ls() if n.startswith("logs-")]
        self.assertEqual(len(archives), 1)
        self.assertEqual(self.ls(), sorted(["keep.txt"] + archives))       # the logs themselves went to the trash
        self.assertEqual(os.listdir(keep), archives)
        with __import__("tarfile").open(os.path.join(self.work, archives[0])) as t:
            self.assertEqual(sorted(t.getnames()), ["a.log", "b.log"])
        self.ex.run_line("undo")                       # the logs come back from the trash
        self.assertIn("a.log", self.ls())

    def test_backup_with_nothing_to_do(self):
        self.touch("only.txt")
        r = self.play("backup_and_prune.tfx")
        self.assertEqual(r.state, "done")
        self.assertEqual(self.ls(), ["only.txt"])

    def test_bulk_rename_photos_ends_where_it_started(self):
        self.play("bulk_rename_photos.tfx")
        self.assertEqual(self.ls("photos-demo"), ["IMG_0001.JPG", "IMG_0002.JPG", "IMG_0003.JPG", "IMG_0004.JPG", "notes.TXT"])

    def test_watch_inbox_reacts_to_an_outside_change(self):
        threading.Timer(0.6, lambda: open(os.path.join(self.work, "go.txt"), "w").close()).start()
        t0 = time.time()
        self.play("watch_inbox.tfx")
        self.assertGreater(time.time() - t0, 0.5)
        self.assertEqual(self.ls("processed"), ["go.txt"])

    def test_python_api_demo(self):
        self.touch("small.txt", size=10)
        self.touch("big.bin", size=5000)
        self.touch("mid.bin", size=500)
        self.touch("tiny.bin", size=50)
        self.ex.reload_all()
        self.play("api_demo.py")
        with zipfile.ZipFile(os.path.join(self.work, "biggest.zip")) as z:
            self.assertEqual(sorted(z.namelist()), ["big.bin", "mid.bin", "tiny.bin"])
        self.assertIn("zipped 3 files (5,550 bytes)", " | ".join(t for _, _, t in self.ex.events))

    def test_python_api_demo_in_an_empty_folder_exits_cleanly(self):
        r = self.play("api_demo.py")
        self.assertEqual(r.state, "done")

    def test_init_script(self):
        self.play("init.tfx")
        self.assertEqual(self.ex.options["panel"], "right")
        self.assertEqual(self.ex.keymap_user["f2"], "@rename")
        self.assertEqual(self.ex.keymap_user["ctrl-g"], "shell git status --short")


@unittest.skipUnless(shutil.which("bash") and sys.platform != "win32", "needs bash and POSIX tools")
class TestRemoteExample(ExampleBase):
    def test_remote_control_script_against_a_headless_server(self):
        self.touch("one.log", "two.log", "readme.txt")
        run_dir = os.path.join(self.root, "run")
        os.mkdir(run_dir, 0o700)
        env = dict(os.environ, PYTHONPATH=ROOT, TFX_RUNTIME=run_dir, TFX_HOME=os.path.join(self.root, "state"),
                   TFX="%s -m tfx" % sys.executable)
        env.pop("TFX_SOCKET", None)
        server = subprocess.Popen([sys.executable, "-m", "tfx", "serve", self.work], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            self.assertIn("listening on", server.stdout.readline())
            out = subprocess.run(["bash", os.path.join(EX, "remote_control.sh")], env=env, capture_output=True,
                                 text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn("selected 2 log file(s)", out.stdout)
            self.assertIn("remote control finished", out.stdout)
            self.assertEqual(sorted(os.listdir(os.path.join(self.work, "old-logs"))), ["one.log", "two.log"])
            self.assertEqual(sorted(os.listdir(self.work)), ["old-logs", "readme.txt"])
            state = subprocess.run([sys.executable, "-m", "tfx", "ctl", "--state"], env=env, capture_output=True, text=True)
            self.assertEqual(json.loads(state.stdout)["cwd"], self.work)
        finally:
            subprocess.run([sys.executable, "-m", "tfx", "ctl", "quit"], env=env, capture_output=True, timeout=20)
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
            server.stdout.close()


if __name__ == "__main__":
    unittest.main()
