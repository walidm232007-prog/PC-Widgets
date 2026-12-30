"""The Shelf: the island at the top of the screen that keeps files (SHELF.md).

One see-through window, fixed at the top centre of the main display, with the
island drawn inside it. Nothing about it is a widget on the board: it is out
only while a file is coming or while it holds some.

Three things follow from where it sits, over the tabs and title bars people
click all day:

- it lets the mouse through unless the pointer has a reason to be on it. It is
  solid while a drag is being caught (core/dragwatch.py says when) and while
  the pointer is inside the open Shelf, and at no other time. The small pill is
  see-through to clicks, so its hover is read from the pointer's position, not
  from mouse events it never gets;
- it opens only for a pointer that stays on it, or for Ctrl+Alt+S. Opened with
  the keys it waits for the pointer to come and go again, takes files anywhere
  on it, and shows even with nothing on it;
- it isn't there at all over a full-screen app.

The window never changes size. Growing and shrinking are painted, on the main
display's own refresh, because resizing a see-through window stutters. Every
moving value is a Glide: where it came from, where it is going and when it set
off, so a frame is a function of the time alone - a dropped one is skipped, and
the selftest can ask for any moment it likes.
"""
from __future__ import annotations

import math
import time
from typing import List, Optional, Sequence, Tuple

from PySide6.QtCore import (QEasingCurve, QMimeData, QPoint, QPointF, QRect, QRectF, Qt,
                            QTimer, QUrl)
from PySide6.QtGui import (QColor, QCursor, QDrag, QFont, QFontMetricsF, QGuiApplication,
                           QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import QWidget

from ..core import (dock_shell, dragwatch, frameclock, oledrop, shelf as shelf_mod, shelfcopy,
                    typography, winapi)
from ..core.thumbs import Thumbs
from . import theme

# Sizes at 100%.
WINDOW = (560, 220)             # the open Shelf and its shadow fit inside
CATCH = (520, 150)              # what a drag can land on once it is being caught
STRIP = (400, 64)               # where a drag has to touch the top edge
TOP = 8                         # the island hangs this far below the edge
SIZES = {"target": (300, 44, 22), "over": (324, 50, 25), "landed": (300, 44, 22),
         "pill": (66, 32, 16), "open": (452, 152, 30)}

ACCENT = QColor("#FFD60A")
WHITE = QColor(255, 255, 255)
SOFT = QColor(255, 255, 255, 153)
GREY = QColor("#3a3a3c")
RED = QColor("#FF453A")

# The open Shelf: the row of tiles.
ROW_X, ROW_TOP, TILE_Y = 14, 46, 54
TILE_W, TILE_GAP, TILE_PX, TILE_R = 72, 12, 64, 12

# Times in seconds.
LANDED = 2.6
DWELL = 0.35                    # the pointer rests this long before it opens
CLOSE = 0.35                    # and has to be gone this long before it closes
QUIET = 1.2                     # no opening this soon after a drop
GRACE = 0.4                     # a drag that slipped off may come back
NO_DRAG = 0.6                   # caught, but no drag arrived: not a file
RELEASE = 0.15                  # let go: the drop is still on its way here
SIZE_S, FADE_S, EDGE_S, CONTENT_S = 0.34, 0.25, 0.2, 0.2
SWAP_S, BOUNCE_S = 0.13, 0.55   # the count taking the arrow's place


def _bezier(x1, y1, x2, y2) -> QEasingCurve:
    curve = QEasingCurve(QEasingCurve.BezierSpline)
    curve.addCubicBezierSegment(QPointF(x1, y1), QPointF(x2, y2), QPointF(1, 1))
    return curve


SPRING = _bezier(0.3, 1.35, 0.6, 1.0)       # overshoots a little, then settles
EASE = _bezier(0.25, 0.1, 0.25, 1.0)


class Glide:
    """Some numbers on their way from one set of values to another."""

    def __init__(self, *values: float, seconds: float, curve: QEasingCurve) -> None:
        self.start = self.end = tuple(float(v) for v in values)
        self.t0 = -1e9
        self.seconds, self.curve = seconds, curve

    def at(self, now: float) -> Tuple[float, ...]:
        t = (now - self.t0) / self.seconds
        if t >= 1:
            return self.end
        k = self.curve.valueForProgress(max(0.0, t))
        return tuple(a + (b - a) * k for a, b in zip(self.start, self.end))

    def to(self, now: float, *values: float, jump: bool = False) -> None:
        """Set off for ``values`` from wherever it is now."""
        values = tuple(float(v) for v in values)
        if jump:
            self.start = self.end = values
            self.t0 = -1e9
        elif values != self.end:
            self.start, self.end, self.t0 = self.at(now), values, now

    @property
    def done_at(self) -> float:
        return self.t0 + self.seconds


def _px_font(px: int, weight=QFont.Normal) -> QFont:
    """Type sized in pixels, as on the design. typography's sizes are points, a
    third bigger on Windows; its letter spacing for the same number is the
    spacing wanted, so only the size is changed."""
    f = typography.font(px, weight)
    f.setPixelSize(px)
    return f


def _bounce(t: float) -> Tuple[float, float]:
    """(scale, opacity) of a symbol arriving, ``t`` from 0 to 1: up to 130%,
    back to 90%, to 106%, then still."""
    if t <= 0:
        return 0.5, 0.0
    marks = ((0, 0.5), (0.4, 1.3), (0.65, 0.9), (0.85, 1.06), (1, 1.0))
    for (a, x), (b, y) in zip(marks, marks[1:]):
        if t < b:
            k = (t - a) / (b - a)
            return x + (y - x) * (k * k * (3 - 2 * k)), min(1.0, t / 0.4)
    return 1.0, 1.0


class Island(QWidget):
    """The Shelf's window. ``board`` is None in the selftest's renders, and
    ``offscreen`` keeps the window unmapped and the real mouse out of it."""

    def __init__(self, board=None, *, shelf=None, thumbs=None, offscreen: bool = False) -> None:
        super().__init__(None, Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint
                         | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint)
        self.board = board
        self.offscreen = offscreen
        self.setWindowTitle("PC Widgets Shelf")
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        if offscreen:
            self.setAttribute(Qt.WA_DontShowOnScreen)
        self.setMouseTracking(True)

        self.shelf = shelf if shelf is not None else shelf_mod.Shelf(self)
        self.thumbs = thumbs if thumbs is not None else Thumbs(self)
        self.shelf.changed.connect(self._shelf_changed)
        self.shelf.progress.connect(self.update)
        self.shelf.settled.connect(self._copy_settled)
        self.thumbs.ready.connect(lambda _path: self.update())

        # What is happening. ``mode`` is what is drawn, worked out from these.
        self.mode = "hidden"
        self.arming = False             # a drag reached the top; catching
        self.coming = False             # and it carries files
        self.over = False               # and is right over the island
        self.landed = False
        self.opened = False
        self.summoned = False           # opened with the keys: a drop target as it is
        self.visited = False            # and the pointer has been on it since
        self.away = False               # a full-screen app has the display
        self.dragging = False           # a file is on its way out of the Shelf
        self.offer: List[str] = []      # paths or names being dragged in
        self.offer_paths: List[str] = []
        self.drop_title = self.drop_sub = ""
        self.drop_paths: List[str] = []
        self._ended: List[str] = []     # copied off a drive, and not yet said
        self.quiet_until = 0.0
        self.landed_until = 0.0
        self.arrived = -1e9             # when the count began to bounce in
        self.content_from = -1e9        # when what is drawn last changed
        self.on_since: Optional[float] = None     # pointer resting on the pill
        self.off_since: Optional[float] = None    # pointer gone from the open Shelf
        self.scroll = 0.0
        self.hover = ""                 # "clear", "x:<id>", "tile:<id>" or ""
        self.pressed: Optional[Tuple[str, QPointF]] = None

        self.size_ = Glide(*SIZES["pill"], seconds=SIZE_S, curve=SPRING)
        self.shown = Glide(0, seconds=FADE_S, curve=EASE)
        self.edge = Glide(1, 0, 0, seconds=EDGE_S, curve=EASE)    # width, yellow, deep shadow

        self._busy_until = 0.0
        self._ticker = frameclock.Ticker(self._frame)
        self._s = 1.0
        self._through: Optional[bool] = None

        # One-shot waits, each named for what it does when it runs out.
        self._grace = self._once(self._drag_gone)
        self._nothing = self._once(self._not_a_drag)
        self._let_go = self._once(self._released)
        self._settle = self._once(self._landing_over)
        self._upkeep = QTimer(self)
        self._upkeep.timeout.connect(self._keep_up)

        self.hwnd = int(self.winId())
        self._place()
        self.watch: Optional[dragwatch.DragWatch] = None
        self.target: Optional[oledrop.DropTarget] = None
        if not offscreen:
            winapi.make_desktop_window(self.hwnd)
            self.target = oledrop.DropTarget(self)
            self.target.register(self.hwnd)
            self.watch = dragwatch.DragWatch(self._watch_zone, self)
            self.watch.armed.connect(self._armed)
            self.watch.disarmed.connect(self._disarmed)
            self.watch.paused.connect(self.set_away)
            self.watch.polled.connect(self.pointer)
            self.watch.start()
            self._upkeep.start(1000)
            if board is not None:
                board.displays_changed.connect(self._displays_changed)
        self._pass_clicks(True)
        self.shelf.check()
        self.sync()

    def _once(self, call) -> QTimer:
        t = QTimer(self)
        t.setSingleShot(True)
        t.timeout.connect(call)
        return t

    def now(self) -> float:
        return time.perf_counter()

    def shutdown(self) -> None:
        """Off the screen and off the mouse. What it holds stays saved."""
        self._ticker.stop()
        self._upkeep.stop()
        for t in (self._grace, self._nothing, self._let_go, self._settle):
            t.stop()
        if self.watch is not None:
            self.watch.stop()
        if self.target is not None:
            self.target.revoke()
        self.thumbs.shutdown()
        self.shelf.shutdown()
        self.hide()
        self.close()
        self.deleteLater()

    # -- where it is ------------------------------------------------------ #
    def _place(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        g = screen.geometry()
        self._s = screen.logicalDotsPerInch() / 96.0 if not self.offscreen else self._s
        w, h = round(WINDOW[0] * self._s), round(WINDOW[1] * self._s)
        self.setGeometry(g.x() + (g.width() - w) // 2, g.y(), w, h)

    def _displays_changed(self) -> None:
        frameclock.clock().displays_changed()
        self._place()
        self.update()

    def _watch_zone(self) -> QRect:
        """Where a drag has to touch the edge - and where a press that starts
        is not a file on its way here: the strip, and the open Shelf."""
        w = round(STRIP[0] * self._s)
        zone = QRect(self.x() + (self.width() - w) // 2, self.y(), w, round(STRIP[1] * self._s))
        if self.opened:
            zone = zone.united(self._on_screen(self.body()))
        return zone

    def _on_screen(self, r: QRectF) -> QRect:
        s = self._s
        return QRectF(self.x() + r.x() * s, self.y() + r.y() * s,
                      r.width() * s, r.height() * s).toAlignedRect()

    def body(self, now: Optional[float] = None) -> QRectF:
        """The island, in the window at 100%: where it is heading, or with a
        time, where it is then."""
        w, h, _r = self.size_.end if now is None else self.size_.at(now)
        return QRectF((WINDOW[0] - w) / 2, TOP, w, h)

    def _local(self, x: float, y: float) -> QPointF:
        return QPointF((x - self.x()) / self._s, (y - self.y()) / self._s)

    def _pass_clicks(self, on: bool) -> None:
        if on != self._through:
            self._through = on
            if not self.offscreen:
                winapi.set_click_through(self.hwnd, on)

    def _keep_up(self) -> None:
        """Once a second: over any window that got on top of it (dock_shell's
        buried says how one does), and looking after what it holds."""
        if self.isVisible() and dock_shell.buried(self.hwnd):
            winapi.bring_to_front(self.hwnd, topmost=True)

    # -- what to draw ------------------------------------------------------ #
    def _mode(self) -> str:
        if self.away:
            return "hidden"
        if self.summoned:
            return "open"
        if self.coming:
            return "over" if self.over else "target"
        if not self.shelf.items:
            return "hidden"
        if self.opened:
            return "open"
        return "landed" if self.landed else "pill"

    def sync(self) -> None:
        """Work out what to draw and set off for it."""
        now = self.now()
        if not self.opened:
            self.summoned = self.visited = False
        mode, was = self._mode(), self.mode
        still = not winapi.animations_enabled()
        if mode == "hidden":
            self.opened = self.summoned = False
            self.shown.to(now, 0, jump=still or self.away)
        else:
            w, h, r = SIZES[mode]
            if mode == "pill":
                n = len(self.shelf.items)
                w = 66 if n < 10 else 74 if n < 100 else 82
            # Coming from nothing it scales up at its own size, rather than
            # growing out of whatever it last was.
            unseen = self.shown.at(now)[0] <= 0.01
            self.size_.to(now, w, h, r, jump=still or unseen)
            self.shown.to(now, 1, jump=still)
            yellow = self.coming
            self.edge.to(now, {"target": 1.5, "over": 2}.get(mode, 2 if yellow else 1),
                         1 if yellow else 0,
                         1 if mode in ("over", "open") else 0, jump=still or unseen)
        if mode != was:
            self.mode = mode
            if {mode, was} != {"target", "over"}:
                self.content_from = now
            if mode != "open":
                self.hover, self.pressed = "", None
            if still:
                self.content_from = self.arrived = -1e9
        self._busy(max(self.size_.done_at, self.shown.done_at, self.edge.done_at,
                       self.content_from + CONTENT_S + 0.1,
                       self.arrived + SWAP_S + BOUNCE_S))
        self._show()

    def _show(self) -> None:
        wanted = not self.away and (self.mode != "hidden" or self.arming
                                    or self.now() < self._busy_until)
        if wanted and not self.isVisible():
            self.show()
            if not self.offscreen:
                winapi.bring_to_front(self.hwnd, topmost=True)
        elif not wanted and self.isVisible():
            self.hide()
        self.update()

    def _busy(self, until: float) -> None:
        self._busy_until = max(self._busy_until, until)
        if self._busy_until > self.now() and not self.offscreen:
            self._ticker.start()

    def _frame(self) -> None:
        if self.now() >= self._busy_until:
            self._ticker.stop()
            self._show()
        self.update()

    def set_away(self, on: bool) -> None:
        """A full-screen app took the main display, or gave it back."""
        self.away = bool(on)
        if on:
            self._forget_drag()
            self.opened = self.summoned = self.landed = False
            self._busy_until = 0.0
        self.sync()

    def _shelf_changed(self) -> None:
        self.scroll = min(self.scroll, self._scroll_max())
        self.sync()

    # -- a drag coming in --------------------------------------------------- #
    def _armed(self) -> None:
        if self.dragging or self.summoned:
            # One of its own files on its way out; or it is open and takes the
            # drag as it is.
            self.watch.stand_down()
            return
        self._let_go.stop()
        self._grace.stop()
        self.arming, self.opened = True, False
        self._pass_clicks(False)
        self._nothing.start(round(NO_DRAG * 1000))
        self.sync()
        if not self.offscreen:
            winapi.bring_to_front(self.hwnd, topmost=True)

    def _disarmed(self) -> None:
        """The button was let go. If files were over the island the drop itself
        may still be on its way from the other program, and Windows must find
        this window under the pointer when it lands, so it stays solid a moment
        longer."""
        self._nothing.stop()
        if self.arming and self.coming and not self.away:
            self._let_go.start(round(RELEASE * 1000))
        else:
            self._released()

    def _released(self) -> None:
        self._forget_drag()
        self.sync()

    def _forget_drag(self) -> None:
        for t in (self._grace, self._nothing, self._let_go):
            t.stop()
        self.arming = self.coming = self.over = False
        self._pass_clicks(True)

    def _stand_down(self, again: bool) -> None:
        """Get out of the way of a drag that isn't for the Shelf: for good, or
        until it touches the edge once more."""
        self._forget_drag()
        if self.watch is not None:
            self.watch.stand_down(again)
        self.sync()

    def _drag_gone(self) -> None:
        self._stand_down(again=True)

    def _not_a_drag(self) -> None:
        # A selection being swept to the top of a page, a slider, a drawing.
        self._stand_down(again=False)

    # What Windows calls, through oledrop.DropTarget. x and y are physical.
    def drag_enter(self, data, _keys, x, y, allowed) -> int:
        self._nothing.stop()
        if self.dragging or not (self.arming or self.summoned):
            return oledrop.NONE
        offer = oledrop.read_offer(data)
        if not offer.has_files or not oledrop.pick_effect(allowed):
            # Not from in here: Windows is in the middle of asking.
            if not self.summoned:
                QTimer.singleShot(0, lambda: self._stand_down(again=False))
            return oledrop.NONE
        self._grace.stop()
        self.coming = True
        self.offer, self.offer_paths = offer.names, offer.paths[:3]
        self.over = self._is_over(x, y)
        self.sync()
        return oledrop.COPY | oledrop.LINK

    def drag_over(self, _keys, x, y, _allowed) -> int:
        if not self.coming:
            return oledrop.NONE
        self._grace.stop()
        over = self._is_over(x, y)
        if over != self.over:
            self.over = over
            self.sync()
        return oledrop.COPY | oledrop.LINK

    def drag_leave(self) -> None:
        if self.coming:
            self.over = False
            if self.summoned:
                self.coming = False
            else:
                self._grace.start(round(GRACE * 1000))
            self.sync()

    def drop(self, data, _keys, _x, _y, _allowed) -> int:
        if self.dragging:
            return oledrop.NONE
        offer = oledrop.read_offer(data)
        self._forget_drag()
        if offer.paths:
            added = self.shelf.add_paths(offer.paths)
        else:
            got = [(v.name, data.contents(v)) for v in offer.virtual]
            read = [(n, b) for n, b in got if b]
            added = self.shelf.add_virtual(read, offer.url) if read else None
        if added is None or not (added.items or added.already):
            self.sync()
            return oledrop.NONE
        self._arrived(added)
        return oledrop.COPY | oledrop.LINK

    def _is_over(self, x, y) -> bool:
        # A little slack, and the gap above it: the pointer pressed against
        # the top edge is over the island as far as anyone can tell.
        return self.body().adjusted(-4, -TOP, 4, 4).contains(self._local(x, y))

    def _arrived(self, added) -> None:
        """Say what arrived, unless the open Shelf is there to show it."""
        if self.opened:
            self.scroll = 0.0
            self.sync()
        else:
            self.land(added)

    def receive(self, paths: Sequence[str]) -> bool:
        """Files from Explorer's Send to menu. False if none could be kept."""
        added = self.shelf.add_paths(paths)
        if not (added.items or added.already):
            return False
        self._arrived(added)
        return True

    def land(self, added) -> None:
        """Files arrived: say what, bounce the count in, then settle."""
        now, n = self.now(), len(self.shelf.items)
        fresh = len(added.items)
        shown = added.items or self.shelf.items[:added.already]
        self.drop_title = shelf_mod.describe([i.name for i in shown])
        self.drop_paths = [i.path for i in shown[:3]]
        if not fresh:
            self.drop_sub = "Already on the Shelf"
        elif added.copying:
            self.drop_sub = "Copying · leave the drive in"
        elif n == fresh:
            self.drop_sub = "On the Shelf"
        else:
            self.drop_sub = f"On the Shelf · {n} items"
        self.landed, self.opened = True, False
        self.scroll = 0.0
        self.quiet_until = now + QUIET
        self.arrived = now
        self._settle.start(round(LANDED * 1000))
        self.sync()

    def _copy_settled(self, id: str, how: str) -> None:
        """A copy off a USB stick ended. Once the last has, say so, so it's
        plain that the stick isn't needed any more - or that it still is."""
        if how != shelfcopy.GONE:
            self._ended.append(id)
        items = self.shelf.items
        if any(self.shelf.copying(i.id) is not None for i in items):
            return
        ended = [i for i in items if i.id in self._ended]
        left = [i for i in ended if i.stick]
        self._ended = []
        # Never on top of something else going on; the open Shelf says it anyway.
        if not ended or self.opened or self.arming or self.dragging or self.away:
            self.update()
            return
        shown = left or ended
        self.drop_title = shelf_mod.describe([i.name for i in shown])
        self.drop_sub = "Not copied · leave the drive in" if left else "Copied · the drive can go"
        self.drop_paths = [i.path for i in shown[:3]]
        if not self.landed:
            self.landed, self.arrived = True, self.now()
        self._settle.start(round(LANDED * 1000))
        self.sync()

    def _landing_over(self) -> None:
        self.landed = False
        self.sync()

    # -- the pointer --------------------------------------------------------- #
    def pointer(self, held: bool, pos: QPoint) -> None:
        """Where the pointer is, about thirty times a second."""
        if self.away or self.arming or self.dragging:
            return
        now, at = self.now(), self._local(pos.x(), pos.y())
        body = self.body().adjusted(-4, -TOP, 4, 4) if self.summoned else self.body()
        inside = self.mode != "hidden" and body.contains(at)
        if self.opened:
            # Solid only under the pointer: its shadow, and everything round
            # it, belong to the window beneath.
            self._pass_clicks(not inside and self.pressed is None)
            if inside or self.pressed is not None:
                self.off_since = None
                self.visited = True
            elif self.summoned and not self.visited:
                pass                    # the pointer is still on its way
            elif self.off_since is None:
                self.off_since = now
                self._set_hover("")
            elif now - self.off_since >= CLOSE:
                self.close_shelf()
            return
        if not inside or held or now < self.quiet_until or self.mode not in ("pill", "landed"):
            self.on_since = None
        elif self.on_since is None:
            self.on_since = now
        elif now - self.on_since >= DWELL:
            self.open_shelf()

    def summon(self) -> None:
        """Ctrl+Alt+S: open, with or without anything on it, or close again."""
        if self.away or self.arming or self.dragging:
            return
        if self.opened:
            self.close_shelf()
            return
        self.summoned, self.visited = True, False
        self.open_shelf()
        # Out of the way until the pointer comes.
        self._pass_clicks(True)
        if not self.offscreen:
            winapi.bring_to_front(self.hwnd, topmost=True)

    def open_shelf(self) -> None:
        self.opened, self.landed = True, False
        self.on_since = self.off_since = None
        self._settle.stop()
        self.scroll = 0.0
        self.shelf.check()
        self._pass_clicks(False)
        self.sync()

    def close_shelf(self) -> None:
        self.opened = self.summoned = False
        if not self.arming:
            self.coming = self.over = False
        self.on_since = self.off_since = None
        self._pass_clicks(True)
        self.sync()

    def tile_rect(self, i: int) -> QRectF:
        """Tile ``i``'s column, in the island's own coordinates."""
        return QRectF(ROW_X + i * (TILE_W + TILE_GAP) - self.scroll, TILE_Y, TILE_W, 90)

    def x_rect(self, i: int) -> QRectF:
        t = self.tile_rect(i)
        return QRectF(t.right() + 2 - 20, t.top() - 6, 20, 20)

    def clear_rect(self) -> QRectF:
        w = QFontMetricsF(_px_font(12, QFont.Medium)).horizontalAdvance("Clear") + 24
        return QRectF(SIZES["open"][0] - 9 - w, 9, w, 26)

    def _scroll_max(self) -> float:
        n = len(self.shelf.items)
        return max(0.0, n * (TILE_W + TILE_GAP) - TILE_GAP - (SIZES["open"][0] - 2 * ROW_X))

    def part_at(self, window_pos: QPointF) -> str:
        """What is under a point in the window: "clear", "x:<id>",
        "tile:<id>", or "" for the rest of the open Shelf."""
        if not self.opened:
            return ""
        p = QPointF(window_pos.x() / self._s, window_pos.y() / self._s) - self.body().topLeft()
        if self.shelf.items and self.clear_rect().contains(p):
            return "clear"
        if p.y() >= ROW_TOP and ROW_X - 2 <= p.x() <= SIZES["open"][0] - ROW_X + 2:
            items = self.shelf.items
            for i, item in enumerate(items):
                if self.x_rect(i).contains(p):
                    return "x:" + item.id
            for i, item in enumerate(items):
                if self.tile_rect(i).contains(p):
                    return "tile:" + item.id
        return ""

    def _set_hover(self, part: str) -> None:
        if part != self.hover:
            self.hover = part
            self.update()

    def mouseMoveEvent(self, e) -> None:
        if self.pressed is not None and self.pressed[0].startswith("tile:"):
            moved = e.position() - self.pressed[1]
            if math.hypot(moved.x(), moved.y()) > 6 * self._s:
                part, self.pressed = self.pressed[0], None
                self._drag_out(part[5:])
            return
        self._set_hover(self.part_at(e.position()))

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton and self.opened:
            self.pressed = (self.part_at(e.position()), e.position())

    def mouseReleaseEvent(self, e) -> None:
        if e.button() != Qt.LeftButton or self.pressed is None:
            return
        part, self.pressed = self.pressed[0], None
        if part != self.part_at(e.position()):
            return
        if part == "clear":
            self.shelf.clear()
        elif part.startswith("x:"):
            self.shelf.remove(part[2:])
            self._set_hover(self.part_at(e.position()) if self.opened else "")
        if not self.opened:
            self._pass_clicks(True)

    def leaveEvent(self, _e) -> None:
        self._set_hover("")

    def wheelEvent(self, e) -> None:
        d = e.pixelDelta() if not e.pixelDelta().isNull() else e.angleDelta() * 0.7
        step = d.x() if abs(d.x()) > abs(d.y()) else d.y()
        self.scroll = max(0.0, min(self._scroll_max(), self.scroll - step))
        self._set_hover(self.part_at(e.position()))
        self.update()
        e.accept()

    # -- a file going out ------------------------------------------------- #
    def out_mime(self, item) -> QMimeData:
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(item.path)])
        return md

    def _drag_out(self, item_id: str) -> None:
        """Hand a file to wherever it is dropped, as Explorer would: the place it
        is dropped on moves it within a drive and copies it to another, and Ctrl
        and Shift choose. One still being copied off a stick can only be copied."""
        item = next((i for i in self.shelf.items if i.id == item_id), None)
        if item is None or self.shelf.is_missing(item.id):
            return
        drag = QDrag(self)
        drag.setMimeData(self.out_mime(item))
        px = round(TILE_PX * self._s)
        picture = QPixmap(px, px)
        picture.fill(Qt.transparent)
        p = QPainter(picture)
        self._hints(p)
        p.scale(self._s, self._s)
        self._paint_thumb(p, QRectF(0, 0, TILE_PX, TILE_PX), item.path, TILE_R)
        p.end()
        drag.setPixmap(picture)
        drag.setHotSpot(QPoint(px // 2, px // 2))
        self.dragging = True
        self._set_hover("")
        # Out of its way: what the file is going to may be right underneath.
        self._pass_clicks(True)
        halfway = self.shelf.copying(item.id) is not None
        try:
            drag.exec(Qt.CopyAction if halfway
                      else Qt.CopyAction | Qt.MoveAction | Qt.LinkAction)
        finally:
            self.dragging = False
            # Whatever exec returns: for a file Explorer moved it is "nothing",
            # the same as for a drag given up.
            if not halfway:
                self.shelf.sent_out(item.id)
            # Wherever it went, the pointer is most likely gone from here.
            if not self._on_screen(self.body()).contains(QCursor.pos()):
                self.close_shelf()

    # -- painting ------------------------------------------------------------ #
    @staticmethod
    def _hints(p: QPainter) -> None:
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.setRenderHint(QPainter.TextAntialiasing)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        if self.arming and not self.away:
            # Invisible but not empty: Windows sends a drag straight through
            # pixels that are fully see-through.
            w, h = CATCH[0] * self._s, CATCH[1] * self._s
            p.fillRect(QRectF((self.width() - w) / 2, 0, w, h), QColor(0, 0, 0, 1))
        elif self.summoned:             # the same, for the gap above it
            b, s = self.body(), self._s
            p.fillRect(QRectF(b.x() * s, 0, b.width() * s, b.bottom() * s), QColor(0, 0, 0, 1))
        img = self.render_at(self.now())
        if img is not None:
            p.drawImage(0, 0, img)
        p.end()

    def render_at(self, now: float) -> Optional[QImage]:
        """The island at one moment, or None while there is nothing to see.

        On a straight-alpha image, as the dock draws itself: on a premultiplied
        one Qt sets text with ClearType, and the letters get coloured edges."""
        shown = self.shown.at(now)[0]
        if shown <= 0.004:
            return None
        s = self._s
        img = QImage(round(WINDOW[0] * s), round(WINDOW[1] * s), QImage.Format_ARGB32)
        img.fill(Qt.transparent)
        p = QPainter(img)
        self._hints(p)
        p.scale(s, s)
        p.setOpacity(min(1.0, shown))
        # In and out it scales from 55%, from the middle of its top edge.
        k = 0.55 + 0.45 * shown
        p.translate(WINDOW[0] / 2, TOP)
        p.scale(k, k)
        p.translate(-WINDOW[0] / 2, -TOP)
        self._paint(p, now)
        p.end()
        return img

    def _paint(self, p: QPainter, now: float) -> None:
        body = self.body(now)
        r = min(self.size_.at(now)[2], body.height() / 2)
        width, yellow, deep = self.edge.at(now)
        self._paint_shadow(p, body, deep)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0))
        p.drawRoundedRect(body, r, r)

        p.save()
        clip = QPainterPath()
        clip.addRoundedRect(body, r, r)
        p.setClipPath(clip)
        # Hiding, it takes what it last showed along with it.
        mode = self.mode if self.mode != "hidden" else getattr(self, "_drawn", "pill")
        self._drawn = mode
        delay = {"pill": 0.1, "open": 0.08}.get(mode, 0.0)
        fade = max(0.0, min(1.0, (now - self.content_from - delay) / CONTENT_S))
        opacity = p.opacity()
        # Laid out for where the island is heading, and centred on where it is,
        # so nothing in it slides about while it grows.
        end = SIZES[mode] if mode != "pill" else self.size_.end
        p.translate(body.center().x() - end[0] / 2, body.y())
        if mode != "landed":
            p.setOpacity(opacity * fade)
        if mode == "pill":
            self._paint_pill(p, end[0], end[1])
        elif mode == "open":
            self._paint_open(p)
        else:
            self._paint_wide(p, end[0], end[1], mode, now, opacity, fade)
        p.restore()

        half = width / 2
        edge = QColor(255, 255, 255, 46)
        colour = QColor(*(round(a + (b - a) * yellow) for a, b in
                          zip(edge.getRgb(), ACCENT.getRgb())))
        p.setPen(QPen(colour, width))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(body.adjusted(half, half, -half, -half), r - half, r - half)

    def _paint_shadow(self, p: QPainter, body: QRectF, deep: float) -> None:
        """The shadow it is heading for, stretched to where it is: a new blur
        for every size on the way would be made and thrown away each frame."""
        w, h, r = self.size_.end
        opacity = p.opacity()
        for blur, alpha, dy, share in ((14, 89, 4, 1 - deep), (34, 128, 14, deep)):
            hit = theme.shadow_image(w, h, r, blur, alpha) if share > 0.01 else None
            if hit is None:
                continue
            img, pad = hit
            p.setOpacity(opacity * min(1.0, share))
            p.drawImage(body.adjusted(-pad, -pad + dy, pad, pad + dy), img)
        p.setOpacity(opacity)

    # The parts, each in the island's own coordinates.
    def _paint_wide(self, p, w, h, mode, now, opacity, fade) -> None:
        """Catching, over and landed: ring, two lines, picture. The previews
        and the ring sit concentric with the round ends."""
        ring = QRectF(round((h - 26) / 2) - 1, (h - 26) / 2, 26, 26)
        preview = QRectF(w - (h / 2 - 7) - 30, (h - 30) / 2, 30, 30)
        full = mode in ("over", "landed")
        self._ring(p, ring, ACCENT if full else QColor(255, 255, 255, 56))
        if mode == "landed":
            # The arrow shrinks away, then the count bounces in where it was.
            gone = min(1.0, (now - self.arrived) / SWAP_S)
            if gone < 1:
                self._about(p, ring.center(), 1 - 0.7 * gone, opacity * (1 - gone),
                            lambda: self._tray_arrow(p, ring))
            size, seen = _bounce((now - self.arrived - SWAP_S) / BOUNCE_S)
            if seen > 0:
                self._about(p, ring.center(), size, opacity * seen,
                            lambda: self._count(p, ring))
            p.setOpacity(opacity * fade)
            title, sub, paths, n = (self.drop_title, self.drop_sub, self.drop_paths,
                                    len(self.drop_paths))
        else:
            self._tray_arrow(p, ring)
            title = "Drop to keep"
            sub = shelf_mod.describe(self.offer) if mode == "over" and self.offer \
                else "on the Shelf"
            paths, n = self.offer_paths, min(3, len(self.offer))
        left = ring.right() + 10
        width = preview.left() - 10 - left
        top = (h - 30) / 2
        self._line(p, QRectF(left, top, width, 16), title, _px_font(13, QFont.Medium), WHITE)
        self._line(p, QRectF(left, top + 16, width, 14), sub, _px_font(11), SOFT)
        p.setOpacity(opacity if mode == "landed" else p.opacity())
        self._stack(p, preview, paths, max(1, n))

    def _paint_pill(self, p, w, h) -> None:
        items = self.shelf.items
        thumb = QRectF(10, (h - 22) / 2, 22, 22)
        if items:
            self._paint_thumb(p, thumb, items[0].path, 6, self.shelf.is_missing(items[0].id))
            busy = [f for f in (self.shelf.copying(i.id) for i in items) if f is not None]
            if busy:
                self._paint_far(p, thumb, 6, sum(busy) / len(busy))
        left = thumb.right() + 8
        self._line(p, QRectF(left, 0, w - 10 - left, h), str(len(items) or 1),
                   _px_font(13, QFont.DemiBold), ACCENT)

    def _paint_open(self, p) -> None:
        w, h, _r = SIZES["open"]
        items = self.shelf.items
        ring = QRectF(9, 9, 26, 26)
        self._ring(p, ring, ACCENT)
        if self.coming or not items:
            self._tray_arrow(p, ring)
        else:
            self._count(p, ring)
        clear = self.clear_rect()
        missing = sum(1 for i in items if self.shelf.is_missing(i.id))
        n = len(items)
        sub = f"{n} item{'' if n == 1 else 's'} · "
        if self.coming:
            what = shelf_mod.describe(self.offer) if self.offer else ""
            sub = "Drop to keep" + (f" · {what}" if what else "")
        elif not n:
            sub = "Nothing on it yet"
        elif missing:
            sub += ("one has" if missing == 1 else f"{missing} have") + " gone missing"
        elif any(self.shelf.copying(i.id) is not None for i in items):
            sub += "copying, leave the drive in"
        elif any(i.stick for i in items):
            on = sum(1 for i in items if i.stick)
            sub += ("one is" if on == 1 else f"{on} are") + " still on the drive"
        else:
            sub += f"drag {'it' if n == 1 else 'one'} out to use it"
        room = clear.left() - 10 - 45
        self._line(p, QRectF(45, 8, room, 15), "Shelf", _px_font(13, QFont.DemiBold), WHITE,
                   Qt.AlignLeft)
        self._line(p, QRectF(45, 23, room, 13), sub, _px_font(11), SOFT, Qt.AlignLeft)
        if not items:
            self._paint_empty(p, QRectF(ROW_X, TILE_Y - 4, w - 2 * ROW_X, h - TILE_Y - 10))
            return
        lit = self.hover == "clear"
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 62 if lit else 41))
        p.drawRoundedRect(clear, 13, 13)
        self._line(p, clear.adjusted(0, -0.5, 0, -0.5), "Clear", _px_font(12, QFont.Medium), WHITE)

        p.save()
        row = QRectF(ROW_X, ROW_TOP, w - 2 * ROW_X, h - ROW_TOP)
        p.setClipRect(row.adjusted(-2, 0, 2, 0), Qt.IntersectClip)
        for i, item in enumerate(items):
            t = self.tile_rect(i)
            if t.right() < row.left() - 4 or t.left() > row.right() + 4:
                continue
            gone = self.shelf.is_missing(item.id)
            pic = QRectF(t.left() + 4, t.top(), TILE_PX, TILE_PX)
            self._paint_thumb(p, pic, item.path, TILE_R, gone)
            far = self.shelf.copying(item.id)
            if far is not None and not gone:
                self._paint_far(p, pic, TILE_R, far)
            self._line(p, QRectF(t.left() - 4, t.top() + 70, TILE_W + 8, 13),
                       "Missing" if gone else item.name, _px_font(11),
                       QColor("#FF6961") if gone else QColor(255, 255, 255, 217))
        # Tiles that run on past the ends fade into the black.
        for on, x, a, b in ((self.scroll > 0.5, row.left() - 2, 255, 0),
                            (self.scroll < self._scroll_max() - 0.5, row.right() - 22, 0, 255)):
            if on:
                g = QLinearGradient(x, 0, x + 24, 0)
                g.setColorAt(0, QColor(0, 0, 0, a))
                g.setColorAt(1, QColor(0, 0, 0, b))
                p.fillRect(QRectF(x, row.top(), 24, row.height()), g)
        for i, item in enumerate(items):
            if self.hover in ("x:" + item.id, "tile:" + item.id):
                self._x_button(p, self.x_rect(i), self.hover[0] == "x")
        p.restore()

    def _paint_empty(self, p, r: QRectF) -> None:
        """Opened with nothing on it: where to drop something."""
        pen = QPen(ACCENT if self.coming else QColor(255, 255, 255, 62), 1.5)
        pen.setDashPattern([4, 3.5])
        p.setPen(pen)
        p.setBrush(QColor(255, 214, 10, 22) if self.coming else Qt.NoBrush)
        p.drawRoundedRect(r, 18, 18)
        self._line(p, r, "Drop files here to keep them handy", _px_font(12), SOFT)

    @staticmethod
    def _about(p, centre: QPointF, size: float, opacity: float, draw) -> None:
        p.save()
        p.setOpacity(opacity)
        p.translate(centre)
        p.scale(size, size)
        p.translate(-centre)
        draw()
        p.restore()

    @staticmethod
    def _line(p, r: QRectF, text: str, font: QFont, colour, align=Qt.AlignHCenter) -> None:
        p.setFont(font)
        p.setPen(colour)
        fits = QFontMetricsF(font).elidedText(text, Qt.ElideMiddle, r.width() + 0.5)
        p.drawText(r, align | Qt.AlignVCenter | Qt.TextDontClip | Qt.TextSingleLine, fits)

    @staticmethod
    def _ring(p, r: QRectF, colour) -> None:
        p.setPen(QPen(colour, 3))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(r.center(), 11.5, 11.5)

    def _count(self, p, r: QRectF) -> None:
        n = len(self.shelf.items)
        self._line(p, r.adjusted(-4, 0, 4, 0), str(n),
                   _px_font(12 if n < 100 else 9, QFont.DemiBold), ACCENT)

    @staticmethod
    def _tray_arrow(p, r: QRectF) -> None:
        pen = QPen(ACCENT, 2)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        path = QPainterPath()
        for line in (((13, 7), (13, 15.5)), ((9.6, 12.2), (13, 15.6), (16.4, 12.2)),
                     ((8, 17.2), (8, 19), (18, 19), (18, 17.2))):
            path.moveTo(r.x() + line[0][0], r.y() + line[0][1])
            for x, y in line[1:]:
                path.lineTo(r.x() + x, r.y() + y)
        p.drawPath(path)

    def _stack(self, p, r: QRectF, paths: Sequence[str], n: int) -> None:
        """What is being dragged: the first picture, up to two fanned behind."""
        opacity = p.opacity()
        for i, dx, turn in ((2, 5, 8), (1, -5, -9)):
            if i < n:
                p.save()
                p.setOpacity(opacity * 0.85)
                p.translate(r.center() + QPointF(dx, 1))
                p.rotate(turn)
                self._paint_thumb(p, QRectF(-13, -13, 26, 26), paths[i] if i < len(paths) else "", 7)
                p.restore()
        self._paint_thumb(p, r, paths[0] if paths else "", 7)

    def _paint_thumb(self, p, r: QRectF, path: str, radius: float, missing: bool = False) -> None:
        """A file's picture filling the square, or its icon on grey; a framed
        hill while there is nothing to show yet."""
        shape = QPainterPath()
        shape.addRoundedRect(r, radius, radius)
        k = r.width() / 64
        if missing:
            self._paint_missing(p, r, shape, k)
            return
        got = self.thumbs.get(path) if path else None
        if got is None:
            p.fillPath(shape, GREY)
            pen = QPen(QColor(255, 255, 255, 178), 2.8 * k)
            pen.setJoinStyle(Qt.RoundJoin)
            p.save()
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            o = r.center()
            p.drawRoundedRect(QRectF(o.x() - 14 * k, o.y() - 12 * k, 28 * k, 24 * k), 4 * k, 4 * k)
            hill = QPainterPath(QPointF(o.x() - 11 * k, o.y() + 8 * k))
            for x, y in ((-4, 1), (1, 6), (5, 2), (11, 8)):
                hill.lineTo(o.x() + x * k, o.y() + y * k)
            p.drawPath(hill)
            p.restore()
            return
        img, picture = got
        if picture:
            side = min(img.width(), img.height())
            part = QRectF((img.width() - side) / 2, (img.height() - side) / 2, side, side)
            # Filled as a texture rather than clipped: a clip's edge isn't
            # smooth, and at 22 px the corners are most of the picture.
            layer = QImage(max(1, round(r.width() * self._s * 2)),
                           max(1, round(r.height() * self._s * 2)), QImage.Format_ARGB32_Premultiplied)
            layer.fill(Qt.transparent)
            q = QPainter(layer)
            self._hints(q)
            box = QRectF(layer.rect())
            q.setPen(Qt.NoPen)
            q.setBrush(Qt.black)
            rr = radius * box.width() / r.width()
            q.drawRoundedRect(box, rr, rr)
            q.setCompositionMode(QPainter.CompositionMode_SourceIn)
            q.drawImage(box, img, part)
            q.end()
            p.drawImage(r, layer)
        else:
            p.fillPath(shape, GREY)
            icon = QRectF(0, 0, 46 * k, 46 * k)
            icon.moveCenter(r.center())
            p.drawImage(icon, img)

    @staticmethod
    def _paint_far(p, r: QRectF, radius: float, far: float) -> None:
        """How much of a file has been copied: a ring filling over its picture."""
        k = r.width() / 64
        p.save()
        shape = QPainterPath()
        shape.addRoundedRect(r, radius, radius)
        p.fillPath(shape, QColor(0, 0, 0, 150))
        size = 13 * k if k > 0.6 else 19 * k            # still a ring at 22 px
        wide = 3.5 * k if k > 0.6 else 6.5 * k
        ring = QRectF(-size, -size, 2 * size, 2 * size).translated(r.center())
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 80), wide))
        p.drawEllipse(ring)
        pen = QPen(ACCENT, wide)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        p.drawArc(ring, 90 * 16, -round(360 * 16 * max(0.02, min(1.0, far))))
        p.restore()

    @staticmethod
    def _paint_missing(p, r: QRectF, shape: QPainterPath, k: float) -> None:
        p.save()
        opacity = p.opacity()
        p.setOpacity(opacity * 0.3)
        p.fillPath(shape, QColor("#F2F2F7"))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#C7C7CC"))
        for y, w in ((13, 38), (22, 30), (31, 35), (40, 32), (49, 21)):
            p.drawRoundedRect(QRectF(r.x() + 13 * k, r.y() + y * k, w * k, 4 * k), 2 * k, 2 * k)
        p.setOpacity(opacity)
        c = r.center()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(RED, 2.5 * k))
        p.drawEllipse(c, 11.5 * k, 11.5 * k)
        pen = QPen(RED, 2.2 * k)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        p.drawLine(QPointF(c.x(), c.y() - 5.2 * k), QPointF(c.x(), c.y() + k))
        p.setPen(Qt.NoPen)
        p.setBrush(RED)
        p.drawEllipse(QPointF(c.x(), c.y() + 5 * k), 1.4 * k, 1.4 * k)
        p.restore()

    @staticmethod
    def _x_button(p, r: QRectF, lit: bool) -> None:
        p.setPen(QPen(QColor(255, 255, 255, 46), 1))
        p.setBrush(QColor("#5a5a5e") if lit else GREY)
        p.drawEllipse(r.adjusted(0.5, 0.5, -0.5, -0.5))
        pen = QPen(WHITE, 1.6)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        c = r.center()
        p.drawLine(c + QPointF(-3, -3), c + QPointF(3, 3))
        p.drawLine(c + QPointF(3, -3), c + QPointF(-3, 3))
