"""
shelf.py
========
What the Shelf island holds: the list, the few copies behind it, and the rules
for both. No windows here - the island draws this, the board owns it. SHELF.md
is the design.

The Shelf remembers where a file is; it doesn't copy it. Only something that
would otherwise vanish is copied: a picture a browser hands over as bytes, a
file a program wrote to a temp folder just for the drag, and anything on a drive
that can be pulled out (shelfcopy.py). Those copies live in a folder of the
Shelf's own, one folder per item so each keeps its own name.

A file dragged out may be moved by whatever it was dropped on. What that program
says it did is no guide: Explorer, having moved a file, answers "nothing". So the
Shelf looks for itself. If the file has gone from where it was soon after being
dragged out, it was moved, and it leaves the Shelf; if it's there, it stays.

The rule everything here bends to: **a file of the person's is never moved,
renamed or deleted.** Taking something off the Shelf forgets it, and only the
Shelf's own copy goes - to the Recycle Bin, never straight off the disk. The
list on disk isn't trusted to say which files those are. An entry claiming to be
a copy is believed only if it sits in the one folder that copy would be in, and
that is checked again, with links followed, right before anything is thrown out.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from PySide6.QtCore import QObject, QTimer, Signal

from . import dragwatch, shelfcopy, store

#: The largest file copied during a drop. The drop waits for the copy, and so
#: does the program the file came from.
COPY_LIMIT = 64 * 1024 * 1024

#: The longest name given to a copy, in the UTF-16 units Windows counts. With
#: the folders above it the whole path stays under the 260 the shell's delete
#: can handle.
NAME_LIMIT = 100

#: How long after being dragged out a file that goes is taken to have been
#: moved: a big one takes minutes to reach another drive. And when to look.
OUT_S = 600.0
OUT_LOOKS = (0.0, 0.3, 1.0, 3.0, 10.0, 30.0, 120.0, 300.0)

#: Item.stick, for something on a drive that can be pulled out.
COPYING, STAYS = "copying", "stays"

PICTURES = {".jpg", ".jpeg", ".jfif", ".png", ".gif", ".bmp", ".webp", ".tif",
            ".tiff", ".heic", ".heif", ".avif", ".svg", ".ico"}

_ID = re.compile(r"[0-9a-f]{12}")
_RESERVED = re.compile(r"(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9\u00b9\u00b2\u00b3])",
                       re.IGNORECASE)
# Not allowed in a file name, and the marks that make "gpj.exe" read as
# "exe.jpg" on screen.
_BAD = re.compile('[<>:"/\\\\|?*\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]')


@dataclass
class Item:
    """One thing on the Shelf."""

    id: str
    path: str                       # where it is: the person's file, or our copy
    name: str
    folder: bool
    size: Optional[int]             # bytes; None for a folder, or when unknown
    added: float                    # time.time() when it was dropped
    copy: bool                      # the file at ``path`` is the Shelf's own
    url: str = ""                   # the page or link a copy came from
    stick: str = ""                 # COPYING off a drive, or STAYS on it; else ""
    origin: str = ""                # where on that drive a copy came from


@dataclass
class Added:
    """What a drop came to."""

    items: List[Item] = field(default_factory=list)     # new, in the drop's order
    already: int = 0                # were on the Shelf; now the newest again
    failed: int = 0                 # gone, or couldn't be written

    @property
    def copying(self) -> bool:
        return any(i.stick == COPYING for i in self.items)


# --------------------------------------------------------------------------- #
#  Names and places
# --------------------------------------------------------------------------- #
def copies_dir() -> str:
    """The Shelf folder. LocalAppData, not the roaming profile the list is in:
    pictures have no business being synced from PC to PC."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "PCWidgets", "Shelf")


def safe_name(name: str) -> str:
    """A name Windows will accept, from one a web page chose.

    A separator would write outside the item's folder, a device name such as
    ``NUL`` isn't a file at all, and Explorer can't open a name that ends in a
    dot or a space.
    """
    name = _BAD.sub("_", str(name)).strip().rstrip(". ")
    stem, ext = os.path.splitext(name)
    if len(ext) > 16:                       # a sentence with a dot in it
        stem, ext = name, ""
    room = NAME_LIMIT - _units(ext)
    while _units(stem) > room:
        stem = stem[:-1]
    name = (stem.rstrip(". ") if not ext else stem) + ext
    if not name.strip("._ "):
        return "Untitled"
    if _RESERVED.fullmatch(name.split(".", 1)[0].rstrip()):
        name = "_" + name                   # NUL.txt is still NUL
    return name


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _key(path: str) -> str:
    return os.path.normcase(path)


def _is_picture(thing: Union[str, Item]) -> bool:
    if isinstance(thing, Item):
        return not thing.folder and _is_picture(thing.name)
    return os.path.splitext(thing)[1].lower() in PICTURES


def describe(names_or_items: Iterable[Union[str, Item]]) -> str:
    """What to call a handful of files: the name of one, "3 photos" when every
    one is a picture, otherwise "2 items"."""
    things = list(names_or_items)
    if len(things) == 1:
        return things[0].name if isinstance(things[0], Item) else str(things[0])
    if things and all(_is_picture(t) for t in things):
        return f"{len(things)} photos"
    return f"{len(things)} items"


def _gone(path: str) -> bool:
    """Is there nothing at ``path``? A file that is there but can't be looked
    at - no permission, held by another program - is not missing."""
    try:
        os.stat(path)
        return False
    except OSError as exc:
        return getattr(exc, "winerror", None) not in (5, 32)
    except ValueError:
        return True


# --------------------------------------------------------------------------- #
#  The Recycle Bin
# --------------------------------------------------------------------------- #
def recycle(folder: str) -> bool:
    """Send one folder to the Recycle Bin. Whether it went.

    There is no second way: a folder that can't be recycled stays where it is.
    Windows deletes for good, without a word, what the bin can't take - too big
    for it, or a drive that has none - when it is told not to ask. The nuke
    warning is the exception to that: it asks first, in just that case.
    """
    if sys.platform != "win32":
        return False
    import ctypes.wintypes as wt

    class SHFILEOPSTRUCTW(ctypes.Structure):
        # shellapi.h packs this to the byte, but only in 32-bit builds.
        if ctypes.sizeof(ctypes.c_void_p) == 4:
            _pack_ = 1
        _fields_ = [("hwnd", wt.HWND), ("wFunc", wt.UINT),
                    ("pFrom", ctypes.c_void_p), ("pTo", ctypes.c_void_p),
                    ("fFlags", wt.WORD), ("fAnyOperationsAborted", wt.BOOL),
                    ("hNameMappings", ctypes.c_void_p),
                    ("lpszProgressTitle", wt.LPCWSTR)]

    FO_DELETE = 3
    SILENT, NOCONFIRMATION, ALLOWUNDO = 0x0004, 0x0010, 0x0040
    NOERRORUI, WANTNUKEWARNING = 0x0400, 0x4000
    names = ctypes.create_unicode_buffer(folder + "\0")     # a list, ended by two
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = ctypes.addressof(names)
    op.fFlags = SILENT | NOCONFIRMATION | ALLOWUNDO | NOERRORUI | WANTNUKEWARNING
    call = ctypes.WinDLL("shell32").SHFileOperationW
    call.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
    call.restype = ctypes.c_int
    return call(ctypes.byref(op)) == 0 and not op.fAnyOperationsAborted


# --------------------------------------------------------------------------- #
#  The Shelf
# --------------------------------------------------------------------------- #
class Shelf(QObject):
    """The list, kept on disk as it changes.

    ``discard`` is handed the folder of a copy that is no longer wanted; the
    selftest passes its own, so it never fills a real Recycle Bin. Everything
    is called on the GUI thread; only ``check`` looks at the disk from another.
    """

    changed = Signal()              # what's on it, or what's missing, is different
    progress = Signal()             # a copy off a drive has got further
    settled = Signal(str, str)      # one has ended: its id, and how (shelfcopy)
    _checked = Signal(object)       # from the worker: {item id: is it gone}

    def __init__(self, parent: Optional[QObject] = None, *,
                 discard: Optional[Callable[[str], object]] = None) -> None:
        super().__init__(parent)
        self._discard = discard or recycle
        self._items: List[Item] = []            # newest first
        self._missing: Dict[str, bool] = {}
        self._checking = False
        self._again = False
        self._closed = False
        self._leaving: Dict[str, float] = {}    # dragged out: until when it may be moved
        self._far: Dict[str, float] = {}        # how far a copy has got
        self._copier = shelfcopy.Copier(self)
        self._copier.moved.connect(self._copy_moved)
        self._copier.finished.connect(self._copy_done)
        self._checked.connect(self._check_done)
        self._items = self._load()
        for item in self._items:
            self._start_copy(item)              # cut short by the PC going off
        self.check()                            # what went while we weren't running

    @property
    def items(self) -> List[Item]:
        """Newest first. A list of its own, safe to loop over while removing."""
        return list(self._items)

    # -- putting things on ----------------------------------------------- #
    def add_paths(self, paths: Sequence[str]) -> Added:
        """Remember dropped files where they are, copying any about to vanish.

        The first file of a drop leads the row, as it led the selection.
        """
        out = Added()
        front: List[Item] = []
        known = {_key(i.path): i for i in self._items}
        for i in self._items:
            if i.origin:
                known.setdefault(_key(i.origin), i)
        for raw in paths:
            try:
                path = os.path.abspath(raw)
                if _gone(path):
                    out.failed += 1
                    continue
                have = known.get(_key(path))
                if have is not None and _key(have.path) != _key(path) \
                        and not _same_file(path, have.path):
                    have = None             # another stick, or the file has changed
                if have is not None:
                    self._leaving.pop(have.id, None)
                    if have not in front:
                        have.added = time.time()
                        self._missing.pop(have.id, None)
                        front.append(have)
                        if have not in out.items:
                            out.already += 1
                    continue
                item = self._take(path)
            except (OSError, ValueError, TypeError) as exc:
                store.report(f"the Shelf couldn't take a dropped file: {exc!r}")
                out.failed += 1
                continue
            known[_key(path)] = item            # the same file twice in one drop
            out.items.append(item)
            front.append(item)
        self._put(front)
        for item in out.items:
            self._start_copy(item)
        return out

    def add_virtual(self, files: Sequence[Tuple[str, bytes]], url: str = "") -> Added:
        """Keep files that exist nowhere yet: names and bytes from a browser."""
        out = Added()
        for name, data in files:
            # No bytes is a source that wouldn't hand them over, not a file.
            if not data or len(data) > COPY_LIMIT:
                out.failed += 1
                continue
            try:
                def write(dest: str, data=data) -> None:
                    with open(dest, "xb") as fh:
                        fh.write(data)
                    _mark_from_web(dest, url)
                out.items.append(self._copy_in(name, write, url))
            except (OSError, ValueError, TypeError) as exc:
                store.report(f"the Shelf couldn't write a dropped picture: {exc!r}")
                out.failed += 1
        self._put(out.items)
        return out

    def _take(self, path: str) -> Item:
        """The Item for a dropped path: remembered, or copied out of temp."""
        folder = os.path.isdir(path)
        size = None if folder else os.path.getsize(path)
        name = os.path.basename(path.rstrip("\\/")) or path
        if not folder and size <= COPY_LIMIT and dragwatch.in_temp(path):
            try:
                return self._copy_in(name, lambda dest: shutil.copy2(path, dest))
            except OSError as exc:
                # Better remembered, and perhaps missing later, than refused.
                store.report(f"the Shelf couldn't copy a file out of temp: {exc!r}")
        item = Item(_new_id(), path, name, folder, size, time.time(), False)
        # A whole drive isn't something to put down for a moment.
        if _pulls_out(path) and os.path.dirname(path) != path:
            item.stick, item.origin = COPYING, path
        return item

    # -- off a drive that can be pulled out -------------------------------- #
    def _start_copy(self, item: Item) -> None:
        if item.stick == COPYING and not item.copy:
            self._far.setdefault(item.id, 0.0)
            self._copier.start(item.id, item.path, copies_dir(), safe_name(item.name))

    def copying(self, id: str) -> Optional[float]:
        """How far a copy has got, 0 to 1; None when it isn't being copied."""
        return self._far.get(id)

    def _copy_moved(self, id: str, far: float) -> None:
        if id in self._far:
            self._far[id] = far
            self.progress.emit()

    def _copy_done(self, id: str, how: str, size: int) -> None:
        self._far.pop(id, None)
        if self._closed:
            return
        item = next((i for i in self._items if i.id == id), None)
        if item is None:                        # taken off as the last byte landed
            folder = os.path.join(copies_dir(), id)
            if how == shelfcopy.COPIED:
                self._throw(Item(id, os.path.join(folder, "x"), "x", False, None, 0.0, True))
            return
        if how == shelfcopy.COPIED:
            item.path = os.path.join(copies_dir(), id, safe_name(item.name))
            item.copy, item.stick = True, ""
            if not item.folder:
                item.size = size
            self._missing.pop(id, None)
        elif how == shelfcopy.GONE:
            self.check()                        # and again if the stick comes back
        else:
            item.stick = STAYS
            if how == shelfcopy.FAILED:
                store.report("the Shelf couldn't copy something off a removable drive: "
                             f"{self._copier.error}")
        self._save()
        self.changed.emit()
        self.settled.emit(id, how)

    # -- dragged out -------------------------------------------------------- #
    def sent_out(self, id: str) -> None:
        """It was dragged out and let go of somewhere. If that moved it, it is
        off the Shelf as soon as it has gone from where it was."""
        self._leaving[id] = time.monotonic() + OUT_S
        for wait in OUT_LOOKS:
            QTimer.singleShot(round(wait * 1000), self, self._look_out)

    def _look_out(self) -> None:
        now = time.monotonic()
        self._leaving = {i: t for i, t in self._leaving.items() if t > now}
        if self._leaving:
            self.check()

    def _moved_out(self, ids) -> None:
        for item in [i for i in self._items if i.id in ids]:
            if item.copy and _ID.fullmatch(item.id):
                try:                            # its folder; only ever an empty one
                    os.rmdir(os.path.join(copies_dir(), item.id))
                except OSError:
                    pass
        self._items = [i for i in self._items if i.id not in ids]
        for ident in ids:
            self._missing.pop(ident, None)
            self._leaving.pop(ident, None)
        self._save()

    def _copy_in(self, name: str, write: Callable[[str], object], url: str = "") -> Item:
        ident, name = _new_id(), safe_name(name)
        folder = os.path.join(copies_dir(), ident)
        dest = os.path.join(folder, name)
        os.makedirs(folder)
        try:
            write(dest)
            size = os.path.getsize(dest)
        except BaseException:
            # Half a file, written a moment ago in a folder made for it.
            for undo, what in ((os.remove, dest), (os.rmdir, folder)):
                try:
                    undo(what)
                except OSError:
                    pass
            raise
        return Item(ident, dest, name, False, size, time.time(), True, url or "")

    def _put(self, front: List[Item]) -> None:
        if not front:
            return
        ids = {i.id for i in front}
        self._items = front + [i for i in self._items if i.id not in ids]
        self._save()
        self.changed.emit()

    # -- taking things off ------------------------------------------------ #
    def remove(self, id: str) -> None:
        """Take one off. The person's file stays where it is."""
        self._drop([i for i in self._items if i.id == id])

    def clear(self) -> None:
        self._drop(self._items)

    def _drop(self, going: Sequence[Item]) -> None:
        going = list(going)
        if not going:
            return
        ids = {i.id for i in going}
        self._items = [i for i in self._items if i.id not in ids]
        for ident in ids:
            self._missing.pop(ident, None)
            self._leaving.pop(ident, None)
            self._far.pop(ident, None)
            self._copier.stop(ident)
        # Off the list first: a copy left behind is clutter, but an entry for a
        # copy already thrown out would come back as Missing.
        self._save()
        for item in going:
            self._throw(item)
        self.changed.emit()

    def _throw(self, item: Item) -> None:
        folder = self._own_folder(item)
        if folder is None:
            return
        try:
            if self._discard(folder) is False:
                store.report("the Shelf couldn't recycle one of its copies; it was left")
        except Exception as exc:
            store.report(f"the Shelf couldn't recycle one of its copies: {exc!r}")

    @staticmethod
    def _own_folder(item: Item) -> Optional[str]:
        """The folder holding the Shelf's copy of ``item``, or None if there is
        any doubt that it is the Shelf's.

        Links are followed first, so a junction can't lead the delete out of
        the Shelf folder, and it has to be that item's own folder: not the
        Shelf folder itself, nor another item's.
        """
        if not item.copy or not _ID.fullmatch(item.id):
            return None
        try:
            root = os.path.realpath(copies_dir())
            folder = os.path.realpath(os.path.dirname(item.path))
            inside = os.path.commonpath([_key(root), _key(folder)]) == _key(root)
        except (OSError, ValueError):
            return None
        if not inside or _key(folder) != _key(os.path.join(root, item.id)) \
                or not os.path.isdir(folder):
            return None
        return folder

    # -- what has gone missing -------------------------------------------- #
    def is_missing(self, id: str) -> bool:
        """Was the file gone at the last look? Never looks: this is asked while
        painting."""
        return self._missing.get(id, False)

    def check(self) -> None:
        """Look again, on a thread, for files moved or deleted by something
        else. Asking after a file on a sleeping network drive can take half a
        minute, which must not be the board's half minute."""
        if self._closed:
            return
        if self._checking:
            self._again = True
            return
        if not self._items:
            return
        self._checking, self._again = True, False
        look = [(i.id, i.path) for i in self._items]
        threading.Thread(target=self._look, args=(look,), daemon=True,
                         name="shelf-check").start()

    def _look(self, look) -> None:
        found = {ident: _gone(path) for ident, path in look}
        try:
            self._checked.emit(found)           # queued to the GUI thread
        except RuntimeError:
            pass                                # the board has closed meanwhile

    def _check_done(self, found: Dict[str, bool]) -> None:
        self._checking = False
        if self._closed:
            return
        now = time.monotonic()
        out = {i for i, gone in found.items() if gone and self._leaving.get(i, 0.0) > now
               and i not in self._far}
        if out:
            self._moved_out(out)
        ids = {i.id for i in self._items}
        moved = bool(out)
        for ident, gone in found.items():
            if ident in ids and gone != self._missing.get(ident, False):
                self._missing[ident] = gone
                moved = True
                if not gone:                    # the stick is back
                    self._start_copy(next(i for i in self._items if i.id == ident))
        if self._again:
            self.check()
        if moved:
            self.changed.emit()

    def shutdown(self) -> None:
        """The list is already on disk; a look still under way is ignored."""
        self._closed = True
        self._copier.shutdown()

    # -- on disk ----------------------------------------------------------- #
    @staticmethod
    def _files() -> List[str]:
        """Two homes, for the reason the layout has two (store._both_paths)."""
        return [os.path.join(d, "shelf.json") for d in (store._dir(), store._mirror_dir())]

    def _load(self) -> List[Item]:
        dated = []
        for src in self._files():
            try:
                dated.append((os.path.getmtime(src), src))
            except OSError:
                pass
        order = [src for _t, src in sorted(dated, key=lambda d: -d[0])]
        order += [src + ".bak" for src in self._files()]    # only if neither reads
        for src in order:
            try:
                rows = _read(src)
            except FileNotFoundError:
                continue
            except Exception as exc:
                store.report(f"could not read {src}: {exc!r}")
                continue
            out: List[Item] = []
            ids, paths = set(), set()
            for row in reversed(rows):              # newest last on disk
                item = _item(row)
                if item is None or item.id in ids or _key(item.path) in paths:
                    continue
                ids.add(item.id)
                paths.add(_key(item.path))
                out.append(item)
            if len(out) != len(rows):
                store.report(f"skipped {len(rows) - len(out)} unreadable entries in {src}")
            return out
        return []

    def _save(self) -> bool:
        try:
            blob = json.dumps({"version": 1,
                               "items": [asdict(i) for i in reversed(self._items)]}, indent=2)
        except Exception as exc:
            store.report(f"could not serialise the Shelf: {exc!r}")
            return False
        landed = False
        for dest in self._files():
            tmp = dest + ".tmp"
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(blob)
                # One step back, once the new list is safely written - unless
                # the old one is broken: that would push out the good backup.
                try:
                    _read(dest)
                    shutil.copy2(dest, dest + ".bak")
                except Exception:
                    pass
                os.replace(tmp, dest)
                landed = True
            except Exception as exc:
                store.report(f"could not write {dest}: {exc!r}")
        return landed


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _pulls_out(path: str) -> bool:
    return dragwatch.drive_kind(path) in ("removable", "optical")


def _same_file(a: str, b: str) -> bool:
    """Is one the copy made of the other? A copy keeps the size and the date.
    Never true of folders: finding out would mean looking through them."""
    try:
        x, y = os.stat(a), os.stat(b)
    except OSError:
        return False
    return os.path.isfile(a) and x.st_size == y.st_size and abs(x.st_mtime - y.st_mtime) < 2.1


def _mark_from_web(path: str, url: str) -> None:
    """Note that a file came from the internet, as a browser's own download is
    noted, so Windows still warns before running one that is a program."""
    if not url.lower().startswith(("http://", "https://")):
        return
    try:
        with open(path + ":Zone.Identifier", "w", encoding="ascii") as fh:
            fh.write("[ZoneTransfer]\nZoneId=3\n")
    except (OSError, ValueError):
        pass                                # a drive that can't hold the note


def _read(src: str) -> list:
    with open(src, "r", encoding="utf-8") as fh:
        rows = json.load(fh)["items"]
    if not isinstance(rows, list):
        raise ValueError("the items are not a list")
    return rows


def _item(row) -> Optional[Item]:
    """An Item from the list on disk, or None for anything that isn't one."""
    if not isinstance(row, dict):
        return None
    ident, path = row.get("id"), row.get("path")
    if not isinstance(ident, str) or not _ID.fullmatch(ident) \
            or not isinstance(path, str) or "\x00" in path or not os.path.isabs(path):
        return None
    name, size, added, url = (row.get(k) for k in ("name", "size", "added", "url"))
    if not isinstance(name, str) or not name:
        name = os.path.basename(path.rstrip("\\/")) or path
    if type(size) is not int or size < 0:
        size = None
    try:
        added = float(added)
        added = added if math.isfinite(added) else 0.0
    except (TypeError, ValueError, OverflowError):
        added = 0.0
    # By the words of the path alone: following links could mean waiting for a
    # network drive as the board starts. _own_folder follows them.
    own = _key(os.path.dirname(os.path.abspath(path))) == \
        _key(os.path.abspath(os.path.join(copies_dir(), ident)))
    copy = row.get("copy") is True and own
    stick, origin = row.get("stick"), row.get("origin")
    return Item(ident, path, name, row.get("folder") is True, size, added, copy,
                url if isinstance(url, str) else "",
                stick if stick in (COPYING, STAYS) and not copy else "",
                origin if isinstance(origin, str) else "")
