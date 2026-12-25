"""
numerals.py
===========
Figures made to be stretched: any height, one stroke.

The time on Apple's lock screen can be pulled taller without its strokes getting
heavier or its curves going out of round. A font can't do that here. Scaled, its
strokes across swell; stretched only between its curves, it kinks, because no
ordinary figure has straight sides to stretch - a 0 is curved all the way down.

So these are drawn rather than set. Each figure is the line a pen would follow,
between round ends of a fixed shape and straight sides that take up whatever
height is left, and the pen goes along it afterwards at one width. Any height is
drawn from scratch, so none is a distortion of another.

At their natural height they have the proportions of a modern grotesque. The
strokes across are a little finer than those down, as in any good face: equal
ones look heavier lying flat.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QPainterPath, QPainterPathStroker, QPolygonF, QTransform

NATURAL = 1.34          # height over width of a 0 nobody has stretched
STROKE = 0.255          # the pen, over the width of a 0
FLAT = 0.88             # a stroke across, over a stroke down
GAP = 0.15              # between figures, over the width of a 0
COLON = 0.27            # the colon's dots, likewise

WIDTHS = {"1": 0.56, "2": 0.93, "3": 0.96, "4": 1.05, "5": 0.95, "6": 0.98,
          "7": 0.90, "8": 0.98, "9": 0.98}

# How far a curve's handles reach. A circle's are 0.55; longer ones square the
# shoulder slightly, and let the curve run out into the straight side with no
# visible start.
ACROSS, DOWN = 0.57, 0.64
ROUND = 0.74            # height of a round end, over the width it spans


def width(ch: str) -> float:
    """How wide a figure is, over the width of a 0."""
    return COLON if ch == ":" else WIDTHS.get(ch, 1.0)


def _corner(path: QPainterPath, to: QPointF, flat_first: bool) -> None:
    """A quarter turn from where the path is: leaving across and arriving
    upright, or the other way about."""
    a = path.currentPosition()
    dx, dy = to.x() - a.x(), to.y() - a.y()
    if flat_first:
        path.cubicTo(a.x() + dx * ACROSS, a.y(), to.x(), to.y() - dy * DOWN, to.x(), to.y())
    else:
        path.cubicTo(a.x(), a.y() + dy * DOWN, to.x() - dx * ACROSS, to.y(), to.x(), to.y())


def _ring(left: float, top: float, right: float, bottom: float) -> QPainterPath:
    mid = (left + right) / 2.0
    r = min((bottom - top) / 2.0, (right - left) * ROUND)
    path = QPainterPath(QPointF(mid, top))
    _corner(path, QPointF(right, top + r), True)
    path.lineTo(right, bottom - r)
    _corner(path, QPointF(mid, bottom), False)
    _corner(path, QPointF(left, bottom - r), True)
    path.lineTo(left, top + r)
    _corner(path, QPointF(mid, top), False)
    path.closeSubpath()
    return path


def _polygon(*points) -> QPainterPath:
    path = QPainterPath()
    path.addPolygon(QPolygonF([QPointF(x, y) for x, y in points]))
    path.closeSubpath()
    return path


def figure(ch: str, w0: float, h: float) -> QPainterPath:
    """One figure as a shape, its box's top left at 0, 0: ``h`` high, for a time
    whose 0 is ``w0`` wide."""
    s = w0 * STROKE                         # a stroke down
    f = s * FLAT                            # a stroke across
    w = w0 * width(ch)
    # The pen's line runs half a stroke inside the box.
    x0, x1, y0, y1 = s / 2.0, w - s / 2.0, f / 2.0, h - f / 2.0
    mid, tall, wide = w / 2.0, y1 - y0, x1 - x0
    lines, solids, clip = [], [], None

    def end(height: float) -> float:
        """How far down a round end reaches in a bowl this high."""
        return min(height / 2.0, wide * ROUND)

    # Where an open stroke stops: just past its curve, a little further on a
    # taller figure.
    r = end(tall)
    stop = min(wide * 0.50 + 0.05 * tall, tall * 0.30)

    if ch == "0":
        lines.append(_ring(x0, y0, x1, y1))

    elif ch == "1":
        drop, thick = w0 * 0.25, w0 * 0.225
        solids.append(_polygon((w - s * 0.98, 0), (w, 0), (w, h), (w - s, h),
                               (w - s, thick), (0, drop + thick), (0, drop)))

    elif ch == "2":
        path = QPainterPath(QPointF(x0, y0 + stop))
        _corner(path, QPointF(mid, y0), False)
        # Round the shoulder, then one long sweep down to the foot.
        turn = y0 + min(r * 0.92, tall * 0.31)
        _corner(path, QPointF(x1, turn), True)
        fall = y1 - turn
        bx, by, ay = x1 - wide * 0.30, turn + fall * 0.56, y1
        # Its outer edge meets the foot at the box's corner.
        lean = (bx - x0) / (ay - by)
        ax = (s * math.hypot(1.0, lean) - lean * f) / 2.0 - s * 0.03
        path.cubicTo(x1, turn + fall * 0.40, bx, by, ax, ay)
        # Carried on past the foot and cut off square there.
        n = math.hypot(ax - bx, ay - by)
        path.lineTo(ax + (ax - bx) / n * s * 2, ay + (ay - by) / n * s * 2)
        lines.append(path)
        solids.append(_polygon((0, h - f), (w, h - f), (w, h), (0, h)))
        clip = QRectF(0, 0, w, h)

    elif ch == "3":
        waist, inner = y0 + tall * 0.475, x1 - wide * 0.045
        spring = x0 + wide * 0.52
        up, low = end(waist - y0), end(y1 - waist)
        path = QPainterPath(QPointF(x0 + wide * 0.03, y0 + stop * 0.92))
        _corner(path, QPointF(mid, y0), False)
        _corner(path, QPointF(inner, y0 + up), True)
        path.lineTo(inner, waist - up)
        _corner(path, QPointF(spring, waist), False)
        path.lineTo(x0 + wide * 0.30, waist)
        lines.append(path)
        path = QPainterPath(QPointF(x0 + wide * 0.30, waist))
        path.lineTo(spring, waist)
        _corner(path, QPointF(x1, waist + low), True)
        path.lineTo(x1, y1 - low)
        _corner(path, QPointF(mid, y1), False)
        _corner(path, QPointF(x0, y1 - stop), True)
        lines.append(path)

    elif ch == "4":
        stem = w - w0 * 0.17                # its right side
        bar = h - min(h * 0.205, w0 * 0.42)         # the bar's underside
        top, foot = stem - s - w0 * 0.07, bar - f
        lean = top / foot
        slab = s * math.hypot(1.0, lean)
        solids += [
            _polygon((stem - s, 0), (stem, 0), (stem, h), (stem - s, h)),
            _polygon((0, foot), (w, foot), (w, bar), (0, bar)),
            # The slanted stroke, down to the bar's underside.
            _polygon((top, 0), (min(stem, top + slab), 0), (slab, foot), (slab, bar),
                     (0, bar), (0, foot)),
        ]

    elif ch == "5":
        bowl = y0 + tall * 0.375
        low = end(y1 - bowl)
        lean = w0 * 0.035
        arm = bowl + min(low * 0.62, w0 * 0.34)
        a = w0 * 0.045
        solids += [
            _polygon((a + lean, 0), (w - w0 * 0.045, 0), (w - w0 * 0.045, f), (a + lean, f)),
            _polygon((a + lean, 0), (a + lean + s, 0), (a + s * 0.98, arm), (a, arm)),
        ]
        path = QPainterPath(QPointF(a + s * 0.5, arm))
        path.cubicTo(a + s * 0.5, arm - (arm - bowl) * 0.62, mid - wide * 0.24, bowl,
                     mid + wide * 0.02, bowl)
        _corner(path, QPointF(x1, bowl + low), True)
        path.lineTo(x1, y1 - low)
        _corner(path, QPointF(mid, y1), False)
        _corner(path, QPointF(x0, y1 - stop), True)
        lines.append(path)

    elif ch in "69":
        bowl = y0 + tall * 0.385
        path = QPainterPath(QPointF(x1 - wide * 0.02, y0 + stop * 0.92))
        _corner(path, QPointF(mid + wide * 0.02, y0), False)
        _corner(path, QPointF(x0, y0 + r), True)
        path.lineTo(x0, max(y0 + r, y1 - end(y1 - bowl)))
        lines += [path, _ring(x0, bowl, x1, y1)]

    elif ch == "8":
        waist, inset = y0 + tall * 0.475, wide * 0.04
        lines += [_ring(x0 + inset, y0, x1 - inset, waist), _ring(x0, waist, x1, y1)]

    elif ch == "7":
        foot, cut = w * 0.14, f * 1.02
        slab = s * 1.02
        for _ in range(3):                  # its width across depends on its slant
            slab = s * 1.02 * math.hypot(1.0, (w - foot - slab) / (h - cut))
        run = (w - foot - slab) / (h - cut)
        solids.append(_polygon((0, 0), (w, 0), (w, cut), (foot + slab, h), (foot, h),
                               (foot + run * (h - f), f), (0, f)))

    # The pen is as wide as a stroke down; drawn on a taller page that is then
    # pressed flat, its strokes across come out finer.
    pen = QPainterPathStroker()
    pen.setWidth(s)
    pen.setCapStyle(Qt.FlatCap)
    pen.setJoinStyle(Qt.MiterJoin)
    pen.setCurveThreshold(0.02)
    out = QPainterPath()
    out.setFillRule(Qt.WindingFill)
    for line in lines:
        shape = pen.createStroke(QTransform.fromScale(1.0, 1.0 / FLAT).map(line))
        shape.setFillRule(Qt.WindingFill)
        solids.append(QTransform.fromScale(1.0, FLAT).map(shape))
    for shape in solids:
        shape.setFillRule(Qt.WindingFill)
        out = out.united(shape) if not out.isEmpty() else shape
    if clip is not None:
        box = QPainterPath()
        box.addRect(clip)
        out = out.intersected(box)
    if ch == "9":                           # a 6, turned over
        out = QTransform(-1, 0, 0, -1, w, h).map(out)
    out.setFillRule(Qt.WindingFill)
    return out
