"""
deskorder.py
============
Keeps parked cards directly in front of the desktop, wherever the desktop is.

The desktop is a window like any other: Explorer's ``Progman``, or a ``WorkerW``
on older versions. It is normally behind everything, so a card pushed to the
very back lies just in front of it. Win+D, and the Show desktop corner of the
taskbar, don't move the other windows away - they lift the desktop in front of
them, and a card at the very back ends up behind the wallpaper with the rest.

So "parked" means just in front of the desktop, not at the back. That is a
question about the order the windows are in now, and :func:`settle` puts right
whatever it finds: cards behind the desktop come in front of it, and cards left
over other windows once the desktop goes back down go down with it.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from typing import List, NamedTuple, Sequence

from . import winapi

_HWNDPREV = 3
_GWL_EXSTYLE, _WS_EX_TOPMOST = -20, 0x8
_CLOAKED = 14

DESKTOP, WINDOW, NOTHING = "desktop", "window", ""

try:
    _user = ctypes.WinDLL("user32")
    _dwm = ctypes.WinDLL("dwmapi")
    _ENUM = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    _user.EnumWindows.argtypes = [_ENUM, wt.LPARAM]
    for _name in ("GetWindow", "GetForegroundWindow"):
        getattr(_user, _name).restype = wt.HWND
    _user.GetWindow.argtypes = [wt.HWND, wt.UINT]
    _user.IsWindowVisible.argtypes = _user.IsIconic.argtypes = [wt.HWND]
    _user.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    _user.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
except (AttributeError, OSError):          # not Windows
    _user = _dwm = None


def foreground() -> int:
    return int(_user.GetForegroundWindow() or 0) if _user is not None else 0


def topmost(hwnd: int) -> bool:
    return bool(_user.GetWindowLongW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOPMOST)


def kind(hwnd: int) -> str:
    """The desktop, a window somebody can see, or nothing that matters here:
    hidden, minimised, on another virtual desktop, or always on top."""
    if not _user.IsWindowVisible(hwnd) or _user.IsIconic(hwnd):
        return NOTHING
    box = wt.RECT()
    _user.GetWindowRect(hwnd, ctypes.byref(box))
    w, h = box.right - box.left, box.bottom - box.top
    if w <= 0 or h <= 0:
        return NOTHING
    name = ctypes.create_unicode_buffer(16)
    _user.GetClassNameW(hwnd, name, len(name))
    if name.value in ("Progman", "WorkerW"):
        # Explorer has small WorkerW windows of its own about, too.
        return DESKTOP if w >= 640 and h >= 480 else NOTHING
    if topmost(hwnd):
        return NOTHING
    cloak = wt.DWORD()
    _dwm.DwmGetWindowAttribute(hwnd, _CLOAKED, ctypes.byref(cloak), ctypes.sizeof(cloak))
    return NOTHING if cloak.value else WINDOW


class Order(NamedTuple):
    desktop: int            # its window, or 0 if there is none to be found
    behind: List[int]       # cards the desktop is in front of
    over: bool              # a card is in front of somebody's window


def windows() -> List[int]:
    """Every window, front to back, as they were at one moment. Going from one
    to the next instead loses its way when a window on the way moves or closes."""
    found: List[int] = []
    _user.EnumWindows(_ENUM(lambda h, _: found.append(int(h or 0)) or True), 0)
    return found


def look(cards: Sequence[int]) -> Order:
    """Where the cards are, front to back, against the desktop and the rest."""
    left, seen, over = set(cards), False, False
    for h in windows():
        if h in left:
            left.discard(h)
            seen = True
        else:
            what = kind(h)
            if what == DESKTOP:
                return Order(h, [c for c in cards if c in left], over)
            over = over or (seen and what == WINDOW)
    return Order(0, [], over)


def _in_front_of(desktop: int, cards: Sequence[int]) -> None:
    """Put cards directly in front of the desktop."""
    for card in cards:
        ahead = int(_user.GetWindow(desktop, _HWNDPREV) or 0)
        if ahead and ahead != card and not topmost(ahead):
            winapi.place_below(card, ahead)
        elif ahead != card:
            # Nothing but always-on-top windows ahead of it. Going below one of
            # those would make the card always-on-top as well.
            winapi.bring_to_front(card, topmost=False)


def settle(cards: Sequence[int], floating: bool = False) -> None:
    """Park cards in front of the desktop. ``floating`` ones may be over other
    windows, and are only brought out from behind the desktop."""
    cards = [int(c) for c in cards]
    if _user is None or not cards:
        return
    now = look(cards)
    if now.over and not floating:
        for c in cards:
            winapi.send_to_bottom(c)        # also ends always-on-top
        now = look(cards)
    if now.behind:
        _in_front_of(now.desktop, now.behind)
        for c in look(cards).behind:        # the desktop itself is always on top
            winapi.bring_to_front(c, topmost=True)


class Watch:
    """Says when it's worth looking. Showing the desktop always changes which
    window is in front, and asking for that is next to free; walking every
    window isn't quite. So: a few looks after each change, while Windows is
    still moving things, and otherwise one in a while."""

    AFTER, EVERY = 6, 15            # looks after a change; ticks between others

    def __init__(self) -> None:
        self._front = -1
        self._soon = 0
        self._ticks = 0

    def due(self) -> bool:
        front = foreground()
        self._ticks += 1
        if front != self._front:
            self._front, self._soon = front, self.AFTER
        if self._soon > 0 or self._ticks >= self.EVERY:
            self._soon -= 1
            self._ticks = 0
            return True
        return False
