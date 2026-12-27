import os
import select
import shutil
import sys
import termios
import time
import tty
from contextlib import contextmanager


class WatchQuit(Exception):
    pass


@contextmanager
def watch_input(enabled):
    if not enabled or sys.stdin is None or not sys.stdin.isatty():
        yield None
        return
    descriptor = sys.stdin.fileno()
    previous = termios.tcgetattr(descriptor)
    try:
        tty.setcbreak(descriptor, termios.TCSANOW)
        yield descriptor
    finally:
        termios.tcsetattr(descriptor, termios.TCSANOW, previous)


def check_quit(descriptor, timeout=0):
    if descriptor is None or not select.select([descriptor], [], [], timeout)[0]:
        return
    keys = os.read(descriptor, 1024)
    if not keys or b"q" in keys.lower():
        raise WatchQuit
    return keys


def wait(seconds, descriptor, refresh=None):
    if descriptor is None:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while (remaining := deadline - time.monotonic()) > 0:
        keys = check_quit(descriptor, min(remaining, 0.25) if refresh else remaining)
        if refresh:
            refresh(keys or b"")


class WatchScreen:
    """Keep long snapshots inside the terminal instead of scrolling past the header."""

    def __init__(self):
        self.size = None
        self.offset = 0
        self.lines = []
        self.notice = ""
        self.render = None

    def update(self, render, notice=""):
        if render is not None:
            self.render = render
        self.notice = notice
        self.refresh(force=True)

    def refresh(self, keys=b"", force=False):
        size = shutil.get_terminal_size()
        width, height = max(1, size.columns - 1), max(1, size.lines - 1)
        resized = size != self.size
        if resized or force:
            self.size = size
            self.lines = self.render(width).splitlines() if self.render else []
        footer = [self.notice[:width]] if self.notice else []
        clipped = len(self.lines) + len(footer) > height
        available = max(1, height - len(footer) - int(clipped))
        old = self.offset
        keys = keys.replace(b"\033[A", b"k").replace(b"\033[B", b"j")
        for key in keys:
            if key == ord("g"):
                self.offset = 0
            elif key == ord("G"):
                self.offset = len(self.lines)
            elif key == ord(" "):
                self.offset += available
            elif key in b"jk":
                self.offset += 1 if key == ord("j") else -1
        self.offset = max(0, min(self.offset, len(self.lines) - available))
        if not (resized or force or self.offset != old):
            return
        end = self.offset + available
        if clipped:
            hint = f"{self.offset + 1}-{end}/{len(self.lines)}  j/k scroll  g/G top/end  q quit"
            footer.append(hint[:width])
        frame = self.lines[self.offset : end] + footer
        # Erase only old line tails and the unused bottom region. One flush
        # prevents visible blank frames and keeps ANSI links intact.
        start = "\033[2J\033[H" if resized else "\033[H"
        sys.stdout.write(start + "\033[K\r\n".join(frame[:height]) + "\033[J\r\n")
        sys.stdout.flush()
