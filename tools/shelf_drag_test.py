#!/usr/bin/env python3
"""
shelf_drag_test.py
==================
The first step of the Shelf island: can the board notice a file being dragged
to the top of the screen, and catch it, without getting in the way of anything
else up there?

Run it, then drag files to the top edge of the screen, right above the middle.
An island like the Shelf's appears to catch them and says what it caught. The
small window lists what to try, and every step - with what each drop carried -
also goes into ``shelf_drag_test.log`` beside this file. Git ignores the log:
it holds the names of the files you dragged.

Nothing is changed: a caught file is only looked at, never moved or copied.
Between drags there is no window at the top of the screen at all; the catcher
exists only while a mouse button is held (widgets/core/dragwatch.py says how).

    python tools/shelf_drag_test.py
"""
from __future__ import annotations

import datetime
import os
import signal
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import PySide6  # noqa: E402
from PySide6.QtCore import QFileInfo, QRect, QRectF, QSize, Qt, QTimer  # noqa: E402
from PySide6.QtGui import (QColor, QFont, QFontMetrics, QGuiApplication,  # noqa: E402
                           QImageReader, QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QApplication, QFileIconProvider, QLabel,  # noqa: E402
                               QPlainTextEdit, QVBoxLayout, QWidget)

from widgets.core import dragwatch as dw  # noqa: E402
from widgets.core import typography, winapi  # noqa: E402

LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shelf_drag_test.log")

CATCHER = (400, 64)     # the island's spot and a margin round it
TOP = 8                 # the island hangs this far below the top edge
NEAR = (300, 44)        # a file has reached the top: the island, as on the canvas
OVER = (324, 50)        # the file is over it
PREVIEW = 30
ACCENT = QColor("#FFD60A")
LANDED_MS = 2600
PHOTOS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff"}
PHOTO_LIMIT = 20 * 1024 * 1024    # bigger pictures show their icon instead

STEPS = """<b>Try each of these. The log below records what happened.</b>
<ol style="margin-left: 0px; -qt-list-indent: 1">
<li>One file from File Explorer: drag it to the top edge of the screen, right
above the middle. When the island appears, move down onto it and let go.</li>
<li>Several files at once, from the desktop.</li>
<li>A picture from a web page, in each browser you use.</li>
<li>A file from a USB stick.</li>
<li>Drag a file up to the top edge, then away again, and let go somewhere
else. Nothing should be caught.</li>
<li>Click browser tabs and title bars along the top of the screen, in the
middle too, with a window maximised. Nothing should be in the way.</li>
<li>Drag a window by its title bar to the top middle: Windows' snap layouts
should still open. Then drag a browser tab along the top.</li>
</ol>
Nothing you drop is moved or copied."""


def px_font(px: int, weight=QFont.Normal) -> QFont:
    """Type sized in pixels, as on the canvas. typography sizes are points -
    a third bigger on Windows - but its letter spacing for the same number
    is the spacing wanted, so only the size is changed."""
    f = typography.font(px, weight)
    f.setPixelSize(px)
    return f


def catcher_zone() -> QRect:
    """The catcher's place: the top centre of the main display."""
    g = QGuiApplication.primaryScreen().geometry()
    w, h = CATCHER
    return QRect(g.x() + (g.width() - w) // 2, g.y(), w, h)


def short_format(name: str) -> str:
    """'application/x-qt-windows-mime;value="FileContents"' -> 'FileContents'."""
    marker = ';value="'
    return name.split(marker, 1)[1].rstrip('"') if marker in name else name


def report(drop: dw.Drop) -> str:
    """Everything a drop carried, for the log."""
    lines = [f"dropped: {drop.label()}"]
    for f in drop.files:
        size = ("folder" if f.folder else
                f"{f.size:,} bytes" if f.size is not None else "size unknown")
        where = f"{f.drive} drive" + (", temp folder" if dw.in_temp(f.path) else "")
        fate = "would be copied" if f.vanishing else "would be remembered where it is"
        state = "" if f.exists else ", NOT FOUND"
        lines.append(f"  file: {f.path} [{size}; {where}{state}] -> {fate}")
    for name, size in drop.virtual:
        given = f"{size:,} bytes" if size is not None else "size not given"
        lines.append(f"  virtual file (written by the source on request): {name} "
                     f"[{given}] -> would be copied")
    if drop.virtual:
        got = drop.virtual_bytes
        lines.append("  first virtual file read through Qt: "
                     + ("not tried" if got is None else
                        f"{got:,} bytes" if got else "NOTHING, Qt could not read it"))
    if drop.image:
        lines.append("  carries a picture as image data")
    for link in drop.links:
        lines.append(f"  web address: {link[:120]}{'...' if len(link) > 120 else ''}")
    lines.append("  formats offered: "
                 + (", ".join(short_format(f) for f in drop.formats) or "none"))
    return "\n".join(lines)


class Log:
    """Writes each line to the console, the log file and the panel."""

    def __init__(self) -> None:
        self.view: QPlainTextEdit | None = None
        self._file = open(LOG, "a", encoding="utf-8")

    def __call__(self, text: str) -> None:
        stamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        for i, line in enumerate(text.splitlines() or [""]):
            line = f"{stamp if i == 0 else ' ' * len(stamp)}  {line}"
            print(line, flush=True)
            self._file.write(line + "\n")
            if self.view is not None:
                self.view.appendPlainText(line)
        self._file.flush()


# --------------------------------------------------------------------------- #
#  The catcher, and the island drawn on it
# --------------------------------------------------------------------------- #
class Island(QWidget):
    """Invisible while it waits for a file; the island once one is coming."""

    def __init__(self, log: Log) -> None:
        super().__init__(None, Qt.FramelessWindowHint | Qt.Tool
                         | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus)
        self.log = log
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAcceptDrops(True)
        self.mode = "off"            # off, catching, near, over, landed
        self.drop = dw.Drop()
        self.thumb: QPixmap | None = None
        self.thumb_is_photo = False
        self._landed = QTimer(self)
        self._landed.setSingleShot(True)
        self._landed.setInterval(LANDED_MS)
        self._landed.timeout.connect(self._landed_over)
        self.setGeometry(catcher_zone())
        # The window is made now, so Windows knows it takes drops before the
        # first drag comes; it stays out of the taskbar and never takes focus.
        self.hwnd = int(self.winId())
        winapi.make_desktop_window(self.hwnd)

    # -- up and down ----------------------------------------------------- #
    def arm(self) -> None:
        self._landed.stop()
        self.setGeometry(catcher_zone())
        self.mode = "catching"
        winapi.set_click_through(self.hwnd, False)
        self.show()
        winapi.bring_to_front(self.hwnd, topmost=True)
        self.update()

    def disarm(self) -> None:
        if self.mode == "landed":
            return               # still showing what it caught, letting clicks through
        self.mode = "off"
        self.hide()

    def _landed_over(self) -> None:
        if self.mode == "landed":
            self.mode = "off"
            self.hide()

    # -- the drag -------------------------------------------------------- #
    @staticmethod
    def _action(e):
        """Copy, or else Link, and never Move: answering Move to Explorer can
        make it delete the originals once the drop is over, and this test
        keeps nothing."""
        allowed = e.possibleActions()
        for action in (Qt.CopyAction, Qt.LinkAction):
            if allowed & action:
                return action
        return None

    def _island_rect(self) -> QRectF:
        w, h = OVER if self.mode == "over" else NEAR
        return QRectF((self.width() - w) / 2, TOP, w, h)

    def _mode_at(self, pos) -> str:
        return "over" if self._island_rect().adjusted(-4, 0, 4, 4).contains(pos) else "near"

    def dragEnterEvent(self, e) -> None:
        d = dw.describe_drop(e.mimeData())
        action = self._action(e)
        if not d.has_files or action is None:
            why = "carries no files" if not d.has_files else "can only be moved"
            self.log(f"drag over the catcher ignored: it {why}\n  formats offered: "
                     + (", ".join(short_format(f) for f in d.formats) or "none"))
            e.ignore()
            return
        self.drop = d
        self._load_thumb(d)
        self.mode = self._mode_at(e.position())
        self.log(f"file drag over the catcher: {d.label()}")
        e.setDropAction(action)
        e.accept()
        self.update()

    def dragMoveEvent(self, e) -> None:
        action = self._action(e)
        if action is None or not self.drop.has_files:
            e.ignore()
            return
        mode = self._mode_at(e.position())
        if mode != self.mode:
            self.mode = mode
            self.update()
        e.setDropAction(action)
        e.accept()

    def dragLeaveEvent(self, _e) -> None:
        if self.mode in ("near", "over"):
            self.log("file drag left the catcher without dropping")
            self.mode = "catching"
            self.update()

    def dropEvent(self, e) -> None:
        action = self._action(e)
        if action is None:
            e.ignore()
            return
        self.drop = dw.describe_drop(e.mimeData(), full=True)
        e.setDropAction(action)
        e.accept()
        self.log(report(self.drop))
        self.mode = "landed"
        winapi.set_click_through(self.hwnd, True)
        self._landed.start()
        self.update()

    def _load_thumb(self, d: dw.Drop) -> None:
        """The first file's picture, or its icon from Explorer."""
        self.thumb, self.thumb_is_photo = None, False
        if not d.files:
            return
        path = d.files[0].path
        try:
            if (os.path.splitext(path)[1].lower() in PHOTOS
                    and os.path.getsize(path) <= PHOTO_LIMIT):
                reader = QImageReader(path)
                reader.setAutoTransform(True)
                size = reader.size()
                if size.isValid() and min(size.width(), size.height()) > 0:
                    k = 2 * PREVIEW / min(size.width(), size.height())
                    if k < 1:
                        reader.setScaledSize(QSize(max(1, round(size.width() * k)),
                                                   max(1, round(size.height() * k))))
                image = reader.read()
                if not image.isNull():
                    self.thumb, self.thumb_is_photo = QPixmap.fromImage(image), True
                    return
            icon = QFileIconProvider().icon(QFileInfo(path)).pixmap(44, 44)
            self.thumb = None if icon.isNull() else icon
        except OSError:
            pass

    # -- drawing --------------------------------------------------------- #
    def paintEvent(self, _event) -> None:
        if self.mode == "off":
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if self.mode in ("catching", "near", "over"):
            # Invisible but not empty: Windows sends clicks and drags straight
            # through pixels that are fully transparent.
            p.fillRect(self.rect(), QColor(0, 0, 0, 1))
        if self.mode != "catching":
            self._paint_island(p)
        p.end()

    def _paint_island(self, p: QPainter) -> None:
        body = self._island_rect()
        x, y, w, h = body.x(), body.y(), body.width(), body.height()
        r = h / 2
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0))
        p.drawRoundedRect(body, r, r)
        # The edge: the Shelf's yellow while a file is coming, a hairline after.
        edge, colour = {"near": (1.5, ACCENT), "over": (2.0, ACCENT)}.get(
            self.mode, (1.0, QColor(255, 255, 255, 46)))
        half = edge / 2
        p.setPen(QPen(colour, edge))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(body.adjusted(half, half, -half, -half), r - half, r - half)

        # Ring on the left, preview on the right, each concentric with the
        # pill's round end - the spacing settled on the canvas.
        pad_left = round((h - 26) / 2) - 1
        pad_right = h / 2 - 7
        ring = QRectF(x + pad_left, y + (h - 26) / 2, 26, 26)
        preview = QRectF(x + w - pad_right - PREVIEW, y + (h - PREVIEW) / 2,
                         PREVIEW, PREVIEW)
        self._paint_ring(p, ring)
        self._paint_preview(p, preview)

        left = ring.right() + 10
        width = preview.left() - 10 - left
        top = y + (h - 30) / 2
        title, sub = self._words()
        f = px_font(13, QFont.Medium)
        p.setFont(f)
        p.setPen(QColor(255, 255, 255))
        p.drawText(QRectF(left, top, width, 16), Qt.AlignCenter | Qt.TextDontClip,
                   QFontMetrics(f).elidedText(title, Qt.ElideMiddle, int(width)))
        f = px_font(11)
        p.setFont(f)
        p.setPen(QColor(255, 255, 255, 153))
        p.drawText(QRectF(left, top + 16, width, 14), Qt.AlignCenter | Qt.TextDontClip,
                   QFontMetrics(f).elidedText(sub, Qt.ElideRight, int(width)))

    def _words(self):
        d = self.drop
        if self.mode == "landed":
            keep = sum(1 for f in d.files if not f.vanishing)
            copy = (len(d.files) - keep + len(d.virtual)
                    + (1 if d.image and not d.files and not d.virtual else 0))
            said = [f"remember {keep}"] if keep else []
            said += [f"copy {copy}"] if copy else []
            return d.label(), ("Would " + " · ".join(said)) if said else "Caught"
        if self.mode == "over":
            return "Drop to keep", d.label()
        return "Drop to keep", "on the Shelf"

    def _paint_ring(self, p: QPainter, ring: QRectF) -> None:
        track = ACCENT if self.mode in ("over", "landed") else QColor(255, 255, 255, 56)
        p.setPen(QPen(track, 3))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(ring.center(), 11.5, 11.5)
        if self.mode == "landed":
            p.setFont(px_font(12, QFont.DemiBold))
            p.setPen(ACCENT)
            p.drawText(ring, Qt.AlignCenter | Qt.TextDontClip, str(self.drop.count))
            return
        # A file going down into a tray, in the Shelf's yellow.
        pen = QPen(ACCENT, 2)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        ox, oy = ring.left(), ring.top()
        glyph = QPainterPath()
        glyph.moveTo(ox + 13, oy + 7)
        glyph.lineTo(ox + 13, oy + 15.5)
        glyph.moveTo(ox + 9.6, oy + 12.2)
        glyph.lineTo(ox + 13, oy + 15.6)
        glyph.lineTo(ox + 16.4, oy + 12.2)
        glyph.moveTo(ox + 8, oy + 17.2)
        glyph.lineTo(ox + 8, oy + 19)
        glyph.lineTo(ox + 18, oy + 19)
        glyph.lineTo(ox + 18, oy + 17.2)
        p.drawPath(glyph)

    def _paint_preview(self, p: QPainter, rect: QRectF) -> None:
        clip = QPainterPath()
        clip.addRoundedRect(rect, 7, 7)
        p.save()
        p.setClipPath(clip)
        pm = self.thumb
        if pm is not None and self.thumb_is_photo:
            k = max(rect.width() / pm.width(), rect.height() / pm.height())
            w, h = pm.width() * k, pm.height() * k
            p.drawPixmap(QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h),
                         pm, QRectF(pm.rect()))
        else:
            p.fillRect(rect, QColor("#3a3a3c"))
            if pm is not None:
                icon = QRectF(0, 0, 22, 22)
                icon.moveCenter(rect.center())
                p.drawPixmap(icon, pm, QRectF(pm.rect()))
            else:
                self._paint_picture_glyph(p, rect)
        p.restore()

    @staticmethod
    def _paint_picture_glyph(p: QPainter, rect: QRectF) -> None:
        """A framed hill: a picture with nothing to show yet."""
        pen = QPen(QColor(255, 255, 255, 178), 1.3)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        ox, oy = rect.center().x() - 8, rect.center().y() - 8
        p.drawRoundedRect(QRectF(ox + 1.5, oy + 2.5, 13, 11), 2, 2)
        hill = QPainterPath()
        hill.moveTo(ox + 2.5, oy + 12)
        hill.lineTo(ox + 6, oy + 8.5)
        hill.lineTo(ox + 8.5, oy + 11)
        hill.lineTo(ox + 10.5, oy + 9)
        hill.lineTo(ox + 13.5, oy + 12)
        p.drawPath(hill)


# --------------------------------------------------------------------------- #
#  The panel
# --------------------------------------------------------------------------- #
class Panel(QWidget):
    """The small window: what to try, and the log as it grows."""

    def __init__(self, log: Log) -> None:
        super().__init__()
        self.setWindowTitle("Shelf drag test")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)
        title = QLabel("Shelf drag test")
        title.setFont(typography.font(17, QFont.DemiBold))
        self.status = QLabel()
        self.status.setFont(typography.font(13, QFont.Medium))
        steps = QLabel(STEPS)
        steps.setTextFormat(Qt.RichText)
        steps.setWordWrap(True)
        steps.setFont(typography.font(13))
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setLineWrapMode(QPlainTextEdit.NoWrap)
        mono = QFont("Cascadia Mono")
        mono.setStyleHint(QFont.Monospace)
        mono.setPointSizeF(9)
        view.setFont(mono)
        foot = QLabel(f"Also written to {LOG}\nClose this window to stop.")
        foot.setWordWrap(True)
        foot.setTextInteractionFlags(Qt.TextSelectableByMouse)
        foot.setFont(typography.font(11))
        for w in (title, self.status, steps):
            lay.addWidget(w)
        lay.addWidget(view, 1)
        lay.addWidget(foot)
        log.view = view
        self.set_paused(False)
        self.resize(660, 760)

    def set_paused(self, paused: bool) -> None:
        self.status.setText(
            "Paused: a full-screen app is in front of the main display." if paused
            else "Watching. Drag files to the top edge of the screen, right above the middle.")

    def closeEvent(self, e) -> None:
        QApplication.quit()
        super().closeEvent(e)


def main() -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)       # the panel's close quits
    typography.load_bundled()
    log = Log()
    screen = QGuiApplication.primaryScreen()
    g = screen.geometry()
    z = catcher_zone()
    log("=== Shelf drag test started")
    log(f"Python {sys.version.split()[0]}, PySide6 {PySide6.__version__}; main display "
        f"{g.width()}x{g.height()} at {g.x()},{g.y()}, scale {screen.devicePixelRatio():g}; "
        f"{len(QGuiApplication.screens())} display(s); catcher {z.width()}x{z.height()} "
        f"at {z.x()},{z.y()}")
    island = Island(log)
    panel = Panel(log)
    watch = dw.DragWatch(catcher_zone)
    watch.armed.connect(island.arm)
    watch.disarmed.connect(island.disarm)
    watch.paused.connect(panel.set_paused)
    watch.note.connect(log)

    def stop() -> None:
        watch.stop()
        island.hide()
        log("=== stopped")

    app.aboutToQuit.connect(stop)
    # Ctrl+C in the terminal stops it too: Python only sees the signal when
    # control comes back from Qt, so come back now and then.
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    wake = QTimer()
    wake.timeout.connect(lambda: None)
    wake.start(250)
    panel.show()
    watch.start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
