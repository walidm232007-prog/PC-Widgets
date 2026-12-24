"""Glass Dock: a floating dock on the main display, in the board's own glass.

Start and the apps sit in the middle, music on one side and Windows' own
controls on the right. Everything native - which windows are open, which app
each belongs to, its icon and name, the network and the speakers - is read by
:class:`Watcher` on its own thread and handed over as one :class:`Snapshot`,
so painting never waits on another process. That is a lesson, not a style:
icons read during paint called into COM, COM pumped messages, and the pump
re-entered paint.
"""
from __future__ import annotations

import itertools
import math
import os
import threading
import time
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Optional

from PySide6.QtCore import (QAbstractAnimation, QEasingCurve, QObject, QPointF, QRect, QRectF,
                            Qt, QTimer, Signal)
from PySide6.QtGui import (QBrush, QColor, QFont, QFontMetricsF, QImage, QLinearGradient,
                           QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import QApplication, QColorDialog, QFileDialog, QMenu, QToolTip, QWidget

from ..core import audio, behind, dock_shell as shell, media, palette, typography, winapi
from ..core.card import GLASS_FADE_MS, Fader, squircle
from ..core.frameclock import Ticker, Tween, clock
from ..core.store import _log, report
from .theme import paint_shadow

# Sizes at 100% scaling; all of them are multiplied by the display's scale.
WINDOW_H = 64       # the window: the capsule, the gap under it and room for its shadow
TOP, BAR_H = 4, 52  # the capsule inside it, floating 8 px above the screen's edge
NEON_TOP = 14       # more room above it while a neon glow has to fit
SIDE = 16           # transparent room left and right, for the shadow
RADIUS = 12
PAD = 4             # inside the capsule, before the first plate
PLATE = 44          # a button's hover plate, and the pitch of the app row
ICON = 32           # Windows' own app icon size, so icons come out sharp, not resampled
LOGO = 23           # the Start logo: two 11 px tiles and a 1 px gap at 100%
SEP = 17            # a hairline and the room either side of it
MUSIC_WIDE, MUSIC_NARROW = 216, 80
BARS = 5            # the visualiser's bands, 3 px wide and 2 px apart
REACH = 2.5         # magnified: how many buttons away the pointer is still felt
SWELL_MS = 130      # the row swelling as the pointer arrives, or settling as it goes
ROW_MS = 260        # an app opening into the row, or closing out of it
ART_FADE_MS = 420   # one cover dissolving into the next, as on the Now Playing widget
NEON_FPS = 60       # the neon's cap; everything that moves runs at the display's rate
PEEK_MS, UNPEEK_MS = 450, 350       # window previews: hover to show, away to hide
ICON_FONT = "Segoe Fluent Icons"    # Windows 11's own symbols; MDL2 on Windows 10
NETWORK_GLYPH = {"ethernet": "", "wifi": "", "cellular": "",
                 "offline": ""}
NETWORK_NAME = {"ethernet": "Ethernet", "wifi": "Wi-Fi", "cellular": "Cellular",
                "offline": "No internet"}


def paint_windows_logo(p: QPainter, centre: QPointF, size: float) -> None:
    """The Windows 11 logo, as Windows' own shell draws it.

    From the logo that ships with the taskbar (Icons\\WindowsLogo.svg in the
    MicrosoftWindows.Client.Core system app): two-by-two tiles with a gap of a
    eleventh of a tile, only the outer corners rounded, and one gradient from
    #4DD2FF at the top left to Windows blue, #0078D4, three quarters of the way
    to the bottom right. Tiles and gap are snapped to whole pixels, or the gap
    smears at taskbar sizes. It is Microsoft's mark, used for the one thing it
    means here: this button opens Windows' Start.
    """
    gap = max(1, round(size / 23))
    tile = max(4, round((size - gap) / 2))
    span = 2 * tile + gap
    x0, y0 = round(centre.x() - span / 2), round(centre.y() - span / 2)
    unit = span / 11.5                      # the SVG's logo spans 11.5 units
    rad = 0.5 * unit
    path = QPainterPath()
    for col, row in ((0, 0), (1, 0), (0, 1), (1, 1)):
        x, y = x0 + col * (tile + gap), y0 + row * (tile + gap)
        path.addPath(_tile(x, y, tile, rad, col, row))
    grad = QLinearGradient(x0 + 1.74259 * unit, y0, x0 + 9.23502 * unit, y0 + 11.5 * unit)
    grad.setColorAt(0.0, QColor("#4dd2ff"))
    grad.setColorAt(0.75, QColor("#0078d4"))
    grad.setColorAt(1.0, QColor("#0078d4"))
    p.save()
    p.setPen(Qt.NoPen)
    p.setBrush(QBrush(grad))
    p.drawPath(path)
    p.restore()


def _tile(x: float, y: float, s: float, r: float, col: int, row: int) -> QPainterPath:
    """One tile of the logo, rounded only at the logo's own outer corner."""
    path = QPainterPath()
    if (col, row) == (0, 0):
        path.moveTo(x + r, y)
        path.lineTo(x + s, y)
        path.lineTo(x + s, y + s)
        path.lineTo(x, y + s)
        path.lineTo(x, y + r)
        path.arcTo(QRectF(x, y, 2 * r, 2 * r), 180, -90)
    elif (col, row) == (1, 0):
        path.moveTo(x, y)
        path.lineTo(x + s - r, y)
        path.arcTo(QRectF(x + s - 2 * r, y, 2 * r, 2 * r), 90, -90)
        path.lineTo(x + s, y + s)
        path.lineTo(x, y + s)
    elif (col, row) == (0, 1):
        path.moveTo(x, y)
        path.lineTo(x + s, y)
        path.lineTo(x + s, y + s)
        path.lineTo(x + r, y + s)
        path.arcTo(QRectF(x, y + s - 2 * r, 2 * r, 2 * r), 270, -90)
    else:
        path.moveTo(x, y)
        path.lineTo(x + s, y)
        path.lineTo(x + s, y + s - r)
        path.arcTo(QRectF(x + s - 2 * r, y + s - 2 * r, 2 * r, 2 * r), 0, -90)
        path.lineTo(x, y + s)
    path.closeSubpath()
    return path


# --------------------------------------------------------------------------- #
#  Neon outline
# --------------------------------------------------------------------------- #
NEON_PRESETS = (("Cyber", ["#00e5ff", "#ff2bd6"]), ("Cyan", ["#00e5ff"]),
                ("Magenta", ["#ff2bd6"]), ("Aurora", ["#21ffb2", "#00c3ff", "#9d4bff"]),
                ("Sunset", ["#ffb000", "#ff2e63"]), ("Fire", ["#ffd000", "#ff3c00"]),
                ("Toxic", ["#b6ff00"]), ("Ice", ["#e6f9ff", "#38bdf8"]))
NEON_MOTIONS = (("static", "Static"), ("fade", "Fade"), ("circulate", "Circulate"))
NEON_STRENGTHS = (("25", "Subtle"), ("50", "Medium"), ("75", "Bright"), ("100", "Intense"))
BAR_STYLES = (("default", "Default"), ("neon", "Neon"))
FADE_S, LAP_S = 3.0, 6.0        # a breath in and out; one lap of the dock


class NeonRing:
    """A neon tube round the dock: a hot, near-white core on the outline and a
    bloom of its colour, still, fading in and out, or running round.

    The colour is laid along the outline itself, by distance travelled round
    it, not by angle from the centre. On a bar fifteen times wider than tall,
    angle crawls along the long edges and races round the ends.

    The glow is a real blur, built once per size and strength. A frame then
    only re-colours the pixels the glow covers - a lookup and a multiply - so
    Circulate costs about a millisecond a frame, and Static and Fade nothing
    beyond the first.
    """
    LUT = 720

    def __init__(self):
        self._geo_key = self._geo = None
        self._lut_key = self._lut = None
        self._still = (None, None)
        self._shape = squircle

    def frame(self, size, capsule, radius, s, colours, motion, strength, t, rounded=False):
        """rounded: a plain rounded rectangle - Windows 11's own corners, round a
        popup - instead of the dock's squircle."""
        self._shape = _rounded if rounded else squircle
        try:
            import numpy as np
        except ImportError:
            return self._plain(size, capsule, radius, s, colours, motion, t)
        geo = self._geometry(np, size, capsule, radius, s, strength)
        lut = self._colours(np, colours, motion)
        if motion == "fade":
            level = 0.3 + 0.7 * (0.5 - 0.5 * np.cos(2 * np.pi * t / FADE_S))
        else:
            level = 1.0
        shift = int((t / LAP_S % 1.0) * self.LUT) if motion == "circulate" else 0
        key = (geo["key"], self._lut_key, round(level, 3), shift)
        if self._still[0] == key:
            return self._still[1]
        idx = (geo["u"] - shift) % self.LUT
        rgba = lut[idx]
        a = geo["alpha"] * rgba[:, 3] * level
        core = geo["core"][:, None]
        rgb = rgba[:, :3] * (1.0 - core) + 255.0 * core     # the tube's hot centre
        out = np.zeros((geo["h"] * geo["w"], 4), np.uint8)
        act = geo["act"]
        out[act, 0] = (rgb[:, 2] * a).astype(np.uint8)          # premultiplied BGRA
        out[act, 1] = (rgb[:, 1] * a).astype(np.uint8)
        out[act, 2] = (rgb[:, 0] * a).astype(np.uint8)
        out[act, 3] = (a * 255.0).astype(np.uint8)
        img = QImage(out.tobytes(), geo["w"], geo["h"], geo["w"] * 4,
                     QImage.Format_ARGB32_Premultiplied).copy()
        self._still = (key, img)
        return img

    def _geometry(self, np, size, capsule, radius, s, strength):
        w, h = size.width(), size.height()
        key = (w, h, capsule.x(), capsule.y(), capsule.width(), capsule.height(),
               round(radius, 2), round(s, 3), strength, self._shape)
        shape = self._shape
        if key == self._geo_key:
            return self._geo
        from .theme import _blur_alpha
        k = max(0.1, min(1.0, strength / 100.0))

        def alpha_of(paint):
            img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
            img.fill(Qt.transparent)
            p = QPainter(img)
            p.setRenderHint(QPainter.Antialiasing)
            paint(p)
            p.end()
            raw = np.frombuffer(img.constBits(), np.uint8, count=img.bytesPerLine() * h)
            return raw.reshape(h, img.bytesPerLine())[:, 3:w * 4:4].astype(np.float32) / 255.0

        def tube(p):
            p.setPen(QPen(QColor(255, 255, 255), (1.3 + 0.9 * k) * s))
            p.setBrush(Qt.NoBrush)
            p.drawPath(shape(capsule, radius))

        def inside(p):
            p.fillPath(shape(capsule, radius), QColor(255, 255, 255))

        core = alpha_of(tube)
        glow = _blur_alpha(core * 255.0, max(1, round((1.5 + 2.5 * k) * s))) / 255.0
        glow *= 1.0 - 0.8 * alpha_of(inside)       # it shines out; inside, the glass hides it
        alpha = np.clip(glow * (1.2 + 2.6 * k) + core, 0.0, 1.0)
        act = np.flatnonzero(alpha.ravel() > 0.004)
        ys, xs = np.divmod(act, w)
        u = _perimeter(np, xs + 0.5, ys + 0.5, capsule, min(radius * 1.5286, capsule.height() / 2))
        self._geo = {"key": key, "w": w, "h": h, "act": act,
                     "u": (u * self.LUT).astype(np.int32) % self.LUT,
                     "alpha": alpha.ravel()[act], "core": core.ravel()[act] * 0.55}
        self._geo_key = key
        return self._geo

    def _colours(self, np, colours, motion):
        key = (tuple(colours), motion)
        if key == self._lut_key:
            return self._lut
        n = self.LUT
        cols = [QColor(c) for c in colours] or [QColor("#00e5ff")]
        rgb = np.array([[c.red(), c.green(), c.blue()] for c in cols], np.float32)
        pos = np.arange(n, dtype=np.float32) / n
        lut = np.ones((n, 4), np.float32)
        if len(cols) == 1:
            lut[:, :3] = rgb[0]
            if motion == "circulate":
                # One colour circulating is a comet: a bright head, a tail
                # fading behind it, and the rest of the ring left dim.
                # The head brightens over a short run instead of starting
                # at full strength, or it showed as a hard edge.
                behind = (1.0 - pos) % 1.0
                lut[:, 3] = 0.12 + 0.88 * np.exp(-behind * 2.6) * (1.0 - np.exp(-behind / 0.02))
        else:
            stops = np.linspace(0.0, 1.0, len(cols) + 1)    # back round to the first
            ring = np.vstack([rgb, rgb[:1]])
            for ch in range(3):
                lut[:, ch] = np.interp(pos, stops, ring[:, ch])
        self._lut, self._lut_key = lut, key
        self._still = (None, None)
        return lut

    def _plain(self, size, capsule, radius, s, colours, motion, t):
        """Without numpy: the tube and a stepped glow in the first colour."""
        img = QImage(size, QImage.Format_ARGB32_Premultiplied)
        img.fill(Qt.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        c = QColor(colours[0] if colours else "#00e5ff")
        if motion == "fade":
            p.setOpacity(0.3 + 0.7 * (0.5 - 0.5 * math.cos(2 * math.pi * t / FADE_S)))
        for width, alpha in ((9, 30), (5, 70), (2, 255)):
            c.setAlpha(alpha)
            p.setPen(QPen(c, width * s))
            p.drawPath(self._shape(capsule, radius))
        p.end()
        return img


def _rounded(rect, radius):
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    return path


def neon_bars(colours, motion, t, n=BARS):
    """The neon outline carried onto the visualiser: a (colour, brightness)
    for each bar, left to right.

    Still or fading, the colours spread across the bars once, left to right.
    Circulating, they run across them at the ring's pace, wrapping round as
    the ring does, and a single colour is the ring's comet: a bright head
    with a tail behind it. The tail keeps a floor here, unlike the ring's,
    or a bar behind the head would vanish while it still meters the music.
    """
    cols = [QColor(c) for c in colours if QColor(c).isValid()] or [QColor("#00e5ff")]
    level = 0.3 + 0.7 * (0.5 - 0.5 * math.cos(2 * math.pi * t / FADE_S)) \
        if motion == "fade" else 1.0
    shift = (t / LAP_S) % 1.0 if motion == "circulate" else 0.0

    def mix(a, b, f):
        return QColor.fromRgbF(a.redF() + (b.redF() - a.redF()) * f,
                               a.greenF() + (b.greenF() - a.greenF()) * f,
                               a.blueF() + (b.blueF() - a.blueF()) * f)

    out = []
    for i in range(n):
        if len(cols) == 1:
            colour, bright = QColor(cols[0]), 1.0
            if motion == "circulate":
                behind = (1.0 - (i / n - shift)) % 1.0
                head = math.exp(-behind * 2.6) * (1.0 - math.exp(-behind / 0.02))
                bright = 0.35 + 0.65 * head
        elif motion == "circulate":
            pos = (i / n - shift) % 1.0 * len(cols)        # the ring's stops, wrapping
            k = int(pos)
            colour, bright = mix(cols[k % len(cols)], cols[(k + 1) % len(cols)], pos - k), 1.0
        else:
            pos = i / max(1, n - 1) * (len(cols) - 1)       # once across, no wrap
            k = min(int(pos), len(cols) - 2)
            colour, bright = mix(cols[k], cols[k + 1], pos - k), 1.0
        out.append((colour, bright * level))
    return out


def _paint_liquid(p, cap, radius, glass, area, x, y, owner, coarse):
    """The capsule's slice of desktop through liquid glass (lens.py), bent for
    where it stands and kept on ``owner`` until that, its size or the wallpaper
    changes - so a hover, a cover fade or a slide just draws it again. Coarse:
    on the grid a card uses while it's dragged, for a capsule changing size at
    every frame. False if it can't bend: frosted glass instead."""
    if owner is None or not getattr(glass, "ready", False):
        return False
    from ..core.card import DRAG_STEP
    left, top = round(cap.x()), round(cap.y())
    w, h = round(cap.width()), round(cap.height())
    sx, sy = round(x - area.left()) + left, round(y - area.top()) + top
    # Growing, it's bent for its width rounded up to 16 px and drawn squeezed
    # into the capsule, under 2% narrower: a handful of sizes per animation,
    # each worked out once, instead of a new one at every frame.
    bw = -(-w // 16) * 16 if coarse else w
    key = (id(glass), glass.generation, sx, sy, bw, h, radius, coarse)
    kept = getattr(owner, "_liquid", None)
    if kept is not None and kept[0] != key and kept[0][0] == key[0] and kept[0][2:] == key[2:]:
        # The glass changed somewhere else - a live wallpaper moving behind a
        # card, say: the same bend, still true here.
        changed = getattr(glass, "changed_since", None)
        if changed is not None and not changed(kept[0][1], (sx, sy, bw, h)):
            kept = owner._liquid = (key, kept[1])
    if kept is None or kept[0] != key:
        img = glass.bend(sx, sy, bw, h, radius, step=DRAG_STEP if coarse else None)
        if img is None:
            return False
        kept = owner._liquid = (key, img)
    p.drawImage(QRectF(left, top, w, h), kept[1])
    return True


def _paint_pinned(p, cap, radius, s, glass, area, x, y, owner, span):
    """Liquid glass for a capsule whose ends move, with the picture in it held
    still: only the ends pass over it.

    One pane as long as the capsule can get, ``span`` (its left and right in
    the window), is bent where it stands and doesn't move. Over it go the
    capsule's two ends, each cut from the same pane slid to where that end is,
    fading into the fixed one past the bend. Bending the whole capsule afresh
    for each width, coarsely and squeezed to fit as _paint_liquid does, let the
    picture slide about in it by several pixels, most of all with the pointer
    on the first or last app, where an end moves with every step."""
    if not getattr(glass, "ready", False):
        return False
    top, h = round(cap.y()), round(cap.height())
    left, right, wide = round(cap.x()), round(cap.x() + cap.width()), span[1] - span[0]
    ox, sy = round(x - area.left()), round(y - area.top()) + top
    solid, end = round(40 * s), round(56 * s)
    kept = owner.__dict__.setdefault("_pinned", {})

    def pane(slot, at, part):
        """A pane whose left is ``at``, kept until what it shows changes."""
        where = (ox + at + (part[0] if part else 0), sy, part[1] - part[0] if part else wide, h)
        key = (id(glass), at, ox, sy, wide, h, radius, part)
        old = kept.get(slot)
        if old is not None and old[0] == key and (
                old[1] == glass.generation or not glass.changed_since(old[1], where)):
            kept[slot] = (key, glass.generation, old[2])
            return old[2]
        seen = glass.generation
        # The ends a pixel at a time: on a coarser grid the picture would
        # shift within it as an end moved by single pixels.
        img = glass.bend(ox + at, sy, wide, h, radius, step=1 if part else None, part=part)
        if img is not None and part:
            img = img.convertToFormat(QImage.Format_ARGB32_Premultiplied)
            fade = QLinearGradient(solid, 0, end, 0) if not part[0] else \
                QLinearGradient(end - solid, 0, 0, 0)
            fade.setColorAt(0.0, QColor(0, 0, 0, 255))
            fade.setColorAt(1.0, QColor(0, 0, 0, 0))
            q = QPainter(img)
            q.setCompositionMode(QPainter.CompositionMode_DestinationIn)
            q.fillRect(img.rect(), fade)
            q.end()
        if img is not None:
            kept[slot] = (key, seen, img)
        return img

    parts = [(span[0], wide, pane("whole", span[0], None)),
             (left, end, pane("left", left, (0, end))),
             (right - end, end, pane("right", right - wide, (wide - end, wide)))]
    if any(img is None for _, _, img in parts):
        return False
    for at, w, img in parts:
        p.drawImage(QRectF(at, top, w, h), img)
    return True


def _paint_rim(p, cap, radius, dark, glass, sliced):
    """The lit rim round the capsule. Sliced, while it changes width: its two
    ends from the rim of a short capsule, the straight run between stretched
    from one column of it - exact, since a straight edge is lit the same all
    along, and it saves working out a rim for every frame's width."""
    left, top = round(cap.x()), round(cap.y())
    w, h = round(cap.width()), round(cap.height())
    end = math.ceil(min(radius * 1.5286, h / 2)) + 4      # past each corner's curve
    if not sliced or w <= 2 * end + 2:
        p.drawImage(QPointF(left, top), glass.rim(w, h, radius, dark))
        return
    base = glass.rim(2 * end + 2, h, radius, dark)
    p.drawImage(QRectF(left, top, end, h), base, QRectF(0, 0, end, h))
    p.drawImage(QRectF(left + end, top, w - 2 * end, h), base, QRectF(end, 0, 1, h))
    p.drawImage(QRectF(left + w - end, top, end, h), base, QRectF(end + 2, 0, end, h))


def paint_material(p, cap, s, pal, board, tint, area, x, y, owner=None, coarse=False,
                   source=None, span=None):
    """The dock's capsule - its shadow, glass or matte fill, and its light - in
    a window whose whole rect is area, at x, y on the screen. The music menu
    draws itself with this too, so the two match exactly.

    The glass is liquid (see lens.py), kept on ``owner``, when the board's
    glass can bend: a lit rim, like the cards'. Otherwise frosted, with a sheen
    and a hairline. ``coarse`` while the capsule changes size every frame.
    ``span``: the furthest its two ends go, for one that swells and settles all
    the time; what is in its glass then keeps still as they move.
    ``source`` stands in for the board's glass: the dock's LiveGlass, which
    shows the windows behind it (behind.py)."""
    state = board.state
    source = source or board.glass
    radius = RADIUS * s
    paint_shadow(p, cap, radius, blur=round(14 * s), alpha=80 if pal.dark else 50, dy=3 * s)
    path = squircle(cap, radius)
    p.save()
    p.setClipPath(path)
    glass = state.dock_style == "glass"
    liquid = False
    if glass:
        liquid = _paint_pinned(p, cap, radius, s, source, area, x, y, owner, span) \
            if span is not None else \
            _paint_liquid(p, cap, radius, source, area, x, y, owner, coarse)
        drew = liquid or source.paint_into(p, area, x, y)
        tint.setAlpha(max(70, min(225, state.glass_tint)) if drew else 235)
    p.fillPath(path, tint)
    if glass and not liquid:
        # Light from above: a sheen on the upper half of the glass.
        sheen = QLinearGradient(0, cap.top(), 0, cap.center().y())
        sheen.setColorAt(0.0, QColor(255, 255, 255, 22 if pal.dark else 90))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillPath(path, sheen)
    p.restore()
    p.setBrush(Qt.NoBrush)
    if liquid:
        # The edge catching a light from the top left, as on the cards.
        _paint_rim(p, cap, radius, pal.dark, source, sliced=coarse or span is not None)
        return
    if glass:
        # A hairline that catches that light along the top edge.
        edge = QLinearGradient(0, cap.top(), 0, cap.bottom())
        if pal.dark:
            edge.setColorAt(0.0, QColor(255, 255, 255, 70))
            edge.setColorAt(1.0, QColor(255, 255, 255, 18))
        else:
            edge.setColorAt(0.0, QColor(0, 0, 0, 22))
            edge.setColorAt(1.0, QColor(0, 0, 0, 40))
        p.setPen(QPen(QBrush(edge), 1.0))
    else:
        # Solid is matte: one flat colour and an even hairline, with no
        # sheen or lit edge - those are what read as glass.
        p.setPen(QPen(QColor(255, 255, 255, 20) if pal.dark else QColor(0, 0, 0, 26), 1.0))
    p.drawPath(squircle(cap.adjusted(0.5, 0.5, -0.5, -0.5), radius - 0.5))


def _perimeter(np, x, y, rect, r):
    """How far round a rounded rectangle's outline each point sits, 0..1,
    clockwise from the top edge's left end - measured to its nearest point."""
    x0, y0, x1, y1 = rect.left(), rect.top(), rect.right(), rect.bottom()
    top, side = max(0.0, (x1 - x0) - 2 * r), max(0.0, (y1 - y0) - 2 * r)
    arc = np.pi * r / 2
    cx, cy = np.clip(x, x0 + r, x1 - r), np.clip(y, y0 + r, y1 - r)
    dx, dy = x - cx, y - cy
    flat = (dx == 0) & (dy == 0)            # inside the straight part: the nearer long edge
    dy = np.where(flat, np.where(y < (y0 + y1) / 2, -1.0, 1.0), dy)
    pos = np.zeros_like(x, dtype=np.float64)
    right, left, up, down = dx > 0, dx < 0, dy < 0, dy > 0
    straight_x, straight_y = dx == 0, dy == 0
    pos = np.where(straight_x & up, x - (x0 + r), pos)
    pos = np.where(right & up, top + r * np.arctan2(dx, -dy), pos)
    pos = np.where(right & straight_y, top + arc + (y - (y0 + r)), pos)
    pos = np.where(right & down, top + arc + side + r * np.arctan2(dy, dx), pos)
    pos = np.where(straight_x & down, top + 2 * arc + side + ((x1 - r) - x), pos)
    pos = np.where(left & down, 2 * top + 2 * arc + side + r * np.arctan2(-dx, dy), pos)
    pos = np.where(left & straight_y, 2 * top + 3 * arc + side + ((y1 - r) - y), pos)
    pos = np.where(left & up, 2 * top + 3 * arc + 2 * side + r * np.arctan2(-dy, -dx), pos)
    return (pos / (2 * top + 2 * side + 4 * arc)) % 1.0


# --------------------------------------------------------------------------- #
#  Reading the desktop, off the GUI thread
# --------------------------------------------------------------------------- #
@dataclass
class Snapshot:
    """One reading of the desktop, handed from the watcher to the dock."""
    tasks: list = field(default_factory=list)       # shell.Task, front first
    taskbar_pins: list = field(default_factory=list)    # the taskbar's own, in its order
    pins: dict = field(default_factory=dict)        # pin target -> (key, aumid, program)
    names: dict = field(default_factory=dict)       # app key -> what Start calls it
    launch: dict = field(default_factory=dict)     # app key -> what opens another one
    icons: dict = field(default_factory=dict)       # app key or pin target -> QImage
    large: dict = field(default_factory=dict)       # the same at twice the size, to magnify
    network: str = "ethernet"
    speakers: Optional[tuple] = None                # (level 0..1, muted)
    battery: object = None
    source: object = None                           # the watcher that read it

    def signature(self):
        bat = self.battery
        return ([(t.hwnd, t.title, t.app, t.minimised) for t in self.tasks], self.taskbar_pins,
                sorted(self.pins.items()), sorted(self.names.items()),
                sorted((k, v.cacheKey() if v is not None else 0)
                       for k, v in self.icons.items()),
                sorted((k, v.cacheKey() if v is not None else 0)
                       for k, v in self.large.items()),
                self.network, self.speakers,
                (bat.present, bat.percent, bat.charging) if bat else None)


class Watcher(QObject):
    """Reads the desktop for the dock: every second, and soon after a window
    comes, goes or takes the foreground.

    Window lists, app identities, icons, names, the network and the speakers
    are all native calls, and some can block - a hung window answering
    WM_GETICON, the shell drawing a Store app's artwork - so none of them run
    on the GUI thread. A snapshot goes out only when something changed.
    """
    ready = Signal(object)

    def __init__(self, own_aumid: str = ""):
        super().__init__()
        self.own = own_aumid
        self.pins: list = []
        self.px = ICON
        self.large = False          # read the pictures at twice the size as well
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._icons: dict = {}      # (key, px) -> QImage or None
        self._window: set = set()   # the slots whose picture is the window's own icon
        self._tried: dict = {}      # (key, px) -> when that picture was last asked for
        self._names: dict = {}
        self._launch: dict = {}
        self._resolved: dict = {}   # pin target -> (key, aumid, program)
        self._slow = (0.0, "ethernet", None)    # network and speakers, once a second
        self._last = None
        self._error = ""
        self._thread = threading.Thread(target=self._run, daemon=True, name="dock-watch")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def poke(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        com = shell.com_thread()
        speakers = shell.Speakers() if com else None
        try:
            while not self._stop.is_set():
                try:
                    snap = self.read(speakers)
                    signature = snap.signature()
                    if signature != self._last and not self._stop.is_set():
                        self._last = signature
                        self.ready.emit(snap)
                    self._error = ""
                except Exception as exc:
                    if repr(exc) != self._error:        # once, not every second
                        self._error = repr(exc)
                        _log(f"dock: reading the desktop failed ({exc!r})")
                self._wake.wait(1.0)
                self._wake.clear()
        finally:
            if speakers is not None:
                speakers.close()
            if com:
                shell.com_done()

    def read(self, speakers=None) -> Snapshot:
        tasks = shell.tasks(self.own)
        now = time.monotonic()
        if now - self._slow[0] >= 1.0:
            self._slow = (now, shell.network(), speakers.read() if speakers else None)
        px = self.px
        taskbar = shell.taskbar_pins()
        snap = Snapshot(tasks=tasks, taskbar_pins=taskbar, network=self._slow[1],
                        speakers=self._slow[2], battery=winapi.battery(), source=self)
        for target in taskbar + [p for p in self.pins if p not in taskbar]:
            if target not in self._resolved:
                self._resolved[target] = resolve_pin(target)
            key, aumid, program = snap.pins[target] = self._resolved[target]
            snap.names[key] = self._name(key, aumid, program, target)
            snap.launch[key] = target
            snap.icons[target] = self._picture(target, px, aumid=aumid, file=target)
            if self.large:
                snap.large[target] = self._picture(target, 2 * px, aumid=aumid, file=target)
        me = os.getpid()
        fronts = {}
        for t in tasks:
            fronts.setdefault(t.app, t)
        for key, t in fronts.items():
            if t.pid == me:
                continue            # the dock paints the board's own icon itself
            snap.names[key] = self._name(key, t.aumid, t.path, "", t.title)
            if self._launch.get(key):
                snap.launch[key] = self._launch[key]
            snap.icons[key] = self._picture(key, px, aumid=t.aumid, hwnd=t.hwnd, file=t.path)
            # A window's own icon has no larger one to ask for, and the
            # program's may be another picture: a web app's window is Chrome.
            if self.large and (key, px) not in self._window:
                snap.large[key] = self._picture(key, 2 * px, aumid=t.aumid, file=t.path)
        return snap

    def _name(self, key, aumid, program, target="", title=""):
        if key not in self._names:
            name = launch = ""
            if target:
                name = shell.display_name(target)
            if not name and aumid:
                name = shell.display_name("shell:AppsFolder\\" + aumid)
                launch = "shell:AppsFolder\\" + aumid if name else ""
            if not name and program:
                name = shell.display_name(program)
            if not launch and program.lower().endswith(".exe") and \
                    os.path.basename(program).lower() != "applicationframehost.exe":
                launch = program
            self._names[key], self._launch[key] = name, launch
        return self._names[key] or title

    def _picture(self, key, px, aumid="", hwnd=0, file=""):
        """An app's picture at ``px``: its Start artwork, else the window's own
        icon when it is big enough, else the program's. A missing one is asked
        for again after ten seconds - some apps set their icon a moment after
        the window appears."""
        slot = (key, px)
        now = time.monotonic()
        if slot in self._icons and (self._icons[slot] is not None or
                                    now - self._tried[slot] < 10.0):
            return self._icons[slot]
        img = shell.shell_image("shell:AppsFolder\\" + aumid, px) if aumid else None
        small, from_window = None, False
        if img is None and hwnd:
            small = shell.window_icon(hwnd)
            if small is not None and small.width() >= px * 0.75:
                img, small, from_window = small, None, True
        if img is None and file and not file.lower().endswith("applicationframehost.exe"):
            img = shell.shell_image(file, px)
        if img is None:
            img, from_window = small, small is not None
        if len(self._icons) > 256:
            self._icons.clear()
            self._tried.clear()
            self._window.clear()
        # Whether the picture is the window's, whichever way it was settled on.
        (self._window.add if from_window and img is not None else self._window.discard)(slot)
        self._icons[slot], self._tried[slot] = img, now
        return img


def resolve_pin(target: str):
    """(app key, app ID, program) for a pinned target, so a pin and the app's
    running windows share one button. Opens shortcuts: worker thread only."""
    if not target.lower().endswith(".lnk"):
        return resolve_guess(target)
    from PySide6.QtCore import QFileInfo
    aumid = shell.file_aumid(target)
    found = QFileInfo(target).symLinkTarget()
    program = os.path.normpath(found) if found else ""
    if not program and aumid.lower() == "microsoft.windows.explorer":
        # The File Explorer pin points into the shell namespace, not at a
        # program, and folder windows declare no app ID of their own.
        program = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "explorer.exe")
    return shell.app_key(aumid, program) or "pin:" + target.lower(), aumid, program


def _owns(aumid: str, program: str, t) -> bool:
    """Whether a pin's app owns a window. App IDs decide when both have one -
    a Chrome web app runs chrome.exe but is its own app."""
    if aumid and t.aumid:
        return aumid.lower() == t.aumid.lower()
    return bool(program) and os.path.normcase(program) == os.path.normcase(t.path)


@dataclass
class Entry:
    """One app button: its pin, its windows, or both."""
    key: str
    name: str
    windows: list                 # shell.Task, front first
    pin: str = ""                 # the saved pin target, when pinned
    icon: str = ""                # whose picture in Snapshot.icons
    own: bool = False             # the PC Widgets app window itself


class _Repaint(QObject):
    """What a cover fade repaints each step: the dock, and the music menu
    when it is open - they share the one fade."""

    def __init__(self, dock):
        super().__init__(dock)
        self.dock = dock

    def update(self):
        self.dock.update()
        music = self.dock._music
        if music is not None and music.isVisible():
            music.update()


# --------------------------------------------------------------------------- #
#  The dock
# --------------------------------------------------------------------------- #
class GlassDock(QWidget):
    """A dock takes no activation on click, so app buttons can toggle their window."""
    track_ready = Signal(object)

    def __init__(self, board, *, preview=False):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
                         Qt.WindowDoesNotAcceptFocus)
        self.board = board
        self.preview = preview
        self.setWindowTitle("PC Widgets Glass Dock")
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        # Qt shows tooltips only over the active window unless told otherwise,
        # and the dock is never active - without this not one of them appeared.
        self.setAttribute(Qt.WA_AlwaysShowToolTips)
        self.setMouseTracking(True)
        self.lease = shell.TaskbarLease()
        if not preview:
            # Auto-hide this lease (or one before a crash or a power cut) turned
            # on: the first time the dock lets the taskbar go, it goes back off.
            self.lease.autohid = bool(getattr(board.state, "dock_autohid_taskbar", False))
        self._reservation = None      # the hidden app-bar window, made on first use
        self._workarea = None
        self._watcher = None
        self._events = None
        self._snap = Snapshot()
        self._entries = []
        self._order = {}              # app key -> when it first appeared: a stable row
        self._arrivals = itertools.count()
        self._items = []              # (id, plate, payload) from _relayout
        self._seps = []
        self._limit = None            # the widest the row may be, from the last placement
        self._row_key = None          # the row's ids as last laid out, to notice a change
        self._shown = []              # the row as drawn: [id, payload, from, to, presence]
        self._fading = {}             # id -> presence, for those opening or closing
        self._animate_rows = not preview
        self._previews = None         # the live window previews, made on first hover
        self._music = None            # the music menu, made on first click
        self._live = None             # (NowPlaying, when read): every reading, position and all
        self._peek = QTimer(self)     # hover that long on an app before its previews rise
        self._peek.setSingleShot(True)
        self._peek.setInterval(PEEK_MS)
        self._peek.timeout.connect(self._show_previews)
        self._unpeek = QTimer(self)   # and away from it and them that long before they go
        self._unpeek.setSingleShot(True)
        self._unpeek.setInterval(UNPEEK_MS)
        self._unpeek.timeout.connect(self.hide_previews)
        # Every animation here steps on the main display's refresh (see
        # frameclock): Qt's own 16 ms animation timer hitched on a 200 Hz panel.
        self._grow = Tween(self)
        self._grow.setStartValue(0.0)
        self._grow.setEndValue(1.0)
        self._grow.setDuration(ROW_MS)
        self._grow.setEasingCurve(QEasingCurve.OutCubic)
        self._grow.valueChanged.connect(self._grow_step)
        self._grow.finished.connect(self._grown)
        self._capsule = QRectF()
        self._bars = QRectF()
        self._music_wide = True
        # Magnification: the row as laid out at rest, and how far it has
        # swelled round the pointer (_bend_row makes _items and the rest of the
        # drawn layout from the two).
        self._can_magnify = not preview
        self._rest = None             # (items, seps, capsule, bars, the row's two ends)
        self._scale = {}              # id -> how large it is drawn, for those magnified
        self._spread = (0, 0)         # how far the capsule has grown, left and right
        self._over_row = False
        self._point = 0.0             # where along the row the pointer is, or last was
        self._slip = 0.0              # what is left of a jump to where it came back in
        self._rise = 0.0              # 0..1, linear in time; _swell eases it
        self._bent = None             # what the row was last bent for
        self._swell_at = self._still_at = 0.0
        self._swell_tick = Ticker(self._swell_step)
        self._base = self._base_key = None      # the dock without its row, kept as it swells
        self._row_layer = None        # the row alone, to go over the neon while magnified
        self._pixmaps = {}            # picture key -> (QImage cacheKey, QPixmap)
        self._art = {}                # (art id, px) -> QPixmap: the two a cross-fade needs
        # Cover cross-fade, as the Now Playing widget does it: the outgoing
        # sleeve is kept until the ramp ends. The music menu shares it.
        self._art_id = None           # (track, has a cover): what counts as a new sleeve
        self._art_shown = self._art_prev = None
        self._art_fade = Fader(_Repaint(self), fps=None)
        self._art_fade.finish()       # nothing to fade into on the first paint
        self._static_fade = 1.0       # the fade's value the cached image was drawn at
        self._static = None           # everything but the bars, until something changes
        # When the glass behind the dock changes, the dock as it was drawn
        # before is kept and faded out as the new one fades in, the way the
        # cards fade their glass.
        self._glass_seen = None       # the glass's generation the dock was drawn at
        self._glass_from = None
        self._glass_fade = Fader(_Repaint(self), fps=None)
        self._glass_fade.finish()
        self._pal = None
        self._fonts = None
        self._hover = ""
        self._pressed = ""
        self._fg = 0
        self._tray_since = 0.0        # when the taskbar was raised for its tray; 0 = not
        self._tray_timer = QTimer(self)
        self._tray_timer.setInterval(250)
        self._tray_timer.timeout.connect(self._refresh)
        self._flyout_at_press = False
        self._auto = False            # something fullscreen: the dock waits below the edge
        self._up = True               # where it is (or is going) meanwhile
        self._dwell = self._away = 0
        self._edge_timer = QTimer(self)
        self._edge_timer.setInterval(100)
        self._edge_timer.timeout.connect(self._edge_tick)
        self._slider = Tween(self)
        self._slider.valueChanged.connect(lambda v: self.move(self.x(), round(v)))
        self._slider.finished.connect(self._slid)
        self._glass_at = None         # while sliding: where the glass is sampled, fixed
        # What is really behind the dock, captured while a window covers it
        # (behind.py), and the glass that paints from it or the wallpaper.
        self._behind = behind.Behind(board.glass)
        self._through = behind.LiveGlass(self._behind)
        self._behind.changed.connect(self._on_behind)
        self._excluded = set()        # windows left out of screen captures
        self._neon = NeonRing()
        self._neon_img = None
        self._neon_timer = Ticker(self._neon_tick, max_fps=NEON_FPS)
        self._running = False
        self._listening = False
        self._stop = None
        self._tap = None
        self._np = media.NowPlaying()
        self._levels = (0.0,) * BARS
        self._s = 1.0
        self._minute = ""
        self._frame = Ticker(self._animate)     # the bars: redrawn only when they change
        self._watch = QTimer(self)
        self._watch.setInterval(1000)
        self._watch.timeout.connect(self._refresh)
        self._soon = QTimer(self)     # coalesces a burst of window events into one read
        self._soon.setSingleShot(True)
        self._soon.setInterval(120)
        self._soon.timeout.connect(self._poke)
        self.track_ready.connect(self._on_track)
        board.prefs_changed.connect(self.sync)
        board.glass_changed.connect(self._glass_changed)
        board.displays_changed.connect(lambda: QTimer.singleShot(0, self._refresh))
        board.displays_changed.connect(clock().displays_changed)   # a new main display or rate
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        self.sync()

    # -- lifecycle -------------------------------------------------------- #
    def invalidate(self):
        self._static = self._base = None
        self._neon_img = None
        self.update()

    def _glass_changed(self):
        """The board's glass changed. Drawn again only if what lies behind the
        dock did - a live wallpaper moving behind a card leaves it alone - and
        then faded into rather than switched."""
        seen = self._glass_seen
        rect = (self.x(), self.y(), self.width(), self.height())
        if (seen is not None and self._static is not None
                and not self._through.changed_since(seen, rect)):
            self._glass_seen = self._through.generation
            return
        # Live glass's frames switch, as the cards' do; anything else fades.
        if (self._static is not None and self.board.state.dock_style == "glass"
                and (seen is None or self._through.fade_since(seen, rect))):
            self._glass_from = self._static
            self._glass_fade.start(GLASS_FADE_MS)
        self.invalidate()

    def sync(self):
        if self.preview:
            self._rebuild()
            self._relayout()
            self.invalidate()
            return
        if not self.board.state.dock_enabled:
            self.shutdown()
            return
        if not self._running:
            self._start()
        self._watcher.pins = list(self.board.state.dock_pins)
        self._watcher.large = self._magnifies()
        if not self._magnifies():
            self._settle_row()
        self._poke()
        self._rebuild()
        self._fonts = None
        self.invalidate()
        self._refresh()
        self._sync_neon()
        self._sync_behind()

    def _start(self):
        self._running = True
        if self._reservation is None:
            self._reservation = QWidget(None, Qt.Tool | Qt.FramelessWindowHint)
            self._workarea = shell.WorkArea(int(self._reservation.winId()))
        # One capture serves the whole process (see audio.py); it only opens
        # while a track is playing - see _listen.
        self._tap = audio.acquire()
        self._stop = threading.Event()
        # Each worker keeps its own stop token: a quick off/on must never revive
        # an older worker when a slow WinRT read eventually finishes.
        threading.Thread(target=self._poll, args=(self._stop,), daemon=True,
                         name="dock-media").start()
        self._watcher = Watcher(shell.own_aumid())
        self._watcher.px = round(ICON * self._s)
        self._watcher.pins = list(self.board.state.dock_pins)
        self._watcher.large = self._magnifies()
        self._watcher.ready.connect(self._apply)
        self._watcher.start()
        try:
            self._events = shell.WindowEvents(self._window_event)
        except OSError as exc:
            _log(f"dock: window events unavailable, polling only ({exc!r})")
        self._fg = shell.foreground()
        self._watch.start()

    def shutdown(self):
        self._running = False
        self._sync_behind()
        self._watch.stop()
        self._frame.stop()
        self._soon.stop()
        self._tray_timer.stop()
        self._tray_since = 0.0
        self._neon_timer.stop()
        self._edge_timer.stop()
        self._slider.stop()
        self._grow.stop()
        self._row_key, self._fading = None, {}    # the next layout starts settled
        self.hide_previews()
        self.close_music()
        self._settle_row()
        self._auto, self._up = False, True
        self.hide()
        if self._workarea is not None:
            self._workarea.release()
        self.lease.restore()
        self._keep_autohid()
        if self._stop:
            self._stop.set()
        if self._watcher is not None:
            self._watcher.stop()
            self._watcher = None
        if self._events is not None:
            self._events.close()
            self._events = None
        if self._tap is not None:
            if self._listening:
                self._listening = False
                audio.listen(False)
            self._tap = None
            audio.release()
        self._levels = (0.0,) * BARS

    def closeEvent(self, event):
        self.shutdown()
        if self._reservation is not None:
            self._reservation.close()
        for panel in (self._previews, self._music):
            if panel is not None:
                panel.close()
        super().closeEvent(event)

    # -- what the worker threads hand over -------------------------------- #
    def _poll(self, stop):
        source = media.MediaSource()
        last = None
        while not stop.is_set():
            try:
                np = source.poll()
                # The music menu counts the position on from here; the dock
                # itself repaints only when what it shows changed.
                self._live = (np, time.monotonic())
                signature = (np.title, np.artist, np.playing, np.available, id(np.art), np.source)
                if signature != last and not stop.is_set():
                    last = signature
                    self.track_ready.emit(np)
            except Exception as exc:
                _log(f"dock: media read failed ({exc!r})")
            stop.wait(3.0 if source.backend == "helper" else 1.0)

    def _on_track(self, np):
        if not self._running:
            return
        self._np = np
        self._listen(np.playing and np.available)
        self._check_artwork(np)
        self.invalidate()
        if self._music is not None:
            self._music.refresh()

    def _check_artwork(self, np):
        """Start a cross-fade when the cover changes - the Now Playing
        widget's rule. Identity is the track, plus whether a cover exists yet,
        never the image object: the backend decodes the thumbnail afresh on
        every poll, and keying on that restarted the widget's fade endlessly.
        The title can land a poll or two before its cover, which then fades in
        rather than appears."""
        art = np.art if np.available else None
        has = art is not None and not art.isNull()
        ident = (f"{np.artist} — {np.title}".strip(" —") if np.available and np.title else "", has)
        if ident == self._art_id:
            if has:
                self._art_shown = art       # same sleeve, freshly decoded: no fade
            return
        had = self._art_id is not None
        self._art_id = ident
        self._art_prev, self._art_shown = self._art_shown, art if has else None
        if had and (self._art_prev is not None or has):
            self._art_fade.start(ART_FADE_MS)
        else:
            self._art_fade.finish()         # the first cover: nothing to dissolve from

    def covers(self, np):
        """(cover now, outgoing cover or None, how far the fade is, 0..1)."""
        fade = self._art_fade
        art = self._art_shown if self._art_id is not None else (np.art if np.available else None)
        prev = self._art_prev if fade.active else None
        return art, prev, (fade.value if fade.active else 1.0)

    def _listen(self, want):
        """Meter the speakers only while a track plays, as Now Playing does.

        The tap hears the whole mix: left open, the bars danced to a voice call
        or a game with nothing playing, and it cost 1.4% of a core all day.
        """
        if self._tap is None or want == self._listening:
            return
        self._listening = want
        audio.listen(want)
        if want and self.isVisible():
            self._frame.start()
        elif not want:
            self._frame.stop()
            self._levels = (0.0,) * BARS

    def _apply(self, snap):
        if snap.source is not self._watcher or not self._running:
            return
        self._snap = snap
        self._rebuild()
        if self.isVisible():
            self._place()
        self.invalidate()
        self._refresh_previews()

    def _window_event(self, event, hwnd):
        if event == shell.EVENT_SHOW and hwnd == self.lease.hwnd:
            # Explorer shows its hidden bar by itself: an auto-hiding one when
            # the pointer touches the bottom edge - the very move that brings
            # the dock up - and on Start, Win+B and the like. Hide it again at
            # once, unless it was raised on purpose for its tray.
            if self._running and not self._tray_since and self.board.state.dock_replace_taskbar:
                self.lease.rehide()
        if event == shell.EVENT_FOREGROUND and hwnd != self._fg:
            self._fg = hwnd
            self.invalidate()
        if not self._soon.isActive():
            self._soon.start()

    def _poke(self):
        if self._watcher is not None:
            self._watcher.poke()
        if self._running and not self.preview:
            self._refresh()             # a window maximised, restored or gone: react now

    # -- placement -------------------------------------------------------- #
    def _refresh(self):
        if self.preview or not self._running:
            return
        screen = QApplication.primaryScreen()
        if screen is None:
            self._conceal()
            self._workarea.release()
            self.lease.restore()
            self._keep_autohid()
            return
        g = screen.geometry()
        if self._covered(g):
            # A maximised or fullscreen window fills the main display: the dock
            # slides down off the edge, as an auto-hiding taskbar does, and the
            # mouse resting on the bottom edge brings it back (see _edge_tick).
            # The taskbar is never shown here: showing it used to activate it,
            # taking the focus from a fullscreen game every second. It is kept
            # hidden, though - that same edge raises an auto-hiding bar, and
            # leaving it visible here put it up beside the dock.
            if not self._tray_since:
                self._lease_taskbar()
            if not self._auto:
                self._auto, self._dwell, self._away = True, 0, 0
                self._edge_timer.start()
                if self.isVisible():
                    self._slide(False)
            self._stay_on_top()
            return
        if self._auto:
            self._auto = False
            self._edge_timer.stop()
        if self._tray_since:
            if self._tray_busy():
                if self.lease.hwnd:
                    self._conceal()         # the real bar takes the dock's place a while
                self.lease.reveal()
                return
            self._tray_since = 0.0
            self._tray_timer.stop()
        self._lease_taskbar()
        self._place(screen)
        fg = shell.foreground()
        minute = time.strftime("%H:%M")
        if fg != self._fg or minute != self._minute:
            self._fg, self._minute = fg, minute
            self.invalidate()
        if not self._up:
            self._slide(True)               # the fullscreen app has gone: back up
        elif not self.isVisible():
            self.show()
            if self._listening:
                self._frame.start()
        if self._over_row and not self.geometry().contains(*shell.cursor()[:2]):
            self._leave_row()               # it left without Windows saying so
        self._sync_neon()
        self._sync_behind()
        self._stay_on_top()

    def _stay_on_top(self, force=False):
        """Back over the windows if an ordinary one has got on top of the dock
        (see shell.buried), checked every second and soon after the foreground
        changes - its open panels too, so they stay in front of it. Rising
        from below the screen's edge it comes up on top regardless (force):
        down there nothing overlaps it, so the check would see nothing."""
        if self.preview or not self.isVisible():
            return
        hwnd = int(self.winId())
        if not force and not shell.buried(hwnd):
            return
        winapi.bring_to_front(hwnd, topmost=True)
        previews = self._previews
        for panel in (getattr(previews, "halo", None), previews, self._music):
            if panel is not None and panel.isVisible():
                winapi.bring_to_front(int(panel.winId()), topmost=True)

    # -- seeing through to the windows behind (behind.py) ----------------- #
    def _sync_behind(self):
        """Watch the strip under the dock while it is up, or on its way up, as
        glass - the music menu's too while it is open. Down, keep the last
        capture for the next slide up; off, drop it and put the dock back in
        screenshots."""
        state = self.board.state
        wanted = (not self.preview and self._running and state.dock_style == "glass"
                  and state.dock_see_through)
        if not wanted:
            self._behind.stop()
            self._exclude(())
            return
        screen = QApplication.primaryScreen()
        if screen is None or not self._up or (not self.isVisible() and
                                              self._slider.state() != QAbstractAnimation.Running):
            self._behind.stop(keep=True)
            return
        rects, skip = [self._target(screen)], [int(self.winId())]
        music = self._music
        if music is not None and music.up:
            rects.append(music.rest())
            skip.append(int(music.winId()))
        self._exclude(skip)
        panels = [w for w in (self._previews, getattr(self._previews, "halo", None))
                  if w is not None and w.isVisible()]
        self._behind.watch(rects, skip + [int(w.winId()) for w in panels])

    def _exclude(self, hwnds):
        """Leave just these of the dock's windows out of screen captures, so
        the grab sees past them; the rest go back into captures."""
        want = {int(h) for h in hwnds if h}
        for h in self._excluded - want:
            behind.exclude(h, False)
        for h in want - self._excluded:
            if not behind.exclude(h, True):
                want.discard(h)
        self._excluded = want

    def _on_behind(self):
        """A new capture, or the window behind went: draw the glass again."""
        self.invalidate()
        music = self._music
        if music is not None and music.isVisible():
            music.update()

    def _lease_taskbar(self):
        if self.board.state.dock_replace_taskbar:
            if not self.lease.hide():
                self.lease.restore()        # fail open: the dock floats above the bar
        else:
            self.lease.restore()
        self._keep_autohid()

    def _keep_autohid(self):
        """Save whether the lease has turned Windows' auto-hide on, so that a
        crash or a power cut can't leave it on: the next start puts it back."""
        state = self.board.state
        autohid = bool(getattr(self.lease, "autohid", False))
        if self.preview or getattr(state, "dock_autohid_taskbar", False) == autohid:
            return
        state.dock_autohid_taskbar = autohid
        persist = getattr(self.board, "persist", None)
        if persist is not None:
            persist()

    def _covered(self, g):
        """A window maximised or fullscreen on the main display. Maximised
        counts: most people's "full screen" is the maximise button."""
        full = winapi.fullscreen_monitor()
        if full and QRect(full[0], full[1], full[2] - full[0], full[3] - full[1]).intersects(g):
            return True
        return shell.maximised_on([t.hwnd for t in self._snap.tasks],
                                  (g.x(), g.y(), g.x() + g.width(), g.y() + g.height()))

    def _conceal(self):
        self.hide_previews()
        self.close_music()
        self._slider.stop()
        self._settle_row()
        self._glass_at = None
        self._up = True
        self.hide()
        self._frame.stop()
        self._neon_timer.stop()
        self._sync_behind()

    def _slide(self, up):
        """Down off the screen's bottom edge, or back up, the way the taskbar
        goes when something is fullscreen."""
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        rect = self._target(screen)
        below = screen.geometry().y() + screen.geometry().height()
        if not up:
            self._settle_row()
            self.hide_previews()
            self.close_music()
        self._slider.stop()
        self._up = up
        if up and not self.isVisible():
            self.setGeometry(rect.translated(0, below - rect.y()))
            self.show()
            if self._listening:
                self._frame.start()
            self._sync_neon()
        elif not up and not self.isVisible():
            return
        if up:
            self._stay_on_top(force=True)   # over the window that filled the screen
        self.move(rect.x(), self.y())
        # The dock is drawn once for the whole slide, its glass sampled where
        # it rests up, and only the window moves. Re-rendering it for the
        # wallpaper under every step cost 2 ms a frame - over a third of a
        # 200 Hz frame - for glass that shifts a few pixels while it moves.
        at = (rect.x(), rect.y())
        if at != self._glass_at:
            self._glass_at = at
            self.invalidate()
        self._slider.setStartValue(self.y())
        self._slider.setEndValue(rect.y() if up else below)
        self._slider.setDuration(180 if up else 240)
        self._slider.setEasingCurve(QEasingCurve.OutCubic if up else QEasingCurve.InCubic)
        self._slider.start()
        self._sync_behind()

    def _slid(self):
        self._glass_at = None
        if not self._up:
            self.hide()
            self._frame.stop()
            self._neon_timer.stop()
        self._sync_behind()

    def _edge_tick(self):
        """While something is fullscreen: the pointer resting on the main
        display's bottom edge brings the dock up; once it has been away from
        the dock for a moment, it goes back down. A hidden pointer - a game
        that has captured the mouse - never brings it up. Start does, as it
        brings up the taskbar, and holds it up until Start closes."""
        screen = QApplication.primaryScreen()
        if screen is None or self._slider.state() == QAbstractAnimation.Running:
            return
        g = screen.geometry()
        x, y, shown = shell.cursor()
        start = shell.is_start(shell.foreground())
        if not self._up:
            if start:
                self._dwell = 0
                self._slide(True)
                return
            edge = shown and g.x() <= x < g.x() + g.width() and y >= g.y() + g.height() - 1
            self._dwell = self._dwell + 1 if edge else 0
            if self._dwell >= 2:            # resting there, not just passing through
                self._dwell = 0
                self._slide(True)
            return
        near = self.geometry().adjusted(-12, -24, 12, 0).contains(x, y) or \
            self._over_panels(x, y) or (self._music is not None and self._music.up)
        if start or near or QApplication.activePopupWidget() is not None:
            self._away = 0
            return
        self._away += 1
        if self._away >= 6:
            self._away = 0
            self._slide(False)

    def _top(self):
        """Room above the capsule: for its shadow, a neon glow, and an icon
        magnified as far as it goes - no more than each needs."""
        top = NEON_TOP if self.board.state.dock_neon else TOP
        return max(top, self._headroom() + 2) if self._magnifies() else top

    # -- magnification ---------------------------------------------------- #
    # The row swells round the pointer the way the Mac's Dock does: the button
    # under it largest, its neighbours less, pushed aside to make room, and the
    # dock a little longer for it. Everything follows from where the pointer is
    # along the row at rest. Each point of the row moves away from the pointer
    # by the swelling between the two, and the point under the pointer stays
    # put - so the button under it is the one that was there, a click lands
    # where it looks, and running along the row the dock's ends hold still.
    def _magnifies(self):
        return self._can_magnify and self.board.state.dock_magnify

    def _gain(self):
        """How much larger than usual the button under the pointer gets."""
        return max(1.0, min(2.0, self.board.state.dock_magnify_size / 100.0)) - 1.0

    def _headroom(self):
        """How far above the capsule a fully magnified icon stands, in 100%
        units. Icons grow up from their own bottom edge."""
        return max(0, math.ceil(ICON * self._gain() - (BAR_H - ICON) / 2))

    def _panels_top(self):
        """The screen line the dock's window previews rise from."""
        lift = round(self._headroom() * self._s) if self._magnifies() else 0
        return self.y() + self._capsule.top() - lift

    def _bend_row(self):
        """Work out the drawn layout from the one at rest."""
        if self._rest is None:
            return
        items, seps, capsule, bars, (left, right) = self._rest
        t = self._rise
        gain = self._gain() * t * t * (3.0 - 2.0 * t) if self._magnifies() else 0.0
        at = max(left, min(right, self._point + self._slip))
        self._bent = (gain, at)
        if gain <= 0.0005:
            self._scale, self._spread = {}, (0, 0)
            self._items, self._seps = items, seps
            self._capsule, self._bars = capsule, bars
            return
        reach = REACH * PLATE * self._s

        def moved(x):
            d = max(-reach, min(reach, x - at))
            return x + gain * (d / 2 + reach / (2 * math.pi) * math.sin(math.pi * d / reach))

        # The two ends in whole pixels, or the type beyond them would shimmer.
        a, b = round(left - moved(left)), round(moved(right) - right)
        self._scale, self._spread = {}, (a, b)
        shift = lambda x: -a if x < left else b if x >= right else 0
        self._items = []
        for ident, r, payload in items:
            if _in_row(ident):
                x0, x1 = moved(r.left()), moved(r.right())
                d = min(1.0, abs(r.center().x() - at) / reach)
                self._scale[ident] = 1.0 + gain * math.cos(math.pi * d / 2) ** 2
                self._items.append((ident, QRectF(x0, r.y(), x1 - x0, r.height()), payload))
            else:
                self._items.append((ident, r.translated(shift(r.center().x()), 0), payload))
        self._seps = [x + shift(x) for x in seps]
        self._capsule = capsule.adjusted(-a, 0, b, 0)
        self._bars = bars.translated(shift(bars.center().x()), 0)

    def _raised(self, ident, rect):
        """A button with the part of its icon standing above the capsule."""
        size = self._scale.get(ident, 1.0)
        top = rect.center().y() + ICON * self._s * (0.5 - size)
        return rect.adjusted(0, min(0.0, top - rect.top()), 0, 0)

    def _on_row(self, pos):
        """Whether the pointer is along the row: anywhere in the capsule's
        height, between the buttons too, or on an icon standing above it."""
        if self._rest is None:
            return False
        left, right = self._rest[4]
        if not left <= pos.x() < right or pos.y() > self._capsule.bottom():
            return False
        return pos.y() >= self._capsule.top() or any(
            self._raised(i, r).contains(pos) for i, r, _ in self._items if i in self._scale)

    def _follow_pointer(self, pos):
        if not self._magnifies() or not self._on_row(pos):
            if self._over_row:
                self._leave_row()
            return
        if not self._over_row:
            self._over_row = True
            # Back before the row had settled, somewhere else along it: slide
            # over there rather than jump.
            self._slip = self._point + self._slip - pos.x() if self._rise > 0.0 else 0.0
        self._point = pos.x()
        self._swell()

    def _leave_row(self):
        self._over_row = False
        self._swell()

    def _swell(self):
        if not self._swell_tick.isActive():
            self._swell_at = self._still_at = time.perf_counter()
            self._swell_tick.start()

    def _settle_row(self):
        """At rest at once: the dock is going, or no longer magnifies."""
        self._swell_tick.stop()
        self._over_row, self._rise, self._slip = False, 0.0, 0.0
        if self._scale:
            self._bend_row()
            self.invalidate()

    def _swell_step(self):
        now = time.perf_counter()
        dt, self._swell_at = min(0.05, now - self._swell_at), now
        goal = 1.0 if self._over_row else 0.0
        step = dt * 1000.0 / SWELL_MS if winapi.animations_enabled() else 1.0
        self._rise = min(goal, self._rise + step) if goal > self._rise else \
            max(goal, self._rise - step)
        self._slip *= math.exp(-dt / 0.04)
        if abs(self._slip) < 0.3 or not self._rise:
            self._slip = 0.0
        was, spread = self._bent, self._spread
        self._bend_row()
        if self._bent != was:
            self._still_at = now
            self._static = None
            if self._spread != spread:
                self._base = None
            self.update()
        elif now - self._still_at > 0.12:
            # Still for a moment, not just between two reports of the mouse.
            self._swell_tick.stop()

    def _sync_neon(self):
        """The neon only animates while it shows, moves, and the dock is up."""
        state = self.board.state
        moving = state.dock_neon and state.dock_neon_motion != "static" and \
            self.isVisible() and self._running
        if moving and not self._neon_timer.isActive():
            self._neon_timer.start()
        elif not moving:
            self._neon_timer.stop()

    def _neon_tick(self):
        self._neon_img = None
        self.update()

    def _neon_frame(self):
        """The current neon layer, or None. Recomputed once per tick, so the
        bars' 50 fps repaints just draw it again."""
        state = self.board.state
        if not state.dock_neon or self._capsule.isEmpty():
            return None
        if self._neon_img is None:
            self._neon_img = self._neon.frame(
                self.size(), self._rest[2], RADIUS * self._s, self._s, state.dock_neon_colors,
                state.dock_neon_motion, state.dock_neon_strength, time.monotonic())
        return self._neon_img

    def _paint_neon(self, p):
        """The neon round the capsule. It is worked out for the capsule at
        rest: while the row swells, the picture is drawn in three, its ends
        moved out and the straight run between them stretched. Working the
        glow out again for every width took longer than a frame."""
        neon = self._neon_frame()
        if neon is None:
            return
        a, b = self._spread
        if not a and not b:
            p.drawImage(0, 0, neon)
            return
        cap, end = self._rest[2], round(24 * self._s)
        left, right = self._rest[4]
        x0 = round(max(left, cap.left() + end))
        x1 = round(min(right, cap.right() - end))
        w, h = self.width(), self.height()
        p.drawImage(QRectF(-a, 0, x0, h), neon, QRectF(0, 0, x0, h))
        p.drawImage(QRectF(x0 - a, 0, x1 - x0 + a + b, h), neon, QRectF(x0, 0, x1 - x0, h))
        p.drawImage(QRectF(x1 + b, 0, w - x1, h), neon, QRectF(x1, 0, w - x1, h))

    def _place(self, screen=None):
        screen = screen or QApplication.primaryScreen()
        if screen is None or self._workarea is None:
            return
        rect = self._target(screen)
        if self._up and self._slider.state() != QAbstractAnimation.Running and \
                self.geometry() != rect:
            self.setGeometry(rect)

    def _target(self, screen):
        """Where the dock belongs on the main display, reserving its space."""
        s = max(1.0, screen.logicalDotsPerInch() / 96.0)
        if s != self._s:
            self._s, self._fonts = s, None
            if self._watcher is not None:
                self._watcher.px = round(ICON * s)
                self._watcher.poke()
        g = screen.geometry()
        monitor = (g.x(), g.y(), g.x() + g.width(), g.y() + g.height())
        width = self._relayout(g.width() - round(48 * s))
        height = round((self._top() + WINDOW_H - TOP) * s)
        bar = self.lease.hwnd or shell.taskbar()
        # In place of the taskbar the dock sits at the screen's edge; beside it,
        # just above it. It reserves no space: like an auto-hiding taskbar it
        # gets out of the way of a maximised window instead, which keeps the
        # whole height. (Reserving it left maximised windows 64 px short.)
        bottom = monitor[3] if self.lease.hwnd else shell.taskbar_edge(monitor, bar)
        self._workarea.release()
        return QRect(g.x() + (g.width() - width) // 2, bottom - height, width, height)

    def resizeEvent(self, event):
        # The row is centred in the window, which is wider than it while the
        # row animates: lay it out again for the width the window now has.
        if self.preview or self._limit:
            self._relayout()
        self.invalidate()

    def moveEvent(self, event):
        if self._glass_at is None:
            self.invalidate()       # the glass behind it moved

    # -- the row ---------------------------------------------------------- #
    def _pin_targets(self):
        """The taskbar's pins in its order, less any removed from the dock, then
        the dock's own. Pinning to the taskbar from Start shows up here too."""
        state = self.board.state
        targets = [t for t in self._snap.taskbar_pins if t not in state.dock_hidden]
        return targets + [p for p in state.dock_pins if p not in targets]

    def _rebuild(self):
        """Pins first, in their order, each with any windows of its app; then
        the other running apps in the order they opened."""
        snap = self._snap
        taken, keys, entries = set(), set(), []
        for target in self._pin_targets():
            key, aumid, program = snap.pins.get(target) or resolve_guess(target)
            if key in keys:
                continue                    # pinned on the taskbar and in the dock
            keys.add(key)
            wins = [t for t in snap.tasks if t.hwnd not in taken and _owns(aumid, program, t)]
            taken.update(t.hwnd for t in wins)
            name = snap.names.get(key) or os.path.splitext(os.path.basename(target))[0]
            entries.append(Entry(key, name, wins, pin=target, icon=target))
        groups = {}
        for t in snap.tasks:
            if t.hwnd not in taken:
                groups.setdefault(t.app, []).append(t)
        # A counter, not the clock: apps first seen together must keep the
        # order they arrived in, not re-sort by z-order on every activation.
        for key in groups:
            if key not in self._order:
                self._order[key] = next(self._arrivals)
        for key in [k for k in self._order if k not in groups]:
            del self._order[key]
        me = os.getpid()
        for key in sorted(groups, key=self._order.get):
            wins = groups[key]
            entries.append(Entry(key, snap.names.get(key) or wins[0].title, wins, icon=key,
                                 own=wins[0].pid == me))
        self._entries = entries

    def _font_set(self):
        if self._fonts is None:
            s = self._s
            self._fonts = {
                "title": typography.font(9.5, QFont.DemiBold),
                "sub": typography.font(8.5),
                "time": typography.font(9, QFont.Medium),
                "date": typography.font(8.5),
                "letter": typography.font(12, QFont.DemiBold),
                "glyph": _symbols(16 * s), "small": _symbols(12 * s), "note": _symbols(15 * s),
            }
        return self._fonts

    def _system(self):
        """The right-hand buttons and their widths, in 100% units."""
        f, s = self._font_set(), self._s
        n = 3 if self._snap.battery is not None and self._snap.battery.present else 2
        tm, dm = QFontMetricsF(f["time"]), QFontMetricsF(f["date"])
        clock = max(tm.horizontalAdvance("12:59 PM"), tm.horizontalAdvance(_time()),
                    dm.horizontalAdvance("Wed Sep 30"), dm.horizontalAdvance(_date())) / s
        return [("tray", 28), ("quick", 12 + 22 * n), ("clock", round(clock) + 20)]

    def _relayout(self, limit=None):
        """Place every button; returns the width the window needs - while the
        row animates, room for it both before and after. Pixel edges are
        rounded from running totals, so nothing drifts at 125% or 150%."""
        s = self._s
        if limit:
            self._limit = limit
        system = self._system()
        # Room for the row to swell into: at an end of it, half the most it grows.
        spare = math.ceil(self._gain() * REACH * PLATE / 2) * 2 if self._magnifies() else 0
        fixed = 2 * SIDE + 2 * PAD + 2 * SEP + sum(w for _, w in system) + 2 * (len(system) - 1)
        limit_u = (limit or (self.width() if self.preview else self._limit or 1 << 20)) / s - spare
        entries = list(self._entries)
        music = MUSIC_WIDE
        if fixed + music + (1 + len(entries)) * PLATE > limit_u:
            music = MUSIC_NARROW            # the artist goes before any app does
        room = max(2, int((limit_u - fixed - music) // PLATE))
        row = [("start", None)] + [("app:" + e.key, e) for e in entries]
        if len(row) > room:
            row = row[:room - 1] + [("more", [e for _, e in row[room - 1:]])]
        shown = self._merge_row(row)
        natural = fixed + music + len(row) * PLATE
        now = fixed + music + sum(presence for _, _, presence in shown) * PLATE
        width = round(now * s)
        ox = round(max(0.0, (self.width() - width) / 2))
        top = self._top()
        y, h = round((top + (BAR_H - PLATE) / 2) * s), round(PLATE * s)
        items, seps = [], []
        cursor = SIDE + PAD

        def put(ident, w, payload=None):
            nonlocal cursor
            x0, x1 = round(ox + cursor * s), round(ox + (cursor + w) * s)
            items.append((ident, QRectF(x0, y, x1 - x0, h), payload))
            cursor += w

        def sep():
            nonlocal cursor
            seps.append(round(ox + (cursor + SEP / 2) * s))
            cursor += SEP

        if self.board.state.dock_music_side == "right":
            for ident, payload, presence in shown:
                put(ident, PLATE * presence, payload)
            sep()
            put("music", music)
        else:
            put("music", music)
            sep()
            for ident, payload, presence in shown:
                put(ident, PLATE * presence, payload)
        sep()
        for i, (ident, w) in enumerate(system):
            cursor += 2 if i else 0
            put(ident, w)
        self._music_wide = music == MUSIC_WIDE
        capsule = QRectF(round(ox + SIDE * s), round(top * s),
                               width - 2 * round(SIDE * s), round(BAR_H * s))
        m = next(r for i, r, _ in items if i == "music")
        bw = round(3 * s) * BARS + round(2 * s) * (BARS - 1)
        bars = QRectF(m.right() - round(10 * s) - bw, m.center().y() - 11 * s, bw, 22 * s)
        line = [r for i, r, _ in items if _in_row(i)]
        self._rest = (items, seps, capsule, bars, (line[0].left(), line[-1].right()))
        self._bend_row()
        return round((max(natural, now) + spare) * s)

    def _merge_row(self, row):
        """The row as drawn: (id, payload, presence) for each slot.

        A new app's slot opens from nothing and a closed one's closes, where
        it stood, while the others slide along - instead of the whole row
        jumping in one frame. Payloads are refreshed every layout; a closing
        slot keeps its last one to draw while it goes."""
        ids = [i for i, _ in row]
        if ids == self._row_key:
            fresh = dict(row)
            for slot in self._shown:
                if slot[0] in fresh:
                    slot[1] = fresh[slot[0]]
        else:
            moving = self._row_key is not None and self._animate_rows and self.isVisible() \
                and self._up and self._slider.state() != QAbstractAnimation.Running
            self._row_key = ids
            if not moving:
                self._grow.stop()
                self._shown = [[i, payload, 1.0, 1.0, 1.0] for i, payload in row]
            else:
                current = {slot[0]: slot for slot in self._shown}
                after, prev = {}, None      # closing slots, by the slot they followed
                for slot in self._shown:
                    if slot[0] in ids:
                        prev = slot[0]
                    elif slot[4] > 0.0:
                        after.setdefault(prev, []).append(slot)
                shown = list(after.get(None, []))
                for ident, payload in row:
                    was = current[ident][4] if ident in current else 0.0
                    shown.append([ident, payload, was, 1.0, was])
                    shown.extend(after.get(ident, []))
                for slot in shown:
                    if slot[0] not in ids:
                        slot[2], slot[3] = slot[4], 0.0
                self._shown = shown
                self._grow.stop()
                self._grow.start()
        self._fading = {slot[0]: slot[4] for slot in self._shown if slot[4] < 1.0 or slot[3] < 1.0}
        return [(slot[0], slot[1], slot[4]) for slot in self._shown]

    def _grow_step(self, value):
        for slot in self._shown:
            slot[4] = slot[2] + (slot[3] - slot[2]) * value
        if self._row_key is not None:
            self._relayout()
            self.invalidate()

    def _grown(self):
        """Settled: drop the closed slots and fit the window to the row again."""
        self._shown = [slot for slot in self._shown if slot[3] > 0.0]
        for slot in self._shown:
            slot[2] = slot[4] = slot[3]
        self._fading = {}
        self._relayout()
        self.invalidate()
        if self._running and not self.preview:
            self._place()

    # -- painting --------------------------------------------------------- #
    def _palette(self):
        state, pal = self.board.state, self.board.palette
        colour = QColor(state.dock_color) if state.dock_color else QColor(pal.card)
        if not colour.isValid():
            colour = QColor(pal.card)
        if state.dock_color and state.dock_style == "solid":
            light = 0.2126 * colour.redF() + 0.7152 * colour.greenF() + 0.0722 * colour.blueF()
            pal = palette.build("light" if light > 0.55 else "dark", state.accent)
        return pal, colour

    def paintEvent(self, event):
        # A cover fade redraws the cached dock at each of its steps, the last
        # one included - the ramp has stopped by the time that one paints.
        fade = self._art_fade.value
        if self._static is None or self._static.size() != self.size() or fade != self._static_fade:
            if fade != self._static_fade:
                self._static_fade, self._base = fade, None      # the cover is in the base
            self._static = self._render()
        p = QPainter(self)
        old = self._glass_from
        if old is not None and self._glass_fade.value < 1.0 and old.size() == self._static.size():
            p.drawImage(0, 0, self._glass_blend(old, self._glass_fade.value))
            self._paint_neon(p)
        elif self._scale and self.board.state.dock_neon:
            # The outline runs behind the icons standing above it.
            self._glass_from = None
            p.drawImage(0, 0, self._base)
            self._paint_neon(p)
            p.drawPixmap(0, 0, self._row_pixmap())
        else:
            self._glass_from = None
            p.drawPixmap(0, 0, self._static)
            self._paint_neon(p)
        if self._np.available and not self._bars.isEmpty():
            self._paint_bars(p)
        p.end()

    def _glass_blend(self, old: QPixmap, t: float) -> QImage:
        """The dock ``t`` of the way from ``old`` to the cached one: each
        weighted on a clear image, then added, so the see-through shadow and
        edges blend too, rather than thickening as one laid over the other
        does. The new one is weighted on an image of its own first: added at
        an opacity, Qt clamps the sum before weighing it, and the dock came
        out a quarter see-through halfway."""
        out, new = (QImage(self._static.size(), QImage.Format_ARGB32_Premultiplied) for _ in range(2))
        for img in (out, new):
            img.setDevicePixelRatio(self._static.devicePixelRatio())
            img.fill(Qt.transparent)
        q = QPainter(new)
        q.setOpacity(t)
        q.drawPixmap(0, 0, self._static)
        q.end()
        q = QPainter(out)
        q.setOpacity(1.0 - t)
        q.drawPixmap(0, 0, old)
        q.setOpacity(1.0)
        q.setCompositionMode(QPainter.CompositionMode_Plus)
        q.drawImage(0, 0, new)
        q.end()
        return out

    def _render(self) -> QPixmap:
        """The dock whole: its row drawn over the rest of it, which is kept, so
        a row swelling under the pointer costs little more than its icons."""
        if self._base is None or self._base.size() != self.size():
            self._base = self._render_base()
        if self._base.isNull() or self._capsule.isEmpty():
            return QPixmap.fromImage(self._base)
        self._row_layer = None
        return self._with_row(self._base.copy())

    def _row_pixmap(self) -> QPixmap:
        """The row by itself, for the neon to go under; drawn once per change."""
        if self._row_layer is None:
            clear = self._base.copy()
            clear.fill(Qt.transparent)
            self._row_layer = self._with_row(clear)
        return self._row_layer

    def _with_row(self, img: QImage) -> QPixmap:
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        self._paint_items(p, row=True)
        p.end()
        return QPixmap.fromImage(img)

    def _render_base(self) -> QImage:
        # Drawn on a straight-alpha image, then converted once. On a
        # premultiplied one Qt always renders glyphs with ClearType, whatever
        # the font asks for, and on glass every letter and symbol came out with
        # red and blue edges. Its DPI is the screen's, so points stay the size
        # they are on the cards.
        img = QImage(self.size(), QImage.Format_ARGB32)
        img.fill(Qt.transparent)
        if img.isNull() or self._capsule.isEmpty():
            return img
        dpm = round(self.logicalDpiX() / 0.0254)
        img.setDotsPerMeterX(dpm)
        img.setDotsPerMeterY(dpm)
        self._glass_seen = self._through.generation
        self._pal, tint = self._palette()
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        self._paint_material(p, tint)
        line = QColor(255, 255, 255, 40) if self._pal.dark else QColor(0, 0, 0, 30)
        for x in self._seps:
            p.fillRect(QRectF(x, self._capsule.center().y() - 12 * self._s, 1, 24 * self._s), line)
        self._paint_items(p, row=False)
        p.end()
        return img

    def _paint_items(self, p, row):
        """The buttons of the row, or the others."""
        for ident, rect, payload in self._items:
            if _in_row(ident) != row:
                continue
            presence = self._fading.get(ident)
            if presence is None:
                self._paint_item(p, ident, rect, payload)
            elif presence > 0.01:
                # Opening or closing: drawn at full size, then scaled about
                # the slot's centre and faded, so it never spills past it.
                c = rect.center()
                full = QRectF(c.x() - PLATE * self._s / 2, rect.y(), PLATE * self._s, rect.height())
                p.save()
                p.setOpacity(presence)
                p.translate(c)
                p.scale(presence, presence)
                p.translate(-c)
                self._paint_item(p, ident, full, payload)
                p.restore()

    def _paint_material(self, p, tint):
        x, y = self._glass_at or (self.x(), self.y())
        # While the row grows or shrinks the capsule is a new width every frame,
        # so its glass is bent on the coarse grid until it settles (_grown).
        growing = self._grow.state() == QAbstractAnimation.Running
        # One that magnifies changes width all the time: its glass is pinned.
        edge = round(SIDE * self._s)
        span = (edge, self.width() - edge) if self._magnifies() else None
        paint_material(p, self._capsule, self._s, self._pal, self.board, tint,
                       QRectF(0, 0, self.width(), self.height()), x, y,
                       owner=self, coarse=growing, source=self._through, span=span)

    def _plate(self, p, ident, rect, active=False, radius=10):
        dark = self._pal.dark
        if self._pressed == ident:
            fill = QColor(255, 255, 255, 14) if dark else QColor(0, 0, 0, 20)
        elif self._hover == ident and ident not in self._scale:     # its size says so
            fill = QColor(255, 255, 255, 26) if dark else QColor(0, 0, 0, 14)
        elif active:
            fill = QColor(255, 255, 255, 16) if dark else QColor(0, 0, 0, 9)
        else:
            return
        p.fillPath(squircle(rect, radius * self._s), fill)

    @contextmanager
    def _magnified(self, p, ident, rect):
        """Draw a button's icon at the size it has swelled to, standing on the
        line it stands on at rest."""
        size = self._scale.get(ident, 1.0)
        if size <= 1.0:
            yield 1.0
            return
        whole = self._raised(ident, rect)
        if whole.top() < self._capsule.top():
            # Windows gives a clear pixel's click to what is behind it. An
            # icon's corners, and the gaps between two standing side by side,
            # are the dock's: next to nothing is drawn there, but not nothing.
            p.fillRect(QRectF(whole.left(), whole.top(), whole.width(),
                              self._capsule.top() - whole.top()), QColor(0, 0, 0, 1))
        c = rect.center()
        foot = c.y() + ICON * self._s / 2
        p.save()
        p.translate(c.x(), foot)
        p.scale(size, size)
        p.translate(-c.x(), -foot)
        yield size
        p.restore()

    def _paint_item(self, p, ident, rect, payload):
        s, pal = self._s, self._pal
        c = rect.center()
        if ident == "music":
            self._paint_music(p, rect)
            return
        if ident.startswith("app:"):
            active = any(t.hwnd == self._fg for t in payload.windows)
            self._plate(p, ident, rect, active)
            px = round(ICON * s)
            with self._magnified(p, ident, rect) as size:
                x = c.x() - px / 2
                box = QRectF(x if size > 1.0 else round(x), round(c.y() - px / 2), px, px)
                if self._pressed == ident:
                    box = box.adjusted(2 * s, 2 * s, -2 * s, -2 * s)    # it sinks under the click
                pm = (self._picture(payload, 2 * px) if size > 1.0 else None) or \
                    self._picture(payload, px)
                if pm is not None:
                    p.drawPixmap(box, pm, QRectF(pm.rect()))
                else:
                    _letter_tile(p, box, payload.name, s, self._font_set()["letter"])
            if payload.windows:
                w = (16 if active else 6) * s
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(pal.accent) if active else
                           QColor(255, 255, 255, 140) if pal.dark else QColor(0, 0, 0, 110))
                p.drawRoundedRect(QRectF(c.x() - w / 2, c.y() + 18 * s, w, 3 * s), 1.5 * s, 1.5 * s)
            return
        self._plate(p, ident, rect)
        f = self._font_set()
        if ident == "start":
            size = LOGO * s * (0.9 if self._pressed == ident else 1.0)
            with self._magnified(p, ident, rect):
                paint_windows_logo(p, c, size)
        elif ident == "more":
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(pal.text))
            with self._magnified(p, ident, rect):
                for dx in (-6, 0, 6):
                    p.drawEllipse(QPointF(c.x() + dx * s, c.y()), 1.6 * s, 1.6 * s)
        elif ident == "tray":
            p.setFont(f["small"])
            p.setPen(QColor(pal.text))
            p.drawText(rect, Qt.AlignCenter, "")
        elif ident == "quick":
            p.setFont(f["glyph"])
            p.setPen(QColor(pal.text))
            for i, g in enumerate(self._quick_glyphs()):
                p.drawText(QRectF(rect.x() + (6 + 22 * i) * s, rect.y(), 22 * s, rect.height()),
                           Qt.AlignCenter, g)
        elif ident == "clock":
            p.setPen(QColor(pal.text))
            p.setFont(f["time"])
            p.drawText(QRectF(rect.x(), c.y() - 16 * s, rect.width(), 16 * s),
                       Qt.AlignHCenter | Qt.AlignBottom, _time())
            p.setFont(f["date"])
            p.setPen(QColor(pal.text_dim))
            p.drawText(QRectF(rect.x(), c.y() + 1 * s, rect.width(), 15 * s),
                       Qt.AlignHCenter | Qt.AlignTop, _date())

    def _quick_glyphs(self):
        snap = self._snap
        glyphs = [NETWORK_GLYPH.get(snap.network, "")]
        if snap.speakers is None:
            glyphs.append("")
        else:
            level, muted = snap.speakers
            glyphs.append("" if muted else "" if level <= 0.0 else
                          "" if level < 0.34 else "" if level < 0.67 else "")
        bat = snap.battery
        if bat is not None and bat.present:
            glyphs.append(chr(0xE850 + max(0, min(10, round(bat.percent / 10)))))
        return glyphs

    def _picture(self, entry, px):
        if entry.own:
            icon = QApplication.windowIcon()
            return None if icon.isNull() else icon.pixmap(px, px)
        pictures = self._snap.large if px > round(ICON * self._s) else self._snap.icons
        img = pictures.get(entry.icon)
        if img is None:
            return None
        slot = (entry.icon, px)
        hit = self._pixmaps.get(slot)
        if hit is not None and hit[0] == img.cacheKey() and hit[1].width() == px:
            return hit[1]
        if img.width() != px or img.height() != px:
            img = img.scaled(px, px, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        pm = QPixmap.fromImage(img)
        if len(self._pixmaps) > 128:
            self._pixmaps.clear()
        self._pixmaps[slot] = (pictures[entry.icon].cacheKey(), pm)
        return pm

    def _paint_music(self, p, rect):
        s, pal, np = self._s, self._pal, self._np
        self._plate(p, "music", rect, radius=12)
        px = round(ICON * s)
        art = QRectF(rect.x() + round(6 * s), round(rect.center().y() - px / 2), px, px)
        shape = squircle(art, 7 * s)
        cover, prev, t = self.covers(np)
        pm, old = self._art_pixmap(cover, px), self._art_pixmap(prev, px)
        if pm is None or (old is None and t < 1.0):
            # No cover: the track's own colour, or a quiet plate when idle -
            # also what a cover fades in from, and fades out to.
            p.fillPath(shape, QColor(*np.tint()) if np.available else
                       QColor(255, 255, 255, 30) if pal.dark else QColor(0, 0, 0, 16))
        # The outgoing cover stays solid under the incoming one while it fades
        # in; both at half strength let the dark dock show through mid-fade.
        # It fades out itself only when no cover follows it.
        for picture, alpha in ((old, 1.0 if pm is not None else 1.0 - t), (pm, t)):
            if picture is not None and alpha > 0.004:
                p.save()
                p.setClipPath(shape)
                p.setOpacity(alpha)
                p.drawPixmap(art, picture, QRectF(picture.rect()))
                p.restore()
        if pm is None and old is None:
            p.setFont(self._font_set()["note"])
            p.setPen(QColor(255, 255, 255, 235) if np.available else QColor(pal.text_dim))
            p.drawText(art, Qt.AlignCenter, "")
        if not self._music_wide:
            return
        f = self._font_set()
        x = art.right() + round(10 * s)
        tw = self._bars.left() - round(10 * s) - x if np.available else rect.right() - x - 8 * s
        c = rect.center().y()
        p.setFont(f["title"])
        p.setPen(QColor(pal.text))
        title = np.title if np.available else "Not playing"
        p.drawText(QRectF(x, c - 17 * s, tw, 16 * s), Qt.AlignLeft | Qt.AlignBottom,
                   QFontMetricsF(f["title"]).elidedText(title, Qt.ElideRight, tw))
        p.setFont(f["sub"])
        p.setPen(QColor(pal.text_dim))
        sub = (np.artist or np.source) if np.available else "Spotify or Apple Music"
        p.drawText(QRectF(x, c + 1 * s, tw, 15 * s), Qt.AlignLeft | Qt.AlignTop,
                   QFontMetricsF(f["sub"]).elidedText(sub, Qt.ElideRight, tw))

    def _art_pixmap(self, art, px):
        if art is None or art.isNull():
            return None
        key = (art.cacheKey(), px)
        if key in self._art:
            return self._art[key]
        side = min(art.width(), art.height())
        square = art.copy((art.width() - side) // 2, (art.height() - side) // 2, side, side)
        pm = QPixmap.fromImage(square.scaled(px, px, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
        if len(self._art) > 4:
            self._art.clear()           # only two are live at once, mid-fade
        self._art[key] = pm
        return pm

    def _paint_bars(self, p):
        """The visualiser, redrawn alone at 50 fps over the cached dock."""
        s, pal, state = self._s, self._pal or self.board.palette, self.board.state
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        bw, gap = round(3 * s), round(2 * s)
        c = self._bars.center().y()
        rects = []
        for i, level in enumerate(self._levels if self._listening else (0.0,) * BARS):
            h = (4 + 18 * max(0.0, min(1.0, level))) * s
            rects.append(QRectF(self._bars.x() + i * (bw + gap), c - h / 2, bw, h))
        if state.dock_bars != "neon":
            p.setBrush(QColor(pal.accent) if self._listening else QColor(pal.text_faint))
            for r in rects:
                p.drawRoundedRect(r, bw / 2, bw / 2)
            return
        # Paused, the bars keep their colours, dimmed and still, without a glow.
        k = max(0.1, min(1.0, state.dock_neon_strength / 100.0))
        t = time.monotonic() if self._listening else 0.0
        for r, (colour, bright) in zip(rects, neon_bars(state.dock_neon_colors,
                                                        state.dock_neon_motion, t)):
            if not self._listening:
                bright *= 0.45
            if self._listening:
                # A stepped bloom, as the ring draws without numpy: at 3 px
                # wide a real blur 50 times a second buys nothing visible.
                for grow, alpha in ((1.0 + 3.0 * k, 0.12), (0.5 + 1.5 * k, 0.25)):
                    glow = QColor(colour)
                    glow.setAlphaF(alpha * (0.6 + 0.6 * k) * bright)
                    g = grow * s
                    p.setBrush(glow)
                    p.drawRoundedRect(r.adjusted(-g, -g, g, g), bw / 2 + g, bw / 2 + g)
            body = QColor(colour)
            body.setAlphaF(min(1.0, 0.25 + 0.75 * bright))
            p.setBrush(body)
            p.drawRoundedRect(r, bw / 2, bw / 2)
            # The tube's hot, near-white core, as on the outline.
            core = QColor(255, 255, 255)
            core.setAlphaF(0.55 * bright)
            p.setBrush(core)
            cw = max(1.0, bw / 3)
            p.drawRoundedRect(QRectF(r.center().x() - cw / 2, r.top() + cw, cw,
                                     max(0.0, r.height() - 2 * cw)), cw / 2, cw / 2)

    def _bars_moving(self):
        """Neon bars that fade or circulate change between level readings."""
        state = self.board.state
        return state.dock_bars == "neon" and state.dock_neon_motion != "static"

    def _animate(self):
        levels = self._tap.levels() if self._tap else self._levels
        if levels != self._levels or self._bars_moving():
            self._levels = levels
            if not self._bars.isEmpty():
                g = round(6 * self._s) if self.board.state.dock_bars == "neon" else 1
                self.update(self._bars.toAlignedRect().adjusted(-g, -g, g, g))

    # -- input ------------------------------------------------------------ #
    def _hit(self, pos):
        """The button under the pointer; one closing out of the row is gone."""
        current = self._row_key or ()
        return next((item for item in self._items if self._raised(item[0], item[1]).contains(pos) and
                     (item[0] not in self._fading or item[0] in current)), None)

    def mouseMoveEvent(self, event):
        self._follow_pointer(event.position())
        hit = self._hit(event.position())
        ident = hit[0] if hit else ""
        if ident != self._hover:
            was, self._hover = self._hover, ident
            self.setToolTip(self._tip(hit))
            if self._magnifies() and all(not i or _in_row(i) for i in (was, ident)):
                self._static = None         # only the row can look different
                self.update()
            else:
                self.invalidate()
            self._hover_previews(hit)

    def leaveEvent(self, event):
        if self._over_row:
            self._leave_row()
        if self._hover or self._pressed:
            self._hover = self._pressed = ""
            self.invalidate()
        self._previews_left()

    # -- window previews -------------------------------------------------- #
    def _hover_previews(self, hit):
        """An app with windows: its previews rise after a moment, or at once
        when another app's are already up - moving along the row follows the
        pointer, as on the taskbar. Anything else lets them go."""
        if self.preview:
            return
        entry = hit[2] if hit and hit[0].startswith("app:") else None
        if entry is not None and entry.windows:
            self._unpeek.stop()
            if self._previews_up():
                self._show_previews()
            else:
                self._peek.start()
        else:
            self._peek.stop()
            if self._previews_up():
                self._unpeek.start()

    def _previews_up(self):
        return self._previews is not None and self._previews.up

    def _show_previews(self):
        hit = next(((i, r, e) for i, r, e in self._rest[0] if i == self._hover), None)
        if hit is None or not hit[0].startswith("app:") or not hit[2].windows or \
                not self.isVisible() or not self._up:
            return
        if self._previews is None:
            from .dock_previews import WindowPreviews
            self._previews = WindowPreviews(self)
        QToolTip.hideText()
        self._previews.show_for(hit[0], hit[2], self.x() + hit[1].center().x(),
                                self._panels_top())

    def _refresh_previews(self):
        """The dock read its windows again: titles changed, or one closed."""
        if not self._previews_up():
            return
        ident = self._previews.ident
        hit = next(((i, r, e) for i, r, e in self._rest[0] if i == ident), None)
        if hit is None or not hit[2].windows:
            self.hide_previews()
        else:
            self._previews.show_for(ident, hit[2], self.x() + hit[1].center().x(),
                                    self._panels_top())

    def _keep_previews(self):
        self._unpeek.stop()

    def _previews_left(self):
        self._peek.stop()
        if self._previews_up():
            self._unpeek.start()

    def hide_previews(self):
        self._peek.stop()
        self._unpeek.stop()
        if self._previews is not None:
            self._previews.dismiss()

    # -- the music menu --------------------------------------------------- #
    def toggle_music(self, rect):
        """The music menu above the music: open it, or close it again."""
        if self._music is not None and self._music.up:
            self._music.dismiss()
            return
        if self.preview or not self.isVisible() or not self._up:
            return
        if self._music is None:
            from .dock_music import MusicPanel
            self._music = MusicPanel(self)
        self.hide_previews()
        QToolTip.hideText()
        self._music.open(self.x() + rect.center().x(), self.y() + self._capsule.top())
        self._sync_behind()

    def close_music(self):
        if self._music is not None:
            self._music.dismiss()

    def holds(self, x, y):
        """Whether a point of the screen is on the dock itself. Its window is
        wider than the dock looks, for the row to swell into."""
        return self._capsule.translated(self.x(), self.y()).contains(x, y) or any(
            self._raised(i, r).translated(self.x(), self.y()).contains(x, y)
            for i, r, _ in self._items if i in self._scale)

    def _over_panels(self, x, y):
        return any(panel is not None and panel.up and panel.geometry().contains(x, y)
                   for panel in (self._previews, self._music))

    def mousePressEvent(self, event):
        hit = self._hit(event.position())
        if event.button() in (Qt.LeftButton, Qt.MiddleButton) and hit:
            self._pressed = hit[0]
            # Whether the hidden icons were open as the arrow went down - by the
            # release the click may already have started to dismiss them.
            self._flyout_at_press = hit[0] == "tray" and bool(shell.overflow_window())
            self.invalidate()
        # A click acts on the app; the previews go, as the taskbar's do. After
        # the press is taken, so nothing going wrong in them can cost the click:
        # it once did, on every click, until the board was restarted.
        self.hide_previews()
        if not hit or hit[0] != "music":
            self.close_music()                  # its release toggles it instead

    def mouseReleaseEvent(self, event):
        hit = self._hit(event.position())
        pressed, self._pressed = self._pressed, ""
        self.invalidate()
        if not hit or hit[0] != pressed:
            return
        if event.button() == Qt.LeftButton:
            self._click(*hit)
        elif event.button() == Qt.MiddleButton and hit[0].startswith("app:"):
            target = self._launch_target(hit[2])
            if target:
                self._launch(target)              # middle-click: another window, as on the taskbar

    def wheelEvent(self, event):
        hit = self._hit(event.position())
        if hit and hit[0] == "quick" and event.angleDelta().y():
            shell.key(0xAF if event.angleDelta().y() > 0 else 0xAE)   # volume up / down
            QTimer.singleShot(150, self._poke)

    def _click(self, ident, rect, payload):
        if ident == "start":
            shell.shortcut()
        elif ident == "music":
            self.toggle_music(rect)
        elif ident == "tray":
            if self._flyout_at_press:
                shell.close_overflow()            # a second click closes them, at once
            else:
                self.open_tray()
        elif ident == "quick":
            shell.shortcut(0x41)                  # Win+A: quick settings
        elif ident == "clock":
            shell.shortcut(0x4E)                  # Win+N: notifications and calendar
        elif ident == "more":
            menu = QMenu(self)
            for entry in payload:
                menu.addAction(entry.name, lambda e=entry: self._open(e))
            menu.exec(self.mapToGlobal(rect.topLeft().toPoint()))
        elif ident.startswith("app:"):
            self._open(payload)

    def _open(self, entry):
        """Open a pinned app; bring a running one forward; minimise it if it is
        already in front. With several windows, each click brings the next."""
        wins = entry.windows
        if not wins:
            target = self._launch_target(entry)
            if target:
                self._launch(target)
            return
        fg = shell.foreground()
        if any(t.hwnd == fg for t in wins):
            if len(wins) == 1:
                shell.minimise(fg)
            else:
                shell.activate(wins[-1].hwnd)     # the one longest behind: clicks cycle
        else:
            shell.activate(wins[0].hwnd)
        self._poke()

    def _launch_target(self, entry):
        if entry.pin:
            return entry.pin
        return self._snap.launch.get(entry.key, "")

    def _launch(self, target):
        """ShellExecute, on a thread of its own: it can sit in COM for a while,
        and the dock must not freeze under the click."""
        def run():
            com = shell.com_thread()
            try:
                os.startfile(target)
            except OSError as exc:
                _log(f"dock: could not open {os.path.basename(target)!r} ({exc!r})")
            finally:
                if com:
                    shell.com_done()
        threading.Thread(target=run, daemon=True, name="dock-launch").start()

    def _tip(self, hit):
        if not hit:
            return ""
        ident, _, payload = hit
        np = self._np
        if ident == "start":
            return "Start"
        if ident == "music":
            if not np.available:
                return "Nothing playing in Spotify or Apple Music"
            return f"{np.title} · {np.artist}" if np.artist else np.title
        if ident == "tray":
            return "Show hidden icons"
        if ident == "quick":
            parts = [NETWORK_NAME.get(self._snap.network, "Network")]
            if self._snap.speakers is not None:
                level, muted = self._snap.speakers
                parts.append("Muted" if muted else f"Volume {round(level * 100)}%")
            return " · ".join(parts)
        if ident == "clock":
            return time.strftime("%A, %B %#d, %Y")
        if ident == "more":
            return "More apps"
        if ident.startswith("app:"):
            if payload.windows and not self.preview:
                return ""                       # its previews show every window's title
            if len(payload.windows) == 1:
                return payload.windows[0].title
            if payload.windows:
                return f"{payload.name} · {len(payload.windows)} windows"
            return payload.name
        return ""

    # -- menus ------------------------------------------------------------ #
    def contextMenuEvent(self, event):
        self.hide_previews()
        self.close_music()
        hit = self._hit(QPointF(event.pos()))
        if hit and hit[0] == "start":
            shell.shortcut(0x58)                  # Win+X, as Start's own right-click
            return
        menu = QMenu(self)
        if hit and hit[0].startswith("app:"):
            self._app_menu(menu, hit[2])
            self._dock_menu(menu.addMenu("Glass Dock"))
        elif hit and hit[0] == "music":
            menu.addAction("Previous track", media.prev_track)
            menu.addAction("Pause" if self._np.playing else "Play", media.play_pause)
            menu.addAction("Next track", media.next_track)
            menu.addSeparator()
            self._dock_menu(menu.addMenu("Glass Dock"))
        else:
            self._dock_menu(menu)
        menu.exec(event.globalPos())

    def _app_menu(self, menu, entry):
        for t in entry.windows:
            title = t.title if len(t.title) <= 60 else t.title[:57] + "…"
            menu.addAction(title, lambda h=t.hwnd: shell.activate(h))
        if entry.windows:
            menu.addSeparator()
        target = self._launch_target(entry)
        if target:
            menu.addAction("New window" if entry.windows else "Open", lambda: self._launch(target))
        if entry.pin:
            menu.addAction("Unpin from dock", lambda: self._unpin(entry.pin))
        elif target:
            menu.addAction("Pin to dock", lambda: self._pin(target))
        if entry.windows:
            menu.addAction("Close window" if len(entry.windows) == 1 else "Close all windows",
                           lambda: [shell.close(t.hwnd) for t in entry.windows])
        menu.addSeparator()

    def _pin(self, target):
        state = self.board.state
        if target in state.dock_hidden:
            self.board.set_dock("hidden", [p for p in state.dock_hidden if p != target])
        if target not in self._pin_targets():
            self.board.set_dock("pins", state.dock_pins + [target])

    def _unpin(self, target):
        """Off the dock only: a taskbar pin is remembered as removed, so the
        taskbar itself is never changed."""
        state = self.board.state
        if target in state.dock_pins:
            self.board.set_dock("pins", [p for p in state.dock_pins if p != target])
        if target in self._snap.taskbar_pins:
            self.board.set_dock("hidden", state.dock_hidden + [target])

    def _dock_menu(self, menu):
        state = self.board.state
        menu.addAction("Pin an app…", self.add_pin)
        if state.dock_hidden:
            menu.addAction("Show all taskbar pins", lambda: self.board.set_dock("hidden", []))
        menu.addSeparator()
        for key, label in (("glass", "Glass"), ("solid", "Solid colour")):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(state.dock_style == key)
            action.triggered.connect(lambda _=False, v=key: self.board.set_dock("style", v))
        menu.addAction("Choose colour…", self.choose_color)
        if state.dock_color:
            menu.addAction("Use theme colour", lambda: self.board.set_dock("color", ""))
        grow = menu.addAction("Magnify icons")
        grow.setCheckable(True)
        grow.setChecked(state.dock_magnify)
        grow.triggered.connect(lambda checked: self.board.set_dock("magnify", checked))
        side = "right" if state.dock_music_side == "left" else "left"
        menu.addAction(f"Move music to the {side}", lambda: self.board.set_dock("music_side", side))
        self._neon_menu(menu.addMenu("Neon outline"))
        bars = menu.addMenu("Visualiser")
        for key, label in BAR_STYLES:
            act = bars.addAction(label)
            act.setCheckable(True)
            act.setChecked(state.dock_bars == key)
            act.triggered.connect(lambda _=False, v=key: self.board.set_dock("bars", v))
        menu.addSeparator()
        menu.addAction("Show Windows taskbar", self.reveal_taskbar)
        menu.addAction("Turn off Glass Dock", lambda: self.board.set_dock("enabled", False))

    def _neon_menu(self, menu):
        state = self.board.state
        on = menu.addAction("Neon outline")
        on.setCheckable(True)
        on.setChecked(state.dock_neon)
        on.triggered.connect(lambda checked: self.board.set_dock("neon", checked))
        self.neon_colour_menu(menu.addMenu("Colours"))
        menu.addSeparator()
        for key, label in NEON_MOTIONS:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(state.dock_neon_motion == key)
            act.triggered.connect(lambda _=False, v=key: self._neon_set("neon_motion", v))
        menu.addSeparator()
        for key, label in NEON_STRENGTHS:
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(state.dock_neon_strength == int(key))
            act.triggered.connect(lambda _=False, v=int(key): self._neon_set("neon_strength", v))

    def neon_colour_menu(self, menu):
        """Presets, one colour of your own, or up to three blended round the ring.
        Choosing one turns the outline on."""
        current = [c.lower() for c in self.board.state.dock_neon_colors]
        for name, colours in NEON_PRESETS:
            act = menu.addAction(_swatch(colours), name)
            act.setCheckable(True)
            act.setChecked(current == [c.lower() for c in colours])
            act.triggered.connect(lambda _=False, c=colours: self._neon_set("neon_colors", list(c)))
        menu.addSeparator()
        menu.addAction("Custom colour…", lambda: self._neon_pick(replace=True))
        if len(current) < 3:
            menu.addAction("Add a colour…", lambda: self._neon_pick(replace=False))
        if len(current) > 1:
            menu.addAction("Remove the last colour",
                           lambda: self._neon_set("neon_colors", current[:-1]))
        return menu

    def _neon_pick(self, replace):
        colours = self.board.state.dock_neon_colors
        start = QColor(colours[-1] if colours else "#00e5ff")
        picked = QColorDialog.getColor(start, None, "Neon colour")
        if picked.isValid():
            self._neon_set("neon_colors", [picked.name()] if replace
                           else list(colours) + [picked.name()])

    def _neon_set(self, key, value):
        self.board.set_dock(key, value)
        if not self.board.state.dock_neon:
            self.board.set_dock("neon", True)

    def reveal_taskbar(self):
        """The real taskbar, in the dock's place, until it loses the focus."""
        self._tray_since = time.monotonic()
        self._tray_timer.start()
        self._refresh()
        threading.Thread(target=_raise_tray, daemon=True, name="dock-tray").start()

    def open_tray(self):
        """Windows' own hidden icons, popped up above the dock's arrow, with the
        taskbar left hidden.

        Win+B gives the hidden bar's "Show hidden icons" arrow the keyboard
        focus and Enter opens its flyout - both work while the bar is hidden,
        tried on a live desktop. Explorer then leaves the flyout wherever it is
        moved. The first version showed the taskbar in place of the dock
        instead, and an auto-hiding one appeared parked below the screen.
        """
        arrow = next((r for i, r, _ in self._items if i == "tray"), None)
        screen = QApplication.primaryScreen()
        if arrow is None or screen is None:
            return
        g = screen.geometry()
        cx = self.x() + round(arrow.center().x())
        top = self.y() + round(self._capsule.top()) - round(6 * self._s)
        threading.Thread(target=_show_overflow, daemon=True, name="dock-tray",
                         args=(cx, top, (g.x(), g.y(), g.x() + g.width(), g.y() + g.height()))
                         ).start()

    def _tray_busy(self):
        since = time.monotonic() - self._tray_since
        if since < 2.5:
            return True                     # still coming up
        if since > 120:
            return False
        if shell.overflow_window():
            return True
        fg = shell.foreground()
        return bool(fg) and fg == shell.taskbar()

    def add_pin(self):
        path, _ = QFileDialog.getOpenFileName(self, "Pin an app", "",
                                              "Applications (*.exe *.lnk *.url)")
        if path:
            self._pin(os.path.normpath(path))

    def choose_color(self):
        colour = QColorDialog.getColor(QColor(self.board.state.dock_color or self.board.palette.card),
                                       self, "Dock colour")
        if colour.isValid():
            self.board.set_dock("color", colour.name())


_tray_seen = set()


def _raise_tray():
    time.sleep(0.1)                         # the bar has just been shown
    shell.shortcut(0x42)                    # Win+B raises an auto-hiding bar too


def _show_overflow(cx, top, screen):
    """Win+B, then Enter only once UI Automation says the focus is on the
    "Show hidden icons" arrow (Windows 11 names it SystemTrayIcon). With no
    hidden icons Win+B lands on the first tray icon instead, and Enter there
    would open that app. Then the flyout is moved above the dock's arrow."""
    com = shell.com_thread()
    try:
        shell.shortcut(0x42)                # Win+B: focus the notification area
        for _ in range(8):
            time.sleep(0.1)
            name, ident, cls = shell.focused_control() or ("", "", "")
            if "hidden icons" in name.lower() or ident == "SystemTrayIcon":
                break
        else:
            shell.key(0x1B)                 # Escape: give the tray its focus back
            if (name, ident, cls) not in _tray_seen:    # what it was instead, once
                _tray_seen.add((name, ident, cls))
                report(f"dock: the tray's focus was {name!r} ({ident!r}, {cls!r}), "
                       "not the hidden-icons arrow")
            return
        shell.key(0x0D)
        for _ in range(40):
            time.sleep(0.025)
            flyout = shell.overflow_window()
            if flyout:
                shell.place_above(flyout, cx, top, screen)
                return
    finally:
        if com:
            shell.com_done()


def resolve_guess(target: str):
    """A pin the watcher has not read yet. App IDs and programs are plain text;
    a shortcut has to be opened to know its app, and that waits for the
    watcher's thread."""
    low = target.lower()
    if low.startswith("shell:appsfolder\\"):
        aumid = target[len("shell:AppsFolder\\"):]
        return shell.app_key(aumid), aumid, ""
    program = target if low.endswith(".exe") else ""
    return shell.app_key("", program) or "pin:" + low, "", program


def _in_row(ident: str) -> bool:
    """Start and the apps: the part of the dock that magnifies."""
    return ident in ("start", "more") or ident.startswith("app:")


def _time() -> str:
    return time.strftime("%#I:%M %p")


def _date() -> str:
    return time.strftime("%a %b %#d")


def _swatch(colours):
    """A menu icon: the preset's colours side by side."""
    from PySide6.QtGui import QIcon
    pm = QPixmap(18, 18)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    grad = QLinearGradient(2, 0, 16, 0)
    for i, c in enumerate(colours):
        grad.setColorAt(i / max(1, len(colours) - 1), QColor(c))
    p.setBrush(QBrush(grad))
    p.setPen(Qt.NoPen)
    p.drawEllipse(QRectF(2, 2, 14, 14))
    p.end()
    return QIcon(pm)


def _symbols(px: float) -> QFont:
    """Windows' symbol font: Segoe Fluent Icons on 11, MDL2 Assets on 10,
    which has the same code points."""
    global _SYMBOL_FAMILY
    if _SYMBOL_FAMILY is None:
        from PySide6.QtGui import QFontDatabase
        _SYMBOL_FAMILY = ICON_FONT if ICON_FONT in QFontDatabase.families() \
            else "Segoe MDL2 Assets"
    font = QFont(_SYMBOL_FAMILY)
    font.setPixelSize(round(px))
    return font


_SYMBOL_FAMILY = None


def _letter_tile(p, box, name, s, font):
    """For an app with no icon at all: its initial on a colour of its own,
    rather than a generic screen that says nothing about which app it is."""
    hue = zlib.crc32(name.encode("utf-8", "replace")) % 360
    p.fillPath(squircle(box, 8 * s), QColor.fromHsl(hue, 140, 105))
    p.setPen(QColor(255, 255, 255))
    p.setFont(font)
    p.drawText(box, Qt.AlignCenter, (name.strip()[:1] or "?").upper())
