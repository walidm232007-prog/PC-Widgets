"""
whatsnew.py
===========
The window that opens once after an update and says what it brought, in the
words of widgets/releases.py. Settings › Updates opens it again.

The pictures are the real thing where they can be, as the gallery's are: a tile
painted offscreen in the person's own theme, the Shelf's island drawing itself.
None of them reads anything of the person's: sample data, and photos that come
with the app. A release adds a picture by adding a function to ART.
"""

from __future__ import annotations

import math
import os
from typing import Callable, Dict, List, Optional, Sequence

from PySide6.QtCore import QObject, QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (QBrush, QColor, QFont, QIcon, QImage, QLinearGradient, QPainter, QPen)
from PySide6.QtWidgets import (QApplication, QGridLayout, QHBoxLayout, QSizePolicy, QVBoxLayout,
                               QWidget)

from ..core import startup, winapi
from ..releases import Feature, Release
from . import previews, theme
from .chrome import Chrome
from .theme import Button, Cached, IconTile, Text

ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "assets")

WIDTH = 760                     # the window, without its shadow
SIDE = 28                       # its margins
GAP = 14                        # between the pictures
ART_H = 176                     # a picture; the first one, across both columns, too


# --------------------------------------------------------------------------- #
#  The pictures: each paints ``w`` x ``h`` on ``p``, for the look of ``board``
# --------------------------------------------------------------------------- #
def _cards(p: QPainter, w: float, h: float, board, cards: Sequence) -> None:
    """Tiles side by side in the middle, then let go of. A tile that couldn't
    be made is left out."""
    cards = [c for c in cards if c is not None]
    dev = p.deviceTransform().m11()
    each = w / max(1, len(cards)) if len(cards) == 1 else h
    left = (w - each * len(cards)) / 2.0
    for i, card in enumerate(cards):
        card.opacity_ = board.state.opacity
        card.glass_tint = board.state.glass_tint
        img = previews.compose(card, round(each * dev), round(h * dev), pad=16 * dev, max_scale=dev)
        p.drawImage(QRectF(left + i * each, 0, each, h), img)
        card.close()
        card.deleteLater()


def _tile(kind: str, size: str, face: str = "", **config) -> Callable:
    def draw(p, w, h, board) -> None:
        card = previews.sample(kind, size, board.palette, board.glass, face)
        if card is not None:
            card.config.update(config)
        _cards(p, w, h, board, [card])
    return draw


def _glass_text(p, w, h, board) -> None:
    cards = [previews.sample(kind, "small", board.palette, board.glass, face)
             for kind, face in (("clock", "digital"), ("disk", ""))]
    for card in cards:
        if card is not None:
            card.config["text"] = "glass"
    _cards(p, w, h, board, cards)


def _photo_clock(p, w, h, board) -> None:
    """Treetops in front of the time. Their outline comes with the app, so
    nothing has to be looked for while the window opens."""
    card = previews.sample("clock", "medium", board.palette, board.glass, "photo")
    if card is not None:
        path = os.path.join(ASSETS, "weather", "snow.jpg")
        photo = QImage(path)
        outline = QImage(photo.size(), QImage.Format_Alpha8)
        grey = QImage(os.path.join(ASSETS, "whatsnew", "snow-outline.png"))
        if not photo.isNull() and grey.size() == photo.size():
            grey = grey.convertToFormat(QImage.Format_Grayscale8)
            grey.reinterpretAsFormat(QImage.Format_Alpha8)
            outline = grey
            card.config["image"] = path
            card.cut_out = True
            card._subject = lambda: (photo, outline)
        card._shown = ("", "10:09", "AM")
    _cards(p, w, h, board, [card])


def _desk(p, w, h) -> None:
    """A made-up desktop behind the Shelf and the dock."""
    g = QLinearGradient(0, 0, w, h)
    g.setColorAt(0.0, QColor("#1d2b64"))
    g.setColorAt(0.55, QColor("#5b4b9a"))
    g.setColorAt(1.0, QColor("#d9788f"))
    p.fillRect(QRectF(0, 0, w, h), g)


class _Kept(QObject):
    """A Shelf with four of the app's own photos on it, and their pictures. It
    never touches the person's Shelf."""

    changed, progress, settled, ready = Signal(), Signal(), Signal(str, str), Signal(str)

    def __init__(self) -> None:
        super().__init__()
        from ..core.shelf import Item
        names = (("snow", "Trees.jpg"), ("partly", "Clouds.jpg"), ("clear", "Sun.jpg"),
                 ("storm", "Storm.jpg"), ("fog", "Park.jpg"))
        self.items = [Item(k, os.path.join(ASSETS, "weather", k + ".jpg"), name, False, 1, 0.0,
                           False) for k, name in names]

    def check(self) -> None: pass
    def shutdown(self) -> None: pass
    def is_missing(self, _id) -> bool: return False
    def copying(self, _id): return None

    def get(self, path):
        img = QImage(path)
        return None if img.isNull() else (img, True)


def _shelf(p, w, h, board) -> None:
    from .island import WINDOW, Island
    _desk(p, w, h)
    kept = _Kept()
    isl = Island(None, shelf=kept, thumbs=kept, offscreen=True)
    try:
        isl._s = p.deviceTransform().m11()
        isl.open_shelf()
        img = isl.render_at(isl.now() + 5.0)
    finally:
        isl.shutdown()
    if img is not None:
        p.drawImage(QRectF((w - WINDOW[0]) / 2.0, 0, *WINDOW), img)


def _magnify(p, w, h, board) -> None:
    """The dock with the pointer on an icon: the dock's own bulge
    (dock.GlassDock._bend_row) over made-up apps."""
    _desk(p, w, h)
    apps = (("folder", "#0a84ff"), ("search", "#30b0c7"), ("photo", "#ff9f0a"),
            ("gallery", "#5e5ce6"), ("moon", "#bf5af2"), ("settings", "#8e8e93"))
    size, gap, gain, reach = 30.0, 7.0, 0.75, 92.0
    step = size + gap
    at = 2 * step + size / 2                    # over the third
    base = h - 30.0

    def moved(x):
        d = max(-reach, min(reach, x - at))
        return x + gain * (d / 2 + reach / (2 * math.pi) * math.sin(math.pi * d / reach))

    spots = []
    for i in range(len(apps)):
        x0, x1 = moved(i * step), moved(i * step + size)
        spots.append((x0, x1 - x0))
    a, b = spots[0][0], spots[-1][0] + spots[-1][1]
    shift = (w - (b - a)) / 2.0 - a
    capsule = QRectF(a + shift - 11, base - size - 9, b - a + 22, size + 18)
    path = theme.smooth(capsule, 15)
    p.fillPath(path, QColor(255, 255, 255, 52))
    p.setPen(QPen(QColor(255, 255, 255, 110), 1.0))
    p.setBrush(Qt.NoBrush)
    p.drawPath(path)
    for (glyph, colour), (x, wide) in zip(apps, spots):
        r = QRectF(x + shift, base - wide, wide, wide)
        tone = QColor(colour)
        g = QLinearGradient(r.topLeft(), r.bottomLeft())
        g.setColorAt(0.0, tone.lighter(125))
        g.setColorAt(1.0, tone.darker(108))
        p.fillPath(theme.smooth(r, wide * 0.24), g)
        k = wide * 0.25
        theme.glyph(p, glyph, r.adjusted(k, k, -k, -k), "#ffffff", 1.6 * wide / size)
    # The pointer, on the icon it has grown.
    x, wide = spots[2]
    tip = QPointF(x + shift + wide * 0.56, base - wide * 0.42)
    arrow = [(0, 0), (0, 16.5), (3.9, 12.9), (6.4, 18.6), (9.0, 17.5), (6.5, 11.9), (11.8, 11.5)]
    p.setPen(QPen(QColor("#ffffff"), 1.3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(QColor("#000000"))
    p.drawPolygon([tip + QPointF(*pt) for pt in arrow])


ART: Dict[str, Callable] = {
    "shelf": _shelf,
    "timer": _tile("timer", "medium"),
    "headlines": _tile("headlines", "medium"),
    "duesoon": _tile("duesoon", "medium"),
    "photoclock": _photo_clock,
    "glasstext": _glass_text,
    "magnify": _magnify,
}


class Picture(Cached, QWidget):
    """A picture in a rounded well, drawn when it's first needed and again
    when the theme or the glass changes."""

    def __init__(self, art: str, board) -> None:
        super().__init__()
        self.art, self.board = art, board
        self._image: Optional[QImage] = None
        self.setFixedHeight(ART_H)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def draw(self) -> None:
        dpr = self.devicePixelRatioF()
        img = QImage(max(1, round(self.width() * dpr)), max(1, round(self.height() * dpr)),
                     QImage.Format_ARGB32_Premultiplied)
        img.fill(QColor(theme.current().well))
        p = theme.hints(QPainter(img))
        p.scale(dpr, dpr)
        try:
            ART[self.art](p, float(self.width()), float(self.height()), self.board)
        finally:
            p.end()
        img.setDevicePixelRatio(dpr)
        self._image = img
        self.update()

    def paint_key(self):
        return 0 if self._image is None else self._image.cacheKey()

    def paint(self, p: QPainter) -> None:
        ui = theme.current()
        theme.hints(p)
        r = QRectF(self.rect())
        path = theme.smooth(r.adjusted(0.5, 0.5, -0.5, -0.5), 18)
        if self._image is None:
            p.fillPath(path, QColor(ui.well))
        else:
            # As a brush: a clipped corner isn't smoothed.
            p.fillPath(path, QBrush(self._image))
        p.setPen(QPen(QColor(ui.edge), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)


def _feature(f: Feature, board) -> QWidget:
    w = QWidget()
    col = QVBoxLayout(w)
    col.setContentsMargins(0, 0, 0, 0)
    col.setSpacing(0)
    w.picture = Picture(f.art, board)
    col.addWidget(w.picture)
    col.addSpacing(10)
    title = Text(f.title, 11.5, QFont.DemiBold)
    title.setContentsMargins(4, 0, 4, 0)
    col.addWidget(title)
    col.addSpacing(2)
    text = Text(f.text, 9.75, tone="dim", wrap=True, align=Qt.AlignLeft | Qt.AlignTop)
    text.setContentsMargins(4, 0, 4, 0)
    col.addWidget(text)
    col.addStretch(1)
    return w


class WhatsNew(Chrome, QWidget):
    """``releases``: what to tell, newest first. ``quiet`` opens it without
    taking the keyboard, for an update that came in at sign-in."""

    closed = Signal()

    def __init__(self, board, releases: Sequence[Release], version: str,
                 quiet: bool = False) -> None:
        super().__init__(None)
        self.board = board
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        if quiet:
            self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setWindowTitle("What's new in PC Widgets")
        ico = startup.icon_path()
        if ico:
            self.setWindowIcon(QIcon(ico))
        theme.set_current(theme.build(board.palette))
        self.setPalette(theme.qpalette(theme.current()))
        self.setFont(theme.font(10))

        features = [f for r in releases for f in r.features if f.art in ART]
        also = [t for r in releases for t in r.also]

        body = QWidget()
        col = QVBoxLayout(body)
        col.setContentsMargins(SIDE, 4, SIDE, 24)
        col.setSpacing(0)
        self.pictures: List[Picture] = []
        if features:
            grid = QGridLayout()
            grid.setHorizontalSpacing(GAP)
            grid.setVerticalSpacing(24)
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
            # An odd one out goes first, across both columns.
            wide = len(features) % 2
            for i, f in enumerate(features):
                cell = _feature(f, board)
                self.pictures.append(cell.picture)
                if wide and i == 0:
                    grid.addWidget(cell, 0, 0, 1, 2)
                else:
                    n = i - wide
                    grid.addWidget(cell, wide + n // 2, n % 2)
            col.addLayout(grid)
        if also:
            if features:
                col.addSpacing(26)
                col.addWidget(Text("Also in this update", 11.5, QFont.DemiBold))
                col.addSpacing(10)
            for i, line in enumerate(also):
                row = QHBoxLayout()
                row.setSpacing(12)
                row.addWidget(IconTile("check", "#30d158", size=20), 0, Qt.AlignTop)
                row.addWidget(Text(line, 10, wrap=True, align=Qt.AlignLeft | Qt.AlignTop), 1)
                if i:
                    col.addSpacing(10)
                col.addLayout(row)
        col.addStretch(1)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 26, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(Text("What's new", 22, QFont.Bold, align=Qt.AlignCenter))
        lay.addSpacing(2)
        lay.addWidget(Text(f"PC Widgets {version}", 10.5, tone="dim", align=Qt.AlignCenter))
        lay.addSpacing(18)
        self.area = theme.scroll_area(body)
        lay.addWidget(self.area, 1)
        foot = QHBoxLayout()
        foot.setContentsMargins(SIDE, 14, SIDE, 20)
        self.go = Button("Continue", "primary", height=38, slot=self.close)
        self.go.setFixedWidth(200)
        foot.addWidget(self.go, 0, Qt.AlignCenter)
        lay.addLayout(foot)
        self._scrolls = False

        # As tall as what it says, up to what the screen has room for.
        screen = QApplication.primaryScreen()
        room = screen.availableGeometry()
        m = theme.WINDOW_SHADOW
        w = min(WIDTH if features else 520, room.width() - 40)
        body.setFixedWidth(w)
        need = body.heightForWidth(w) if body.hasHeightForWidth() else body.sizeHint().height()
        rest = 26 + lay.itemAt(0).sizeHint().height() + 2 + lay.itemAt(2).sizeHint().height() \
            + 18 + 14 + 38 + 20
        h = min(need + rest, 800, room.height() - 60)
        self._scrolls = need + rest > h
        self.setFixedSize(w + 2 * m, h + 2 * m)
        self.move(room.center() - QPoint(w // 2 + m, h // 2 + m))
        self.init_chrome(kinds=("close",))
        self.go.setFocus()

        # The pictures come one at a time, between events; new glass - it may
        # still be on its way just after a start - means new pictures.
        self._queue: List[Picture] = []
        self._pump = QTimer(self)
        self._pump.setInterval(0)
        self._pump.timeout.connect(self._draw_next)
        self._again = QTimer(self)
        self._again.setSingleShot(True)
        self._again.setInterval(400)
        self._again.timeout.connect(self.draw_pictures)
        board.glass_changed.connect(self._again.start)
        board.prefs_changed.connect(self._again.start)
        self._palette = board.palette

    def edge_hit(self, pt):
        return None                     # one size: nothing to pull

    def open(self) -> None:
        self.show()
        self.raise_()
        if not self.testAttribute(Qt.WA_ShowWithoutActivating):
            self.activateWindow()

    # -- pictures ---------------------------------------------------------- #
    def draw_pictures(self) -> None:
        if self._palette != self.board.palette:         # the theme was changed meanwhile
            self._palette = self.board.palette
            theme.set_current(theme.build(self._palette))
            for w in self.findChildren(QWidget):
                w.update()
            self.update()
        self._queue = list(self.pictures)
        self._pump.start()

    def _draw_next(self) -> None:
        if not self._queue:
            self._pump.stop()
            return
        self._queue.pop(0).draw()

    # -- window ------------------------------------------------------------ #
    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        self.draw_pictures()

    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        self.paint_backdrop(p, ev.rect())
        if self._scrolls:
            # A hairline where the page runs under the button.
            body = self.body_rect()
            y = self.area.geometry().bottom() + 1
            p.fillRect(body.left() + 1, y, body.width() - 2, 1, QColor(theme.current().line))
        p.end()

    def keyPressEvent(self, ev) -> None:
        if ev.key() in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter):
            self.close()
        else:
            super().keyPressEvent(ev)

    def closeEvent(self, ev) -> None:
        self._pump.stop()
        self._again.stop()
        for signal in (self.board.glass_changed, self.board.prefs_changed):
            try:
                signal.disconnect(self._again.start)
            except (RuntimeError, TypeError):
                pass
        super().closeEvent(ev)
        self.closed.emit()
