"""Drive the real curses UI inside a pseudo-terminal and read the rendered screen (needs `pip install pyte`)."""
import fcntl
import os
import pty
import select
import signal
import struct
import sys
import termios
import time

import pyte

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Term:
    def __init__(self, args, rows=30, cols=110, cwd=None, env=None):
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        e = dict(os.environ, TERM="xterm-256color", LANG="C.UTF-8", LC_ALL="C.UTF-8", PYTHONPATH=ROOT)
        e.update(env or {})
        pid, fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.chdir(cwd or ROOT)
            os.execvpe(sys.executable, [sys.executable, "-m", "tfx"] + list(args), e)
        self.pid, self.fd = pid, fd
        self.output = b""
        self.eof = False

    def pump(self, secs=0.4):
        end = time.time() + secs
        while time.time() < end:
            r, _, _ = select.select([self.fd], [], [], 0.05)
            if r:
                try:
                    data = os.read(self.fd, 65536)
                except OSError:
                    self.eof = True
                    return False
                if not data:
                    self.eof = True
                    return False
                self.output += data
                self.stream.feed(data)
        return True

    def wait_for(self, text, timeout=8.0):
        end = time.time() + timeout
        while time.time() < end:
            self.pump(0.1)
            if text in self.text():
                return True
        return False

    def send(self, s, wait=0.25):
        os.write(self.fd, s.encode() if isinstance(s, str) else s)
        self.pump(wait)

    def text(self):
        return "\n".join(self.screen.display)

    def row(self, i):
        return self.screen.display[i]

    def alive(self, grace=1.5):
        """False once the process has exited. After pty EOF it is given a moment to finish dying."""
        end = time.time() + grace
        while self._alive():
            if not self.eof or time.time() > end:
                return True
            time.sleep(0.01)
        return False

    def _alive(self):
        try:  # a finished child may linger as a zombie, so ask /proc first
            with open(f"/proc/{self.pid}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            pass
        try:
            p, _ = os.waitpid(self.pid, os.WNOHANG)
            return p == 0
        except ChildProcessError:
            return False

    def cell(self, y, x):
        """pyte Char at row y, column x (has .data .fg .bg .bold .reverse .underscore)."""
        return self.screen.buffer[y][x]

    def find(self, text):
        """(row, col) of the first occurrence of text on screen, or None."""
        for y, line in enumerate(self.screen.display):
            x = line.find(text)
            if x >= 0:
                return y, x
        return None

    def resize(self, rows, cols):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.screen.resize(rows, cols)
        os.kill(self.pid, signal.SIGWINCH)
        self.pump(0.5)

    def close(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        except (OSError, ChildProcessError):
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass

    def dump(self, title=""):
        print(f"┏━ {title} " + "━" * max(0, 100 - len(title)))
        for line in self.screen.display:
            print("┃" + line.rstrip())
        print("┗" + "━" * 104)
