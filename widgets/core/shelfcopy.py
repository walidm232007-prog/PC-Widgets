"""
shelfcopy.py
============
Copies what is dropped from a drive that can be pulled out, for the Shelf.

A file on a USB stick can't just be remembered where it is: the stick is often
gone by the time the file is wanted. A stick is slow and a video is big, though,
so the copying is done on a thread, one drop after another, and says how far it
has got.

A copy is made in a folder of its own named ``<id>.part`` and takes the item's
name, ``<id>``, only once every byte is there. So a folder with an item's name
is always whole, whatever happened in between - the stick pulled out, the PC
switched off - and one that still ends in ``.part`` is always rubbish.
"""
from __future__ import annotations

import ctypes
import os
import re
import shutil
import stat
import sys
import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Tuple

from PySide6.QtCore import QObject, Signal

#: The most copied for one thing dropped. Nobody dropping a drive's worth of
#: folders on the Shelf means to fill the PC with them.
MOST = 4 * 1024 ** 3
#: And what is always left free on the PC's own drive.
SPARE = 2 * 1024 ** 3

STEP_S = 0.1                    # between reports of how far it has got

_PART = re.compile(r"[0-9a-f]{12}\.part")

# What became of it.
COPIED, TOO_BIG, GONE, FAILED = "copied", "too big", "gone", "failed"


class Stopped(Exception):
    """It was taken off the Shelf, or the board is closing."""


class _TooBig(Exception):
    pass


def _long(path: str) -> str:
    """The spelling Windows takes for a path of any length: a folder inside a
    folder on a stick can pass 260 characters once it is under AppData."""
    path = os.path.abspath(path)
    if sys.platform != "win32" or path.startswith("\\\\"):
        return path
    return "\\\\?\\" + path


def _is_link(entry: os.DirEntry) -> bool:
    """A symbolic link or a junction: it leads somewhere that isn't in here."""
    if entry.is_symlink():
        return True
    attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def survey(path: str, stopped: Callable[[], bool],
           most: int) -> Tuple[List[str], List[Tuple[str, int]], int]:
    """(folders, (file, size) pairs, bytes in all) in a folder, as paths from
    it. Links are left out rather than followed."""
    folders: List[str] = []
    files: List[Tuple[str, int]] = []
    total = 0
    todo = [""]
    while todo:
        here = todo.pop()
        with os.scandir(_long(os.path.join(path, here))) as entries:
            for e in entries:
                if stopped():
                    raise Stopped
                if _is_link(e):
                    continue
                name = os.path.join(here, e.name)
                if e.is_dir(follow_symlinks=False):
                    folders.append(name)
                    todo.append(name)
                else:
                    size = e.stat(follow_symlinks=False).st_size
                    files.append((name, size))
                    total += size
                    if total > most:
                        raise _TooBig
    return folders, files, total


def _copy_file(src: str, dest: str, moved: Callable[[int], None],
               stopped: Callable[[], bool]) -> None:
    """One file, with its dates and whatever else Windows keeps with it."""
    if sys.platform != "win32":
        shutil.copy2(src, dest)
        moved(os.path.getsize(dest))
        return
    import ctypes.wintypes as wt
    I64 = ctypes.c_longlong
    ROUTINE = ctypes.WINFUNCTYPE(wt.DWORD, I64, I64, I64, I64, wt.DWORD, wt.DWORD,
                                 wt.HANDLE, wt.HANDLE, ctypes.c_void_p)

    def step(_total, done, *_rest) -> int:
        try:
            if stopped():
                return 1                    # PROGRESS_CANCEL, which deletes the half
            moved(done)
        except Exception:
            return 1
        return 0

    routine = ROUTINE(step)
    call = ctypes.WinDLL("kernel32", use_last_error=True).CopyFileExW
    call.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ROUTINE, ctypes.c_void_p, ctypes.c_void_p, wt.DWORD]
    call.restype = wt.BOOL
    if not call(_long(src), _long(dest), routine, None, None, 1):   # never over a file
        error = ctypes.get_last_error()
        if stopped():
            raise Stopped
        raise ctypes.WinError(error)


def scrap(folder: str) -> None:
    """Delete one of our own ``.part`` folders, read-only files and all. Python
    doesn't follow a junction in it, and nothing here ever makes one."""
    name = os.path.basename(folder)
    if not _PART.fullmatch(name) or not os.path.isdir(folder) or os.path.islink(folder) \
            or getattr(os.path, "isjunction", lambda _p: False)(folder):
        return

    def writable(call, path, _exc) -> None:
        try:
            os.chmod(path, stat.S_IWRITE)
            call(path)
        except OSError:
            pass
    how = {"onexc": writable} if sys.version_info >= (3, 12) else {"onerror": writable}
    shutil.rmtree(_long(folder), **how)


def sweep(root: str) -> None:
    """Half copies left by a PC that was switched off."""
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if _PART.fullmatch(name):
            scrap(os.path.join(root, name))


class Copier(QObject):
    """The thread, and the list of what it has still to copy.

    Signals arrive on the GUI thread. ``finished`` gives the item's id, what
    became of it, and the size copied.
    """

    moved = Signal(str, float)              # id, 0 to 1
    finished = Signal(str, str, object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._lock = threading.Condition()
        self._todo: Deque[Tuple[str, str, str, str]] = deque()
        self._stops: Dict[str, threading.Event] = {}
        self._thread = None
        self._closed = False
        self._swept = False
        self.error = ""                 # why the last one failed, for the log

    def start(self, ident: str, src: str, root: str, name: str) -> None:
        """Copy ``src`` to ``root/ident/name``."""
        with self._lock:
            if self._closed or ident in self._stops:
                return
            self._stops[ident] = threading.Event()
            self._todo.append((ident, src, root, name))
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name="shelf-copy")
                self._thread.start()
            self._lock.notify()

    def stop(self, ident: str) -> None:
        with self._lock:
            if ident in self._stops:
                self._stops[ident].set()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            for e in self._stops.values():
                e.set()
            self._todo.clear()
            self._lock.notify()
        if self._thread is not None:
            self._thread.join(2.0)          # it stops at the next block copied

    def _run(self) -> None:
        while True:
            with self._lock:
                while not self._todo and not self._closed:
                    self._lock.wait()
                if self._closed:
                    return
                ident, src, root, name = self._todo.popleft()
                stop = self._stops[ident]
            size = 0
            try:
                if not self._swept:
                    self._swept = True
                    sweep(root)
                size = self._copy(ident, src, root, name, stop)
                how = COPIED
            except Stopped:
                how = ""
            except _TooBig:
                how = TOO_BIG
            except Exception as exc:
                self.error = type(exc).__name__ + f" {getattr(exc, 'winerror', '')}"
                how = FAILED if os.path.exists(src) else GONE
            if how != COPIED:
                try:
                    scrap(os.path.join(root, ident + ".part"))
                except OSError:
                    pass                    # the next sweep has it
            with self._lock:
                self._stops.pop(ident, None)
                if self._closed:
                    return
            if how:
                try:
                    self.finished.emit(ident, how, size)
                except RuntimeError:
                    return                  # the board has closed meanwhile

    def _copy(self, ident: str, src: str, root: str, name: str, stop) -> int:
        part = os.path.join(root, ident + ".part")
        dest = os.path.join(part, name)
        folder = os.path.isdir(src)
        os.makedirs(root, exist_ok=True)
        most = min(MOST, shutil.disk_usage(root).free - SPARE)
        if folder:
            folders, files, total = survey(src, stop.is_set, most)
        else:
            folders, files, total = [], [("", os.path.getsize(src))], os.path.getsize(src)
        if total > most:
            raise _TooBig
        os.makedirs(part)
        if folder:
            os.mkdir(_long(dest))
            for d in folders:
                os.mkdir(_long(os.path.join(dest, d)))
        before, told = 0, 0.0

        def moved(done: int) -> None:
            nonlocal told
            now = time.monotonic()
            if now - told >= STEP_S:
                told = now
                self.moved.emit(ident, min(1.0, (before + done) / max(1, total)))

        for rel, size in files:
            if stop.is_set():
                raise Stopped
            _copy_file(os.path.join(src, rel) if rel else src,
                       os.path.join(dest, rel) if rel else dest, moved, stop.is_set)
            before += size
        final = os.path.join(root, ident)
        for attempt in range(20):           # a virus scanner may have it open
            if stop.is_set():
                raise Stopped
            try:
                os.rename(part, final)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.1)
        return total
