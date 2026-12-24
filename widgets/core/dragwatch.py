"""
dragwatch.py
============
How the Shelf island hears that a file is being dragged to the top of the
screen, without a window sitting up there that swallows clicks.

Windows has no "a drag has started" event that another program can listen
for. A window learns of a drag only when the pointer carrying it passes over
that window, so the obvious design is a window parked at the top of the screen,
waiting. It would also take every click aimed at the title bars and browser
tabs underneath - the most-clicked strip of the screen - so nothing is parked
there.

Instead a cheap poll reads the mouse buttons and the pointer, about thirty
times a second. Only when a button is already held down, and the drag then
touches the top edge of the main display right above the island's spot, does
the island put up its catcher: an invisible window the island's own size, in
the island's place. Windows then tells the catcher about the drag as it would
any window under the pointer, which is how the island learns whether files are
coming. The press that started the drag belongs to the window it began in, and
the catcher comes down the moment the button is let go, so a click can never
land on it.

Some drags reach the top edge and are let through untouched: one that started
up there (clicking or dragging a browser tab), a window being moved or resized
(a title bar dragged up to maximise or snap it), and anything done in an open
menu. A full-screen app or game on the main display stops the watching
altogether.

``DragWatch.step`` makes the decisions from what one poll read, so the selftest
can walk it through made-up pointer paths. ``describe_drop`` says what a drop
carried - files, the kind of drive they are on, a picture a browser hands over
as a file it has yet to write - which is what the Shelf needs in order to
choose between remembering where a file is and keeping a copy of it.
"""
from __future__ import annotations

import ctypes
import os
import struct
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QCursor

WINDOWS = sys.platform == "win32"

#: How near the top edge counts as touching it, in Qt's logical pixels. The
#: pointer stops dead at the top of the main display, so a drag pushed up
#: there sits on the top row; the slack covers fractional display scaling.
EDGE = 2

IDLE_MS = 33              # no button held: learn soon enough where a press began
HELD_MS = 15              # a drag under way: catch the touch on the edge at once
PAUSED_MS = 1000          # a full-screen app in front: only watch for it to go
FULLSCREEN_EVERY_MS = 1000

# DragWatch.state
IDLE = "idle"                 # no button held
HELD = "held"                 # a press that began outside the island's spot
LET_THROUGH = "let-through"   # a press that is not ours, until it is let go
ARMED = "armed"               # the catcher is up

if WINDOWS:
    import ctypes.wintypes as wt

    # Libraries of our own, so the argument types set here can't change how
    # another module's calls are made.
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _GUITHREADINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD),
                    ("hwndActive", wt.HWND), ("hwndFocus", wt.HWND),
                    ("hwndCapture", wt.HWND), ("hwndMenuOwner", wt.HWND),
                    ("hwndMoveSize", wt.HWND), ("hwndCaret", wt.HWND),
                    ("rcCaret", wt.RECT)]

    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.GetGUIThreadInfo.argtypes = [wt.DWORD, ctypes.POINTER(_GUITHREADINFO)]
    _user32.GetGUIThreadInfo.restype = wt.BOOL
    _user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    _user32.FindWindowW.restype = wt.HWND
    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = wt.BOOL
    _kernel32.GetDriveTypeW.argtypes = [wt.LPCWSTR]
    _kernel32.GetDriveTypeW.restype = wt.UINT

_GUI_INMOVESIZE = 0x02
_GUI_MENUS = 0x04 | 0x08 | 0x10       # a menu bar, the system menu, a popup menu


# --------------------------------------------------------------------------- #
#  Reading Windows
# --------------------------------------------------------------------------- #
def buttons_held() -> bool:
    """Is the left or right mouse button down, anywhere on screen?

    Either one: Explorer drags files with both, and a left-handed mouse swaps
    them, while GetAsyncKeyState reads the physical buttons.
    """
    if not WINDOWS:
        return False
    state = _user32.GetAsyncKeyState(0x01) | _user32.GetAsyncKeyState(0x02)
    return bool(state & 0x8000)


@dataclass
class DragSigns:
    """What Windows says about a drag as it reaches the edge.

    A window being moved or sized, or a menu, rules a file drag out. The other
    two are only written to the test log for now: if every file drag shows
    them, the island could tell a file drag from any other before it puts the
    catcher up at all.
    """
    move_size: bool = False      # a window is being moved or resized
    menu: bool = False           # a menu is open
    capture_class: str = ""      # the class of the window holding the mouse
    drag_image: bool = False     # the shell's drag picture follows the pointer

    def describe(self) -> str:
        bits = []
        if self.move_size:
            bits.append("a window is being moved or sized")
        if self.menu:
            bits.append("a menu is open")
        bits.append(f"mouse held by {self.capture_class or 'no window'}")
        bits.append("drag picture showing" if self.drag_image else "no drag picture")
        return ", ".join(bits)


def drag_signs() -> DragSigns:
    """DragSigns for the thread of the window in front."""
    signs = DragSigns()
    if not WINDOWS:
        return signs
    try:
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(info)
        if _user32.GetGUIThreadInfo(0, ctypes.byref(info)):
            signs.move_size = bool(info.flags & _GUI_INMOVESIZE)
            signs.menu = bool(info.flags & _GUI_MENUS)
            if info.hwndCapture:
                name = ctypes.create_unicode_buffer(128)
                _user32.GetClassNameW(info.hwndCapture, name, 128)
                signs.capture_class = name.value
        image = _user32.FindWindowW("SysDragImage", None)
        signs.drag_image = bool(image) and bool(_user32.IsWindowVisible(image))
    except Exception:
        pass
    return signs


def fullscreen_on_main() -> bool:
    """Does the window in front cover the whole main display? The main display
    is the one whose top-left corner is the desktop's origin."""
    if not WINDOWS:
        return False
    from widgets.core import winapi
    r = winapi.fullscreen_monitor()
    return r is not None and r[0] <= 0 < r[2] and r[1] <= 0 < r[3]


# --------------------------------------------------------------------------- #
#  The watch
# --------------------------------------------------------------------------- #
class DragWatch(QObject):
    """Watches the mouse and says when to put the catcher up and take it down.

    ``zone`` gives the catcher's rectangle in Qt's logical pixels: the top of
    the main display, the island's width and a margin. It is asked again at
    every press, so a display that changed can't leave it stale. ``signs`` and
    ``fullscreen`` let the selftest stand in for Windows.
    """

    armed = Signal()
    disarmed = Signal()
    paused = Signal(bool)
    polled = Signal(bool, QPoint)  # every look: a button held, and the pointer
    note = Signal(str)            # what happened and why, for the test log

    def __init__(self, zone: Callable[[], QRect], parent: Optional[QObject] = None,
                 *, signs: Callable[[], DragSigns] = drag_signs,
                 fullscreen: Callable[[], bool] = fullscreen_on_main) -> None:
        super().__init__(parent)
        self._zone_of = zone
        self._signs_of = signs
        self._fullscreen = fullscreen
        self.state = IDLE
        self.is_paused = False
        self.zone = QRect()
        self.press = QPoint()
        self.signs = DragSigns()
        self._since_check = FULLSCREEN_EVERY_MS        # look on the first tick
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        self._timer.start(IDLE_MS)

    def stop(self) -> None:
        self._timer.stop()
        self._release()

    # -- the poll -------------------------------------------------------- #
    def _tick(self) -> None:
        self._since_check += self._timer.interval()
        if self._since_check >= FULLSCREEN_EVERY_MS:
            self._since_check = 0
            self.set_paused(self._fullscreen())
        if not self.is_paused:
            held, pos = buttons_held(), QCursor.pos()
            self.step(held, pos)
            self.polled.emit(held, pos)

    def _pace(self, ms: int) -> None:
        if self._timer.isActive() and self._timer.interval() != ms:
            self._timer.setInterval(ms)

    def set_paused(self, on: bool) -> None:
        """Stop watching while a full-screen app is in front, and start again."""
        on = bool(on)
        if on == self.is_paused:
            return
        self.is_paused = on
        if on:
            self._release()
        self._pace(PAUSED_MS if on else IDLE_MS)
        self.paused.emit(on)
        self.note.emit("paused: a full-screen app is in front of the main display"
                       if on else "watching again")

    def stand_down(self, again: bool = False) -> None:
        """The catcher's owner has taken it down with the button still held:
        the drag isn't for it. It stays down until the button is let go, or
        with ``again`` until the drag comes back to the edge."""
        if self.state == ARMED:
            self.state = HELD if again else LET_THROUGH

    def _release(self) -> None:
        was_armed = self.state == ARMED
        self.state = IDLE
        if was_armed:
            self.disarmed.emit()

    # -- the decisions --------------------------------------------------- #
    def step(self, held: bool, pos: QPoint) -> None:
        """One poll: whether a button is held, and where the pointer is."""
        if not held:
            if self.state == ARMED:
                self.note.emit("catcher down: the button was let go")
            if self.state != IDLE:
                self._release()
                self._pace(IDLE_MS)
            return
        if self.state == IDLE:
            # A press, or the first poll to see one. Where it began decides
            # whose it is: one that starts in the island's spot is a click or
            # a drag on a tab or a title bar up there, never a file for us.
            self.zone = QRect(self._zone_of())
            self.press = QPoint(pos)
            self.state = LET_THROUGH if self.zone.contains(pos) else HELD
            self._pace(HELD_MS)
            return
        if self.state == HELD and self._touches_edge(pos):
            self.signs = self._signs_of()
            if self.signs.move_size or self.signs.menu:
                self.state = LET_THROUGH
                self.note.emit("let through: " + ("a window is being moved or sized"
                                                  if self.signs.move_size
                                                  else "a menu is open"))
                return
            self.state = ARMED
            self.note.emit(f"catcher up: the drag touched the top edge at "
                           f"x={pos.x()} ({self.signs.describe()})")
            self.armed.emit()

    def _touches_edge(self, pos: QPoint) -> bool:
        z = self.zone
        return pos.y() <= z.top() + EDGE and z.left() <= pos.x() <= z.right()


# --------------------------------------------------------------------------- #
#  What a drop carries
# --------------------------------------------------------------------------- #
def windows_format(name: str) -> str:
    """How a registered Windows clipboard format is named in Qt's QMimeData."""
    return f'application/x-qt-windows-mime;value="{name}"'


#: A browser hands a dragged picture over as a "virtual" file: a description
#: of the file, and its bytes only when the drop target asks for them.
VIRTUAL_NAMES = windows_format("FileGroupDescriptorW")
VIRTUAL_DATA = windows_format("FileContents")

#: The largest virtual file read in full just to learn that it can be read.
VIRTUAL_READ_LIMIT = 64 * 1024 * 1024

_DRIVES = {2: "removable", 3: "fixed", 4: "network", 5: "optical", 6: "ram"}
_FD_SIZE = 592            # sizeof(FILEDESCRIPTORW)
_FD_FILESIZE = 0x40       # FD_FILESIZE: the size fields are filled in


def drive_kind(path: str) -> str:
    """The kind of drive a path is on: "fixed", "removable", "network",
    "optical", "ram" or "unknown". A USB stick says removable; some USB hard
    drives say fixed, and count as the PC's own disks."""
    if not WINDOWS:
        return "unknown"
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if not drive:
        return "unknown"
    try:
        kind = _kernel32.GetDriveTypeW(drive.rstrip("\\/") + "\\")
        return _DRIVES.get(int(kind), "unknown")
    except Exception:
        return "unknown"


def _temp_roots() -> List[str]:
    """Every folder that is the temp folder for somebody. The browser that
    wrote a picture there need not share this app's idea of it: a program
    started from another one can be handed a TEMP of its own."""
    roots = {tempfile.gettempdir(), os.environ.get("TEMP", ""), os.environ.get("TMP", "")}
    if os.environ.get("LOCALAPPDATA"):
        roots.add(os.path.join(os.environ["LOCALAPPDATA"], "Temp"))
    out = []
    for root in roots:
        if root:
            try:
                out.append(os.path.normcase(os.path.realpath(root)).rstrip("\\/"))
            except (OSError, ValueError):
                pass
    return out


def in_temp(path: str) -> bool:
    """Is a path inside a temp folder? A browser asked for a dragged picture
    as a real file writes it there, and it can vanish at any time."""
    try:
        p = os.path.normcase(os.path.realpath(path))
    except (OSError, ValueError):
        return False
    return any(p == root or p.startswith(root + os.sep) for root in _temp_roots())


@dataclass
class DroppedFile:
    path: str
    exists: bool = False
    folder: bool = False
    size: Optional[int] = None
    drive: str = "unknown"
    vanishing: bool = False       # on a removable drive, a disc or in temp

    @property
    def name(self) -> str:
        return os.path.basename(self.path.rstrip("\\/")) or self.path


def dropped_file(path: str) -> DroppedFile:
    """Everything about one dropped path that the Shelf's choice depends on."""
    exists = os.path.exists(path)
    folder = exists and os.path.isdir(path)
    size = None
    if exists and not folder:
        try:
            size = os.path.getsize(path)
        except OSError:
            pass
    drive = drive_kind(path)
    return DroppedFile(path, exists, folder, size, drive,
                       drive in ("removable", "optical") or in_temp(path))


@dataclass
class Drop:
    """What a drag carries, read from its QMimeData."""
    formats: List[str] = field(default_factory=list)
    files: List[DroppedFile] = field(default_factory=list)
    links: List[str] = field(default_factory=list)
    virtual: List[Tuple[str, Optional[int]]] = field(default_factory=list)
    virtual_bytes: Optional[int] = None   # read of the first virtual file; None if not tried
    image: bool = False                   # carries a picture as image data

    @property
    def count(self) -> int:
        return len(self.files) or len(self.virtual) or (1 if self.image else 0)

    @property
    def has_files(self) -> bool:
        return bool(self.files or self.virtual or self.image)

    def label(self) -> str:
        names = [f.name for f in self.files] or [n for n, _ in self.virtual]
        if len(names) == 1:
            return names[0]
        if names:
            return f"{len(names)} files"
        return "A picture" if self.image else "Nothing"


def parse_file_group_descriptor(blob: bytes) -> List[Tuple[str, Optional[int]]]:
    """Names and sizes from a FILEGROUPDESCRIPTORW, the description a browser
    gives of the files it will write when asked.

    A count, then one 592-byte FILEDESCRIPTORW per file: flags first, the size
    at byte 64 (if the flags say it is filled in), the name at byte 72 in
    UTF-16, up to 260 characters.
    """
    out: List[Tuple[str, Optional[int]]] = []
    if len(blob) < 4:
        return out
    (count,) = struct.unpack_from("<I", blob, 0)
    for i in range(min(count, 4096)):
        off = 4 + i * _FD_SIZE
        if off + _FD_SIZE > len(blob):
            break
        (flags,) = struct.unpack_from("<I", blob, off)
        high, low = struct.unpack_from("<II", blob, off + 64)
        name = blob[off + 72:off + _FD_SIZE].decode("utf-16-le", "replace")
        out.append((name.split("\x00", 1)[0],
                    (high << 32 | low) if flags & _FD_FILESIZE else None))
    return out


def describe_drop(md, full: bool = False) -> Drop:
    """What a drag carries.

    Cheap by default, because a drag passing over waits for the answer. With
    ``full`` - on the drop itself - each file is looked up on disk, and the
    first virtual file is read, to learn whether Qt can get at its bytes.
    """
    d = Drop(formats=[str(f) for f in md.formats()], image=md.hasImage())
    for url in md.urls():
        if url.isLocalFile():
            path = os.path.normpath(url.toLocalFile())
            d.files.append(dropped_file(path) if full else DroppedFile(path))
        elif url.scheme() in ("http", "https"):
            d.links.append(url.toString())
    if VIRTUAL_NAMES in d.formats:
        d.virtual = parse_file_group_descriptor(bytes(md.data(VIRTUAL_NAMES)))
        if full and d.virtual and VIRTUAL_DATA in d.formats:
            size = d.virtual[0][1]
            if size is None or size <= VIRTUAL_READ_LIMIT:
                d.virtual_bytes = len(bytes(md.data(VIRTUAL_DATA)))
    return d
