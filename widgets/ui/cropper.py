"""
cropper.py
==========
Move and scale a background photo inside its card.

The editor shows the whole photo with the card cut out of it: everything outside
the card's shape is dimmed, and inside it is the real card - the photo exactly as
the card will paint it, with the card's own text, scrim and corners on top.
Placing a photo so the time doesn't land across someone's face needs the time to
be there while you do it; a bare crop rectangle would leave that to guesswork.
The zoom controls float over the photo in a dark bar, as in Photos, so they stay
legible over any picture in either theme.

Every change shows on the desktop widget as it is made, so with the editor moved
aside the real thing can be checked too. Cancel puts everything back.

Dialogs here are never parented to a card. A card in the desktop layer is pushed
to the bottom of the z-order every second and a half, and Windows keeps owned
windows above their owner by moving them *with* it - so a dialog owned by a card
would sink behind every other window shortly after it opened.
"""

from __future__ import annotations

import math
import os
import time
from typing import Optional

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QSlider,
    QVBoxLayout, QWidget,
)

from ..core import cutout, imagefit, startup, winapi
from ..core.card import RADIUS, squircle
from ..core.imagefit import Crop
from . import theme
from .chrome import Chrome
from .theme import Button, hints, paint_shadow, rounded, smooth

IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif)"
SLIDER_STEPS = 1000
WHEEL_STEP = 1.0015          # per eighth of a degree: ~1.2x per mouse-wheel notch
HUD_H = 46                   # the floating zoom bar
HUD_ROOM = 72                # canvas height kept clear of the card for it
STAGE = "#161618"            # behind the photo, in either theme
CORNER = 17.0                # the time's outline: its corners, and how far it
OUTLINE = 9.0                # stands off the figures
GRIP = 24.0                  # how near the outline's corner counts as on it
SETTLE_MS = 260              # the photo moving to suit a time just stretched


class HudBar(QWidget):
    """The floating zoom bar: a dark capsule in both themes, over the photo."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setFixedHeight(HUD_H + 16)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 8, 16, 8)
        lay.setSpacing(4)
        self.smaller = Button("", "hud", "minus", height=30, tip="Zoom out")
        self.larger = Button("", "hud", "plus", height=30, tip="Zoom in")
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, SLIDER_STEPS)
        self.slider.setFixedWidth(220)
        self.slider.setStyleSheet(
            "QSlider { background: transparent; min-height: 22px; }"
            "QSlider::groove:horizontal { height: 4px; border-radius: 2px;"
            " background: rgba(255,255,255,0.22); }"
            f"QSlider::sub-page:horizontal {{ background: {theme.current().accent};"
            " border-radius: 2px; }"
            "QSlider::handle:horizontal { background: #ffffff; width: 16px; height: 16px;"
            " margin: -6px 0; border-radius: 8px; border: 1px solid rgba(0,0,0,0.25); }")
        self.slider.setCursor(Qt.PointingHandCursor)
        self.fit = Button("Fit", "hud", height=30, tip="Show all of the photo")
        self.fill = Button("Fill", "hud", height=30, tip="The smallest size with no gaps")
        lay.addWidget(self.smaller)
        lay.addWidget(self.slider)
        lay.addWidget(self.larger)
        lay.addSpacing(10)
        lay.addWidget(self.fit)
        lay.addWidget(self.fill)
        self.setCursor(Qt.ArrowCursor)
        self.adjustSize()

    def mousePressEvent(self, ev) -> None:
        ev.accept()             # the bar is not part of the photo to drag

    def paintEvent(self, _ev) -> None:
        p = hints(QPainter(self))
        r = QRectF(self.rect()).adjusted(6, 6, -6, -6)
        paint_shadow(p, r, r.height() / 2, blur=14, alpha=120, dy=5)
        p.fillPath(rounded(r, r.height() / 2), QColor(24, 24, 28, 214))
        p.setPen(QPen(QColor(255, 255, 255, 34), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawPath(rounded(r.adjusted(0.5, 0.5, -0.5, -0.5), r.height() / 2))
        x = self.fit.geometry().left() - 6.5
        p.setPen(QPen(QColor(255, 255, 255, 40), 1.0))
        p.drawLine(QPointF(x, r.top() + 11), QPointF(x, r.bottom() - 11))
        p.end()


class CropCanvas(QWidget):
    """The photo behind a card-shaped window: drag to move it, scroll to zoom."""

    changed = Signal()

    def __init__(self, card, image: QImage, crop: Crop, parent=None) -> None:
        super().__init__(parent)
        self.card = card
        self.image = image
        self.crop = crop
        # Where the card itself puts a photo nobody has moved. Moving it, or
        # zooming, takes over; a reset hands it back.
        self.auto = False
        # The clock's Photo face: its time is stretched by the corner.
        self._pull = None               # (pointer, width, height, their pixels, auto) at the press
        self._over_grip = False
        self._settling = None           # (from, to, when it began)
        self._settler = QTimer(self)
        self._settler.setInterval(15)
        self._settler.timeout.connect(self._settle_step)
        self.setMouseTracking(True)
        self._drag: Optional[QPointF] = None
        self._view: Optional[QImage] = None
        self._view_key = None
        # The thirds grid shows while the photo is moving and fades from view
        # shortly after - a guide while positioning, clutter otherwise.
        self._moving = False
        self._still = QTimer(self)
        self._still.setSingleShot(True)
        self._still.timeout.connect(self._stop_moving)
        # The card inside the frame is live - a clock ticks - so keep it fresh.
        self._tick = QTimer(self)
        self._tick.timeout.connect(self.update)
        self._tick.start(1000)
        self.setMinimumSize(600, 380)
        self.setCursor(Qt.OpenHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.crop = imagefit.normalise(*self.dims(), crop)
        self.hud = HudBar(self)

    # -- geometry -------------------------------------------------------- #
    def dims(self):
        r = self.card.card_rect()
        return self.image.width(), self.image.height(), r.width(), r.height()

    def frame(self):
        """Where the card sits in the canvas, and how much it is enlarged."""
        _iw, _ih, cw, ch = self.dims()
        room_w, room_h = self.width() - 120, self.height() - 60 - HUD_ROOM
        k = max(0.2, min(room_w / cw, room_h / ch, 2.2))
        fw, fh = cw * k, ch * k
        top = (self.height() - HUD_ROOM - fh) / 2 + 8
        return QRectF((self.width() - fw) / 2, top, fw, fh), k

    def time_box(self):
        """(the outline round the card's time, its width and height over the room
        there is), or None for a card whose time doesn't stretch."""
        ask = getattr(self.card, "stretch_box", None)
        got = ask() if ask is not None else None
        if got is None:
            return None
        frame, k = self.frame()
        card, b = self.card.card_rect(), got[0]
        box = QRectF(frame.left() + (b.left() - card.left()) * k,
                     frame.top() + (b.top() - card.top()) * k, b.width() * k, b.height() * k)
        return box.adjusted(-OUTLINE, -OUTLINE, OUTLINE, OUTLINE), got[1], got[2]

    def _on_grip(self, pos: QPointF) -> bool:
        got = self.time_box()
        if got is None:
            return False
        d = pos - got[0].bottomRight()
        return math.hypot(d.x() + CORNER * 0.3, d.y() + CORNER * 0.3) <= GRIP

    def _card_point(self, pos: QPointF):
        frame, k = self.frame()
        return ((pos.x() - frame.left()) / k, (pos.y() - frame.top()) / k)

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self.hud.move((self.width() - self.hud.width()) // 2,
                      self.height() - self.hud.height() - 8)

    # -- changes --------------------------------------------------------- #
    def _settle(self) -> None:
        """Give the photo back to the card, which may put it elsewhere now the
        time is another height: it glides there rather than jumping."""
        self.card.config.pop("crop", None)
        to = self.card.photo_crop()
        self._settling = (self.crop, imagefit.normalise(*self.dims(), to), time.monotonic())
        self._settler.start()

    def _settle_step(self) -> None:
        if self._settling is None:
            self._settler.stop()
            return
        a, b, began = self._settling
        t = (time.monotonic() - began) * 1000.0 / SETTLE_MS
        if t >= 1.0:
            self.reset()
            return
        t = 1.0 - (1.0 - t) ** 3
        self.set_crop(Crop(*(u + (v - u) * t for u, v in zip(a.key(), b.key()))), keep=True)

    def settle_now(self) -> None:
        """Finish at once: the editor is closing."""
        if self._settling is not None:
            self.reset()

    def reset(self) -> None:
        """Back to where the card puts the photo by itself."""
        self.card.config.pop("crop", None)
        self.set_crop(self.card.photo_crop(), auto=True)

    def set_crop(self, crop: Crop, auto: bool = False, keep: bool = False) -> None:
        if not keep:                    # moved by hand, or done
            self._settling = None
            self._settler.stop()
        self.auto = auto
        self.crop = imagefit.normalise(*self.dims(), crop)
        self.update()
        self.changed.emit()

    def set_image(self, image: QImage) -> None:
        self.image = image
        self._view = self._view_key = None
        self.set_crop(Crop(), auto=True)

    def zoom_to(self, zoom: float, about=None) -> None:
        self.set_crop(imagefit.zoomed(*self.dims(), self.crop, zoom, about))

    def nudge(self, dx: float, dy: float) -> None:
        self._moved()
        self.set_crop(imagefit.moved(*self.dims(), self.crop, dx, dy))

    def _moved(self) -> None:
        self._moving = True
        self._still.start(650)

    def _stop_moving(self) -> None:
        self._moving = False
        self.update()

    # -- painting -------------------------------------------------------- #
    def _view_for(self, w: int, h: int) -> QImage:
        """The photo at the size it is shown, so panning costs nothing.

        Only ever a reduction: when the photo is shown larger than it is, the
        painter scales the original up directly, which is both cheaper and no
        worse than any copy made here.
        """
        if w >= self.image.width() or h >= self.image.height():
            return self.image
        if self._view_key != (w, h):
            self._view = self.image.scaled(w, h, Qt.IgnoreAspectRatio,
                                           Qt.SmoothTransformation)
            self._view_key = (w, h)
        return self._view

    def paintEvent(self, _ev) -> None:
        p = hints(QPainter(self))
        well = QRectF(self.rect())
        p.setClipPath(smooth(well))
        # Photos are judged against dark, so the stage is dark in both themes.
        p.fillRect(self.rect(), QColor(STAGE))

        frame, k = self.frame()
        iw, ih, cw, ch = self.dims()
        left, top, w, h = imagefit.place(iw, ih, cw, ch, self.crop)
        vw, vh = max(1, round(w * k)), max(1, round(h * k))
        p.drawImage(QRectF(round(frame.left() + left * k),
                           round(frame.top() + top * k), vw, vh),
                    self._view_for(vw, vh))

        # Dim everything the card will not show.
        card_path = squircle(frame, RADIUS * k)
        outside = QPainterPath()
        outside.addRect(QRectF(self.rect()))
        p.fillPath(outside.subtracted(card_path), QColor(8, 8, 10, 165))

        # The real card at this scale: photo, scrim, text and all.
        r = self.card.card_rect()
        p.save()
        p.translate(frame.topLeft())
        p.scale(k, k)
        p.translate(-r.left(), -r.top())
        try:
            self.card.paint_card(p, opacity=1.0, shadow=False)
        except RuntimeError:
            pass                    # the card was removed while this was open
        p.restore()

        p.setBrush(Qt.NoBrush)
        if self._moving:
            p.save()
            p.setClipPath(card_path)
            p.setPen(QPen(QColor(255, 255, 255, 95), 1.0))
            for i in (1, 2):
                x = frame.left() + frame.width() * i / 3.0
                y = frame.top() + frame.height() * i / 3.0
                p.drawLine(QPointF(x, frame.top()), QPointF(x, frame.bottom()))
                p.drawLine(QPointF(frame.left(), y), QPointF(frame.right(), y))
            p.restore()
        p.setPen(QPen(QColor(255, 255, 255, 190), 1.25))
        p.drawPath(card_path)
        self._paint_grip(p)
        p.end()

    def _paint_grip(self, p) -> None:
        """The outline round the time, and the corner that stretches it."""
        got = self.time_box()
        if got is None or self._moving:
            return
        box, held = got[0], self._pull is not None
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(0, 0, 0, 60), 3.0))
        p.drawPath(rounded(box, CORNER))
        p.setPen(QPen(QColor(255, 255, 255, 200 if held else 130), 1.5))
        p.drawPath(rounded(box, CORNER))
        arc = QRectF(box.right() - 2 * CORNER, box.bottom() - 2 * CORNER, 2 * CORNER, 2 * CORNER)
        line = QPainterPath()
        line.arcMoveTo(arc, 0.0)
        line.arcTo(arc, 0.0, -90.0)
        wide = 7.0 if held or self._over_grip else 5.5
        p.setPen(QPen(QColor(0, 0, 0, 90), wide + 2.5, Qt.SolidLine, Qt.RoundCap))
        p.drawPath(line)
        p.setPen(QPen(QColor("#ffffff"), wide, Qt.SolidLine, Qt.RoundCap))
        p.drawPath(line)

    # -- input ----------------------------------------------------------- #
    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton and self._on_grip(ev.position()):
            if self._settling is not None:
                self.reset()
            # A photo the card places stays still while the time is stretched
            # over it, and is placed again after.
            box, across, down = self.time_box()
            # The time is centred, so its width grows on both sides at once.
            room = ((box.width() - 2 * OUTLINE) / across / 2.0, (box.height() - 2 * OUTLINE) / down)
            self._pull = (ev.position(), across, down, room, self.auto)
            self.set_crop(self.crop)
            ev.accept()
            return
        if ev.button() == Qt.LeftButton:
            self._drag = ev.position()
            self.setCursor(Qt.ClosedHandCursor)
            self._moved()
            ev.accept()

    def mouseMoveEvent(self, ev) -> None:
        if self._pull is not None:
            began, across, down, room, _auto = self._pull
            d = ev.position() - began
            self.card.stretch_to(across + d.x() / room[0], down + d.y() / room[1])
            self.update()
            return
        if self._drag is None:
            over = self._on_grip(ev.position())
            if over != self._over_grip:
                self._over_grip = over
                self.setCursor(Qt.SizeFDiagCursor if over else Qt.OpenHandCursor)
                self.update()
            return
        _frame, k = self.frame()
        d = ev.position() - self._drag
        self._drag = ev.position()
        self.nudge(d.x() / k, d.y() / k)

    def mouseReleaseEvent(self, _ev) -> None:
        if self._pull is not None:
            auto, self._pull = self._pull[4], None
            if auto:
                self._settle()
            self.update()
            return
        self._drag = None
        self.setCursor(Qt.OpenHandCursor)

    def mouseDoubleClickEvent(self, ev) -> None:
        if self._on_grip(ev.position()):        # back to filling the card
            self.card.stretch_to(1.0, 1.0)
            if self.auto or self._settling is not None:
                self._settle()
            self.update()
            return
        self._moved()
        self.reset()

    def wheelEvent(self, ev) -> None:
        delta = ev.angleDelta().y() or ev.pixelDelta().y()
        if not delta:
            return
        self._moved()
        self.zoom_to(self.crop.zoom * WHEEL_STEP ** delta,
                     self._card_point(ev.position()))
        ev.accept()

    def keyPressEvent(self, ev) -> None:
        step = 20.0 if ev.modifiers() & Qt.ShiftModifier else 4.0
        move = {Qt.Key_Left: (-step, 0.0), Qt.Key_Right: (step, 0.0),
                Qt.Key_Up: (0.0, -step), Qt.Key_Down: (0.0, step)}.get(ev.key())
        if move is not None:
            self.nudge(*move)
        elif ev.key() in (Qt.Key_Plus, Qt.Key_Equal):
            self.zoom_to(self.crop.zoom * 1.1)
        elif ev.key() == Qt.Key_Minus:
            self.zoom_to(self.crop.zoom / 1.1)
        elif ev.key() == Qt.Key_0:
            self.reset()
        else:
            super().keyPressEvent(ev)


class CropDialog(Chrome, QDialog):
    """The editor window. Accept keeps the photo where it is; reject restores."""

    def __init__(self, card, path: str, image: QImage, parent=None) -> None:
        super().__init__(parent)
        self.card = card
        self.path = path
        self._saved = {k: card.config.get(k) for k in ("image", "crop", "stretch")}
        self._gone = False
        card.destroyed.connect(self._card_gone)

        ui = theme.current()
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWindowTitle(f"Background photo — {card.title}")
        ico = startup.icon_path()
        if ico:
            self.setWindowIcon(QIcon(ico))
        self.setPalette(theme.qpalette(ui))
        self.setStyleSheet(theme.stylesheet(ui))
        self.setFont(theme.font(10))
        m = theme.WINDOW_SHADOW
        self.resize(820 + 2 * m, 660 + 2 * m)

        same = card.config.get("image") == path
        self.canvas = CropCanvas(card, image, card.photo_crop() if same else Crop())
        self.canvas.auto = not (same and isinstance(card.config.get("crop"), dict))
        self.canvas.changed.connect(self._changed)
        hud = self.canvas.hud
        self.zoom = hud.slider
        self.zoom.valueChanged.connect(self._slid)
        hud.smaller.clicked.connect(lambda: self.canvas.zoom_to(self.canvas.crop.zoom / 1.15))
        hud.larger.clicked.connect(lambda: self.canvas.zoom_to(self.canvas.crop.zoom * 1.15))
        hud.fit.clicked.connect(self._fit)
        hud.fill.clicked.connect(self._fill)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 16, 22, 20)
        lay.setSpacing(0)
        head = QVBoxLayout()
        head.setSpacing(2)
        title = QLabel("Photo and time" if getattr(card, "places_photo", False)
                       else "Position your photo")
        title.setFont(theme.font(15, QFont.Bold))
        sub = QLabel(f"{card.title} · {card.size_class.capitalize()}")
        sub.setFont(theme.font(9.75))
        sub.setProperty("tone", "dim")
        head.addWidget(title)
        head.addWidget(sub)
        lay.addLayout(head)
        lay.addSpacing(16)
        lay.addWidget(self.canvas, 1)
        lay.addSpacing(10)
        hint = QLabel(("Drag the corner to stretch the time  ·  " if self.canvas.time_box() else "")
                      + "Drag to move  ·  Scroll to zoom  ·  Double-click to reset")
        hint.setFont(theme.font(9))
        hint.setProperty("tone", "faint")
        hint.setAlignment(Qt.AlignCenter)
        lay.addWidget(hint)
        lay.addSpacing(16)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        foot.addWidget(Button("Choose another…", "secondary", "photo", height=34,
                              slot=self._choose_other))
        foot.addWidget(Button("Remove photo", "danger", "trash", height=34,
                              slot=self._remove))
        foot.addStretch(1)
        foot.addWidget(Button("Cancel", "secondary", height=34, slot=self.reject))
        done = Button("Done", "primary", height=34, slot=self.accept)
        done.setFixedWidth(108)
        foot.addWidget(done)
        lay.addLayout(foot)

        self._syncing = False
        self._changed()
        # The clock's Photo face places a photo once it knows what's in it.
        cutout.finder().ready.connect(self._placed)
        self._placed(path)
        self.init_chrome(kinds=("close",))
        self.canvas.setFocus()

    # ------------------------------------------------------------------ #
    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        self.paint_backdrop(p, ev.rect())
        p.end()

    def keyPressEvent(self, ev) -> None:
        if ev.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.accept()
        else:
            super().keyPressEvent(ev)

    def _card_gone(self, *_a) -> None:
        self._gone = True
        QDialog.reject(self)

    def _bounds(self):
        iw, ih, cw, ch = self.canvas.dims()
        return imagefit.zoom_range(iw, ih, cw, ch)

    def _placed(self, path: str) -> None:
        if not self._gone and self.canvas.auto and path == self.path:
            self.canvas.reset()

    def _crop_to_save(self) -> Optional[dict]:
        """None leaves the placing to the card. A photo put back in the middle
        by hand is only worth saying for a card that would put it elsewhere."""
        if self.canvas.auto:
            return None
        saved = imagefit.to_config(self.canvas.crop)
        if saved is None and getattr(self.card, "places_photo", False):
            saved = {"x": 0.5, "y": 0.5, "zoom": 1.0}
        return saved

    def _changed(self) -> None:
        """Show the change on the desktop card, and keep the slider in step."""
        if self._gone:
            return
        self.card.config["image"] = self.path
        saved = self._crop_to_save()
        if saved is None:
            self.card.config.pop("crop", None)
        else:
            self.card.config["crop"] = saved
        self.card.update()

        lo, hi = self._bounds()
        z = max(lo, min(hi, self.canvas.crop.zoom))
        v = 0 if hi <= lo else round(SLIDER_STEPS * math.log(z / lo) / math.log(hi / lo))
        self._syncing = True
        self.zoom.setValue(v)
        self._syncing = False

    def _slid(self, v: int) -> None:
        if self._syncing:
            return
        lo, hi = self._bounds()
        self.canvas._moved()
        self.canvas.zoom_to(lo * (hi / lo) ** (v / SLIDER_STEPS))

    def _fit(self) -> None:
        lo, _hi = self._bounds()
        self.canvas.set_crop(Crop(0.5, 0.5, lo))

    def _fill(self) -> None:
        self.canvas.zoom_to(1.0)

    def _choose_other(self) -> None:
        path = ask_for_photo(self, os.path.dirname(self.path))
        if not path:
            return
        img = imagefit.load(path)
        if img is None:
            _cannot_open(self, path)
            return
        self.path = path
        self.canvas.set_image(img)
        self._placed(path)

    def _remove(self) -> None:
        if not self._gone:
            self.card.set_image(None)
        self.done(QDialog.Accepted)

    def accept(self) -> None:
        if not self._gone:
            self.canvas.settle_now()
            self.card.set_image(self.path, self._crop_to_save())
        super().accept()

    def reject(self) -> None:
        self.canvas._settling = None
        if not self._gone:
            for key, value in self._saved.items():
                if value is None:
                    self.card.config.pop(key, None)
                else:
                    self.card.config[key] = value
            self.card.update()
        super().reject()


# --------------------------------------------------------------------------- #
def ask_for_photo(parent=None, start: str = "") -> str:
    if not start or not os.path.isdir(start):
        pictures = os.path.join(os.path.expanduser("~"), "Pictures")
        start = pictures if os.path.isdir(pictures) else ""
    path, _f = QFileDialog.getOpenFileName(parent, "Choose a background photo",
                                           start, IMAGE_FILTER)
    return path


def _cannot_open(parent, path: str) -> None:
    QMessageBox.warning(parent, "PC Widgets",
                        f"That picture couldn't be opened:\n{path}")


def edit(card, parent=None, image_path: Optional[str] = None) -> bool:
    """Position ``card``'s photo. With ``image_path``, start from that photo -
    one just chosen - instead of the card's current one. True if kept."""
    path = image_path or card.config.get("image")
    if not path:
        return False
    img = imagefit.load(path)
    if img is None:
        _cannot_open(parent, path)
        return False
    dlg = CropDialog(card, path, img, parent)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    kept = dlg.exec() == QDialog.Accepted
    dlg.deleteLater()
    return kept


def choose(card, parent=None) -> bool:
    """Pick a photo for ``card``, then position it. Nothing changes on cancel."""
    current = card.config.get("image") or ""
    path = ask_for_photo(parent, os.path.dirname(current) if current else "")
    if not path:
        return False
    return edit(card, parent, image_path=path)
