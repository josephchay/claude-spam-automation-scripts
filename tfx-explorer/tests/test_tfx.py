"""Headless tests: python -m unittest discover -s tests -v   (no terminal, no extra packages)."""
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

POSIX_ONLY = unittest.skipIf(sys.platform == "win32", "relies on POSIX tools or permissions (sh, sleep, chmod bits, /proc)")

from tfx import CommandError, Explorer, Runner, ScriptError, check_program, load_program, parse  # noqa: E402
from tfx import remote  # noqa: E402
from tfx.core import Aborted  # noqa: E402
from tfx.ui import Prompt, keyname, scroll  # noqa: E402
from tfx.util import SyntaxErr, parse_statement, quote, split_statements, tokenize, tok_raw  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="tfx-t-"))
        self.work = os.path.join(self.root, "work")
        os.mkdir(self.work)
        self.ex = Explorer(self.work, state_dir=os.path.join(self.root, "state"))
        self.ex.interactive = False

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def mk(self, *names, content="x", base=None):
        for n in names:
            p = os.path.join(base or self.work, n)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if n.endswith("/"):
                os.makedirs(p, exist_ok=True)
            else:
                with open(p, "w") as f:
                    f.write(content if content != "x" else n)
        self.ex.reload_all()

    def run_(self, line):
        return self.ex.run_line(line)

    def names(self, sub=""):
        return sorted(os.listdir(os.path.join(self.work, sub)))

    def read(self, rel):
        with open(os.path.join(self.work, rel)) as f:
            return f.read()

    def fails(self, line, text=""):
        with self.assertRaises(CommandError) as cm:
            self.run_(line)
        if text:
            self.assertIn(text, str(cm.exception))


# ═══ navigation & cursor ════════════════════════════════════════════════════
class TestNavigation(Base):
    def test_cd_parent_history_and_cursor_memory(self):
        self.mk("a/", "b/inner.txt", "c.txt")
        self.run_("cd b")
        self.assertEqual(self.ex.tab.cwd, os.path.join(self.work, "b"))
        self.run_("parent")
        self.assertEqual(self.ex.cur.name, "b")           # lands on the folder we came from
        self.run_("back")
        self.assertTrue(self.ex.tab.cwd.endswith("b"))
        self.run_("forward")
        self.assertEqual(self.ex.tab.cwd, self.work)
        self.run_("cd b")
        self.run_("cd -")
        self.assertEqual(self.ex.tab.cwd, self.work)

    def test_cd_errors(self):
        self.mk("f.txt")
        self.fails("cd nowhere", "not a directory")
        self.fails("cd f.txt", "not a directory")
        self.fails("back", "no earlier")

    def test_cursor_and_focus(self):
        self.mk("alpha.txt", "beta.txt", "gamma.md", ".dot")
        self.run_("down 2")
        self.assertEqual(self.ex.cur.name, "gamma.md")
        self.run_("top"); self.assertEqual(self.ex.cur.name, "alpha.txt")
        self.run_("bottom"); self.assertEqual(self.ex.cur.name, "gamma.md")
        self.run_("cursor 2"); self.assertEqual(self.ex.cur.name, "beta.txt")
        self.run_("focus gam"); self.assertEqual(self.ex.cur.name, "gamma.md")
        self.run_("focus *.txt"); self.assertEqual(self.ex.cur.name, "alpha.txt")
        self.fails("focus .dot", "hidden")
        self.fails("focus zzz", "no entry")

    def test_enter_and_reveal(self):
        self.mk("d/x.txt", ".h/y.txt", ".h/.secret")
        self.assertEqual(self.ex.cur.name, "d")
        self.run_("enter")
        self.assertTrue(self.ex.tab.cwd.endswith("d"))
        self.run_("cd " + quote(self.work))
        self.run_("reveal .h/y.txt")                         # a visible file inside a hidden folder
        self.assertFalse(self.ex.tab.show_hidden)
        self.assertEqual(self.ex.cur.name, "y.txt")
        self.run_("reveal .secret")                         # (relative to the folder we are in now) revealing a dotfile switches hidden files on
        self.assertTrue(self.ex.tab.show_hidden)
        self.assertEqual(self.ex.cur.name, ".secret")

    def test_bookmarks_persist(self):
        self.mk("proj/")
        self.run_("bookmark p proj")
        again = Explorer(self.work, state_dir=os.path.join(self.root, "state"))
        self.assertEqual(again.bookmarks["p"], os.path.join(self.work, "proj"))
        self.run_("jump p")
        self.assertTrue(self.ex.tab.cwd.endswith("proj"))
        self.fails("jump nope", "no bookmark")


class TestSelection(Base):
    def test_select_variants(self):
        self.mk("a.py", "b.py", "c.txt", "d/")
        self.assertEqual(self.run_("select *.py"), 2)
        self.run_("select_none"); self.assertEqual(len(self.ex.tab.selection), 0)
        self.assertEqual(self.run_("select --re '^[ab]'"), 2)
        self.run_("select_none")
        self.assertEqual(self.run_("select --dirs"), 1)
        self.run_("select_none")
        self.assertEqual(self.run_("select --files"), 3)
        self.run_("unselect *.py")
        self.assertEqual({os.path.basename(p) for p in self.ex.tab.selection}, {"c.txt"})
        self.run_("invert")
        self.assertEqual(len(self.ex.tab.selection), 3)
        self.fails("select *.zip", "nothing matches")

    def test_mark_toggle_and_down(self):
        self.mk("a", "b")
        self.run_("mark --down")
        self.assertEqual(self.ex.cur.name, "b")
        self.run_("mark")
        self.assertEqual(len(self.ex.tab.selection), 2)
        self.run_("mark")
        self.assertEqual(len(self.ex.tab.selection), 1)


# ═══ file operations ════════════════════════════════════════════════════════
class TestFiles(Base):
    def test_copy_paste_conflict_rename(self):
        self.mk("a.txt")
        self.run_("copy a.txt"); self.run_("paste"); self.run_("paste")
        self.assertEqual(self.names(), ["a (1).txt", "a (2).txt", "a.txt"])
        self.run_("undo 2")
        self.assertEqual(self.names(), ["a.txt"])

    def test_cut_paste_moves_across_dirs(self):
        self.mk("a.txt", "sub/")
        self.run_("cut a.txt"); self.run_("paste sub")
        self.assertEqual(self.names("sub"), ["a.txt"])
        self.assertNotIn("a.txt", self.names())
        self.run_("undo")
        self.assertIn("a.txt", self.names())
        self.fails("paste sub", "clipboard is empty")

    def test_paste_policies(self):
        self.mk("src/a.txt", content="old")
        self.mk("a.txt", content="new")
        self.run_("cd src"); self.run_("copy a.txt"); self.run_("cd ..")
        self.run_("paste --conflict=skip")
        self.assertEqual(self.read("a.txt"), "new")
        self.run_("paste --conflict=overwrite")
        self.assertEqual(self.read("a.txt"), "old")
        self.run_("undo")                                   # overwritten file comes back from the trash
        self.assertEqual(self.read("a.txt"), "new")
        self.fails("paste --conflict=bogus", "--conflict")

    def test_paste_folder_into_itself(self):
        self.mk("d/f.txt")
        self.run_("copy d")
        self.run_("cd d")
        self.fails("paste", "into itself")

    def test_delete_undo_redo_and_selection(self):
        self.mk("a.txt", "b.txt", "keep.md")
        self.run_("select *.txt")
        self.assertEqual(self.run_("delete"), 2)
        self.assertEqual(self.names(), ["keep.md"])
        self.assertEqual(len(self.ex.tab.selection), 0)
        self.run_("undo"); self.assertEqual(self.names(), ["a.txt", "b.txt", "keep.md"])
        self.run_("redo"); self.assertEqual(self.names(), ["keep.md"])
        self.fails("redo", "nothing to redo")

    def test_delete_safety(self):
        self.mk("a.txt")
        self.fails("delete a.txt --permanent", "--force")
        self.fails("delete /", "refusing")
        self.fails("delete " + quote(self.ex.home), "refusing")
        self.run_("delete a.txt --permanent --force")
        self.assertEqual(self.names(), [])
        self.fails("undo", "nothing to undo")

    def test_trash_restore_and_empty(self):
        self.mk("a.txt", "b.txt")
        self.run_("delete a.txt"); self.run_("delete b.txt")
        items = self.run_("trash_list")
        self.assertEqual(len(items), 2)
        self.run_("restore a.txt")
        self.assertIn("a.txt", self.names())
        self.fails("empty_trash", "--force")
        self.run_("empty_trash --force")
        self.assertEqual(self.run_("trash_list"), ["(trash is empty)"])

    def test_restore_name_clash_gets_suffix(self):
        self.mk("a.txt", content="one")
        self.run_("delete a.txt")
        self.mk("a.txt", content="two")
        self.run_("undo")
        self.assertEqual(self.names(), ["a (1).txt", "a.txt"])
        self.assertEqual(self.read("a.txt"), "two")

    def test_mkdir_touch_symlink_duplicate(self):
        self.run_("mkdir a/b/c x")
        self.assertTrue(os.path.isdir(os.path.join(self.work, "a/b/c")))
        self.run_("undo")                                   # one command = one undo step, nested chain included
        self.assertEqual(self.names(), [])
        self.run_("redo")
        self.assertTrue(os.path.isdir(os.path.join(self.work, "a/b/c")))
        self.run_("undo")
        self.run_("touch n.txt")
        self.assertEqual(os.path.getsize(os.path.join(self.work, "n.txt")), 0)
        self.run_("symlink link n.txt")
        self.assertTrue(os.path.islink(os.path.join(self.work, "link")))
        self.run_("duplicate n.txt")
        self.assertIn("n (1).txt", self.names())
        self.run_("duplicate n.txt --as=copy.txt")
        self.assertIn("copy.txt", self.names())
        self.fails("mkdir n.txt", "already exists")

    def test_rename_rules(self):
        self.mk("a.txt", "b.txt")
        self.run_("rename a.txt z.txt")
        self.assertEqual(self.names(), ["b.txt", "z.txt"])
        self.fails("rename z.txt b.txt", "already exists")
        self.fails("rename z.txt z.txt", "unchanged")
        self.fails("rename z.txt sub/q.txt", "invalid name")
        self.run_("undo")
        self.assertEqual(self.names(), ["a.txt", "b.txt"])

    def test_bulk_rename_and_overlapping_sequence(self):
        self.mk("1.txt", "2.txt", "3.txt")
        self.run_("select_all")
        self.run_("rename_seq '{n}.txt' --start=2")         # 1->2, 2->3, 3->4: names overlap
        self.assertEqual(self.names(), ["2.txt", "3.txt", "4.txt"])
        self.assertEqual(self.read("2.txt"), "1.txt")        # contents travelled with their files
        self.assertEqual(self.read("4.txt"), "3.txt")
        self.run_("undo")
        self.assertEqual(self.names(), ["1.txt", "2.txt", "3.txt"])
        self.assertEqual(self.read("3.txt"), "3.txt")
        self.run_("select_none"); self.run_("select *.txt")
        self.run_(r"bulk_rename '(\d)\.txt' 'img_\1.jpg'")
        self.assertEqual(self.names(), ["img_1.jpg", "img_2.jpg", "img_3.jpg"])
        self.fails("bulk_rename zzz yyy", "changes no names")

    @POSIX_ONLY
    def test_chmod(self):
        self.mk("s.sh", "d/f.txt")
        self.run_("chmod 755 s.sh")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.work, "s.sh")).st_mode), 0o755)
        self.run_("chmod go-x s.sh")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.work, "s.sh")).st_mode), 0o744)
        self.run_("undo")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.work, "s.sh")).st_mode), 0o755)
        self.run_("chmod --recursive 700 d")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.work, "d/f.txt")).st_mode), 0o700)
        self.fails("chmod banana s.sh", "bad mode")

    def test_compress_extract_roundtrip(self):
        self.mk("d/a.txt", "d/sub/b.txt")
        for archive in ("out.zip", "out.tar.gz", "out.tar.bz2", "out.tar"):
            self.run_(f"compress {archive} d")
            self.assertTrue(os.path.exists(os.path.join(self.work, archive)), archive)
            self.run_(f"extract {archive}")
            stem = archive.split(".")[0]
            self.assertEqual(self.read(f"{stem}/d/sub/b.txt"), "d/sub/b.txt")
            shutil.rmtree(os.path.join(self.work, stem))
        self.fails("compress out.zip d", "already exists")
        self.run_("extract out.zip --here")
        self.assertTrue(os.path.isdir(os.path.join(self.work, "d")))

    def test_extract_rejects_path_traversal(self):
        evil = os.path.join(self.work, "evil.zip")
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr("../escaped.txt", "pwned")
        self.ex.reload_all()
        self.fails("extract evil.zip", "unsafe path")
        self.assertFalse(os.path.exists(os.path.join(self.root, "escaped.txt")))

    def test_inspect_commands(self):
        self.mk("f.txt", content="hello")
        self.assertEqual(self.run_("size f.txt --bytes"), 5)
        digest = self.run_("hash md5 f.txt")[0]
        self.assertTrue(digest.startswith("5d41402abc4b2a76b9719d911017c592"))
        info = "\n".join(self.run_("info f.txt"))
        self.assertIn("5B", info)
        self.mk("deep/er/needle.log")
        found = self.run_("find needle")
        self.assertEqual(list(found), ["deep/er/needle.log"])
        self.assertEqual(found[0].value, "deep/er/needle.log")


class TestView(Base):
    def test_sort_filter_hidden_search(self):
        self.mk("b10.txt", "b2.txt", "a.md", ".h")
        self.assertEqual([e.name for e in self.ex.tab.entries], ["a.md", "b2.txt", "b10.txt"])   # natural order
        self.run_("hidden on"); self.assertEqual(len(self.ex.tab.entries), 4)
        self.run_("hidden off")
        self.run_("sort ext")
        self.assertEqual(self.ex.tab.entries[0].name, "a.md")
        self.run_("sort name --reverse")
        self.assertEqual(self.ex.tab.entries[0].name, "b10.txt")
        self.run_("sort name")
        self.run_("filter b")
        self.assertEqual([e.name for e in self.ex.tab.entries], ["b2.txt", "b10.txt"])
        self.run_("filter")
        self.run_("search txt"); self.assertEqual(self.ex.cur.name, "b2.txt")
        self.run_("next"); self.assertEqual(self.ex.cur.name, "b10.txt")
        self.run_("next"); self.assertEqual(self.ex.cur.name, "b2.txt")      # wraps
        self.run_("prev"); self.assertEqual(self.ex.cur.name, "b10.txt")
        self.fails("search nothing-like-this", "no match")
        self.fails("sort bogus", "sort key")

    def test_dirs_first_and_tabs(self):
        self.mk("z/", "a.txt")
        self.assertEqual(self.ex.tab.entries[0].name, "z")
        self.run_("option dirs_first off")
        self.assertEqual(self.ex.tab.entries[0].name, "a.txt")
        self.run_("tab_new z")
        self.assertEqual((len(self.ex.tabs), self.ex.ti), (2, 1))
        self.run_("tab 1"); self.assertEqual(self.ex.tab.cwd, self.work)
        self.run_("tab_next"); self.assertTrue(self.ex.tab.cwd.endswith("z"))
        self.run_("tab_close"); self.assertEqual(len(self.ex.tabs), 1)
        self.fails("tab_close", "only tab")

    def test_options(self):
        self.run_("option conflict skip"); self.assertEqual(self.ex.options["conflict"], "skip")
        self.fails("option conflict bogus", "must be one of")
        self.fails("option nothing 1", "unknown option")
        self.run_("delay 0.25"); self.assertEqual(self.ex.options["delay"], 0.25)
        self.fails("delay -1", "")


@POSIX_ONLY
class TestCancel(Base):
    def test_cancelled_copy_leaves_no_partial_file(self):
        from tfx import fsops
        src = os.path.join(self.work, "big.bin")
        with open(src, "wb") as f:
            f.write(b"z" * (3 * fsops.CHUNK))
        ticks = []

        def progress(ctl):
            ticks.append(ctl.done)
            if len(ticks) == 2:
                raise fsops.Cancelled()
        dst = os.path.join(self.work, "copy.bin")
        with self.assertRaises(fsops.Cancelled):
            fsops.copy_item(src, dst, fsops.Ctl(progress, 3 * fsops.CHUNK))
        self.assertFalse(os.path.exists(dst))

    def test_cancelling_a_command_reports_cancelled(self):
        from tfx.fsops import Cancelled
        self.mk("f.txt")

        def hook(label, frac):
            raise Cancelled()
        self.ex.busy_hook = hook
        self.mk("big.bin", content="q" * 10)
        self.fails("shell sleep 30", "cancelled")

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_cancelled_shell_leaves_no_orphan_process(self):
        import glob
        from tfx.fsops import Cancelled
        calls = []

        def hook(label, frac):
            calls.append(1)
            if len(calls) >= 2:
                raise Cancelled()
        self.ex.busy_hook = hook
        t0 = time.time()
        self.fails("shell sleep 31.25; echo never", "cancelled")
        self.assertLess(time.time() - t0, 5)
        want = b"sleep\x0031.25\x00"
        alive = []
        for p in glob.glob("/proc/[0-9]*/cmdline"):
            try:
                with open(p, "rb") as f:
                    if f.read() == want:
                        alive.append(p)
            except OSError:
                pass
        self.assertEqual(alive, [])


@POSIX_ONLY
class TestShell(Base):
    def test_shell_substitution_and_errors(self):
        self.mk("my file.txt")
        self.run_("focus 'my file.txt'")
        self.assertEqual(self.run_("shell cat $NAME"), ["my file.txt"])         # values are shell-quoted for you
        self.run_("mark")
        self.assertEqual(self.run_("shell printf '[%s]' $SEL"), ["[my file.txt]"])   # and '%' is left alone
        self.assertEqual(self.run_("shell date +%d | wc -c"), ["3"])
        self.assertEqual(self.run_("shell echo a; echo b"), ["a", "b"])        # ';' reaches the shell untouched
        self.fails("shell exit 3", "status 3")
        self.ex.options["shell_timeout"] = 0.3
        self.fails("shell sleep 5", "timed out")

    def test_shell_leaves_unknown_variables_to_the_shell(self):
        self.mk("a.txt", "b.txt")
        out = self.run_("shell for f in *.txt; do echo item-$f; done")
        self.assertEqual(out, ["item-a.txt", "item-b.txt"])
        self.run_("focus a.txt")
        self.assertEqual(self.run_("shell echo $NAME"), ["a.txt"])          # tfx knows $NAME (cursor entry)
        self.assertEqual(self.run_("shell echo \\$NAME"), [""])            # '\\$' hands a literal $NAME to sh

    def test_shell_sees_environment(self):
        self.mk("e.txt")
        self.assertEqual(self.run_("shell echo $TFX_CWD"), [self.work])


class TestWatch(Base):
    def test_external_changes_are_noticed_and_flashed(self):
        self.mk("a.txt")
        self.ex.watch_interval = 0
        with open(os.path.join(self.work, "new.txt"), "w") as f:
            f.write("hi")
        self.ex.tick()
        self.assertIn("new.txt", [e.name for e in self.ex.tab.entries])
        fl = self.ex.flash_of(os.path.join(self.work, "new.txt"))
        self.assertIsNotNone(fl)
        self.assertEqual(fl[0].kind, "create")

    def test_vanished_directory_moves_up(self):
        self.mk("gone/")
        self.run_("cd gone")
        os.rmdir(os.path.join(self.work, "gone"))
        self.ex.watch_interval = 0
        self.ex.tick()
        self.assertEqual(self.ex.tab.cwd, self.work)


# ═══ tokenizer & script language ════════════════════════════════════════════
class TestTokenizer(unittest.TestCase):
    def raw(self, line):
        return [tok_raw(t) for t in tokenize(line)]

    def test_quotes_escapes_comments(self):
        self.assertEqual(self.raw("a 'b c' \"d e\" f\\ g # comment"), ["a", "b c", "d e", "f g"])
        self.assertEqual(self.raw("x#y"), ["x#y"])
        self.assertEqual(self.raw("''"), [""])
        with self.assertRaises(SyntaxErr):
            tokenize("a 'oops")

    def test_split_statements(self):
        self.assertEqual(split_statements("a; b 'x;y'; c # d; e"), ["a", "b 'x;y'", "c"])
        self.assertEqual(split_statements("shell echo a; echo b # keep"), ["shell echo a; echo b # keep"])

    def test_expansion(self):
        look = {"X": "1 2", "Y": "v"}.get
        self.assertEqual(parse_statement('cmd "$X" ${Y}z ${Q:-dflt} \'$X\' \\$X', look),
                         ("cmd", ["1 2", "vz", "dflt", "$X", "$X"]))
        with self.assertRaises(SyntaxErr):
            parse_statement("cmd $NOPE", look)

    def test_quote_roundtrip(self):
        for s in ["plain", "with space", "it's", 'dq"x', "$HOME", "", "a;b"]:
            self.assertEqual([tok_raw(t) for t in tokenize(quote(s))], [s])


class TestScripts(Base):
    def go(self, text, **kw):
        r = Runner(self.ex, parse(text, "t.tfx"), live=False, panel=False, **kw)
        r.run()
        return r

    def test_variables_loops_conditions(self):
        self.mk("a.txt", "b.txt", "c.md")
        r = self.go("""
            set DEST out
            mkdir $DEST
            for f in *.txt
              cp_$f
            end
        """)
        self.assertFalse(r.ok)                                   # unknown command inside the loop
        self.assertEqual(r.error_line, 5)
        self.assertIn("unknown command", r.error)
        r = self.go("""
            set DEST out
            for f in *.txt *.md
              focus $f
              copy
              cd $DEST
              paste
              cd ..
            end
            if exists out/a.txt
              set RESULT yes
            elif exists out/zzz
              set RESULT elif
            else
              set RESULT no
            end
            assert $RESULT == yes
            assert $COUNT == 4
        """)
        self.assertTrue(r.ok, r.error)
        self.assertEqual(self.names("out"), ["a.txt", "b.txt", "c.md"])

    def test_repeat_while_break_continue_try(self):
        self.mk("f")
        r = self.go("""
            set N 0
            while $N < 5
              incr N
              if $N == 2
                continue
              end
              if $N == 4
                break
              end
            end
            assert $N == 4
            repeat 3
              mkdir d$N
              incr N
            end
            try cd nowhere
            try assert exists nothing
            assert exists d4
        """)
        self.assertTrue(r.ok, r.error)
        self.assertEqual(self.names(), ["d4", "d5", "d6", "f"])

    def test_on_error_continue_and_stop(self):
        r = self.go("cd nowhere\nmkdir after")
        self.assertFalse(r.ok)
        self.assertEqual((r.error_line, r.state), (1, "failed"))
        self.assertFalse(os.path.exists(os.path.join(self.work, "after")))
        self.ex.options["on_error"] = "continue"
        r = self.go("cd nowhere\nmkdir after")
        self.assertTrue(r.ok)
        self.assertTrue(os.path.exists(os.path.join(self.work, "after")))

    def test_builtin_variables_and_assert(self):
        self.mk("one.txt", "two.txt")
        r = self.go("focus two\nassert $NAME == two.txt\nassert $INDEX == 2\nassert match *.txt $NAME\nassert not selected")
        self.assertTrue(r.ok, r.error)
        r = self.go("assert exists nope")
        self.assertEqual((r.ok, r.error_line), (False, 1))
        self.assertIn("assertion failed", r.error)

    def test_waitfor_exit_include_and_pause_noop(self):
        inc = os.path.join(self.root, "inc.tfx")
        with open(inc, "w") as f:
            f.write("mkdir from_include\n")
        threading.Timer(0.3, lambda: open(os.path.join(self.work, "late.txt"), "w").close()).start()
        r = self.go(f"waitfor exists late.txt --timeout=5\ninclude {quote(inc)}\npause hello\nexit\nmkdir never")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(self.names(), ["from_include", "late.txt"])
        r = self.go("waitfor exists never.txt --timeout=0.4")
        self.assertFalse(r.ok)
        self.assertIn("timed out", r.error)

    def test_scripts_see_files_created_behind_their_back(self):
        for n in ("one.log", "two.log"):                      # no reload: as if another program made them
            open(os.path.join(self.work, n), "w").close()
        r = self.go("assert exists *.log\nselect *.log\nassert $SELECTED == 2\nfor f in *.log\n  echo seen $f\nend")
        self.assertTrue(r.ok, r.error)
        seen = [t for _, _, t in self.ex.events if t.startswith("seen ")]
        self.assertEqual(seen, ["seen one.log", "seen two.log"])
        os.rename(os.path.join(self.work, "one.log"), os.path.join(self.work, "uno.log"))
        r = self.go("assert exists uno.log\nassert missing one.log")
        self.assertTrue(r.ok, r.error)

    def test_command_output_is_logged_once_and_free_text_keeps_dashes(self):
        self.go("shell echo only-once")
        self.assertEqual([t for _, _, t in self.ex.events if t == "only-once"], ["only-once"])
        self.run_("map ctrl-g shell git status --short")
        self.assertEqual(self.ex.keymap_user["ctrl-g"], "shell git status --short")
        self.assertEqual(self.run_("echo --not-a-flag -x"), "--not-a-flag -x")

    def test_syntax_errors_carry_line_numbers(self):
        for text, line, fragment in [("for x in a\nmkdir y", 1, "missing 'end'"), ("mkdir a\nend", 2, "'end'"),
                                     ("else", 1, "'else'"), ("if\n", 1, "needs a condition"),
                                     ("for oops\nend", 1, "for NAME in")]:
            with self.assertRaises(ScriptError) as cm:
                parse(text)
            self.assertEqual(cm.exception.line, line, text)
            self.assertIn(fragment, str(cm.exception))

    def test_check_program(self):
        prog = parse("set A 1\nselct *.py\necho $A $B\nfor f in *.txt\n  echo $f\nend\nshell echo $HOME $NOPE")
        issues = check_program(prog)
        msgs = [m for _, m in issues]
        self.assertTrue(any("did you mean 'select'" in m for m in msgs))
        self.assertIn((3, "undefined variable $B"), issues)
        self.assertEqual(len(issues), 2)                       # `shell` lines may use the shell's own $variables
        self.assertEqual(check_program(parse("set B 1\necho $B"), ()), [])

    def test_abort_and_pause(self):
        r = Runner(self.ex, parse("wait 10\nmkdir never"), live=False, panel=False)
        th = threading.Thread(target=r.run)
        th.start()
        time.sleep(0.2)
        r.paused.set()
        time.sleep(0.2)
        self.assertEqual(r.state, "paused")
        r.paused.clear()
        r.abort.set()
        th.join(3)
        self.assertFalse(th.is_alive())
        self.assertEqual(r.state, "aborted")
        self.assertFalse(os.path.exists(os.path.join(self.work, "never")))

    def test_live_cycle_arms_targets_then_clears(self):
        self.mk("a.txt", "b.txt")
        self.run_("select *.txt")
        n = self.ex.announce("delete", [], 1.0)
        self.assertEqual(n, 2)
        fl = self.ex.flash_of(os.path.join(self.work, "a.txt"))
        self.assertTrue(fl[0].armed)
        self.assertEqual(fl[0].kind, "delete")
        self.run_("delete")
        self.assertFalse(any(f.armed for f in self.ex.flashes.values()))   # armed state never outlives the action

    def test_live_runner_takes_time_and_logs(self):
        self.mk("a.txt")
        self.ex.set_option("delay", 0.2)
        t0 = time.time()
        r = Runner(self.ex, parse("copy a.txt\nmkdir d"), live=True, panel=False)
        r.run()
        self.assertGreater(time.time() - t0, 0.35)
        text = " | ".join(t for _, _, t in self.ex.events)
        self.assertIn("▸ copy a.txt", text)
        self.assertIn("▸ mkdir d", text)


class TestPythonApi(Base):
    def run_py(self, src):
        path = os.path.join(self.root, "s.py")
        with open(path, "w") as f:
            f.write(src)
        r = Runner(self.ex, load_program(path), live=False, panel=False)
        r.run()
        return r

    def test_fx_commands_flags_and_properties(self):
        self.mk("a.txt", "b.txt", "big.log", content="y" * 50)
        r = self.run_py(
            "fx.mkdir('out')\n"
            "fx.select('*.txt')\n"
            "fx.copy()\n"
            "fx.cd('out')\n"
            "fx.paste()\n"
            "assert fx.entries == ['a.txt', 'b.txt'], fx.entries\n"
            "fx.sort('name', reverse=True)\n"
            "assert fx.entries == ['b.txt', 'a.txt'], fx.entries\n"
            "assert fx.cursor == 'a.txt'\n"      # the cursor stays on the same file when the order changes\n"
            "fx.run('cd ..; focus big.log')\n"
            "assert fx.cursor == 'big.log'\n"
            "fx.wait(0.01)\n"
            "assert fx.cwd.endswith('work')\n")
        self.assertTrue(r.ok, r.error)

    def test_failures_map_to_script_lines(self):
        r = self.run_py("fx.mkdir('ok')\nfx.cd('missing')\nfx.mkdir('never')\n")
        self.assertFalse(r.ok)
        self.assertEqual(r.error_line, 2)
        self.assertIn("not a directory", r.error)
        self.assertFalse(os.path.exists(os.path.join(self.work, "never")))
        r = self.run_py("fx.sellect('*.txt')")
        self.assertIn("no command 'sellect'", r.error)
        self.assertIn("did you mean 'select'", r.error)

    def test_python_can_catch_command_errors_but_not_abort(self):
        r = self.run_py("from tfx import CommandError\ntry:\n    fx.cd('nope')\nexcept CommandError:\n    fx.mkdir('recovered')\n")
        self.assertTrue(r.ok, r.error)
        self.assertIn("recovered", self.names())
        r = Runner(self.ex, load_program(self._write("a.py", "import time\ntry:\n    fx.wait(5)\nexcept Exception:\n    pass\nfx.mkdir('late')\n")),
                   live=False, panel=False)
        th = threading.Thread(target=r.run)
        th.start(); time.sleep(0.2); r.abort.set(); th.join(3)
        self.assertEqual(r.state, "aborted")
        self.assertNotIn("late", self.names())

    def _write(self, name, text):
        p = os.path.join(self.root, name)
        with open(p, "w") as f:
            f.write(text)
        return p


# ═══ remote control ═════════════════════════════════════════════════════════
class Pump(threading.Thread):
    """Plays the role of the UI thread: owns the explorer and serves queued calls."""

    def __init__(self, ex):
        super().__init__(daemon=True)
        self.ex, self.ready = ex, threading.Event()

    def run(self):
        self.ex.attach_executor()
        self.ready.set()
        while not self.ex.quit_requested and not self.ex.closed:
            self.ex.pump()
            time.sleep(0.003)


class RemoteTests:
    """Shared by the Unix-socket and the loopback-TCP variants below."""
    transport = None

    def setUp(self):
        super().setUp()
        self.run_dir = os.path.join(self.root, "run")
        os.mkdir(self.run_dir, 0o700)
        self._old = os.environ.get("TFX_RUNTIME")
        self._old_transport = os.environ.get("TFX_TRANSPORT")
        os.environ["TFX_RUNTIME"] = self.run_dir
        if self.transport:
            os.environ["TFX_TRANSPORT"] = self.transport
        os.environ.pop("TFX_SOCKET", None)
        self.pump = Pump(self.ex)
        self.pump.start()
        self.pump.ready.wait(2)
        self.srv = remote.ControlServer(self.ex)
        self.sock = self.srv.start()

    def tearDown(self):
        self.srv.stop()
        self.ex.shutdown()
        if self._old is None:
            os.environ.pop("TFX_RUNTIME", None)
        else:
            os.environ["TFX_RUNTIME"] = self._old
        if self._old_transport is None:
            os.environ.pop("TFX_TRANSPORT", None)
        else:
            os.environ["TFX_TRANSPORT"] = self._old_transport
        super().tearDown()

    def make_stale_endpoint(self):
        raise NotImplementedError

    def test_ping_state_cmd_script(self):
        self.mk("a.txt", "b.txt")
        self.assertEqual(remote.request({"op": "ping"})["result"], "pong")
        self.assertEqual([i["path"] for i in remote.instances()], [self.sock])
        r = remote.request({"op": "cmd", "argv": ["select", "*.txt"]})
        self.assertTrue(r["ok"]); self.assertEqual(r["result"], 2)
        st = remote.request({"op": "state"})["result"]
        self.assertEqual(st["selected"], ["a.txt", "b.txt"])
        r = remote.request({"op": "script", "text": "mkdir viaremote\ncd viaremote\ntouch f.txt\nassert exists f.txt\n"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(os.path.exists(os.path.join(self.work, "viaremote", "f.txt")))
        self.assertEqual(r["steps"], 4)

    def test_errors_are_reported_with_lines(self):
        r = remote.request({"op": "cmd", "argv": ["cd", "nowhere"]})
        self.assertFalse(r["ok"]); self.assertIn("not a directory", r["error"])
        r = remote.request({"op": "script", "text": "echo fine\nassert exists nope\n"})
        self.assertFalse(r["ok"]); self.assertEqual(r["line"], 2)
        r = remote.request({"op": "script", "text": "for x in y\n"})
        self.assertFalse(r["ok"]); self.assertIn("missing 'end'", r["error"])
        self.assertFalse(remote.request({"op": "bogus"})["ok"])
        self.assertFalse(remote.request({"op": "cmd", "argv": []})["ok"])

    def test_shell_argv_is_not_requoted(self):
        self.mk("a.txt", "b.txt")
        r = remote.request({"op": "cmd", "argv": ["shell", "ls | wc -l"]})
        self.assertEqual(r["result"], ["2"])

    def test_quit_and_socket_cleanup_and_stale_removal(self):
        stale = self.make_stale_endpoint()
        self.assertEqual(len(remote.instances()), 1)
        self.assertFalse(os.path.exists(stale))
        remote.request({"op": "cmd", "argv": ["quit"]})
        self.assertTrue(self.ex.quit_requested)
        self.srv.stop()
        self.assertFalse(os.path.exists(self.sock))

    @POSIX_ONLY
    def test_refuses_world_accessible_runtime_dir(self):
        bad = os.path.join(self.root, "open")
        os.mkdir(bad)
        os.chmod(bad, 0o777)
        os.environ["TFX_RUNTIME"] = bad
        with self.assertRaises(PermissionError):
            remote.ControlServer(self.ex).start()

    def test_requests_are_serialised_with_script_runs(self):
        self.mk("a.txt")
        results = []

        def go(n):
            results.append(remote.request({"op": "script", "text": f"mkdir d{n}\nwait 0.15\ntouch d{n}/f"})["ok"])
        threads = [threading.Thread(target=go, args=(i,)) for i in range(3)]
        t0 = time.time()
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        self.assertEqual(results, [True] * 3)
        self.assertGreater(time.time() - t0, 0.4)           # ran one after another
        self.assertEqual(self.names(), ["a.txt", "d0", "d1", "d2"])


@unittest.skipUnless(hasattr(__import__("socket"), "AF_UNIX"), "no Unix sockets on this platform")
class TestRemoteUnix(RemoteTests, Base):
    transport = None

    def make_stale_endpoint(self):
        """An endpoint file whose explorer is gone."""
        import socket as _s
        stale = os.path.join(self.run_dir, "99999.sock")
        s = _s.socket(_s.AF_UNIX, _s.SOCK_STREAM)
        s.bind(stale)
        s.close()                                           # nobody is listening
        return stale


class TestRemoteTcp(RemoteTests, Base):
    """The same suite over the loopback-TCP transport used where Unix sockets do not exist (Windows)."""
    transport = "tcp"

    def make_stale_endpoint(self):
        import socket as _s
        s = _s.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                           # nothing listens on that port any more
        stale = os.path.join(self.run_dir, "99999.tcp")
        with open(stale, "w") as f:
            json.dump({"pid": 99999, "port": port, "token": "x"}, f)
        return stale

    def test_endpoint_is_a_private_tcp_file_and_token_is_required(self):
        import socket as _s
        self.assertTrue(self.sock.endswith(".tcp"))
        if hasattr(os, "getuid"):
            self.assertEqual(stat.S_IMODE(os.stat(self.sock).st_mode), 0o600)
        with open(self.sock) as f:
            info = json.load(f)

        def raw(req):
            c = _s.create_connection(("127.0.0.1", info["port"]), timeout=5)
            c.sendall((json.dumps(req) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = c.recv(4096)
                if not chunk:
                    break
                data += chunk
            c.close()
            return json.loads(data)
        self.assertFalse(raw({"op": "ping"})["ok"])                                  # no token
        self.assertIn("token", raw({"op": "ping", "token": "wrong"})["error"])        # wrong token
        self.assertFalse(raw({"op": "cmd", "argv": ["mkdir", "intruder"]})["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.work, "intruder")))
        self.assertEqual(raw({"op": "ping", "token": info["token"]})["result"], "pong")


# ═══ CLI ════════════════════════════════════════════════════════════════════
class TestCli(Base):
    def run_cli(self, *argv):
        import contextlib
        import io
        from tfx.cli import main
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def script(self, text, name="s.tfx"):
        p = os.path.join(self.root, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_headless_run_and_exit_codes(self):
        ok = self.script("mkdir made\nassert exists made\n")
        rc, out, _ = self.run_cli("run", ok, "--headless", "--cd", self.work)
        self.assertEqual(rc, 0)
        self.assertIn("script finished", out)
        self.assertTrue(os.path.isdir(os.path.join(self.work, "made")))
        bad = self.script("assert exists nothing\n", "bad.tfx")
        rc, out, _ = self.run_cli("run", bad, "--headless", "--cd", self.work)
        self.assertEqual(rc, 1)
        self.assertIn("at line 1", out)
        rc, _, err = self.run_cli("run", os.path.join(self.root, "missing.tfx"), "--headless")
        self.assertEqual(rc, 2)

    def test_vars_and_check(self):
        s = self.script("mkdir $TARGET\n")
        rc, out, _ = self.run_cli("check", s)
        self.assertEqual(rc, 1)
        self.assertIn("undefined variable $TARGET", out)
        rc, out, _ = self.run_cli("check", s, "--var", "TARGET=x")
        self.assertEqual(rc, 0)
        rc, _, _ = self.run_cli("run", s, "--headless", "--cd", self.work, "--var", "TARGET=viavar")
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isdir(os.path.join(self.work, "viavar")))

    def test_python_script_headless(self):
        s = self.script("fx.mkdir('py')\nfx.touch('py/f')\n", "s.py")
        rc, _, _ = self.run_cli("run", s, "--headless", "--cd", self.work)
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(os.path.join(self.work, "py", "f")))

    def test_commands_listing_and_ctl_without_server(self):
        rc, out, _ = self.run_cli("commands")
        self.assertEqual(rc, 0)
        self.assertIn("bulk_rename", out)
        rc, out, _ = self.run_cli("commands", "--md")
        self.assertIn("| `select PATTERN...", out)
        os.environ["TFX_RUNTIME"] = self.root
        os.environ.pop("TFX_SOCKET", None)
        try:
            rc, _, err = self.run_cli("ctl", "pwd")
        finally:
            os.environ.pop("TFX_RUNTIME", None)
        self.assertEqual(rc, 2)
        self.assertIn("no running explorer", err)

    def test_demo_runs_headless_end_to_end(self):
        rc, out, _ = self.run_cli("demo", "--headless")
        self.assertEqual(rc, 0, out[-600:])
        self.assertIn("script finished", out)


# ═══ UI helpers that need no terminal ═══════════════════════════════════════
class TestUiHelpers(unittest.TestCase):
    def test_prompt_editing(self):
        p = Prompt(":", "ab")
        for k in "cd":
            p.key(k)
        self.assertEqual(p.text, "abcd")
        p.key("\x7f"); self.assertEqual(p.text, "abc")
        p.key("\x01"); p.key("X"); self.assertEqual(p.text, "Xabc")
        p.key("\x17"); self.assertEqual(p.text, "abc")             # Ctrl-W deletes the word before the cursor
        p.key("\x05"); p.key("\x15"); self.assertEqual(p.text, "")
        self.assertEqual(p.key("\n"), "submit")
        self.assertEqual(Prompt(":").key("\x1b"), "cancel")

    def test_prompt_history_and_completion(self):
        import curses
        p = Prompt(":", history=["first", "second"])
        p.key(curses.KEY_UP); self.assertEqual(p.text, "second")
        p.key(curses.KEY_UP); self.assertEqual(p.text, "first")
        p.key(curses.KEY_DOWN); p.key(curses.KEY_DOWN); self.assertEqual(p.text, "")
        q = Prompt(":", "cd s", complete=lambda text: (3, ["src/"]))
        q.key("\t"); self.assertEqual(q.text, "cd src/")
        r = Prompt(":", "se", complete=lambda text: (0, ["select", "select_all"]))
        r.key("\t"); self.assertEqual(r.text, "select"); self.assertIn("select_all", r.hint)

    def test_core_completion(self):
        ex = Explorer(tempfile.gettempdir(), state_dir=tempfile.mkdtemp())
        start, cands = ex.complete("sel")
        self.assertIn("select", cands); self.assertIn("select_all", cands)
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "my dir")); open(os.path.join(d, "my file"), "w").close()
        ex.chdir(d)
        _, cands = ex.complete("cd my")
        self.assertEqual(cands, ["my\\ dir/", "my\\ file"])

    def test_keynames_and_scroll(self):
        self.assertEqual([keyname(k) for k in ["\n", "\t", "\x1b", "\x7f", " ", "\x12", "j", "J"]],
                         ["enter", "tab", "esc", "backspace", "space", "ctrl-r", "j", "J"])
        self.assertEqual(scroll(0, 0, 10, 100), 0)
        self.assertEqual(scroll(50, 0, 10, 100), 44)
        self.assertEqual(scroll(99, 90, 10, 100), 90)
        self.assertEqual(scroll(5, 20, 10, 100), 2)


# ═══ portability (Windows, odd terminals) ═══════════════════════════════════
class TestWindowsSemantics(unittest.TestCase):
    """Windows rules, exercised on any OS by flipping util.WINDOWS."""

    def setUp(self):
        from tfx import util
        self.util, self._old = util, util.WINDOWS
        util.WINDOWS = True

    def tearDown(self):
        self.util.WINDOWS = self._old

    def words(self, line):
        return [tok_raw(t) for t in tokenize(line)]

    def test_backslashes_in_paths_survive(self):
        self.assertEqual(self.words(r"cd C:\Users\me\Documents"), ["cd", r"C:\Users\me\Documents"])
        self.assertEqual(self.words(r"cd \\server\share\dir"), ["cd", r"\\server\share\dir"])
        self.assertEqual(self.words(r'cd "C:\Program Files\App"'), ["cd", r"C:\Program Files\App"])
        self.assertEqual(self.words(r"echo a\ b \$X x\;y"), ["echo", "a b", "$X", "x;y"])   # real escapes still work
        self.assertEqual(split_statements(r"cd C:\a; cd C:\b"), [r"cd C:\a", r"cd C:\b"])
        self.assertEqual(split_statements(r"echo one\;two"), [r"echo one\;two"])

    def test_posix_rules_are_unchanged_elsewhere(self):
        self.util.WINDOWS = False
        self.assertEqual(self.words(r"cd C:\Users"), ["cd", "C:Users"])          # backslash escapes anything

    def test_shell_quoting_follows_cmd_exe_rules(self):
        self.assertEqual(self.util.shell_quote("my file.txt"), '"my file.txt"')
        self.assertEqual(self.util.shell_quote("plain.txt"), "plain.txt")
        self.util.WINDOWS = False
        self.assertEqual(self.util.shell_quote("my file.txt"), "'my file.txt'")

    def test_windows_paths_roundtrip_through_quote(self):
        for p in [r"C:\Users\me\My Documents", r"\\srv\share\a b", r"D:\x"]:
            self.assertEqual([tok_raw(t) for t in tokenize(self.util.quote(p))], [p])

    def test_variable_values_with_backslashes_are_inserted_verbatim(self):
        look = {"ROOT": r"C:\Users\me\Temp"}.get
        self.assertEqual(parse_statement("cd $ROOT/Downloads", look), ("cd", [r"C:\Users\me\Temp/Downloads"]))


class TestPortability(Base):
    def test_hidden_flag_hides_entries_like_dotfiles(self):
        self.mk("visible.txt", "secret.txt")
        for e in self.ex.tab.raw:                      # what the Windows "hidden" attribute produces
            if e.name == "secret.txt":
                e.hidden = True
        self.ex.tab.apply_view(True)
        self.assertEqual([e.name for e in self.ex.tab.entries], ["visible.txt"])
        self.assertEqual(self.ex.glob_names("*.txt"), ["visible.txt"])
        self.run_("hidden on")
        self.assertEqual(sorted(e.name for e in self.ex.tab.entries), ["secret.txt", "visible.txt"])

    def test_today_and_now_variables(self):
        import re
        bv = self.ex.builtin_vars()
        self.assertRegex(bv["TODAY"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertRegex(bv["NOW"], r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")
        r = Runner(self.ex, parse("mkdir backup-$TODAY"), live=False, panel=False)
        r.run()
        self.assertTrue(r.ok, r.error)
        self.assertEqual(self.names(), ["backup-" + bv["TODAY"]])

    def test_cli_explains_a_missing_curses_module(self):
        import contextlib
        import io
        from unittest import mock
        from tfx.cli import main
        import tfx as pkg
        for plat, needle in (("win32", "py -m pip install windows-curses"), ("linux", "built without curses")):
            err = io.StringIO()
            saved = pkg.__dict__.pop("ui", None)        # `from . import ui` would otherwise reuse the cached module
            try:
                with mock.patch.dict(sys.modules), mock.patch.object(sys, "platform", plat), \
                        contextlib.redirect_stderr(err):
                    sys.modules.pop("tfx.ui", None)
                    sys.modules["curses"] = None        # `import curses` now raises ImportError
                    with self.assertRaises(SystemExit) as cm:
                        main([self.work])
            finally:
                if saved is not None:
                    pkg.ui = saved
            self.assertEqual(cm.exception.code, 2)
            self.assertIn(needle, err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())

    def test_cli_explains_a_missing_terminal(self):
        import subprocess
        r = subprocess.run([sys.executable, "-m", "tfx", self.work], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT))
        self.assertEqual(r.returncode, 2)
        self.assertIn("real terminal", r.stderr)
        self.assertNotIn("Traceback", r.stderr)


class FakeScreen:
    """Just enough of a curses window to test drawing and key reading without a terminal."""

    def __init__(self, encoding="ascii", keys=(), wide=True):
        self.encoding, self.calls, self.keys = encoding, [], list(keys)
        if wide:
            self.get_wch = self._get
        self.getch = self._getch

    def addstr(self, y, x, s, attr=0):
        s.encode(self.encoding)                       # like curses with a narrow terminal encoding
        self.calls.append((y, x, s))

    def _get(self):
        import curses
        if not self.keys:
            raise curses.error("no input")
        return self.keys.pop(0)

    def _getch(self):
        return self.keys.pop(0) if self.keys else -1


class TestUiRobustness(unittest.TestCase):
    def ui(self, screen, ascii_mode):
        from tfx.ui import SYM_A, SYM_U, UI
        u = UI(None, ascii_mode=ascii_mode)
        u.stdscr, u.h, u.w, u.ascii = screen, 24, 80, ascii_mode
        u.sym = SYM_A if ascii_mode else SYM_U
        return u

    def test_unencodable_characters_become_question_marks_instead_of_crashing(self):
        scr = FakeScreen("cp1252")
        self.ui(scr, False).put(0, 0, "日本 ok é")
        self.assertEqual(scr.calls[-1][2], "?? ok é")

    def test_ascii_mode_folds_symbols(self):
        scr = FakeScreen("ascii")
        self.ui(scr, True).put(0, 0, "▸ cd → x · ok ✓ …")
        self.assertEqual(scr.calls[-1][2], "> cd -> x - ok + ~")

    def test_key_reading_falls_back_to_getch(self):
        u = self.ui(FakeScreen(keys=[97, 410, -1], wide=False), True)
        self.assertEqual([u._getkey(), u._getkey(), u._getkey()], ["a", 410, None])
        u = self.ui(FakeScreen(keys=["x"], wide=True), True)
        self.assertEqual((u._getkey(), u._getkey()), ("x", None))

    def test_unicode_autodetection(self):
        from unittest import mock
        import tfx.ui as ui
        with mock.patch.object(ui, "WIN", True), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WT_SESSION", None)
            os.environ.pop("TFX_UNICODE", None)
            self.assertTrue(ui.autodetect_ascii())                       # legacy console: stay safe
            with mock.patch.dict(os.environ, {"WT_SESSION": "abc"}):
                self.assertFalse(ui.autodetect_ascii())                  # Windows Terminal: Unicode is fine


if __name__ == "__main__":
    unittest.main()
