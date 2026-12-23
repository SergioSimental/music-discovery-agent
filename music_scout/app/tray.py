"""The tray icon (next to the clock on Windows, the menu bar on a Mac): its picture, tooltip, menu and
notifications. What the menu does is up to the main window; this file only shows things.

Left-click opens Music Scout; right-click opens the menu (on a Mac, any click opens the menu). On a system without a tray (some Linux desktops)
available() is False and Music Scout simply quits when its window is closed.
"""
from __future__ import annotations

from PySide6.QtCore import QObject, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from . import mac

GREEN, PAUSED, TEST, BADGE, INK = "#1DB97E", "#7D8A84", "#FFD24A", "#FF8A00", "#0B2A1E"


def available() -> bool:
    return QSystemTrayIcon.isSystemTrayAvailable()


def icon_pixmap(size: int, fill: str = GREEN, badge: bool = False, badge_color: str = BADGE) -> QPixmap:
    """Music Scout's icon at one size: a rounded square with a note, and an optional dot when something needs
    you. Also drawn into packaging/music-scout.ico for the installed app (packaging/make_icon.py)."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    s = size / 20
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(fill))
    p.drawRoundedRect(QRectF(1 * s, 1 * s, 18 * s, 18 * s), 4 * s, 4 * s)
    pen = QPen(QColor(INK), 1.7 * s)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath(QPointF(8 * s, 14 * s))
    path.lineTo(8 * s, 6.5 * s)
    path.lineTo(13 * s, 5.3 * s)
    path.lineTo(13 * s, 12.5 * s)
    p.drawPath(path)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(INK))
    p.drawEllipse(QPointF(6.8 * s, 14 * s), 1.7 * s, 1.7 * s)
    p.drawEllipse(QPointF(11.8 * s, 12.6 * s), 1.7 * s, 1.7 * s)
    if badge:
        p.setBrush(QColor("#1C1C1C"))
        p.drawEllipse(QPointF(15.5 * s, 4.5 * s), 4.5 * s, 4.5 * s)
        p.setBrush(QColor(badge_color))
        p.drawEllipse(QPointF(15.5 * s, 4.5 * s), 3.3 * s, 3.3 * s)
    p.end()
    return pm


TRAY_SIZES = (16, 20, 24, 32, 48, 64)
WINDOW_SIZES = TRAY_SIZES + (128, 256)   # the taskbar and Alt+Tab use the bigger ones


def app_icon(fill: str = GREEN, badge: bool = False, badge_color: str = BADGE, sizes=TRAY_SIZES) -> QIcon:
    """Music Scout's icon, drawn here so there's no image file to lose."""
    icon = QIcon()
    for size in sizes:
        icon.addPixmap(icon_pixmap(size, fill, badge, badge_color))
    return icon


class Tray(QObject):
    """open_window(), run_now(), preview(), toggle_pause() and quit_app() are the main window's."""

    def __init__(self, win, test: bool = False, make_icon=QSystemTrayIcon):
        super().__init__(win)
        self.win, self.test = win, test
        self.icon = make_icon(win)
        self.menu = QMenu()
        self.title_act = self.menu.addAction("Music Scout (Test)" if test else "Music Scout")
        self.title_act.setEnabled(False)
        self.sub_act = self.menu.addAction("")
        self.sub_act.setEnabled(False)
        self.menu.addSeparator()
        self.open_act = self.menu.addAction("Open Music Scout", win.open_window)
        self.run_act = self.menu.addAction("Make a playlist now", win.run_from_tray)
        self.preview_act = self.menu.addAction("Preview", win.preview_from_tray)
        self.menu.addSeparator()
        self.pause_act = self.menu.addAction("Pause schedule", win.toggle_pause)
        self.menu.addSeparator()
        self.quit_act = self.menu.addAction("Quit Music Scout", win.quit_app)
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(self._activated)
        self.icon.messageClicked.connect(self._message_clicked)
        self._on_message = None
        self._fill = TEST if test else GREEN
        self.icon.setIcon(app_icon(self._fill))
        self.icon.setToolTip("Music Scout")

    def show(self) -> None:
        self.icon.show()

    def hide(self) -> None:
        self.icon.hide()

    def _activated(self, reason) -> None:
        if mac.MAC:
            return   # a click opens the menu there; opening the window as well would get in its way
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.win.open_window()

    def _message_clicked(self) -> None:
        cb, self._on_message = self._on_message, None
        (cb or self.win.open_window)()

    def update(self, *, line: str, schedule_on: bool, paused: bool, running: bool, badge: bool) -> None:
        """line: what the tooltip and the menu's second row say ('Next playlist: Thu, Dec 17 at 9:00 AM')."""
        name = "Music Scout (Test)" if self.test else "Music Scout"
        self.icon.setToolTip(f"{name}\n{line}")
        self.sub_act.setText(line)
        self.run_act.setEnabled(not running)
        self.preview_act.setEnabled(not running)
        self.pause_act.setText("Resume schedule" if paused else "Pause schedule")
        self.pause_act.setEnabled(schedule_on)
        fill = PAUSED if (paused and schedule_on) else (TEST if self.test else GREEN)
        self.icon.setIcon(app_icon(fill, badge, "#E5484D" if self.test else BADGE))

    def notify(self, title: str, text: str, on_click=None) -> None:
        """A system notification (bottom-right on Windows). on_click: what clicking it does; else it opens
        Music Scout."""
        self._on_message = on_click
        self.icon.showMessage(title, text, app_icon(self._fill), 15_000)
