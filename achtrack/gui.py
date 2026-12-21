"""Library window: games, playtime and Steam-style achievement lists."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime

from PySide6.QtCore import QDateTime, QEvent, QObject, QPointF, QProcess, QRectF, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import (QAction, QActionGroup, QBrush, QColor, QDesktopServices, QFont, QGuiApplication, QIcon,
                           QImage, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPalette, QPen, QPixmap)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDateTimeEdit, QDialog,
                               QGraphicsBlurEffect, QGraphicsPixmapItem, QGraphicsScene,
                               QGridLayout,
                               QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
                               QMenu, QMessageBox,
                               QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSplitter,
                               QStackedWidget,
                               QTabWidget, QVBoxLayout, QWidget)

from . import __version__, descriptions, desktop, launcher, overview, ports, readerkit, readers, savesync, theme, updater
from .config import APP_ICON, APP_NAME, BACKUP_DIR, DATA_DIR, POPUP_CORNERS, WINDOW_ICON, Config
from .db import MANUAL, PSN, SAVE, SCREEN, STEAM, Database
from .engine import build_unlock_event, needs_review
from .notifier import ToastData, trophy_pixmap
from .scanner import detect_appid_in_tree, detect_steam_id
from .steam_api import cached_icon
from .sync import device_id

REVIEW_MIN_SECONDS = 120   # don't ask after a game was only opened for a moment
POPUP_BURST = 5            # manual unlocks beyond this get one summary popup instead

RARE_PCT = 10.0
LANGUAGES = ["english", "german", "french", "italian", "spanish", "latam", "portuguese", "brazilian", "russian",
             "polish", "ukrainian", "bulgarian", "czech", "hungarian", "romanian", "turkish", "greek", "dutch",
             "swedish", "danish", "norwegian", "finnish", "japanese", "koreana", "schinese", "tchinese", "thai",
             "vietnamese", "indonesian", "arabic"]

P = theme.palette()          # current palette; swapped when the system switches light/dark


def accent() -> QColor:
    return QColor(P["accent"])


# formatting --------------------------------------------------------------

def fmt_playtime(seconds: int) -> str:
    if seconds < 60:
        return "None yet" if seconds <= 0 else "< 1 minute"
    if seconds < 3600:
        m = seconds // 60
        return f"{m} minute{'s' if m != 1 else ''}"
    return f"{seconds / 3600:.1f} hours"


def fmt_short_playtime(seconds: int) -> str:
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds / 3600:.1f} h"


def fmt_day(ts: int | None) -> str:
    if not ts:
        return "Never"
    day = datetime.fromtimestamp(ts).date()
    today = datetime.now().date()
    delta = (today - day).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Yesterday"
    return f"{day.day} {day:%b %Y}" if day.year != today.year else f"{day.day} {day:%b}"


def fmt_unlock(ts: int) -> str:
    dt = datetime.fromtimestamp(ts)
    # Not strftime's %-d / %-I: Windows spells "no leading zero" differently.
    day = f"{dt.day} {dt:%b}" if dt.year == datetime.now().year else f"{dt.day} {dt:%b %Y}"
    return f"{day}, {dt.hour % 12 or 12}:{dt:%M} {'am' if dt.hour < 12 else 'pm'}"


def screen_scale() -> float:
    """Real pixels per point on the sharpest screen: 2 on a Retina display. Artwork scaled to its
    size in points would be stretched back up by that much, and look soft."""
    return max((screen.devicePixelRatio() for screen in QGuiApplication.screens()), default=1.0)


def fit(art: QPixmap, width: int, height: int, radius: int = 0) -> QPixmap:
    """Artwork filling width x height points, cropped from its centre, at the screen's real pixels."""
    scale = screen_scale()
    wide, tall = round(width * scale), round(height * scale)
    pm = art.scaled(wide, tall, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation)
    pm = pm.copy((pm.width() - wide) // 2, (pm.height() - tall) // 2, wide, tall)
    pm.setDevicePixelRatio(scale)
    return rounded(pm, radius) if radius else pm


def fmt_moment(ts: float) -> str:
    """"today at 9:48 pm", "yesterday at 7:02 am", "3 Oct at 1:15 pm"."""
    dt = datetime.fromtimestamp(ts)
    day = fmt_day(int(ts))
    return f"{day.lower() if day in ('Today', 'Yesterday') else day} at {dt.hour % 12 or 12}:{dt:%M} " \
           f"{'am' if dt.hour < 12 else 'pm'}"


def load_pixmap(path: str | None, size: int, gray: bool = False) -> QPixmap:
    pm = QPixmap(path) if path else QPixmap()
    if pm.isNull():
        pm = trophy_pixmap(size * 2)
    if gray:
        img = pm.toImage().convertToFormat(QImage.Format.Format_Grayscale8)
        pm = QPixmap.fromImage(img)
    return fit(pm, size, size)


def detection_key(reason: str) -> str:
    """The field or screen text a detected unlock came from, used to stop matching it again."""
    quoted = re.search(r'"(.+)"\s*$', reason or "")
    if (reason or "").startswith("Seen on screen") and quoted:
        text = re.sub(r"\s+", " ", re.sub(r"[^0-9a-z' ]+", " ", quoted.group(1).lower())).strip()
        return f"screen:{text}"
    return (reason or "").split(" = ")[0]


PLATFORM_LABEL = {"pc": "PC", "ps5": "PS5", "ps4": "PS4", "ps3": "PS3", "psvita": "Vita", "switch": "Switch"}


def platform_name(row) -> str:
    return PLATFORM_LABEL.get((row["platform"] or "pc").lower(), (row["platform"] or "PC").upper())


def sync_text(status: dict | None, what: str, unit: str) -> str:
    if not status:
        return "Not synced yet."
    when = fmt_day(status.get("time"))
    if status.get("error"):
        return f"<span style='color:{P['danger']}'>Last sync failed ({when}): {status['error']}</span>"
    return (f"Last sync {when.lower() if when in ('Today', 'Yesterday') else when}: "
            f"{status.get('games', 0)} games, {status.get(what, 0)} {unit}.")


def device_sync_text(status: dict | None) -> str:
    if not status:
        return "Not syncing with other machines yet."
    if status.get("error"):
        return f"<span style='color:{P['danger']}'>Last sync failed: {status['error']}</span>"
    parts = [f"{status.get('devices', 0)} other machine(s)"]
    for field, label in (("games", "new games"), ("unlocks", "new unlocks"), ("removed", "removals")):
        if status.get(field):
            parts.append(f"{status[field]} {label}")
    return f"Last sync {fmt_day(status.get('time')).lower()}: " + ", ".join(parts) + "."


def backup_text(status: dict | None) -> str:
    if not status:
        return "No backup yet."
    if status.get("error"):
        return f"<span style='color:{P['danger']}'>Last backup failed: {status['error']}</span>"
    return f"Last backup {fmt_day(status.get('time')).lower()} in {status.get('dir', '')}"


def export_text(status: dict | None) -> str:
    if not status:
        return "The phone page hasn't been built yet."
    if status.get("error"):
        return f"<span style='color:{P['danger']}'>Publishing failed: {status['error']}</span>"
    if status.get("url"):
        return f"Published: <a href='{status['url']}' style='color:{P['text']}'>{status['url']}</a>"
    return f"Built: {status.get('page', '')} (add a Vercel token to publish it)"


def steam_sync_text(status: dict | None) -> str:
    if not status:
        return "Not synced yet."
    when = fmt_day(status.get("time"))
    if status.get("error"):
        return f"<span style='color:{P['danger']}'>Last sync failed ({when}): {status['error']}</span>"
    return (f"Last sync {when.lower() if when in ('Today', 'Yesterday') else when}: {status.get('games', 0)} played "
            f"games, {status.get('achievements', 0)} Steam achievements.")


def likelihood(a: dict, hours: float) -> float:
    """Rough chance the player has this: common ones come early, rare ones need hours in the game."""
    pct = a.get("global_pct")
    if pct is None:
        return -1.0
    return pct if pct >= 30 else pct * min(1.0, 0.3 + hours / 20)


def parse_appid(text: str) -> int | None:
    m = re.search(r"/app/(\d+)", text)
    digits = m.group(1) if m else next(iter(re.findall(r"\d+", text)), None)
    return int(digits) if digits and int(digits) > 0 else None


# widgets -----------------------------------------------------------------

GLYPHS = {      # line icons on a 16 x 16 grid
    "home": [[(2, 8), (8, 2.6), (14, 8)], [(3.8, 6.8), (3.8, 13.3), (12.2, 13.3), (12.2, 6.8)]],
    "search": [[(10.1, 10.1), (13.6, 13.6)]],
    "sort": [[(2.4, 4.4), (13.6, 4.4)], [(4.6, 8), (11.4, 8)], [(6.8, 11.6), (9.2, 11.6)]],
    "plus": [[(8, 2.8), (8, 13.2)], [(2.8, 8), (13.2, 8)]],
    "chevron": [[(4.6, 6.4), (8, 9.8), (11.4, 6.4)]],
}


def paint_glyph(widget: QWidget, name: str, x: float, y: float, colour: str) -> None:
    """Draws a line icon with its top left at x, y. Painted rather than kept as an image, so it
    follows the theme and stays sharp on every screen."""
    p = QPainter(widget)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.translate(x, y)
    p.setPen(QPen(theme.colour(P[colour]), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                  Qt.PenJoinStyle.RoundJoin))
    for line in GLYPHS[name]:
        p.drawPolyline([QPointF(*point) for point in line])
    if name == "search":
        p.drawEllipse(QPointF(6.7, 6.7), 4.5, 4.5)


class IconButton(QPushButton):
    """A small button that is only an icon; its tooltip says what it does."""

    def __init__(self, glyph: str, tip: str, name: str = "Icon", colour: str = "muted"):
        super().__init__()
        self.glyph = glyph
        self.colour = colour
        self.setObjectName(name)
        self.setToolTip(tip)
        self.setAccessibleName(tip)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        box = self.contentsRect()
        colour = "muted" if not self.isEnabled() else "text" if self.underMouse() and self.colour == "muted" \
            else self.colour
        drop = 3 if self.objectName() == "PlayMore" else 0      # half the stylesheet's margin above it
        paint_glyph(self, self.glyph, box.center().x() - 7.5, box.center().y() - 7.5 + drop, colour)


class NavItem(QPushButton):
    """A place in the sidebar: an icon and its name."""

    def __init__(self, glyph: str, text: str):
        super().__init__(text)
        self.glyph = glyph
        self.setObjectName("NavItem")
        self.setCheckable(True)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        paint_glyph(self, self.glyph, 10, (self.height() - 16) / 2, "text" if self.isChecked() else "muted")


class SearchField(QLineEdit):
    def __init__(self, placeholder: str):
        super().__init__()
        self.setObjectName("Search")
        self.setPlaceholderText(placeholder)
        self.setClearButtonEnabled(True)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        paint_glyph(self, "search", 9, (self.height() - 16) / 2, "muted")


class LibraryOptions(IconButton):
    """How the game list is sorted and which platform it shows, in one menu behind one icon."""
    SORTS = [("Recently played", "recent"), ("Name (A-Z)", "name"), ("Play time", "playtime"),
             ("Completion", "progress"), ("Genre", "genre"), ("Platform", "platform")]
    PLATFORMS = [("All platforms", "all"), ("PC", "pc"), ("PlayStation", "psn"), ("Switch", "switch")]

    def __init__(self, sort: str, platform: str, on_sort, on_platform):
        super().__init__("sort", "Sort and filter")
        self._menu = QMenu(self)
        self.choices = {}
        for title, options, current, on_change in (("Sort by", self.SORTS, sort, on_sort),
                                                   ("Show", self.PLATFORMS, platform, on_platform)):
            if self.choices:
                self._menu.addSeparator()
            self._menu.addAction(title).setEnabled(False)
            group = QActionGroup(self._menu)
            for label, value in options:
                action = self._menu.addAction(label)
                action.setCheckable(True)
                action.setChecked(value == current)
                action.triggered.connect(lambda _=False, v=value, change=on_change: change(v))
                group.addAction(action)
                self.choices[title, value] = action
        self.setMenu(self._menu)

    def show_platform(self, value: str) -> None:
        self.choices["Show", value].trigger()


class MenuButton(QPushButton):
    """A pop-up button: the current choice plus a menu. Qt's combo popups misbehave on Wayland,
    and menus don't."""

    def __init__(self, options: list, current, on_change, width: int = 0, flat: bool = False):
        super().__init__()
        if flat:
            self.setObjectName("Flat")
        self.setProperty("chevron", True)
        self.options = options              # [(label, value)]
        self.on_change = on_change
        self.value = current if current in [v for _l, v in options] else options[0][1]
        self._menu = QMenu(self)
        group = QActionGroup(self._menu)
        self.actions_by_value = {}
        for label, value in options:
            action = self._menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(value == self.value)
            action.triggered.connect(lambda _=False, v=value: self._choose(v))
            group.addAction(action)
            self.actions_by_value[value] = action
        self.setMenu(self._menu)
        if width:
            self.setMinimumWidth(width)
        self._sync_text()

    def _sync_text(self) -> None:
        label = next(l for l, v in self.options if v == self.value)
        self.setText(label)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        paint_glyph(self, "chevron", self.width() - 24, (self.height() - 16) / 2, "muted")

    def _choose(self, value) -> None:
        self.value = value
        for v, action in self.actions_by_value.items():
            action.setChecked(v == value)
        self._sync_text()
        self.on_change(value)


class _FollowFingers(QObject):
    """Trackpads report how far the fingers moved, in pixels. Left to itself Qt turns that into
    wheel steps sized by the list's row height, so a list ran about four times ahead of the fingers
    and at its own uneven pace. A real mouse wheel reports no pixels and is left alone."""

    def __init__(self, area):
        super().__init__(area)
        self.area = area

    def eventFilter(self, _watched, event) -> bool:
        if event.type() != QEvent.Type.Wheel or event.pixelDelta().isNull():
            return False
        moved = event.pixelDelta()
        horizontal = abs(moved.x()) > abs(moved.y())
        bar = self.area.horizontalScrollBar() if horizontal else self.area.verticalScrollBar()
        bar.setValue(bar.value() - (moved.x() if horizontal else moved.y()))
        event.accept()
        return True


def follow_fingers(area) -> None:
    area.viewport().installEventFilter(_FollowFingers(area))


class Elided(QLabel):
    """A one-line label that ends in "…" when it doesn't fit, and never widens what holds it."""

    def __init__(self, text: str = ""):
        super().__init__(text)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setToolTip(text)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        shown = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width())
        self.style().drawItemText(painter, self.rect(), int(self.alignment()), self.palette(), self.isEnabled(), shown,
                                  QPalette.ColorRole.WindowText)


class Segmented(QFrame):
    """A segmented control: a few choices side by side, one of them picked."""

    def __init__(self, options: list, current, on_change):
        super().__init__()
        self.setObjectName("Segmented")
        self.on_change = on_change
        self.value = current
        self.buttons = {}
        lay = QHBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(2)
        for label, value in options:
            button = QPushButton(label)
            button.setObjectName("Seg")
            button.setCheckable(True)
            button.setChecked(value == current)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _=False, v=value: self._choose(v))
            lay.addWidget(button)
            self.buttons[value] = button

    def _choose(self, value) -> None:
        changed = value != self.value
        self.value = value
        for v, button in self.buttons.items():
            button.setChecked(v == value)
        if changed:
            self.on_change(value)


class Ring(QWidget):
    """Completion as a ring, with the percentage inside it."""

    def __init__(self, size: int = 46):
        super().__init__()
        self.setFixedSize(size, size)
        self.fraction = 0.0
        self.known = False

    def set(self, done: int, total: int) -> None:
        self.known = total > 0
        self.fraction = min(1.0, done / total) if total else 0.0
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        width = 4.5
        box = QRectF(self.rect()).adjusted(width / 2, width / 2, -width / 2, -width / 2)
        pen = QPen(QColor(P["track"]), width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawEllipse(box)
        if self.fraction > 0:
            pen.setColor(QColor(P["accent"]))
            p.setPen(pen)
            p.drawArc(box, 90 * 16, -int(self.fraction * 360 * 16))
        font = p.font()
        font.setPixelSize(11)
        font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        p.setPen(QColor(P["text" if self.known else "muted"]))
        p.drawText(QRectF(self.rect()), Qt.AlignmentFlag.AlignCenter,
                   f"{int(self.fraction * 100)}%" if self.known else "–")


def letter_pixmap(name: str, size: int) -> QPixmap:
    """Stand-in artwork: the game's initial on a plain tile."""
    scale = screen_scale()
    pm = QPixmap(round(size * scale), round(size * scale))
    pm.setDevicePixelRatio(scale)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(P["sel"]))
    p.drawRoundedRect(QRectF(0, 0, size, size), size * 0.26, size * 0.26)
    font = p.font()
    font.setPixelSize(int(size * 0.5))
    font.setWeight(QFont.Weight.DemiBold)
    p.setFont(font)
    p.setPen(QColor(P["muted"]))
    p.drawText(QRectF(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, (name or "?").strip()[:1].upper())
    p.end()
    return pm


def game_thumbnail(appid: int, row, size: int = 40) -> QPixmap:
    art = QPixmap(cached_icon(appid, row["header_url"] or "") or "")
    if art.isNull():
        return letter_pixmap(row["name"] or "", size)
    return fit(art, size, size, int(size * 0.26))


class Dot(QWidget):
    """Small green dot marking the game you're playing."""

    def __init__(self, size: int = 8):
        super().__init__()
        self.setFixedSize(size, size)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(P["live"]))
        p.drawEllipse(self.rect())


def paint_separator(row: QWidget, inset: int) -> None:
    """The line under a row of a group. It starts at the text, as in the system's own grouped
    lists, so the icons read as one column rather than as boxes in a table."""
    if not row.property("last"):
        painter = QPainter(row)
        painter.setPen(theme.colour(P["hair"]))
        painter.drawLine(inset, row.height() - 1, row.width(), row.height() - 1)


def row_facts(row) -> list:
    """Everything the list knows about a game, for its tooltip."""
    facts = [platform_name(row)]
    if row["total_playtime"]:
        facts.append(fmt_short_playtime(row["total_playtime"]))
    if row["total"]:
        facts.append(f"{min(row['unlocked'], row['total'])} of {row['total']} achievements")
    if row["last_any"]:
        facts.append(f"Last played {fmt_day(row['last_any'])}")
    return facts


def row_fact(row, sort: str) -> str:
    """The one fact shown under a game's name: whatever the list is sorted by."""
    if sort == "progress":
        return f"{min(row['unlocked'], row['total'])} of {row['total']}" if row["total"] else "No achievements"
    if sort == "genre":
        return row["genre"] or "No genre"
    if sort == "platform":
        return platform_name(row)
    if sort == "recent":
        return fmt_day(row["last_any"]) if row["last_any"] else "Not played yet"
    return fmt_short_playtime(row["total_playtime"]) if row["total_playtime"] else "Not played yet"


class GameRow(QWidget):
    THUMB = 36

    def __init__(self, row, running: bool, icon: bool = True, sort: str = "recent"):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(8 if icon else 10, 6, 12, 6)
        outer.setSpacing(11)
        if icon:
            thumb = QLabel()
            thumb.setFixedSize(self.THUMB, self.THUMB)
            thumb.setPixmap(game_thumbnail(row["appid"], row, self.THUMB))
            outer.addWidget(thumb, 0, Qt.AlignmentFlag.AlignVCenter)
        lay = QVBoxLayout()
        lay.setSpacing(1)
        name = Elided(row["name"] or f"App {row['appid']}")
        name.setStyleSheet(f"color: {P['text']}; font-size: 13.5px; font-weight: 500; background: transparent;")
        lay.addWidget(name)
        name.setToolTip(f"{name.text()}\n{'  ·  '.join(row_facts(row))}")
        sub = Elided("Playing now" if running else row_fact(row, sort))
        sub.setStyleSheet(f"color: {P['live' if running else 'muted']}; font-size: 11.5px; background: transparent;")
        lay.addWidget(sub)
        outer.addLayout(lay, 1)
        if running:
            outer.addWidget(Dot(), 0, Qt.AlignmentFlag.AlignVCenter)


class AchievementRow(QFrame):
    def __init__(self, appid: int, a: dict, reveal: bool = False):
        super().__init__()
        unlocked = bool(a.get("unlocked_at"))
        self.setObjectName("AchRow")
        self.setProperty("unlocked", unlocked)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 11, 18, 11)
        lay.setSpacing(14)

        icon = QLabel()
        icon.setFixedSize(ACH_ICON, ACH_ICON)
        if unlocked:
            art = load_pixmap(cached_icon(appid, a.get("icon") or ""), ACH_ICON)
        else:
            gray_path = cached_icon(appid, a.get("icon_gray") or "")
            art = load_pixmap(gray_path or cached_icon(appid, a.get("icon") or ""), ACH_ICON, gray=not gray_path)
        icon.setPixmap(rounded(art, 11))
        pct = a.get("global_pct")
        lay.addWidget(icon, 0, Qt.AlignmentFlag.AlignVCenter)

        texts = QVBoxLayout()
        texts.setSpacing(3)
        texts.addStretch(1)
        hidden_locked = a.get("hidden") and not unlocked and not reveal
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        name = QLabel("Hidden achievement" if hidden_locked else (a.get("display_name") or a["name"]))
        name.setObjectName("AchName")
        title_row.addWidget(name)
        if a.get("kind") in ("platinum", "gold"):
            title_row.addWidget(_tag(a["kind"].upper(), "rare" if a["kind"] == "platinum" else "plain"))
        title_row.addStretch(1)
        texts.addLayout(title_row)
        desc_text = ("Details for this achievement will be revealed once unlocked" if hidden_locked
                     else a.get("description") or "")
        if desc_text:
            desc = QLabel(desc_text)
            desc.setObjectName("AchDesc")
            desc.setWordWrap(True)
            texts.addWidget(desc)
        if not unlocked and a.get("max"):
            prog = QHBoxLayout()
            bar = QProgressBar()
            bar.setTextVisible(False)
            bar.setRange(0, int(a["max"]))
            bar.setValue(int(min(a.get("cur") or 0, a["max"])))
            bar.setMaximumWidth(260)
            prog.addWidget(bar)
            lbl = QLabel(f"{int(a.get('cur') or 0):,} / {int(a['max']):,}")
            lbl.setObjectName("AchPct")
            prog.addWidget(lbl)
            prog.addStretch(1)
            texts.addLayout(prog)
        texts.addStretch(1)
        lay.addLayout(texts, 1)

        right = QVBoxLayout()
        right.setSpacing(5)
        right.addStretch(1)
        if unlocked:
            source = a.get("source")
            origin = {STEAM: "Steam", PSN: "PlayStation", MANUAL: "Added by you", SAVE: "Found in your save",
                      SCREEN: "Seen on screen", "port": "PC port", "ryubing": "Ryubing",
                      "nxnative": "Native"}.get(source, "")
            # Only your own additions are labelled; repeating where the rest came from on every row is noise.
            date = QLabel(fmt_unlock(a["unlocked_at"]) + (f"  ·  {origin}" if source == MANUAL else ""))
            date.setToolTip(origin)
            date.setObjectName("AchDate")
            right.addWidget(date, 0, Qt.AlignmentFlag.AlignRight)
        if pct is not None:
            share = f"{pct:.0f}%" if pct >= 10 else f"{pct:.1f}%"
            rare = pct < RARE_PCT
            label = QLabel(f"Rare  ·  {share}" if rare else f"{share} of players")
            label.setObjectName("AchPct")
            label.setProperty("rare", rare)
            right.addWidget(label, 0, Qt.AlignmentFlag.AlignRight)
        right.addStretch(1)
        lay.addLayout(right)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        paint_separator(self, 16 + ACH_ICON + 14)


class HiddenSummaryRow(QFrame):
    def __init__(self, count: int):
        super().__init__()
        self.setObjectName("AchRow")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        self.setProperty("last", True)
        texts = QVBoxLayout()
        texts.setSpacing(3)
        name = QLabel(f"+{count} hidden achievement{'s' if count != 1 else ''} remaining")
        name.setObjectName("AchName")
        desc = QLabel("Details for each achievement will be revealed once unlocked")
        desc.setObjectName("AchDesc")
        texts.addWidget(name)
        texts.addWidget(desc)
        lay.addLayout(texts)


class Stat(QWidget):
    """One tile of the summary: the figure, and what it counts underneath."""

    def __init__(self, label: str):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        self.value = QLabel("-")
        self.value.setObjectName("StatValue")
        cap = QLabel(label)
        cap.setObjectName("StatLabel")
        lay.addWidget(self.value)
        lay.addWidget(cap)


def tile_rule() -> QFrame:
    rule = QFrame()
    rule.setObjectName("TileRule")
    rule.setFixedWidth(1)
    return rule


ACH_ICON = 52
BANNER_W, BANNER_H = 344, 161
WASH_H = 300


def rounded(pm: QPixmap, radius: int) -> QPixmap:
    scale = pm.devicePixelRatio()
    out = QPixmap(pm.size())
    out.setDevicePixelRatio(scale)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, pm.width() / scale, pm.height() / scale), radius, radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, pm)
    p.end()
    return out


def gaussian(pm: QPixmap, radius: float) -> QPixmap:
    """A real Gaussian blur - stretching a tiny thumbnail instead leaves visible blocks."""
    scene = QGraphicsScene()
    item = QGraphicsPixmapItem(pm)
    effect = QGraphicsBlurEffect()
    effect.setBlurRadius(radius)
    effect.setBlurHints(QGraphicsBlurEffect.BlurHint.QualityHint)
    item.setGraphicsEffect(effect)
    scene.addItem(item)
    out = QImage(pm.size(), QImage.Format.Format_ARGB32_Premultiplied)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    scene.render(painter, QRectF(0, 0, pm.width(), pm.height()), QRectF(0, 0, pm.width(), pm.height()))
    painter.end()
    return QPixmap.fromImage(out)


def blurred_wash(pm: QPixmap, width: int, height: int) -> QPixmap:
    """The game's art, blurred to a soft colour field, fading out downwards - the page's tint."""
    # Blur at a workable size, then scale up smoothly: sharp enough to avoid banding, cheap enough
    # to redo whenever you switch games.
    stage = pm.scaled(480, 240, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    blurred = gaussian(stage, 42)
    wash = blurred.scaled(width, height, Qt.AspectRatioMode.IgnoreAspectRatio,
                          Qt.TransformationMode.SmoothTransformation).toImage().convertToFormat(
        QImage.Format.Format_ARGB32_Premultiplied)
    p = QPainter(wash)
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
    fade = QLinearGradient(0, 0, 0, height)
    fade.setColorAt(0.0, QColor(0, 0, 0, 90))
    fade.setColorAt(0.35, QColor(0, 0, 0, 48))
    fade.setColorAt(1.0, QColor(0, 0, 0, 0))
    p.fillRect(0, 0, width, height, QBrush(fade))
    p.end()
    return QPixmap.fromImage(wash)


class DetailView(QWidget):
    def __init__(self, window: "MainWindow"):
        super().__init__()
        self.win = window
        self.appid: int | None = None
        self._sig = None
        self._wash: QPixmap | None = None
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 18)
        root.setSpacing(16)

        header = QHBoxLayout()
        header.setSpacing(24)
        self.banner = QLabel()
        self.banner.setFixedSize(BANNER_W, BANNER_H)
        self.banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(self.banner, 0, Qt.AlignmentFlag.AlignTop)

        info = QVBoxLayout()
        info.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(16)
        heading = QVBoxLayout()
        heading.setSpacing(4)
        self.title = QLabel()
        self.title.setObjectName("GameTitle")
        self.title.setWordWrap(True)
        heading.addWidget(self.title)
        playing = QHBoxLayout()
        playing.setSpacing(7)
        self.running_dot = Dot(7)
        self.running = QLabel("Playing now")
        self.running.setObjectName("Running")
        self.subtitle = QLabel()
        self.subtitle.setObjectName("GameSub")
        playing.addWidget(self.running_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        playing.addWidget(self.running, 0, Qt.AlignmentFlag.AlignVCenter)
        playing.addWidget(self.subtitle, 1, Qt.AlignmentFlag.AlignVCenter)
        heading.addLayout(playing)
        top.addLayout(heading, 1)
        # One split button, like a store's: the action, and beside it how it's done.
        split = QHBoxLayout()
        split.setSpacing(0)
        self.play = QPushButton("▶  Play")
        self.play.setObjectName("PlayMain")
        self.play.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play.clicked.connect(lambda: self.appid is not None and self.win.play(self.appid))
        self.play_how = IconButton("chevron", "How this game starts", "PlayMore", "on_accent")
        self.play_how.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_how.clicked.connect(self._launch_menu)
        split.addWidget(self.play)
        split.addWidget(self.play_how)
        top.addLayout(split, 0)
        top.setAlignment(split, Qt.AlignmentFlag.AlignTop)
        info.addLayout(top)
        info.addSpacing(6)
        info.addStretch(1)

        tiles = QFrame()
        tiles.setObjectName("Tiles")
        tile_lay = QHBoxLayout(tiles)
        tile_lay.setContentsMargins(18, 13, 16, 13)
        tile_lay.setSpacing(18)
        self.stat_time = Stat("Play time")
        self.stat_last = Stat("Last played")
        self.stat_ach = Stat("Achievements")
        self.ring = Ring()
        tile_lay.addWidget(self.stat_time, 1)
        tile_lay.addWidget(tile_rule())
        tile_lay.addWidget(self.stat_last, 1)
        tile_lay.addWidget(tile_rule())
        tile_lay.addWidget(self.stat_ach, 1)
        tile_lay.addWidget(self.ring, 0, Qt.AlignmentFlag.AlignVCenter)
        info.addWidget(tiles)
        self.save_status = QLabel()
        self.save_status.setObjectName("SaveStatus")
        self.save_status.setWordWrap(True)
        header.addLayout(info, 1)
        root.addLayout(header)
        root.addWidget(self.save_status)
        root.addSpacing(4)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.filter = Segmented([("All", 0), ("Unlocked", 1), ("Locked", 2)], 0,
                                lambda _v: self.refresh(force=True))
        bar.addWidget(self.filter)
        self.ach_sort = MenuButton([("Unlocked first", "default"), ("Rarest first", "rarest"),
                                    ("Most common first", "common"), ("Recently unlocked", "recent"),
                                    ("Name (A-Z)", "name")],
                                   window.cfg.achievement_sort, self._ach_sort_changed, flat=True)
        bar.addWidget(self.ach_sort)
        bar.addStretch(1)
        self.search = SearchField("Search achievements")
        self.search.setFixedWidth(220)
        self.search.textChanged.connect(lambda _: self.refresh(force=True))
        bar.addWidget(self.search)
        review = QPushButton("Review…")
        review.setToolTip("Tick achievements you've earned that weren't recorded")
        review.clicked.connect(lambda: self.appid and self.win.open_review(self.appid))
        bar.addWidget(review)
        more = QPushButton("•••")
        more.setObjectName("More")
        more.setToolTip("More")
        more_menu = QMenu(more)
        self.reveal = more_menu.addAction("Reveal hidden achievements")
        self.reveal.setCheckable(True)
        self.reveal.toggled.connect(lambda _: self.refresh(force=True))
        more_menu.addSeparator()
        more_menu.addAction("Refresh from Steam", lambda: self.appid and self.win.request_refresh(self.appid))
        more.setMenu(more_menu)
        bar.addWidget(more)
        root.addLayout(bar)

        self.notice = QLabel()
        self.notice.setObjectName("Hint")
        self.notice.setWordWrap(True)
        self.notice.setOpenExternalLinks(False)
        self.notice.linkActivated.connect(lambda _: self.win.open_settings())
        root.addWidget(self.notice)

        self.list = QListWidget()
        follow_fingers(self.list)
        self.list.setObjectName("AchList")
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._row_menu)
        root.addWidget(self.list, 100)
        root.addStretch(1)

    def _launch_menu(self) -> None:
        if self.appid is not None:
            menu = self.win.launch_menu(self.appid, self)
            menu.exec(self.play_how.mapToGlobal(self.play_how.rect().bottomLeft()))

    def _ach_sort_changed(self, value: str) -> None:
        self.win.cfg.achievement_sort = value
        self.win.cfg.save()
        self.refresh(force=True)

    def paintEvent(self, event) -> None:
        if self._wash is not None:
            QPainter(self).drawPixmap(0, 0, self._wash)
        super().paintEvent(event)

    def show_game(self, appid: int | None) -> None:
        if appid != self.appid:
            self.appid = appid
            self._sig = None
            self.list.scrollToTop()
            if appid is not None:
                self.win.worker.request("icons", appid)
        self.refresh()

    def _save_status(self, db) -> str:
        if not self.win.cfg.save_detection:
            return ""
        files = db.save_files(self.appid)
        readable = [f for f in files if f["readable"]]
        pending = len(db.suggestions(self.appid))
        extra = f"  ·  {pending} possible achievement{'s' if pending != 1 else ''} to review" if pending else ""
        lines = []
        saves = [f for f in files if not f["path"].lower().endswith("user.reg")]
        readable_saves = [f for f in saves if f["readable"]]
        registry = any(f["readable"] for f in files if f["path"].lower().endswith("user.reg"))
        unreadable = len(saves) - len(readable_saves)
        if readable_saves and unreadable:
            # Don't let one readable file speak for the rest: the progress may be in the others.
            formats = sorted({f["format"] for f in readable_saves if f["format"]})
            lines.append(f"{len(readable_saves)} of {len(saves)} save files readable ({', '.join(formats)}); "
                         f"the rest use a format AchTrack can't read{extra}")
        elif readable_saves:
            formats = sorted({f["format"] for f in readable_saves if f["format"]})
            lines.append(f"Save file readable ({', '.join(formats)}) - checked for progress each time "
                         f"the game saves{extra}")
        elif saves:
            lines.append("Save file uses a custom format AchTrack can't read"
                         + (" (only the game's registry settings are readable)" if registry else "") + extra)
        elif registry:
            lines.append("Only the game's registry settings are readable - no save file found yet" + extra)
        elif extra:
            lines.append(extra.strip(" ·"))
        return "\n".join(lines)

    def _row_menu(self, pos) -> None:
        item = self.list.itemAt(pos)
        a = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not a or self.appid is None:
            return
        appid, name = self.appid, a["name"]
        menu = QMenu(self)
        if not a.get("unlocked_at"):
            menu.addAction("Mark as unlocked", lambda: self.win.manual_unlock(appid, [name], int(time.time())))
            menu.addAction("Mark as unlocked on…", lambda: self.win.manual_unlock_on(appid, name))
        elif a.get("source") == MANUAL:
            menu.addAction("Change unlock date…", lambda: self.win.change_unlock_date(appid, name, a["unlocked_at"]))
            menu.addAction("Undo - mark as locked", lambda: self.win.remove_manual_unlock(appid, name))
        elif a.get("source") in (SAVE, SCREEN):
            note = self.win.db.unlock_note(appid, name) or ""
            source = a.get("source")
            label = note if source == SCREEN else f"Found in save: {note}"
            info = menu.addAction(label or "Detected automatically")
            info.setEnabled(False)
            menu.addAction("Not earned - undo and don't match this again",
                           lambda: self.win.reject_detected_unlock(appid, name, source))
        else:
            info = menu.addAction(f"Unlocked via {a.get('source') or 'emulator'}")
            info.setEnabled(False)
        menu.exec(self.list.mapToGlobal(pos))

    def refresh(self, force: bool = False) -> None:
        if self.appid is None:
            return
        db = self.win.db
        game = db.game(self.appid)
        if game is None:
            return
        rows = db.achievements(self.appid)
        schema_total = db.q("SELECT COUNT(*) FROM achievements WHERE appid = ?", (self.appid,))[0][0]
        unlocked = sum(1 for r in rows if r.get("unlocked_at"))
        total = max(schema_total, unlocked)

        self.title.setText(game["name"] or f"App {self.appid}")
        for widget in (self.running, self.running_dot):
            widget.setVisible(self.appid in self.win.running)
        playing = self.appid in self.win.running
        how = launcher.best(db, self.appid)
        self.play.setEnabled(not playing)
        self.play_how.setEnabled(not playing)
        self.play.setText("Playing" if playing else "▶  Play")
        self.play.setToolTip("" if playing else f"Starts {launcher.describe(how)}" if how
                             else "Choose how this game starts")
        total_time = game["total_playtime"] if "total_playtime" in game.keys() else (
            game["playtime"] + game["steam_playtime"] + game["psn_playtime"])
        self.stat_time.value.setText(fmt_playtime(total_time))
        sources = [(f"Steam: {fmt_playtime(game['steam_playtime'])}", game["steam_playtime"]),
                   (f"PlayStation: {fmt_playtime(game['psn_playtime'])}", game["psn_playtime"]),
                   (f"Tracked by {APP_NAME}: {fmt_playtime(game['playtime'])}", game["playtime"])]
        shown = [text for text, value in sources if value]
        self.stat_time.setToolTip("\n".join(shown) if len(shown) > 1 else "")
        last = max(game["last_played"] or 0, game["steam_last_played"] or 0, game["psn_last_played"] or 0)
        self.stat_last.value.setText("Now" if self.appid in self.win.running else fmt_day(last))
        self.stat_ach.value.setText(f"{unlocked} / {total}" if total else "-")
        about = [game["genre"] or ""] + ([platform_name(game)] if (game["platform"] or "pc") != "pc" else [])
        about = "  ·  ".join(part for part in about if part)
        self.subtitle.setText(("  ·  " if about and self.appid in self.win.running else "") + about)
        self.ring.set(unlocked, total)
        self.save_status.setText(self._save_status(db))
        self.save_status.setVisible(bool(self.save_status.text()))
        banner_path = cached_icon(self.appid, game["header_url"] or "")
        art = QPixmap(banner_path) if banner_path else QPixmap()
        if not art.isNull():
            self.banner.setPixmap(fit(art, BANNER_W, BANNER_H, 16))
            self._wash = blurred_wash(art, max(self.width(), 600), WASH_H)
        else:
            self.banner.setPixmap(letter_pixmap(game["name"] or "", BANNER_H))
            self._wash = None
        self.update()

        sync = db.get_meta("steam_sync") or {}
        if game["steam_owned"] and sync.get("error"):
            self.notice.setText(f"<span style='color:{P['danger']}'>Steam sync problem:</span> {sync['error']} "
                                f"<a href='#' style='color:{P['text']}'>Open Settings</a>")
            self.notice.show()
        elif not schema_total:
            if not self.win.cfg.steam_api_key:
                self.notice.setText("Achievement names and icons come from Steam. "
                                    f"<a href='#' style='color:{P['text']}'>Add your free Steam Web API key in Settings</a> "
                                    "to see this game's achievements.")
            else:
                self.notice.setText("No achievement data from Steam yet for this game. "
                                    "It may have no achievements, or Steam couldn't be reached - try Refresh.")
            self.notice.show()
        elif (unlocked < total and game["playtime"] >= 1800 and db.sources_for(self.appid)
              and not db.emulator_unlock_count(self.appid)):
            self.notice.setText("This game's crack hasn't recorded any achievements yet, so they won't unlock by "
                                "themselves. Use <b>Review…</b> or right-click an achievement to add "
                                "what you've earned.")
            self.notice.show()
        else:
            self.notice.hide()

        icons = tuple(bool(cached_icon(self.appid, r.get("icon") or "")) for r in rows)
        query = self.search.text().strip().lower()
        sig = (repr(rows), icons, self.filter.value, self.win.cfg.achievement_sort, self.reveal.isChecked(),
               bool(banner_path), query)
        if sig == self._sig and not force:
            return
        self._sig = sig
        scroll = self.list.verticalScrollBar().value()
        self.list.setUpdatesEnabled(False)
        self.list.clear()

        done = [r for r in rows if r.get("unlocked_at")]
        locked = [r for r in rows if not r.get("unlocked_at")]
        order = self.win.cfg.achievement_sort
        if order == "rarest":
            key = lambda r: (r.get("global_pct") is None, r.get("global_pct") or 0)          # noqa: E731
            done, locked = sorted(done, key=key), sorted(locked, key=key)
        elif order == "common":
            key = lambda r: (r.get("global_pct") is None, -(r.get("global_pct") or 0))       # noqa: E731
            done, locked = sorted(done, key=key), sorted(locked, key=key)
        elif order == "name":
            key = lambda r: (r.get("display_name") or r["name"]).lower()                     # noqa: E731
            done, locked = sorted(done, key=key), sorted(locked, key=key)
        else:
            done.sort(key=lambda r: -r["unlocked_at"])
            locked.sort(key=lambda r: -(r.get("global_pct") or 0))
        mode = self.filter.value
        if order == "recent":
            shown = sorted(done, key=lambda r: -r["unlocked_at"]) if mode != 2 else []
            shown += locked if mode != 1 else []
        else:
            shown = (done if mode != 2 else []) + (locked if mode != 1 else [])
        reveal = self.reveal.isChecked()
        hidden_left = 0
        for r in shown:
            secret = r.get("hidden") and not r.get("unlocked_at") and not reveal
            if query and query not in (f"{r.get('display_name') or r['name']} "
                                       f"{'' if secret else r.get('description') or ''}").lower():
                continue
            if secret and not query:
                hidden_left += 1
                continue
            self._add_row(AchievementRow(self.appid, r, reveal or bool(query)), r)
        if hidden_left:
            self._add_row(HiddenSummaryRow(hidden_left))
        elif self.list.count():
            last = self.list.itemWidget(self.list.item(self.list.count() - 1))
            last.setProperty("last", True)
            _repolish(last)
        self.list.setVisible(bool(self.list.count()))
        self.list.setUpdatesEnabled(True)
        QTimer.singleShot(0, lambda: self.list.verticalScrollBar().setValue(scroll))

    def _add_row(self, widget: QWidget, data: dict | None = None) -> None:
        item = QListWidgetItem()
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        item.setData(Qt.ItemDataRole.UserRole, data)
        widget.adjustSize()
        item.setSizeHint(QSize(0, max(widget.sizeHint().height(), 76)))
        self.list.addItem(item)
        self.list.setItemWidget(item, widget)


# home page ---------------------------------------------------------------

def clear_layout(layout) -> None:
    """Empties a layout, along with the widgets in layouts nested inside it: taking those layouts out
    alone would leave their widgets on screen, under whatever is built next."""
    while layout.count():
        item = layout.takeAt(0)
        if item.widget():
            item.widget().hide()
            item.widget().deleteLater()
        elif item.layout():
            clear_layout(item.layout())
            item.layout().deleteLater()


class Pressable(QFrame):
    """Shows a press the moment it lands and acts on release, so dragging off cancels it."""

    def activate(self) -> None:
        self.on_click()

    def show_pressed(self, pressed: bool) -> None:
        if bool(self.property("pressed")) != pressed:
            self.setProperty("pressed", pressed)
            _repolish(self)

    held = False

    def mousePressEvent(self, event) -> None:
        self.held = True
        self.show_pressed(True)

    def mouseMoveEvent(self, event) -> None:
        if self.held:       # macOS sends moves with no button down too: those are only a hover
            self.show_pressed(self.rect().contains(event.position().toPoint()))

    def mouseReleaseEvent(self, event) -> None:
        held, self.held = self.held, False
        self.show_pressed(False)
        if held and self.rect().contains(event.position().toPoint()):
            self.activate()


class HomeRow(Pressable):
    """A row in one of the home page's groups; clicking it opens the game."""

    def __init__(self, pixmap: QPixmap, title: str, sub: str, tail: str, on_click, rare: bool = False,
                 last: bool = False):
        super().__init__()
        self.setObjectName("HomeRow")
        self.setProperty("last", last)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.on_click = on_click
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 9, 14, 9)
        lay.setSpacing(12)
        icon = QLabel()
        icon.setFixedSize(40, 40)
        icon.setPixmap(pixmap)
        lay.addWidget(icon)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        name = Elided(title)
        name.setObjectName("HomeRowTitle")
        below = Elided(sub)
        below.setObjectName("AchDesc")
        texts.addWidget(name)
        texts.addWidget(below)
        lay.addLayout(texts, 1)
        if tail:
            end = QLabel(tail)
            end.setObjectName("AchPct")
            end.setProperty("rare", rare)
            lay.addWidget(end, 0, Qt.AlignmentFlag.AlignVCenter)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        paint_separator(self, 14 + 40 + 12)


class GameCard(Pressable):
    """A game's artwork, for the row of what you've been playing."""
    WIDTH, WIDEST = 208, 300

    def __init__(self, game: dict, running: bool, on_click):
        super().__init__()
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.on_click = on_click
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        self.art = QLabel()
        self._source = QPixmap(cached_icon(game["appid"], game["art"]) or "")
        if self._source.isNull():
            self._source = letter_pixmap(game["name"], self.WIDTH)
        self.set_width(self.WIDTH)
        lay.addWidget(self.art)
        lay.addSpacing(5)
        name = Elided(game["name"])
        name.setObjectName("HomeRowTitle")
        lay.addWidget(name)
        sub = Elided("Playing now" if running else fmt_day(game["last"]))
        sub.setObjectName("Running" if running else "AchDesc")
        lay.addWidget(sub)

    def set_width(self, width: int) -> None:
        if self.width() == width and self.art.width() == width:
            return
        height = round(width * 215 / 460)       # the shape of Steam's header artwork
        self.setFixedWidth(width)
        self.art.setFixedSize(width, height)
        self._picture = fit(self._source, width, height, 12)
        self._dimmed = None
        self.art.setPixmap(self._picture)

    def show_pressed(self, pressed: bool) -> None:
        # Artwork fills the card, so a background wouldn't show. A QGraphicsOpacityEffect here crashed
        # inside PySide while the home page rebuilt its cards as a game started.
        if pressed and self._dimmed is None:
            self._dimmed = QPixmap(self._picture.size())
            self._dimmed.setDevicePixelRatio(self._picture.devicePixelRatio())
            self._dimmed.fill(Qt.GlobalColor.transparent)
            painter = QPainter(self._dimmed)
            painter.setOpacity(0.7)
            painter.drawPixmap(0, 0, self._picture)
            painter.end()
        self.art.setPixmap(self._dimmed if pressed else self._picture)


class HomeView(QScrollArea):
    """Where the library stands, and what happened lately."""
    TWO_COLUMNS_FROM = 760

    def __init__(self, window: "MainWindow"):
        super().__init__()
        self.win = window
        self._sig = None
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        follow_fingers(self)
        page = QWidget()
        self.setWidget(page)
        self.root = QVBoxLayout(page)
        self.root.setContentsMargins(28, 24, 28, 28)
        self.root.setSpacing(0)
        self._asked: set = set()
        self.cards: list = []
        self.columns: QGridLayout | None = None
        self.groups: list = []

    def _section(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("HomeSection")
        return label

    def _group(self, rows: list) -> QFrame:
        card = QFrame()
        card.setObjectName("Tiles")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(0)
        for row in rows:
            lay.addWidget(row)
        return card

    def _trophy_rows(self, trophies: list, tail) -> list:
        rows = []
        for i, t in enumerate(trophies):
            icon = rounded(load_pixmap(cached_icon(t["appid"], t["icon"]), 40), 9)
            text, rare = tail(t)
            rows.append(HomeRow(icon, t["name"], t["game"], text, lambda a=t["appid"]: self.win.open_game(a), rare,
                                i == len(trophies) - 1))
        return rows

    def refresh(self) -> None:
        data = overview.collect(self.win.db)
        icons = tuple(bool(cached_icon(t["appid"], t["icon"])) for t in data["recent"] + data["rare"])
        art = tuple(bool(cached_icon(g["appid"], g["art"])) for g in data["continue"] + data["almost"])
        sig = (repr(data), icons, art, tuple(sorted(self.win.running)), P["scheme"])
        if sig == self._sig:
            return
        # A game's icons normally arrive when it is opened; these rows show them before that.
        for t in data["recent"] + data["rare"]:
            if t["appid"] not in self._asked and not cached_icon(t["appid"], t["icon"]):
                self._asked.add(t["appid"])
                self.win.worker.request("icons", t["appid"])
        self._sig = sig
        scroll = self.verticalScrollBar().value()
        clear_layout(self.root)
        self.cards, self.groups, self.columns = [], [], None

        title = QLabel("Home")
        title.setObjectName("GameTitle")
        self.root.addWidget(title)
        self.root.addSpacing(14)
        s = data["stats"]
        tiles = QFrame()
        tiles.setObjectName("Tiles")
        tile_lay = QHBoxLayout(tiles)
        tile_lay.setContentsMargins(18, 13, 16, 13)
        tile_lay.setSpacing(18)
        figures = [(f"{s['unlocked']:,}", f"of {s['total']:,} achievements"),
                   (f"{s['seconds'] // 3600:,} h", "Time played"),
                   (f"{s['games']:,}", "Games"),
                   (f"{s['perfect']:,}", "Completed")]
        if s["platinums"]:
            figures.append((f"{s['platinums']:,}", "Platinums"))
        for i, (value, label) in enumerate(figures):
            if i:
                tile_lay.addWidget(tile_rule())
            stat = Stat(label)
            stat.value.setText(value)
            tile_lay.addWidget(stat, 1)
        ring = Ring()
        ring.set(s["unlocked"], s["total"])
        tile_lay.addWidget(ring, 0, Qt.AlignmentFlag.AlignVCenter)
        self.root.addWidget(tiles)

        if data["continue"]:
            self.root.addSpacing(26)
            self.root.addWidget(self._section("Keep playing"))
            self.root.addSpacing(10)
            line = QHBoxLayout()
            line.setSpacing(12)
            for game in data["continue"]:
                card = GameCard(game, game["appid"] in self.win.running,
                                lambda a=game["appid"]: self.win.open_game(a))
                self.cards.append(card)
                line.addWidget(card)
            line.addStretch(1)
            self.root.addLayout(line)

        recent = self._trophy_rows(data["recent"], lambda t: (fmt_day(t["at"]), False))
        almost = []
        for i, g in enumerate(data["almost"]):
            left = g["total"] - g["unlocked"]
            almost.append(HomeRow(game_thumbnail(g["appid"], {"header_url": g["art"], "name": g["name"]}), g["name"],
                                  f"{g['unlocked']} of {g['total']}", f"{left} left",
                                  lambda a=g["appid"]: self.win.open_game(a), False, i == len(data["almost"]) - 1))
        rare = self._trophy_rows(data["rare"], lambda t: (f"{t['pct']:.1f}%", True))
        for name, rows in (("Recently unlocked", recent), ("Almost there", almost), ("Your rarest", rare)):
            if rows:
                holder = QWidget()
                inner = QVBoxLayout(holder)
                inner.setContentsMargins(0, 0, 0, 0)
                inner.setSpacing(10)
                inner.addWidget(self._section(name))
                inner.addWidget(self._group(rows))
                inner.addStretch(1)
                self.groups.append(holder)
        self.root.addSpacing(26)
        self.columns = QGridLayout()
        self.columns.setHorizontalSpacing(16)
        self.columns.setVerticalSpacing(24)
        self.root.addLayout(self.columns)
        self.root.addStretch(1)
        self._arrange(force=True)
        QTimer.singleShot(0, lambda: self.verticalScrollBar().setValue(scroll))

    def _arrange(self, force: bool = False) -> None:
        width = self.viewport().width() - 56
        if self.cards:      # as many as fit, sharing the whole width between them
            count = max(1, min(len(self.cards), (width + 12) // (GameCard.WIDTH + 12)))
            each = max(GameCard.WIDTH, min(GameCard.WIDEST, (width - 12 * (count - 1)) // count))
            for i, card in enumerate(self.cards):
                card.setVisible(i < count)
                if i < count:
                    card.set_width(each)
        if self.columns is None:
            return
        two = width >= self.TWO_COLUMNS_FROM
        if not force and getattr(self, "_two", None) == two:
            return
        self._two = two
        for holder in self.groups:
            self.columns.removeWidget(holder)
        if two and len(self.groups) > 1:
            # The first group on the left, the others stacked on the right.
            self.columns.addWidget(self.groups[0], 0, 0, max(len(self.groups) - 1, 1), 1)
            for row, holder in enumerate(self.groups[1:]):
                self.columns.addWidget(holder, row, 1)
            self.columns.setColumnStretch(0, 1)
            self.columns.setColumnStretch(1, 1)
        else:
            for row, holder in enumerate(self.groups):
                self.columns.addWidget(holder, row, 0)
            self.columns.setColumnStretch(0, 1)
            self.columns.setColumnStretch(1, 0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._arrange()


# achievement review ------------------------------------------------------

def _repolish(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def _tag(text: str, kind: str) -> QLabel:
    tag = QLabel(text)
    tag.setObjectName("Tag")
    tag.setProperty("kind", kind)
    return tag


class ReviewRow(Pressable):
    """One locked achievement with a checkbox; clicking anywhere on the row toggles it."""

    def __init__(self, appid: int, a: dict, found: str | None = None):
        super().__init__()
        self.name = a["name"]
        self.found = found
        self.search_text = f"{a.get('display_name') or ''} {a.get('description') or ''}".lower()
        self.setObjectName("ReviewRow")
        self.setProperty("checked", False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 14, 8)
        lay.setSpacing(12)
        self.check = QCheckBox()
        self.check.toggled.connect(self._toggled)
        lay.addWidget(self.check)
        icon = QLabel()
        icon.setFixedSize(48, 48)
        gray = cached_icon(appid, a.get("icon_gray") or "")
        icon.setPixmap(load_pixmap(gray or cached_icon(appid, a.get("icon") or ""), 48, gray=not gray))
        lay.addWidget(icon)

        texts = QVBoxLayout()
        texts.setSpacing(3)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        name = QLabel(a.get("display_name") or a["name"])
        name.setObjectName("AchName")
        title_row.addWidget(name)
        pct = a.get("global_pct")
        if a.get("hidden"):
            title_row.addWidget(_tag("HIDDEN", "hidden"))
        if pct is not None and pct < RARE_PCT:
            title_row.addWidget(_tag("RARE", "rare"))
        title_row.addStretch(1)
        texts.addLayout(title_row)
        desc = QLabel(a.get("description") or ("Hidden achievement - Steam doesn't publish its description"
                                               if a.get("hidden") else ""))
        desc.setObjectName("AchDesc")
        desc.setWordWrap(True)
        texts.addWidget(desc)
        if found:
            hit = QLabel(found if found.startswith("Seen on screen") else f"Found in your save: {found}")
            hit.setObjectName("Found")
            hit.setWordWrap(True)
            texts.addWidget(hit)
        lay.addLayout(texts, 1)

        if pct is not None:
            label = QLabel(f"{pct:.1f}%")
            label.setObjectName("AchPct")
            label.setProperty("rare", pct < RARE_PCT)
            label.setToolTip("Share of Steam players who have this achievement")
            lay.addWidget(label)

    def _toggled(self, checked: bool) -> None:
        self.setProperty("checked", checked)
        _repolish(self)

    def activate(self) -> None:
        self.check.toggle()


class _UpdateCheck(QThread):
    """Asking the server what's new can take a while on a slow connection; keep the window alive."""
    done = Signal(object)

    def __init__(self, folder, parent=None):
        super().__init__(parent)
        self.folder = folder

    def run(self) -> None:
        self.done.emit(updater.check(self.folder))


class UpdateDialog(QDialog):
    """Check for a newer AchTrack and install it - what `git pull && install.sh` does by hand."""

    def __init__(self, win: "MainWindow"):
        super().__init__(win)
        self.win = win
        self.folder = updater.source_dir()
        self.proc: QProcess | None = None
        self.output: list = []
        self.setWindowTitle("Updates")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 16)
        lay.setSpacing(12)

        self.title = QLabel("Checking for updates…")
        self.title.setObjectName("PageTitle")
        lay.addWidget(self.title)
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(self.detail)
        self.progress = QLabel("")
        self.progress.setObjectName("Hint")
        self.progress.setWordWrap(True)
        self.progress.hide()
        lay.addWidget(self.progress)

        row = QHBoxLayout()
        self.again = QPushButton("Check again")
        self.again.clicked.connect(self.check)
        row.addWidget(self.again)
        row.addStretch(1)
        self.install = QPushButton("Install update")
        self.install.setObjectName("Primary")
        self.install.clicked.connect(self.start_install)
        self.install.hide()
        row.addWidget(self.install)
        self.restart = QPushButton("Restart AchTrack")
        self.restart.setObjectName("Primary")
        self.restart.clicked.connect(self.do_restart)
        self.restart.hide()
        row.addWidget(self.restart)
        lay.addLayout(row)
        self.check()

    def _say(self, title: str, detail: str = "") -> None:
        self.title.setText(title)
        self.detail.setText(detail)
        self.detail.setVisible(bool(detail))
        self.adjustSize()

    def check(self) -> None:
        self.install.hide()
        self.restart.hide()
        self.progress.hide()
        trouble = updater.problem(self.folder)
        if trouble:
            self._say("Can't check for updates", trouble)
            return
        self.again.setEnabled(False)
        self._say("Checking for updates…")
        self._check = _UpdateCheck(self.folder, self)
        self._check.done.connect(self.checked)
        self._check.start()

    def checked(self, status: dict) -> None:
        self.again.setEnabled(True)
        if status["error"]:
            self._say("Couldn't check for updates", status["error"])
        elif not status["behind"]:
            self._say("AchTrack is up to date", f"You have the latest version ({status['current']}).")
        else:
            shown = "".join(f"<li>{c}</li>" for c in status["changes"][:8])
            more = len(status["changes"]) - 8
            extra = f"<p>…and {more} more.</p>" if more > 0 else ""
            count = status["behind"]
            self._say(f"{count} update{'s' if count != 1 else ''} available",
                      f"<ul style='margin-left:-18px'>{shown}</ul>{extra}")
            self.install.show()

    def start_install(self) -> None:
        self.install.hide()
        self.again.setEnabled(False)
        self.output = []
        self._say("Installing the update…", "This takes a minute. You can keep using AchTrack meanwhile.")
        self.progress.setText("Starting…")
        self.progress.show()
        command = updater.update_command(self.folder)
        self.proc = QProcess(self)
        self.proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.finished.connect(self.installed)
        self.proc.errorOccurred.connect(lambda _e: self.installed(1))
        self.proc.start(command[0], command[1:])

    def _read(self) -> None:
        text = bytes(self.proc.readAllStandardOutput()).decode("utf-8", "replace")
        self.output += [line.strip() for line in text.splitlines() if line.strip()]
        if self.output:
            self.progress.setText(self.output[-1][:160])

    def installed(self, code: int, *_args) -> None:
        if self.proc is None:
            return
        self.proc = None
        self.again.setEnabled(True)
        if code == 0:
            self.progress.hide()
            self._say("Update installed", "Restart AchTrack to start using it. Tracking picks up where it left off.")
            self.restart.show()
        else:
            self._say("The update didn't install",
                      "Nothing was changed that stops the current version working. The last thing it said:")
            self.progress.setText("\n".join(self.output[-4:]) or "The installer gave no output.")
            self.progress.show()

    def do_restart(self) -> None:
        subprocess.Popen(updater.relaunch_command(), start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.win.quit_app()

    def closeEvent(self, event) -> None:
        if self.proc is not None:          # let a running install finish; just hide the window
            event.ignore()
            self.hide()
            return
        super().closeEvent(event)


def fmt_size(count: int) -> str:
    return f"{count / 1024:.0f} KB" if count < 1024 * 1024 else f"{count / 1024 / 1024:.1f} MB"


class RestoreSavesDialog(QDialog):
    """Pick a backup of a game's saves - from this machine or another - and put it in place."""

    def __init__(self, win: "MainWindow", appid: int):
        super().__init__(win)
        self.win = win
        self.appid = appid
        game = win.db.game(appid)
        self.name = (game["name"] if game is not None else "") or f"App {appid}"
        self.setWindowTitle(f"Restore saves - {self.name}")
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 16)
        lay.setSpacing(12)
        title = QLabel(f"Restore saves for {self.name}")
        title.setObjectName("PageTitle")
        title.setWordWrap(True)
        lay.addWidget(title)
        self.hint = QLabel("")
        self.hint.setObjectName("Hint")
        self.hint.setWordWrap(True)
        lay.addWidget(self.hint)
        self.list = QListWidget()
        follow_fingers(self.list)
        self.list.setMinimumHeight(190)
        self.list.setStyleSheet(
            f"QListWidget {{ background: {P['field']}; border: 1px solid {P['hair']}; border-radius: 10px;"
            f" padding: 4px; outline: 0; }}"
            f"QListWidget::item {{ padding: 9px 10px; border-radius: 7px; color: {P['text2']}; }}"
            f"QListWidget::item:selected {{ background: {P['sel']}; color: {P['text']}; }}"
            f"QListWidget::item:disabled {{ color: {P['muted']}; }}")
        self.list.itemSelectionChanged.connect(self._selected)
        lay.addWidget(self.list, 1)
        row = QHBoxLayout()
        refresh = QPushButton("Look again")
        refresh.clicked.connect(self.load)
        row.addWidget(refresh)
        row.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        row.addWidget(close)
        self.go = QPushButton("Restore")
        self.go.setObjectName("Primary")
        self.go.clicked.connect(self.restore)
        row.addWidget(self.go)
        lay.addLayout(row)
        self.load()

    def load(self) -> None:
        self.list.clear()
        mine = (self.win.db.get_meta("device") or {}).get("id", "")
        found = savesync.backups(self.win.cfg, BACKUP_DIR, self.appid, self.win.db)
        for entry in found:
            if entry["pending"]:
                item = QListWidgetItem(f"{entry['name']}  ·  still downloading from iCloud")
                item.setFlags(Qt.ItemFlag.NoItemFlags)
            else:
                who = "This machine" if entry["device"] == mine else (entry["device_name"] or "Another machine")
                made = datetime.fromtimestamp(entry["created"])
                when = f"{made.day} {made:%b %Y, %H:%M}"
                note = f"  ·  {entry['note']}" if entry["note"] else ""
                item = QListWidgetItem(f"{who}  ·  {when}  ·  {entry['files']} files, {fmt_size(entry['bytes'])}{note}")
                item.setData(Qt.ItemDataRole.UserRole, entry["path"])
            self.list.addItem(item)
        usable = [i for i in range(self.list.count()) if self.list.item(i).data(Qt.ItemDataRole.UserRole)]
        if usable:
            self.list.setCurrentRow(usable[0])
            self.hint.setText("Newest first. The saves on this machine are backed up before anything is "
                              "replaced, so a restore can be taken back from this same list.")
        elif found:
            self.hint.setText("A backup exists but hasn't finished downloading. Give it a moment and look again.")
        else:
            where = "the folder your devices share" if self.win.cfg.sync_dir.strip() else "this machine"
            self.hint.setText(f"No backups of this game in {where} yet. On the machine that has the saves, "
                              f"right-click the game and choose Back up saves - or just play it there, "
                              f"since a backup is made each time you stop.")
        self._selected()

    def _selected(self) -> None:
        item = self.list.currentItem()
        self.go.setEnabled(bool(item is not None and item.data(Qt.ItemDataRole.UserRole)))

    def restore(self) -> None:
        item = self.list.currentItem()
        if item is None or not item.data(Qt.ItemDataRole.UserRole):
            return
        self.go.setEnabled(False)
        self.hint.setText("Restoring…")
        self.win.worker.request("saves_restore", self.appid, item.data(Qt.ItemDataRole.UserRole))

    def finished_restore(self, status: dict) -> None:
        if status["error"]:
            self.hint.setText(f"<b>Not restored:</b> {status['error']}.")
            self._selected()
            return
        done = status["done"][0]
        kept = " Your previous saves were backed up first and are in this list." if done["safety"] else ""
        self.load()
        self.hint.setText(f"<b>Restored {done['files']} files</b> from {done['from'] or 'the backup'}.{kept}")


class ReadersDialog(QDialog):
    """Save readers: what is installed, adding one from a file, removing one, making a kit."""

    def __init__(self, win: "MainWindow"):
        super().__init__(win)
        self.win = win
        self.setWindowTitle("Save readers")
        self.setMinimumWidth(600)
        self.setAcceptDrops(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 16)
        lay.setSpacing(12)
        title = QLabel("Save readers")
        title.setObjectName("PageTitle")
        lay.addWidget(title)
        hint = QLabel("A reader teaches AchTrack one game's save format, so achievements can unlock from the "
                      "save when the game itself records nothing. Only the ones you install are used. To get "
                      "one, make a kit for the game, give it to an AI assistant, and install the file it "
                      "writes - here, or by dropping it on this window.")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        self.list = QListWidget()
        follow_fingers(self.list)
        self.list.setMinimumHeight(170)
        self.list.setStyleSheet(
            f"QListWidget {{ background: {P['field']}; border: 1px solid {P['hair']}; border-radius: 10px;"
            f" padding: 4px; outline: 0; }}"
            f"QListWidget::item {{ padding: 9px 10px; border-radius: 7px; color: {P['text2']}; }}"
            f"QListWidget::item:selected {{ background: {P['sel']}; color: {P['text']}; }}")
        self.list.itemSelectionChanged.connect(self._selected)
        lay.addWidget(self.list, 1)
        self.result = QLabel("")
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.result.hide()
        lay.addWidget(self.result)
        row = QHBoxLayout()
        kit = QPushButton("Make a kit for a game…")
        kit.clicked.connect(self.make_kit)
        row.addWidget(kit)
        self.remove = QPushButton("Remove")
        self.remove.clicked.connect(self.remove_selected)
        row.addWidget(self.remove)
        self.enable = QPushButton("Install this one")
        self.enable.clicked.connect(lambda: self.install(str(self._current()[1].path)))
        row.addWidget(self.enable)
        row.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        row.addWidget(close)
        add = QPushButton("Install from a file…")
        add.setObjectName("Primary")
        add.clicked.connect(self.pick_file)
        row.addWidget(add)
        lay.addLayout(row)
        self.load()

    def load(self) -> None:
        self.list.clear()
        self.rows = [("installed", r) for r in readers.installed()] + [("available", r) for r in readers.available()]
        for kind, reader in self.rows:
            ability = "unlocks from its own rules" if reader.has_rules else "can only suggest"
            if kind == "installed":
                self.list.addItem(f"{reader.name}  ·  installed  ·  {ability}")
            else:
                item = QListWidgetItem(f"{reader.name}  ·  comes with AchTrack, not installed  ·  {ability}")
                item.setForeground(QColor(P["muted"]))
                self.list.addItem(item)
        if not self.rows:
            item = QListWidgetItem("No readers yet.")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.list.addItem(item)
        self._selected()

    def _current(self) -> tuple:
        row = self.list.currentRow()
        return self.rows[row] if 0 <= row < len(self.rows) else ("", None)

    def _selected(self) -> None:
        kind, _reader = self._current()
        self.remove.setEnabled(kind == "installed")
        self.enable.setVisible(kind == "available")

    def _say(self, text: str) -> None:
        self.result.setText(text)
        self.result.show()
        self.adjustSize()

    def pick_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose the save reader", os.path.expanduser("~/Downloads"),
                                              "Python files (*.py)")
        if path:
            self.install(path)

    def install(self, path: str) -> None:
        try:
            reader = readers.Reader(readers.install(path))
        except (readers.ReaderProblem, OSError, UnicodeError) as e:
            problems = "".join(f"<li>{line}</li>" for line in str(e).replace("; ", "\n").split("\n") if line.strip())
            self._say(f"<b>This reader can't be installed.</b> Copy this back to whoever wrote it and ask for a "
                      f"corrected file:<ul style='margin-left:-18px'>{problems}</ul>")
            return
        decoded, earned = 0, set()
        for row in self.win.db.save_files():
            if os.path.basename(row["path"]).lower() == "user.reg" or not os.path.isfile(row["path"]):
                continue
            try:
                with open(row["path"], "rb") as handle:
                    data = handle.read()
                if not reader.can_read(os.path.basename(row["path"]), data):
                    continue
                rulings = reader.rules(reader.read(os.path.basename(row["path"]), data)) or {}
            except (readers.ReaderProblem, OSError):
                continue
            decoded += 1
            earned |= {name for name, value in rulings.items() if value is True}
        self.win.worker.request("readers")
        self.load()
        if not decoded:
            understood = "It didn't recognise any save file AchTrack knows about yet - play the game once and it will be tried again."
        else:
            understood = f"It decoded {decoded} save file{'s' if decoded != 1 else ''}"
            understood += (f" and finds {len(earned)} achievement{'s' if len(earned) != 1 else ''} already earned - "
                           f"look in that game's review." if earned else ".")
        limits = "" if reader.has_rules else " It has no rules of its own, so it can only suggest achievements, never unlock them."
        self._say(f"<b>Installed the reader for {reader.name}.</b> {understood}{limits}")

    def remove_selected(self) -> None:
        kind, reader = self._current()
        if kind != "installed":
            return
        try:
            readers.remove(reader)
        except readers.ReaderProblem as e:
            self._say(f"Couldn't remove it: {e}.")
            return
        self.load()
        self._say(f"Removed the reader for {reader.name}. Achievements it already unlocked stay unlocked.")

    def make_kit(self) -> None:
        games = {}
        for row in self.win.db.save_files():
            if not row["readable"] and os.path.basename(row["path"]).lower() != "user.reg":
                game = self.win.db.game(row["appid"])
                if game is not None:
                    games[game["name"] or f"App {row['appid']}"] = row["appid"]
        if not games:
            self._say("No game has a save AchTrack can't read at the moment, so there is nothing to make a kit for.")
            return
        name, ok = QInputDialog.getItem(self, APP_NAME, "Make a kit for which game?", sorted(games), 0, False)
        if ok and name:
            self.win.make_reader_kit(games[name])

    def dragEnterEvent(self, event) -> None:
        if any(url.toLocalFile().lower().endswith(".py") for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        for url in event.mimeData().urls():
            if url.toLocalFile().lower().endswith(".py"):
                self.install(url.toLocalFile())
                break


class ShareDialog(QDialog):
    """Builds the page you send to friends - as a file, or as a link."""

    def __init__(self, win: "MainWindow"):
        super().__init__(win)
        self.win = win
        self.setWindowTitle("Share my statistics")
        self.resize(560, 0)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 16)
        lay.setSpacing(12)

        title = QLabel("Share my statistics")
        title.setObjectName("PageTitle")
        lay.addWidget(title)
        blurb = QLabel("One page with your totals, rarest finds, most played games and recent "
                       "unlocks. Send it as a file and it opens by itself, or publish it and send "
                       "the link. It carries no account details and no list of your achievements.")
        blurb.setObjectName("Hint")
        blurb.setWordWrap(True)
        lay.addWidget(blurb)

        form = QFormLayout()
        form.setHorizontalSpacing(14)
        self.name = QLineEdit(win.cfg.share_name)
        self.name.setPlaceholderText("Shown on the page, e.g. your name or handle")
        form.addRow("Name", self.name)
        lay.addLayout(form)

        self.result = QLabel("")
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.result.setOpenExternalLinks(True)
        self.result.hide()
        lay.addWidget(self.result)

        row = QHBoxLayout()
        self.show_file = QPushButton("Show the file")
        self.show_file.clicked.connect(self._reveal)
        self.show_file.hide()
        self.copy = QPushButton("Copy the link")
        self.copy.clicked.connect(self._copy)
        self.copy.hide()
        row.addWidget(self.show_file)
        row.addWidget(self.copy)
        row.addStretch(1)
        self.make_file = QPushButton("Build the file")
        self.make_file.clicked.connect(lambda: self._build(False))
        row.addWidget(self.make_file)
        self.make_link = QPushButton("Publish a link")
        self.make_link.setObjectName("Primary")
        self.make_link.clicked.connect(lambda: self._build(True))
        # Kept enabled even with no token: a button that does nothing when clicked reads as broken.
        row.addWidget(self.make_link)
        lay.addLayout(row)
        self._page = ""
        self._url = ""

    def _build(self, publish: bool) -> None:
        self.win.cfg.share_name = self.name.text().strip()
        self.win.cfg.save()
        if publish and not self.win.cfg.vercel_token.strip():
            self.result.setText("There's no Vercel token on this machine yet, so there's nowhere to "
                                "publish to. Add one in Settings → Backup & phone — or use "
                                "<b>Build the file</b> and send that instead; it needs nothing.")
            self.result.show()
            self.adjustSize()
            return
        for button in (self.make_file, self.make_link):
            button.setEnabled(False)
        self.result.setText("Building…" if not publish else "Building and publishing…")
        self.result.show()
        self.win.worker.request("share", self.name.text().strip(), publish)

    def finished_build(self, status: dict) -> None:
        self.make_file.setEnabled(True)
        self.make_link.setEnabled(True)
        self._page, self._url = status.get("page", ""), status.get("url", "")
        lines = []
        if self._url:
            link = f'<a href="{self._url}" style="color:{P['text']}">{self._url}</a>'
            lines.append(f"Anyone with this link can see it:<br>{link}")
        if self._page:
            size = os.path.getsize(self._page) / 1024 if os.path.exists(self._page) else 0
            lines.append(f"Saved as a {size:.0f} KB file you can send: {self._page}")
        if status.get("error"):
            lines.append(f"<b>{status['error']}</b>")
        self.result.setText("<br><br>".join(lines) or "Nothing came back.")
        self.result.show()
        self.show_file.setVisible(bool(self._page))
        self.copy.setVisible(bool(self._url))

    def _reveal(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(self._page)))

    def _copy(self) -> None:
        QApplication.clipboard().setText(self._url)
        self.copy.setText("Copied")


class ReviewDialog(QDialog):
    """'Did you earn any of these?' - for games whose crack doesn't record achievements."""

    def __init__(self, win: "MainWindow", appid: int, session_seconds: int = 0):
        super().__init__(win)
        self.win = win
        self.appid = appid
        db = win.db
        game = db.game(appid)
        name = game["name"] or f"App {appid}"
        total_seconds = game["playtime"] + game["steam_playtime"]
        self.setWindowTitle(f"Review achievements - {name}")
        self.resize(760, 760)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 14)
        lay.setSpacing(10)

        title = QLabel("Did you earn any of these?")
        title.setStyleSheet("color: white; font-size: 22px; font-weight: 700; letter-spacing: -0.3px;")
        lay.addWidget(title)
        parts = [name]
        if session_seconds:
            parts.append(f"played {fmt_playtime(session_seconds)} this session")
        parts.append(f"{fmt_playtime(total_seconds)} total")
        sub = QLabel("  ·  ".join(parts))
        sub.setObjectName("Muted")
        lay.addWidget(sub)
        self.suggested = db.suggestions(appid)
        hint = QLabel(("Ticked ones were spotted in your save file or on screen - untick any you didn't earn. "
                       if self.suggested
                       else "") +
                      "Tick the ones you've done. The rest is sorted by how likely you are to have each one, based on "
                      "how many Steam players have it and how long you've played. Hidden achievements are included.")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        self.search = SearchField("Search achievements")
        self.search.textChanged.connect(self._filter)
        lay.addWidget(self.search)

        self.list = QListWidget()
        follow_fingers(self.list)
        self.list.setObjectName("AchList")
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setSpacing(2)
        lay.addWidget(self.list, 1)
        hours = total_seconds / 3600
        locked = [a for a in db.achievements(appid) if not a.get("unlocked_at")]
        locked.sort(key=lambda a: (a["name"] not in self.suggested, -likelihood(a, hours)))
        self.rows = []
        for a in locked:
            row = ReviewRow(appid, a, self.suggested.get(a["name"]))
            row.check.setChecked(a["name"] in self.suggested)
            row.check.toggled.connect(self._update_count)
            item = QListWidgetItem()
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            row.adjustSize()
            item.setSizeHint(QSize(0, max(row.sizeHint().height(), 66)))
            self.list.addItem(item)
            self.list.setItemWidget(item, row)
            self.rows.append((item, row))

        bottom = QHBoxLayout()
        self.dont_ask = QCheckBox("Don't ask after sessions of this game")
        self.dont_ask.setChecked(game["review"] == 0)
        bottom.addWidget(self.dont_ask)
        bottom.addStretch(1)
        later = QPushButton("Not now")
        later.clicked.connect(self._close)
        bottom.addWidget(later)
        self.unlock = QPushButton()
        self.unlock.setObjectName("Primary")
        self.unlock.clicked.connect(self._unlock)
        bottom.addWidget(self.unlock)
        lay.addLayout(bottom)
        self._update_count()

    def _filter(self, text: str) -> None:
        query = text.strip().lower()
        for item, row in self.rows:
            item.setHidden(bool(query) and query not in row.search_text)

    def _checked(self) -> list:
        return [row.name for _item, row in self.rows if row.check.isChecked()]

    def _update_count(self, *_args) -> None:
        count = len(self._checked())
        self.unlock.setText(f"Unlock {count} achievement{'s' if count != 1 else ''}" if count else "Unlock")
        self.unlock.setEnabled(bool(count))

    def _save_preference(self) -> None:
        game = self.win.db.game(self.appid)
        if self.dont_ask.isChecked():
            self.win.db.update_game(self.appid, review=0)
        elif game["review"] == 0:
            self.win.db.update_game(self.appid, review=None)

    def _close(self) -> None:
        self._save_preference()
        self.reject()

    def _unlock(self) -> None:
        self._save_preference()
        checked = set(self._checked())
        db = self.win.db
        for _item, row in self.rows:
            if row.found and row.name not in checked:
                # Unticked a save suggestion: don't suggest it from that field again.
                db.reject(self.appid, row.name, detection_key(row.found))
                db.drop_suggestion(self.appid, row.name)
        self.win.manual_unlock(self.appid, [n for n in self._checked()], int(time.time()),
                               notes={r.name: f"Confirmed from save: {r.found}" for _i, r in self.rows if r.found})
        self.accept()


class UnlockDateDialog(QDialog):
    def __init__(self, parent, title: str, ts: int | None = None):
        super().__init__(parent)
        self.setWindowTitle(title)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("When did you unlock it?"))
        self.when = QDateTimeEdit(QDateTime.fromSecsSinceEpoch(ts) if ts else QDateTime.currentDateTime())
        self.when.setCalendarPopup(True)
        self.when.setDisplayFormat("d MMM yyyy  h:mm AP")
        self.when.setMaximumDateTime(QDateTime.currentDateTime())
        lay.addWidget(self.when)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def timestamp(self) -> int:
        return int(self.when.dateTime().toSecsSinceEpoch())


# dialogs -----------------------------------------------------------------

class GameDialog(QDialog):
    def __init__(self, parent, db: Database, appid: int | None = None):
        super().__init__(parent)
        self.db = db
        self.setWindowTitle("Edit game" if appid else "Add a game")
        self.setMinimumWidth(560)
        game = db.game(appid) if appid else None
        lay = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(10)

        self.appid = QLineEdit(str(appid) if appid else "")
        self.appid.setPlaceholderText("e.g. 367520 or https://store.steampowered.com/app/367520/")
        self.appid.setEnabled(appid is None)
        form.addRow("Steam AppID", self.appid)

        folder_row = QHBoxLayout()
        self.folder = QLineEdit(game["game_dir"] or "" if game else "")
        self.folder.setPlaceholderText("Folder containing the game (optional)")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._pick_folder)
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)
        form.addRow("Game folder", folder_row)

        exe_row = QHBoxLayout()
        self.exe = QLineEdit(game["exe_name"] or "" if game else "")
        self.exe.setPlaceholderText("Game.exe  (separate several with ;)")
        browse_exe = QPushButton("Browse…")
        browse_exe.clicked.connect(self._pick_exe)
        exe_row.addWidget(self.exe, 1)
        exe_row.addWidget(browse_exe)
        form.addRow("Executable", exe_row)
        lay.addLayout(form)

        hint = QLabel("Games with a steam_appid.txt or crack config are detected automatically when launched. "
                      "Set the executable if playtime isn't being tracked. You can also launch any game with "
                      "<code>ACHTRACK_APPID=&lt;appid&gt;</code> in its environment.")
        hint.setObjectName("Hint")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("Primary")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self.saved_appid: int | None = None

    def _pick_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Game folder", self.folder.text() or os.path.expanduser("~"))
        if path:
            self.folder.setText(path)
            self._autofill_appid(path)

    def _pick_exe(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Game executable", self.folder.text() or os.path.expanduser("~"))
        if path:
            self.exe.setText(os.path.basename(path))
            if not self.folder.text():
                self.folder.setText(os.path.dirname(path))
                self._autofill_appid(os.path.dirname(path))

    def _autofill_appid(self, folder: str) -> None:
        if self.appid.isEnabled() and not self.appid.text().strip():
            found = detect_appid_in_tree(folder)
            if found:
                self.appid.setText(str(found))

    def _save(self) -> None:
        appid = parse_appid(self.appid.text())
        if not appid:
            QMessageBox.warning(self, APP_NAME, "Enter the game's Steam AppID (the number in its store URL).")
            return
        self.db.ensure_game(appid)
        self.db.update_game(appid, hidden=0)
        self.db.x("UPDATE games SET exe_name = ?, game_dir = ? WHERE appid = ?",
                  (self.exe.text().strip() or None, self.folder.text().strip() or None, appid))
        self.saved_appid = appid
        self.accept()


class SettingsDialog(QDialog):
    """Grouped into tabs: one screen's worth of settings per topic."""

    def __init__(self, parent: "MainWindow"):
        super().__init__(parent)
        self.win = parent
        cfg = parent.cfg
        self.setWindowTitle(f"{APP_NAME} settings")
        self.setMinimumSize(660, 520)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 12)
        root.setSpacing(12)
        tabs = QTabWidget()
        root.addWidget(tabs, 1)

        # --- Accounts -------------------------------------------------------
        accounts = self._page(tabs, "Accounts")
        key_row = QHBoxLayout()
        self.key = QLineEdit(cfg.steam_api_key)
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("32-character key")
        get_key = QPushButton("Get a key")
        get_key.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://steamcommunity.com/dev/apikey")))
        key_row.addWidget(self.key, 1)
        key_row.addWidget(get_key)
        accounts.addRow("Steam Web API key", key_row)

        steam_row = QHBoxLayout()
        self.steam_id = QLineEdit(cfg.steam_id)
        detected = detect_steam_id()
        self.steam_id.setPlaceholderText(f"Detected: {detected}" if detected else "Profile URL or SteamID64")
        sync_now = QPushButton("Sync now")
        sync_now.clicked.connect(self._sync_now)
        steam_row.addWidget(self.steam_id, 1)
        steam_row.addWidget(sync_now)
        accounts.addRow("Steam account", steam_row)
        self.steam_sync = QCheckBox("Copy my Steam games, playtime and achievements into my library")
        self.steam_sync.setChecked(cfg.steam_sync)
        accounts.addRow("", self.steam_sync)
        self.sync_status = self._status(accounts, steam_sync_text(parent.db.get_meta("steam_sync")))

        psn_row = QHBoxLayout()
        self.psn = QLineEdit(cfg.psn_npsso)
        self.psn.setEchoMode(QLineEdit.EchoMode.Password)
        self.psn.setPlaceholderText("NPSSO token from your browser")
        psn_help = QPushButton("Get one")
        psn_help.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://ca.account.sony.com/api/v1/ssocookie")))
        psn_now = QPushButton("Sync now")
        psn_now.clicked.connect(self._psn_now)
        psn_row.addWidget(self.psn, 1)
        psn_row.addWidget(psn_help)
        psn_row.addWidget(psn_now)
        accounts.addRow("PlayStation login", psn_row)
        self.psn_status = self._status(accounts, sync_text(parent.db.get_meta("psn_sync"), "trophies", "trophies"))
        self.psn_describe = QCheckBox("Describe hidden achievements from PlayStation trophy lists")
        self.psn_describe.setChecked(cfg.psn_describe_hidden)
        self.psn_describe.setToolTip("Steam never reveals what a hidden achievement asks for. PlayStation "
                                     "spells every trophy out, so the same game's trophy list can fill in "
                                     "the blanks.")
        accounts.addRow("", self.psn_describe)

        self.language = QComboBox()
        self.language.setEditable(True)
        self.language.addItems(LANGUAGES)
        self.language.setCurrentText(cfg.language)
        accounts.addRow("Achievement language", self.language)

        # --- Popups ---------------------------------------------------------
        popups = self._page(tabs, "Popups")
        self.style = QComboBox()
        self.style.addItem("AchTrack popup", "steam")
        self.style.addItem("Desktop notification", "system")
        self.style.addItem("Both", "both")
        self.style.addItem("Off", "none")
        self.style.setCurrentIndex(max(0, self.style.findData(cfg.popup_style)))
        popups.addRow("Unlock popups", self.style)
        self.corner = QComboBox()
        for corner in POPUP_CORNERS:
            self.corner.addItem(corner.replace("-", " ").capitalize(), corner)
        self.corner.setCurrentIndex(max(0, self.corner.findData(cfg.popup_corner)))
        popups.addRow("Position", self.corner)
        self.seconds = QDoubleSpinBox()
        self.seconds.setRange(2, 20)
        self.seconds.setSingleStep(0.5)
        self.seconds.setSuffix(" s")
        self.seconds.setValue(cfg.popup_seconds)
        popups.addRow("Duration", self.seconds)
        self.sound = QCheckBox("Play a sound when an achievement unlocks")
        self.sound.setChecked(cfg.sound)
        popups.addRow("", self.sound)
        self.session = QCheckBox("Show a “Now playing” popup when a game starts")
        self.session.setChecked(cfg.session_toast)
        popups.addRow("", self.session)
        self.sound_file = self._file_row(cfg.sound_file, "Default chime")
        popups.addRow("Custom sound", self.sound_file[0])
        self.rare_sound_file = self._file_row(cfg.rare_sound_file, "Default rare chime")
        popups.addRow("Custom rare sound", self.rare_sound_file[0])
        tests = QHBoxLayout()
        test = QPushButton("Test popup")
        test.clicked.connect(lambda: self._test(False))
        test_rare = QPushButton("Test rare popup")
        test_rare.clicked.connect(lambda: self._test(True))
        tests.addWidget(test)
        tests.addWidget(test_rare)
        tests.addStretch(1)
        popups.addRow("", tests)

        # --- Detection ------------------------------------------------------
        detect = self._page(tabs, "Detection")
        if not sys.platform.startswith("linux"):
            self._status(detect, f"Playtime tracking and crack watching need Linux. On this machine "
                                 f"{APP_NAME} keeps your library, edits achievements, and syncs Steam, "
                                 f"PlayStation and your other machines.")
        self.review = QCheckBox("After playing a game whose crack doesn't record achievements, ask what I earned")
        self.review.setChecked(cfg.session_review)
        detect.addRow("", self.review)
        self.saves = QCheckBox("Detect achievements from games' save files")
        self.saves.setChecked(cfg.save_detection)
        detect.addRow("", self.saves)
        self.dirs = QPlainTextEdit("\n".join(cfg.scan_dirs))
        self.dirs.setPlaceholderText("One folder per line - Wine prefixes, or folders that contain them")
        self.dirs.setFixedHeight(90)
        detect.addRow("Extra folders", self.dirs)
        self._status(detect, "Prefixes in ~/.wine, ~/Games (Lutris/Heroic), Bottles and Steam's compatdata are "
                             "found automatically.")

        # --- Appearance -----------------------------------------------------
        look = self._page(tabs, "Appearance")
        self.theme = QComboBox()
        self.theme.addItem("Match the system", "auto")
        self.theme.addItem("Graphite (dark)", "dark")
        self.theme.addItem("Porcelain (light)", "light")
        self.theme.setCurrentIndex(max(0, self.theme.findData(cfg.theme)))
        look.addRow("Theme", self.theme)
        self.font = QLineEdit(cfg.font_family)
        self.font.setPlaceholderText("Your desktop's font (e.g. Inter, Fira Sans, Noto Sans)")
        look.addRow("Font", self.font)
        self.x11 = QCheckBox("Use XWayland on Wayland so popups stay on top (restart to apply)")
        self.x11.setChecked(cfg.force_x11)
        look.addRow("", self.x11)
        self.autostart = QCheckBox(f"Start {APP_NAME} in the background when I log in")
        self.autostart.setChecked(desktop.autostart_enabled())
        look.addRow("", self.autostart)

        # --- Backup & phone --------------------------------------------------
        backup = self._page(tabs, "Backup && phone")
        backup_row = QHBoxLayout()
        self.backup_dir = QLineEdit(cfg.backup_dir)
        self.backup_dir.setPlaceholderText(str(BACKUP_DIR))
        pick_backup = QPushButton("Browse…")
        pick_backup.clicked.connect(lambda: self._pick_dir(self.backup_dir))
        backup_now = QPushButton("Back up now")
        backup_now.clicked.connect(lambda: self.win.worker.request("backup"))
        backup_row.addWidget(self.backup_dir, 1)
        backup_row.addWidget(pick_backup)
        backup_row.addWidget(backup_now)
        backup.addRow("Backup folder", backup_row)
        self.backup_daily = QCheckBox("Back up daily (database snapshot + readable JSON export)")
        self.backup_daily.setChecked(cfg.backup_daily)
        backup.addRow("", self.backup_daily)
        self.backup_status = self._status(backup, backup_text(parent.db.get_meta("backup")))

        self.passphrase = QLineEdit(cfg.export_passphrase)
        self.passphrase.setEchoMode(QLineEdit.EchoMode.Password)
        self.passphrase.setPlaceholderText("Passphrase that unlocks the page on your phone")
        backup.addRow("Phone page", self.passphrase)
        token_row = QHBoxLayout()
        self.vercel = QLineEdit(cfg.vercel_token)
        self.vercel.setEchoMode(QLineEdit.EchoMode.Password)
        self.vercel.setPlaceholderText("Vercel token (optional)")
        publish_now = QPushButton("Build && publish")
        publish_now.clicked.connect(self._publish_now)
        token_row.addWidget(self.vercel, 1)
        token_row.addWidget(publish_now)
        backup.addRow("Vercel token", token_row)
        self.vercel_team = QLineEdit(cfg.vercel_team)
        self.vercel_team.setPlaceholderText("Team id or slug (empty = your personal account)")
        backup.addRow("Vercel team", self.vercel_team)
        self.publish_command = QLineEdit(cfg.publish_command)
        self.publish_command.setPlaceholderText("Instead of Vercel, e.g. netlify deploy --dir {dir} --prod")
        backup.addRow("Publish command", self.publish_command)
        self.sync_command = QLineEdit(cfg.sync_command)
        self.sync_command.setPlaceholderText("After backups, e.g. rclone copy {dir} gdrive:AchTrack")
        backup.addRow("Sync command", self.sync_command)

        devices = self._page(tabs, "Devices")
        sync_row = QHBoxLayout()
        self.sync_dir = QLineEdit(cfg.sync_dir)
        self.sync_dir.setPlaceholderText("A folder both machines see (Dropbox, Drive, Syncthing…)")
        pick_sync = QPushButton("Browse…")
        pick_sync.clicked.connect(lambda: self._pick_dir(self.sync_dir))
        sync_now_btn = QPushButton("Sync now")
        sync_now_btn.clicked.connect(self._devices_now)
        sync_row.addWidget(self.sync_dir, 1)
        sync_row.addWidget(pick_sync)
        sync_row.addWidget(sync_now_btn)
        devices.addRow("Shared folder", sync_row)
        self.sync_pull = QLineEdit(cfg.sync_pull_command)
        self.sync_pull.setPlaceholderText("Optional, before merging, e.g. rclone copy icloud:AchTrack {dir}")
        devices.addRow("Fetch command", self.sync_pull)
        self.sync_push = QLineEdit(cfg.sync_push_command)
        self.sync_push.setPlaceholderText("Optional, after writing, e.g. rclone copy {dir} icloud:AchTrack")
        devices.addRow("Upload command", self.sync_push)
        self.saves_auto = QCheckBox("Back up a game's save files to this folder when I stop playing")
        self.saves_auto.setChecked(cfg.saves_auto_backup)
        self.saves_auto.setToolTip("So the other machine can pick up where you left off. Restoring is "
                                   "always something you ask for - right-click a game.")
        devices.addRow("", self.saves_auto)
        self.saves_offer = QCheckBox("When I press Play, offer a newer save from my other machine")
        self.saves_offer.setChecked(cfg.saves_offer_on_play)
        self.saves_offer.setToolTip("What is on this machine is backed up first, so you can always go back. "
                                    "Steam games are left to Steam Cloud.")
        devices.addRow("", self.saves_offer)
        self.device_status = self._status(devices, device_sync_text(parent.db.get_meta("sync")))
        self._status(devices, "Point every machine at the same folder. Unlocks from all of them are combined, "
                              "play time takes the highest per source, and anything you undo stays undone.")
        self.export_status = self._status(backup, export_text(parent.db.get_meta("export")), links=True)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("Primary")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._line_up(tabs)

    # --- helpers ------------------------------------------------------------

    @staticmethod
    def _page(tabs: QTabWidget, title: str) -> QFormLayout:
        page = QWidget()
        form = QFormLayout(page)
        form.setContentsMargins(18, 18, 18, 18)
        form.setSpacing(12)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        scroll = QScrollArea()
        follow_fingers(scroll)
        scroll.setWidget(page)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        tabs.addTab(scroll, title)
        return form

    @staticmethod
    def _line_up(tabs: QTabWidget) -> None:
        """Centres each label on its field; the form layout leaves them riding high."""
        for i in range(tabs.count()):
            form = tabs.widget(i).widget().layout()
            for row in range(form.rowCount()):
                item = form.itemAt(row, QFormLayout.ItemRole.LabelRole)
                if item is not None and item.widget() is not None and item.widget().text():
                    item.widget().setMinimumHeight(32)

    @staticmethod
    def _status(form: QFormLayout, text: str, links: bool = False) -> QLabel:
        label = QLabel(text)
        label.setObjectName("Hint")
        label.setWordWrap(True)
        label.setOpenExternalLinks(links)
        form.addRow("", label)
        return label

    def _file_row(self, value: str, placeholder: str):
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        edit = QLineEdit(value)
        edit.setPlaceholderText(placeholder)
        pick = QPushButton("Browse…")
        pick.clicked.connect(lambda: self._pick_sound(edit))
        h.addWidget(edit, 1)
        h.addWidget(pick)
        return row, edit

    def _pick_dir(self, edit: QLineEdit) -> None:
        path = QFileDialog.getExistingDirectory(self, "Folder", edit.text() or os.path.expanduser("~"))
        if path:
            edit.setText(path)

    def _pick_sound(self, edit: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Sound file", os.path.expanduser("~"),
                                              "Audio (*.wav *.ogg *.oga *.mp3 *.flac)")
        if path:
            edit.setText(path)

    # --- actions ------------------------------------------------------------

    def _sync_now(self) -> None:
        self.win.cfg.steam_api_key = self.key.text().strip()
        self.win.cfg.steam_id = self.steam_id.text().strip()
        self.win.cfg.steam_sync = True
        self.steam_sync.setChecked(True)
        self.win.worker.request("steam_sync")
        self.sync_status.setText("Syncing… (a large library can take a minute)")
        QTimer.singleShot(4000, self._refresh_sync_status)

    def _refresh_sync_status(self) -> None:
        status = self.win.db.get_meta("steam_sync")
        self.sync_status.setText(steam_sync_text(status))
        if status is None or time.time() - status.get("time", 0) > 5:
            QTimer.singleShot(3000, self._refresh_sync_status)

    def _psn_now(self) -> None:
        self.win.cfg.psn_npsso = self.psn.text().strip()
        self.win.cfg.psn_describe_hidden = self.psn_describe.isChecked()
        self.win.cfg.psn_sync = True
        self.win.worker.request("psn_sync")
        self.psn_status.setText("Syncing your PlayStation library…")
        QTimer.singleShot(5000, lambda: self.psn_status.setText(
            sync_text(self.win.db.get_meta("psn_sync"), "trophies", "trophies")))

    def _devices_now(self) -> None:
        self.win.cfg.sync_dir = self.sync_dir.text().strip()
        self.win.cfg.saves_auto_backup = self.saves_auto.isChecked()
        self.win.cfg.saves_offer_on_play = self.saves_offer.isChecked()
        self.win.cfg.sync_pull_command = self.sync_pull.text().strip()
        self.win.cfg.sync_push_command = self.sync_push.text().strip()
        self.win.worker.request("sync")
        self.device_status.setText("Syncing with your other machines…")
        QTimer.singleShot(4000, lambda: self.device_status.setText(device_sync_text(self.win.db.get_meta("sync"))))

    def _publish_now(self) -> None:
        cfg = self.win.cfg
        cfg.export_passphrase = self.passphrase.text()
        cfg.vercel_token = self.vercel.text().strip()
        cfg.vercel_team = self.vercel_team.text().strip()
        cfg.publish_command = self.publish_command.text().strip()
        self.win.worker.request("export", bool(cfg.vercel_token or cfg.publish_command))
        self.export_status.setText("Building the phone page…")
        QTimer.singleShot(6000, lambda: self.export_status.setText(export_text(self.win.db.get_meta("export"))))

    def _apply(self, cfg: Config) -> None:
        cfg.popup_style = self.style.currentData()
        cfg.popup_corner = self.corner.currentData()
        cfg.popup_seconds = float(self.seconds.value())
        cfg.sound = self.sound.isChecked()
        cfg.sound_file = self.sound_file[1].text().strip()
        cfg.rare_sound_file = self.rare_sound_file[1].text().strip()
        cfg.session_toast = self.session.isChecked()

    def _test(self, rare: bool) -> None:
        # Preview with the unsaved popup settings, then put the saved ones back.
        cfg = self.win.cfg
        saved = (cfg.popup_style, cfg.popup_corner, cfg.popup_seconds, cfg.sound, cfg.sound_file,
                 cfg.rare_sound_file, cfg.session_toast)
        self._apply(cfg)
        self.win.notifier.test(rare)
        (cfg.popup_style, cfg.popup_corner, cfg.popup_seconds, cfg.sound, cfg.sound_file,
         cfg.rare_sound_file, cfg.session_toast) = saved

    def _save(self) -> None:
        cfg = self.win.cfg
        old_key, old_lang, old_dirs = cfg.steam_api_key, cfg.language, list(cfg.scan_dirs)
        old_steam = (cfg.steam_id, cfg.steam_sync)
        self._apply(cfg)
        cfg.steam_api_key = self.key.text().strip()
        cfg.language = self.language.currentText().strip() or "english"
        cfg.force_x11 = self.x11.isChecked()
        cfg.steam_id = self.steam_id.text().strip()
        cfg.steam_sync = self.steam_sync.isChecked()
        cfg.psn_npsso = self.psn.text().strip()
        cfg.psn_describe_hidden = self.psn_describe.isChecked()
        cfg.session_review = self.review.isChecked()
        cfg.save_detection = self.saves.isChecked()
        cfg.theme = self.theme.currentData()
        cfg.font_family = self.font.text().strip()
        cfg.backup_dir = self.backup_dir.text().strip()
        cfg.backup_daily = self.backup_daily.isChecked()
        cfg.export_passphrase = self.passphrase.text()
        cfg.vercel_token = self.vercel.text().strip()
        cfg.vercel_team = self.vercel_team.text().strip()
        cfg.publish_command = self.publish_command.text().strip()
        cfg.sync_command = self.sync_command.text().strip()
        cfg.sync_dir = self.sync_dir.text().strip()
        cfg.saves_auto_backup = self.saves_auto.isChecked()
        cfg.saves_offer_on_play = self.saves_offer.isChecked()
        cfg.sync_pull_command = self.sync_pull.text().strip()
        cfg.sync_push_command = self.sync_push.text().strip()
        cfg.scan_dirs = [line.strip() for line in self.dirs.toPlainText().splitlines() if line.strip()]
        cfg.save()
        try:
            desktop.set_autostart(self.autostart.isChecked())
        except OSError as e:
            QMessageBox.warning(self, APP_NAME, f"Couldn't update autostart: {e}")
        if cfg.steam_api_key != old_key or cfg.language != old_lang:
            self.win.worker.request("refresh_all")
        if cfg.scan_dirs != old_dirs:
            self.win.worker.request("rescan")
        if cfg.steam_sync and (cfg.steam_api_key != old_key or (cfg.steam_id, cfg.steam_sync) != old_steam):
            self.win.worker.request("steam_sync")
        self.win.apply_theme()
        self.win.schedule_reload()
        self.accept()


# first run ---------------------------------------------------------------

class WelcomeDialog(QDialog):
    """The first time AchTrack opens: what it does, and the two things only you can give it."""

    def __init__(self, win: "MainWindow"):
        super().__init__(win)
        self.win = win
        self.setWindowTitle(f"Welcome to {APP_NAME}")
        self.setFixedSize(520, 390)
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 26, 28, 20)
        root.setSpacing(16)
        self.pages = QStackedWidget()
        root.addWidget(self.pages, 1)

        cfg = win.cfg
        self.key = QLineEdit(cfg.steam_api_key)
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("Paste your key here")
        self.psn = QLineEdit(cfg.psn_npsso)
        self.psn.setEchoMode(QLineEdit.EchoMode.Password)
        self.psn.setPlaceholderText("Paste the value after \"npsso\" here")
        self.autostart = QCheckBox(f"Start {APP_NAME} in the background when I log in")
        self.autostart.setChecked(True)

        self._page(f"Welcome to {APP_NAME}",
                   "Achievements, popups and play time for your games, including ones Steam doesn't know "
                   "you're playing.\n\n"
                   "It notices when a game is running and records what you unlock. There are two optional "
                   "things to set up, and you can change either later in Settings.")
        self._page("Your Steam key",
                   "Achievement names, descriptions and icons come from Steam, and it asks for a free key. "
                   "On Steam's page, type any domain name, then copy the key it shows.\n\n"
                   "The key stays on this computer. Without one you still get popups and play time, but "
                   "achievements show only their internal names.",
                   self.key, ("Get a key", "https://steamcommunity.com/dev/apikey"))
        self._page("PlayStation (optional)",
                   "Brings in your PlayStation games, play time and trophies.\n\n"
                   "Sign in at playstation.com in your browser, then open the page below. It shows a short "
                   "text with an \"npsso\" value: copy just that value. It stays on this computer. Skip this "
                   "if you don't play on PlayStation.",
                   self.psn, ("Open the page", "https://ca.account.sony.com/api/v1/ssocookie"))
        last = self._page("You're set",
                          "Start a game and it appears in your library. Here is what an unlock looks like:")
        test = QPushButton("Show a popup")
        test.clicked.connect(lambda: self.win.notifier.test(False))
        row = QHBoxLayout()
        row.addWidget(test)
        row.addStretch(1)
        last.insertLayout(2, row)
        last.insertWidget(3, self.autostart)

        for field in (self.key, self.psn):
            field.textChanged.connect(lambda text: self.next.setText("Continue" if text.strip() else "Skip"))
        buttons = QHBoxLayout()
        self.back = QPushButton("Back")
        self.back.clicked.connect(lambda: self._go(-1))
        self.next = QPushButton("Continue")
        self.next.setObjectName("Primary")
        self.next.setDefault(True)
        self.next.clicked.connect(lambda: self._go(1))
        buttons.addWidget(self.back)
        buttons.addStretch(1)
        buttons.addWidget(self.next)
        root.addLayout(buttons)
        self._go(0)

    def _page(self, title: str, text: str, field: QLineEdit | None = None, link: tuple | None = None) -> QVBoxLayout:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        heading = QLabel(title)
        heading.setObjectName("GameTitle")
        heading.setWordWrap(True)
        body = QLabel(text)
        body.setWordWrap(True)
        lay.addWidget(heading)
        lay.addWidget(body)
        if field is not None:
            row = QHBoxLayout()
            row.addWidget(field, 1)
            button = QPushButton(link[0])
            button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(link[1])))
            row.addWidget(button)
            lay.addLayout(row)
        lay.addStretch(1)
        self.pages.addWidget(page)
        return lay

    def _go(self, step: int) -> None:
        index = self.pages.currentIndex() + step
        if index >= self.pages.count():
            self.finish()
            return
        self.pages.setCurrentIndex(index)
        self.back.setVisible(index > 0)
        last = index == self.pages.count() - 1
        filled = {1: self.key, 2: self.psn}.get(index)
        self.next.setText("Done" if last else "Skip" if filled is not None and not filled.text().strip()
                          else "Continue")

    def finish(self) -> None:
        cfg = self.win.cfg
        cfg.steam_api_key = self.key.text().strip()
        cfg.psn_npsso = self.psn.text().strip()
        cfg.welcomed = True
        cfg.save()
        try:
            desktop.set_autostart(self.autostart.isChecked())
        except OSError as e:
            QMessageBox.warning(self, APP_NAME, f"Couldn't set up starting at login: {e}")
        if cfg.steam_api_key:
            self.win.worker.request("refresh_all")
            if cfg.steam_sync:
                self.win.worker.request("steam_sync")
        if cfg.psn_npsso:
            self.win.worker.request("psn_sync")
        self.win.schedule_reload()
        self.accept()

    def reject(self) -> None:
        # Closing it counts as seen: Settings has the same fields, and nobody wants to be asked twice.
        self.win.cfg.welcomed = True
        self.win.cfg.save()
        super().reject()


# main window -------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, cfg: Config, worker, notifier, has_tray: bool):
        super().__init__()
        self.cfg = cfg
        self.worker = worker
        self.notifier = notifier
        self.has_tray = has_tray
        self.db = Database()
        self.running: set = set()
        self._list_sig = None
        self._dirty = True
        self._told_background = False
        self._quitting = False
        self.on_hidden_without_tray = None
        self._reviews: dict = {}
        self.setWindowTitle(APP_NAME)
        if not (sys.platform == "darwin" and ".app/Contents/MacOS/" in sys.executable):
            self.setWindowIcon(QIcon(str(WINDOW_ICON)))
        self.resize(1200, 780)
        self.apply_theme()
        # Follow the desktop switching between light and dark while the app is open.
        hints = QGuiApplication.styleHints()
        if hasattr(hints, "colorSchemeChanged"):
            hints.colorSchemeChanged.connect(lambda _scheme: self.apply_theme())
        self._theme_timer = QTimer(self)
        self._theme_timer.setInterval(20000)
        self._theme_timer.timeout.connect(self._check_theme)
        self._theme_timer.start()

        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.setInterval(400)
        self._reload_timer.timeout.connect(self.reload)

        splitter = QSplitter()
        splitter.setHandleWidth(1)
        side = QWidget()
        side.setObjectName("Sidebar")
        side_lay = QVBoxLayout(side)
        side_lay.setContentsMargins(0, 12, 0, 0)
        side_lay.setSpacing(0)
        self.home_shown = True
        self.nav_home = NavItem("home", "Home")
        self.nav_home.setChecked(True)
        self.nav_home.clicked.connect(self.show_home)
        nav_wrap = QHBoxLayout()
        nav_wrap.setContentsMargins(8, 0, 8, 0)
        nav_wrap.addWidget(self.nav_home)
        side_lay.addLayout(nav_wrap)
        side_lay.addSpacing(16)

        # The library: its name, what can be done with the list, and the search that narrows it.
        self.library_title = QLabel()
        self.library_title.setObjectName("SidebarTitle")
        self.options = LibraryOptions(cfg.sort, cfg.platform_filter, self._sort_changed, self._platform_changed)
        add = IconButton("plus", "Add a game")
        add.clicked.connect(self.add_game)
        head = QHBoxLayout()
        head.setContentsMargins(18, 0, 10, 0)
        head.setSpacing(2)
        head.addWidget(self.library_title, 1)
        head.addWidget(self.options)
        head.addWidget(add)
        side_lay.addLayout(head)
        side_lay.addSpacing(6)
        self.search = SearchField("Search games")
        self.search.textChanged.connect(lambda _: self.reload(force=True))
        search_wrap = QHBoxLayout()
        search_wrap.setContentsMargins(8, 0, 8, 0)
        search_wrap.addWidget(self.search)
        side_lay.addLayout(search_wrap)
        side_lay.addSpacing(8)
        self.no_match = QLabel("No games match")
        self.no_match.setObjectName("Muted")
        self.no_match.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.no_match.setContentsMargins(0, 16, 0, 0)
        self.no_match.hide()
        side_lay.addWidget(self.no_match)
        self.games = QListWidget()
        follow_fingers(self.games)
        self.games.setObjectName("SidebarList")
        self.games.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        # The bar's strip is the list's right margin, there whether or not there is anything to scroll.
        self.games.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        scroll_bar = self.games.verticalScrollBar()
        scroll_bar.rangeChanged.connect(lambda low, high: scroll_bar.setEnabled(high > low))
        self.games.currentItemChanged.connect(self._on_select)
        self.games.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.games.customContextMenuRequested.connect(self._context_menu)
        side_lay.addWidget(self.games, 1)
        side.setMinimumWidth(240)
        splitter.addWidget(side)

        self.stack = QStackedWidget()
        empty = QWidget()
        empty_lay = QVBoxLayout(empty)
        empty_lay.addStretch(1)
        icon = QLabel()
        icon.setPixmap(QIcon(str(APP_ICON)).pixmap(96, 96))
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(icon)
        empty_lay.addSpacing(14)
        heading = QLabel("No games yet")
        heading.setObjectName("PageTitle")
        heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(heading)
        empty_lay.addSpacing(6)
        msg = QLabel("Start a game and it shows up here by itself, or add one by hand.")
        msg.setObjectName("Empty")
        msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        msg.setWordWrap(True)
        empty_lay.addWidget(msg)
        empty_lay.addSpacing(16)
        row = QHBoxLayout()
        row.addStretch(1)
        add2 = QPushButton("Add a game")
        add2.setObjectName("Primary")
        add2.clicked.connect(self.add_game)
        settings = QPushButton("Settings")
        settings.clicked.connect(self.open_settings)
        row.addWidget(add2)
        row.addWidget(settings)
        row.addStretch(1)
        empty_lay.addLayout(row)
        empty_lay.addStretch(2)
        self.stack.addWidget(empty)
        self.detail = DetailView(self)
        self.stack.addWidget(self.detail)
        self.home = HomeView(self)
        self.stack.addWidget(self.home)
        splitter.addWidget(self.stack)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([280, 920])
        self.setCentralWidget(splitter)
        self._build_menu()
        # Or the search box opens focused, ringed and with a blinking caret. Not the game list:
        # focus there selects its first game, and the window would open on that instead of Home.
        self.setFocus()

    def apply_theme(self) -> None:
        global P
        P.update(theme.palette(self.cfg.theme))
        app = QApplication.instance()
        if app is not None:
            app.setPalette(theme.qt_palette(P, QPalette, QColor))
        self.setStyleSheet(theme.stylesheet(P, self.cfg.font_family))
        self.notifier.palette_changed(P)
        self._list_sig = None
        if self.isVisible():
            self.reload(force=True)

    def _check_theme(self) -> None:
        if theme.palette(self.cfg.theme)["scheme"] != P["scheme"]:
            self.apply_theme()

    def _build_menu(self) -> None:
        bar = self.menuBar()
        # A handful of short menus, each one kind of thing, in place of one long list.
        lib = bar.addMenu("Library")
        lib.addAction("Add a game…", self.add_game)
        lib.addAction("Add Heroic's installed games", lambda: self.worker.request("rescan"))
        lib.addSeparator()
        lib.addAction("Rescan for achievement files", lambda: self.worker.request("rescan"))
        lib.addAction("Refresh all achievement data", lambda: self.worker.request("refresh_all"))
        lib.addAction("Save readers…", self.open_readers)
        lib.addSeparator()
        settings_action = lib.addAction("Settings…", self.open_settings)
        settings_action.setMenuRole(QAction.MenuRole.PreferencesRole)   # the app menu on macOS
        # On macOS this becomes the app menu's Quit item, so Cmd-Q really quits.
        quit_action = QAction("Quit", self)
        quit_action.setShortcut(QKeySequence("Ctrl+Q"))     # Qt maps Ctrl to Cmd on macOS
        quit_action.setMenuRole(QAction.MenuRole.QuitRole)
        quit_action.triggered.connect(self.quit_app)
        self.addAction(quit_action)
        lib.addAction(quit_action)

        view = bar.addMenu("View")
        icons_action = QAction("Show game icons", self, checkable=True)
        icons_action.setChecked(self.cfg.show_icons)
        icons_action.toggled.connect(self._icons_toggled)
        view.addAction(icons_action)
        self.show_hidden = QAction("Show removed games", self, checkable=True)
        self.show_hidden.toggled.connect(lambda _: self.reload(force=True))
        view.addAction(self.show_hidden)

        sync = bar.addMenu("Sync")
        sync.addAction("Steam library", self._sync_steam)
        sync.addAction("PlayStation", self._sync_psn)
        sync.addSeparator()
        sync.addAction("My other machines", lambda: self.worker.request("sync"))

        backup = bar.addMenu("Backup")
        backup.addAction("Back up the library now", lambda: self.worker.request("backup"))
        backup.addAction("Back up every game's saves", lambda: self.backup_saves(None))

        share = bar.addMenu("Share")
        share.addAction("Share my statistics…", self.share_stats)
        share.addAction("Build phone page", lambda: self.worker.request("export", bool(self.cfg.vercel_token)))

        helpm = bar.addMenu("Help")
        helpm.addAction("Test achievement popup", lambda: self.notifier.test(False))
        helpm.addAction("Test rare achievement popup", lambda: self.notifier.test(True))
        helpm.addSeparator()
        helpm.addAction("Check for updates…", self.check_updates)
        helpm.addAction(f"About {APP_NAME}", self._about)

    # data ------------------------------------------------------------------

    def schedule_reload(self) -> None:
        if self.isVisible():
            self._reload_timer.start()
        else:
            self._dirty = True

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._dirty:
            self._dirty = False
            self.reload(force=True)
        if not self.cfg.welcomed:
            QTimer.singleShot(300, self._welcome)

    def _welcome(self) -> None:
        if self.cfg.welcomed or getattr(self, "_welcome_dialog", None) is not None:
            return
        if self.cfg.steam_api_key.strip() or self.db.games(include_hidden=True):
            self.cfg.welcomed = True        # already set up: nothing to welcome anyone to
            self.cfg.save()
            return
        self._welcome_dialog = WelcomeDialog(self)
        self._welcome_dialog.show()

    def _sort_changed(self, value: str) -> None:
        self.cfg.sort = value
        self.cfg.save()
        self.reload(force=True)

    def _platform_changed(self, value: str) -> None:
        self.cfg.platform_filter = value
        self.cfg.save()
        self.reload(force=True)

    def _icons_toggled(self, checked: bool) -> None:
        self.cfg.show_icons = checked
        self.cfg.save()
        self.reload(force=True)

    @staticmethod
    def _sort_key(mode: str):
        if mode == "name":
            return lambda r: ((r["name"] or "").lower(), )
        if mode == "playtime":
            return lambda r: (-r["total_playtime"], (r["name"] or "").lower())
        if mode == "progress":
            return lambda r: (-(r["unlocked"] / r["total"] if r["total"] else -1), (r["name"] or "").lower())
        if mode == "genre":
            return lambda r: ((r["genre"] or "zzz").lower(), (r["name"] or "").lower())
        if mode == "platform":
            return lambda r: ((r["platform"] or "pc"), (r["name"] or "").lower())
        return lambda r: (-(r["last_any"] or 0), (r["name"] or "").lower())

    def current_appid(self) -> int | None:
        item = self.games.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def reload(self, force: bool = False) -> None:
        self.refresh_running()
        rows = self.db.games(include_hidden=self.show_hidden.isChecked())
        query = self.search.text().strip().lower()
        if query:
            rows = [r for r in rows if query in (r["name"] or "").lower() or query in (r["genre"] or "").lower()
                    or query in str(r["appid"])]
        chosen = self.cfg.platform_filter
        if chosen == "pc":
            rows = [r for r in rows if (r["platform"] or "pc") == "pc"]
        elif chosen == "psn":
            rows = [r for r in rows if r["psn_id"] or (r["platform"] or "pc") not in ("pc", "switch")]
        elif chosen == "switch":
            rows = [r for r in rows if r["platform"] == "switch"]
        rows = sorted(rows, key=self._sort_key(self.cfg.sort))
        self.library_title.setText(next((label for label, value in LibraryOptions.PLATFORMS
                                         if value == chosen and value != "all"), "Library"))
        sig = tuple((r["appid"], r["name"], self.cfg.sort, self.cfg.platform_filter, self.cfg.show_icons,
                     r["total_playtime"] // 60, r["unlocked"], r["total"], r["hidden"],
                     r["appid"] in self.running, row_fact(r, self.cfg.sort)) for r in rows)
        if force or sig != self._list_sig:
            self._list_sig = sig
            # A search that hid every game must not lose track of the one on show.
            current = self.current_appid() or (None if self.home_shown else self.detail.appid)
            self.games.blockSignals(True)
            self.games.clear()
            select = None
            for r in rows:
                item = QListWidgetItem()
                item.setData(Qt.ItemDataRole.UserRole, r["appid"])
                widget = GameRow(r, r["appid"] in self.running, self.cfg.show_icons, self.cfg.sort)
                if r["hidden"]:
                    widget.setEnabled(False)
                item.setSizeHint(QSize(0, 50 if self.cfg.show_icons else 46))
                self.games.addItem(item)
                self.games.setItemWidget(item, widget)
                if r["appid"] == current:
                    select = item
            if select is None and self.games.count() and not self.home_shown:
                select = self.games.item(0)
            if select is not None:
                self.games.setCurrentItem(select)
            self.games.blockSignals(False)
        has_games = bool(self.db.games(include_hidden=self.show_hidden.isChecked()))
        self.no_match.setVisible(has_games and not self.games.count())
        if not has_games:
            self.stack.setCurrentIndex(0)
        elif self.home_shown:
            self.stack.setCurrentIndex(2)
            self.home.refresh()
        else:
            self.stack.setCurrentIndex(1)
            self.detail.show_game(self.current_appid() or self.detail.appid)

    def _on_select(self, current, _previous) -> None:
        if current is not None:
            self.home_shown = False
            self.nav_home.setChecked(False)
            self.stack.setCurrentIndex(1)
            self.detail.show_game(current.data(Qt.ItemDataRole.UserRole))

    def show_home(self) -> None:
        self.home_shown = True
        self.nav_home.setChecked(True)
        self.games.blockSignals(True)
        self.games.setCurrentItem(None)
        self.games.clearSelection()
        self.games.blockSignals(False)
        self.reload()

    def open_game(self, appid: int) -> None:
        """Shows a game, even if the search or a filter was hiding it from the list."""
        for attempt in range(2):
            for i in range(self.games.count()):
                if self.games.item(i).data(Qt.ItemDataRole.UserRole) == appid:
                    self.games.setCurrentRow(i)
                    self.games.scrollToItem(self.games.item(i))
                    return
            if attempt == 0:
                self.search.clear()
                self.options.show_platform("all")
                self.reload(force=True)

    # events from the engine ------------------------------------------------

    def not_playing(self, appid: int) -> None:
        """Some games hang on exit, leaving a process behind that still is the game. Say so."""
        self.worker.request("not_playing", appid)
        self.statusBar().showMessage("Ended the session. If the game still has a process running, "
                                     "quitting it from Heroic will free it.", 12000)

    def refresh_running(self) -> None:
        """What's playing comes from the engine's own open sessions, not from remembering events.

        A missed signal used to leave "playing now" stuck until the app was restarted.
        """
        self.running = self.db.open_sessions()

    def game_started(self, appid: int, *_args) -> None:
        self.running.add(appid)
        self.schedule_reload()

    def game_stopped(self, appid: int, seconds: int) -> None:
        self.running.discard(appid)
        self.schedule_reload()
        game = self.db.game(appid)
        if (self.cfg.session_review and seconds >= REVIEW_MIN_SECONDS and game is not None
                and not game["psn_id"] and needs_review(self.db, appid)):
            QTimer.singleShot(1500, lambda: self.open_review(appid, seconds))

    # manual unlocks ---------------------------------------------------------

    def open_review(self, appid: int, session_seconds: int = 0) -> None:
        existing = self._reviews.get(appid)
        if existing is not None:
            existing.raise_()
            existing.activateWindow()
            return
        if not self.db.achievement_names(appid):
            QMessageBox.information(self, APP_NAME, "There's no achievement list for this game yet. Add your Steam "
                                                    "Web API key in Settings, or try Refresh from Steam.")
            return
        dialog = ReviewDialog(self, appid, session_seconds)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(lambda _code: self._reviews.pop(appid, None))
        self._reviews[appid] = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def manual_unlock(self, appid: int, names: list, ts: int, popup: bool = True, notes: dict | None = None) -> None:
        notes = notes or {}
        added = [n for n in names if self.db.add_unlock(appid, n, ts, MANUAL, notes.get(n))]
        if popup and added:
            for name in added[:POPUP_BURST]:
                self.notifier.achievement(build_unlock_event(self.db, appid, name, download=False))
            if len(added) > POPUP_BURST:
                game = self.db.game(appid)
                self.notifier.toasts.show(ToastData(
                    kicker="Achievements unlocked", title=f"+{len(added) - POPUP_BURST} more",
                    body=game["name"] or f"App {appid}", sound=None))
        self.reload(force=True)

    def manual_unlock_on(self, appid: int, name: str) -> None:
        dialog = UnlockDateDialog(self, "Mark as unlocked")
        if dialog.exec():
            self.manual_unlock(appid, [name], dialog.timestamp(), popup=False)

    def change_unlock_date(self, appid: int, name: str, ts: int) -> None:
        dialog = UnlockDateDialog(self, "Change unlock date", ts)
        if dialog.exec():
            self.db.x("UPDATE unlocks SET unlocked_at = ? WHERE appid = ? AND name = ? AND source = ?",
                      (dialog.timestamp(), appid, name, MANUAL))
            self.reload(force=True)

    def remove_manual_unlock(self, appid: int, name: str) -> None:
        self.db.remove_unlock(appid, name, MANUAL)
        self.reload(force=True)

    def reject_detected_unlock(self, appid: int, name: str, source: str) -> None:
        note = self.db.unlock_note(appid, name) or ""
        if note:
            self.db.reject(appid, name, detection_key(note))
        self.db.remove_unlock(appid, name, source)
        self.reload(force=True)

    def _sync_psn(self) -> None:
        if not self.cfg.psn_npsso:
            QMessageBox.information(self, APP_NAME, "Add your PlayStation login (NPSSO token) in Settings first.")
            return
        self.worker.request("psn_sync")
        self.statusBar().showMessage("Syncing your PlayStation library…", 5000)

    def _sync_steam(self) -> None:
        if not self.cfg.steam_api_key:
            QMessageBox.information(self, APP_NAME, "Add your Steam Web API key in Settings first.")
            return
        self.worker.request("steam_sync")
        self.statusBar().showMessage("Syncing your Steam library…", 5000)

    def request_refresh(self, appid: int) -> None:
        self.worker.request("refresh", appid)

    def describe_hidden(self, appid: int, trophy_list: str = "", page_url: str = "") -> None:
        """Fills a game's hidden achievement descriptions, which Steam never reveals."""
        if not page_url and not self.cfg.psn_npsso:
            self.describe_from_page(appid, first_ask=True)
            return
        blanks = self.db.blank_descriptions(appid)
        self.statusBar().showMessage(f"Looking up {blanks} hidden achievement"
                                     f"{'s' if blanks != 1 else ''}…", 30000)
        self.worker.request("describe", appid, trophy_list, page_url)

    def share_stats(self) -> None:
        dialog = self._share_dialog = ShareDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(lambda _c: setattr(self, "_share_dialog", None))
        dialog.show()

    def shared(self, status: dict) -> None:
        dialog = getattr(self, "_share_dialog", None)
        if dialog is not None:
            dialog.finished_build(status)
        elif status.get("url"):
            self.statusBar().showMessage(f"Statistics published to {status['url']}", 20000)

    def described(self, appid: int, status: dict) -> None:
        """What came back from a trophy-list lookup."""
        game = self.db.game(appid)
        name = (game["name"] if game is not None else "") or f"App {appid}"
        if status["filled"]:
            where = "that page" if "//" in status["source"] else "its PlayStation trophy list"
            self.statusBar().showMessage(f"Described {status['filled']} hidden achievement"
                                         f"{'s' if status['filled'] != 1 else ''} of {name} "
                                         f"from {where}.", 15000)
            self.reload(force=True)
            return
        self.statusBar().clearMessage()
        if not status["blanks"]:
            self.statusBar().showMessage(f"Every achievement of {name} already has a description.", 8000)
            return
        self.describe_from_page(appid, why=status["error"])

    def forget_descriptions(self, appid: int) -> None:
        game = self.db.game(appid)
        name = (game["name"] if game is not None else "") or f"App {appid}"
        count = len(self.db.q("SELECT 1 FROM learned_descriptions WHERE appid = ?", (appid,)))
        if QMessageBox.question(self, APP_NAME, f"Forget the {count} description"
                                f"{'s' if count != 1 else ''} looked up for {name}? They go back to "
                                f"being blank, the way Steam leaves them.") != QMessageBox.StandardButton.Yes:
            return
        # Blank only what a lookup filled in - hidden achievements Steam did describe stay as they are.
        for row in self.db.q("SELECT name FROM learned_descriptions WHERE appid = ?", (appid,)):
            self.db.x("UPDATE achievements SET description = '' WHERE appid = ? AND name = ?",
                      (appid, row["name"]))
        self.db.x("DELETE FROM learned_descriptions WHERE appid = ?", (appid,))
        self.db.update_game(appid, trophy_src="")
        self.reload(force=True)

    def describe_from_page(self, appid: int, why: str = "", first_ask: bool = False) -> None:
        """Nothing of PlayStation's matched, so ask for a page that lists the achievements.

        Sony only hands out a trophy list by its id and only publishes that id for games your own
        account has played, and the trophy sites don't print the ids - but they do print the
        descriptions, so a page you found is the way through.
        """
        game = self.db.game(appid)
        name = (game["name"] if game is not None else "") or f"App {appid}"
        opening = (f"Steam never reveals what {name}'s hidden achievements ask for."
                   if first_ask else f"Couldn't describe {name} from PlayStation: {why}.")
        text, ok = QInputDialog.getText(
            self, APP_NAME,
            f"{opening}\n\nPaste the address of a page that lists this game's trophies or "
            f"achievements, or just type a name to search by. AchTrack reads the page once and "
            f"only keeps the descriptions if what it says about the achievements you can already "
            f"read matches.\n", text=name)
        text = text.strip() if ok else ""
        if not text:
            return
        if descriptions.trophy_id(text) and "//" not in text:
            self.describe_hidden(appid, trophy_list=text)
        else:
            self.describe_hidden(appid, page_url=text)

    # actions ---------------------------------------------------------------

    def add_game(self) -> None:
        dialog = GameDialog(self, self.db)
        if dialog.exec() and dialog.saved_appid:
            self.worker.request("refresh", dialog.saved_appid)
            self.worker.request("rescan")
            self.reload(force=True)
            self._select(dialog.saved_appid)

    def play(self, appid: int) -> None:
        how = launcher.best(self.db, appid)
        if how is None:
            how = self.choose_program(appid)
            if how is None:
                return
        if self.cfg.saves_offer_on_play and how.kind != "steam":     # Steam has its own cloud saves
            offer = savesync.newer_elsewhere(self.db, self.cfg, BACKUP_DIR, appid, device_id(self.db))
            if offer and offer["blocked"]:
                self.statusBar().showMessage(f"{offer['device_name'] or 'Another machine'} has a newer save, which "
                                             "can be restored after this game has run here once.", 15000)
            elif offer:
                answer = self._ask_about_save(appid, offer)
                if answer == "cancel":
                    return
                if answer == "use":
                    self._play_after_restore = (appid, how)
                    self.statusBar().showMessage("Bringing the save over…", 20000)
                    self.worker.request("saves_restore", appid, offer["path"])
                    return
        self._start_game(appid, how)

    def _ask_about_save(self, appid: int, offer: dict) -> str:
        """"use", "keep" or "cancel"."""
        where = offer["device_name"] or "your other machine"
        box = QMessageBox(self)
        box.setWindowTitle(APP_NAME)
        box.setText(f"{where} has a newer save of {self.db.game(appid)['name'] or 'this game'}.")
        here = f"The one on this machine is from {fmt_moment(offer['here'])}." if offer["here"] \
            else "This machine has no save yet."
        box.setInformativeText(f"The save on {where} is from {fmt_moment(offer['written'])}. {here}\n\n"
                               "If you use it, this machine's save is backed up first, so you can go back "
                               "to it from Restore saves.")
        use = box.addButton(f"Use the save from {where}", QMessageBox.ButtonRole.AcceptRole)
        use.setObjectName("Primary")
        keep = box.addButton("Play with this machine's", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(use)
        box.exec()
        clicked = box.clickedButton()
        return "use" if clicked == use else "keep" if clicked == keep else "cancel"

    def _start_game(self, appid: int, how) -> None:
        try:
            launcher.start(how, appid)
        except OSError as e:
            QMessageBox.warning(self, APP_NAME, f"Couldn't start the game {launcher.describe(how)}:\n{e}\n\n"
                                "Use the ▾ next to Play to choose another way.")
            return
        self.statusBar().showMessage(f"Starting {self.db.game(appid)['name'] or 'the game'} "
                                     f"{launcher.describe(how)}…", 8000)

    def choose_program(self, appid: int):
        game = self.db.game(appid)
        start_in = game["game_dir"] or os.path.expanduser("~")
        path, _ = QFileDialog.getOpenFileName(
            self, f"Choose what starts {game['name'] or 'this game'}", start_in,
            "Programs and scripts (*)" if os.name != "nt" else "Programs (*.exe *.bat *.cmd *.lnk);;All files (*)")
        if not path:
            return None
        how = launcher.Launch("program", path, os.path.basename(path))
        self.set_launch(appid, how)
        return how

    def set_launch(self, appid: int, how) -> None:
        self.db.update_game(appid, launch=how.stored() if how else None)
        self.detail.refresh(force=True)

    def launch_menu(self, appid: int, parent) -> QMenu:
        """The ways this game can start here, with the current one ticked."""
        game = self.db.game(appid)
        current = launcher.best(self.db, appid)
        chosen = bool(game["launch"])
        menu = QMenu(parent)
        names = [game["name"] or ""]
        exes = [e.strip() for e in (game["exe_name"] or "").split(";") if e.strip()]
        options = []
        if appid > 0:
            options.append(launcher.Launch("steam", str(appid), "Steam"))
        for found in (launcher.ryubing(self.db, appid), launcher.native(self.db, appid), launcher.heroic_entry(names),
                      launcher.crossover_app(exes, names), launcher.program(game)):
            if found:
                options.append(found)
        if current and current.kind == "program" and all(o.stored() != current.stored() for o in options):
            options.append(current)
        for option in options:
            label = {"steam": "Start through Steam", "heroic": "Start through Heroic",
                     "ryubing": "Start through Ryubing", "native": "Start natively",
                     "app": f"Start through CrossOver ({os.path.basename(option.value)})"}.get(
                option.kind, f"Start {option.label}")
            action = menu.addAction(label, lambda o=option: self.set_launch(appid, o))
            action.setCheckable(True)
            action.setChecked(bool(current) and current.stored() == option.stored())
        menu.addAction("Choose a program or script…", lambda: self.choose_program(appid))
        menu.addSeparator()
        auto = menu.addAction("Decide automatically", lambda: self.set_launch(appid, None))
        auto.setEnabled(chosen)
        return menu

    def edit_game(self, appid: int) -> None:
        dialog = GameDialog(self, self.db, appid)
        if dialog.exec():
            self.worker.request("rescan")
            self.reload(force=True)

    def _select(self, appid: int) -> None:
        for i in range(self.games.count()):
            if self.games.item(i).data(Qt.ItemDataRole.UserRole) == appid:
                self.games.setCurrentRow(i)
                return

    def _context_menu(self, pos) -> None:
        item = self.games.itemAt(pos)
        if item is None:
            return
        appid = item.data(Qt.ItemDataRole.UserRole)
        game = self.db.game(appid)
        menu = QMenu(self)
        if appid not in self.running:
            menu.addAction("▶  Play", lambda: self.play(appid))
        start_with = self.launch_menu(appid, menu)
        start_with.setTitle("Start with")
        menu.addMenu(start_with)
        menu.addSeparator()
        if game["psn_id"]:
            menu.addAction("Sync PlayStation now", self._sync_psn)
            if ports.port_of(self.db, appid):
                menu.addAction("Back up saves", lambda: self.backup_saves(appid))
                menu.addAction("Restore saves…", lambda: self.restore_saves(appid))
            menu.addSeparator()
            if game["hidden"]:
                menu.addAction("Restore to library", lambda: self._set_hidden(appid, False))
            else:
                menu.addAction("Remove from library", lambda: self._set_hidden(appid, True))
            menu.exec(self.games.mapToGlobal(pos))
            return
        if appid in self.running:
            menu.addAction("I'm not playing this — end the session", lambda: self.not_playing(appid))
        menu.addAction("Review achievements…", lambda: self.open_review(appid))
        menu.addAction("Back up saves", lambda: self.backup_saves(appid))
        menu.addAction("Restore saves…", lambda: self.restore_saves(appid))
        if any(not f["readable"] for f in self.db.save_files(appid)):
            menu.addAction("Make a save-reader kit…", lambda: self.make_reader_kit(appid))
        after = menu.addMenu("After a session")
        group = QActionGroup(after)
        for label, value in (("Ask automatically (crack not recording)", None), ("Always ask what I earned", 1),
                             ("Never ask", 0)):
            action = after.addAction(label)
            action.setCheckable(True)
            action.setChecked(game["review"] == value)
            action.triggered.connect(lambda _=False, v=value: self.db.update_game(appid, review=v))
            group.addAction(action)
        menu.addSeparator()
        if self.db.blank_descriptions(appid):
            menu.addAction("Describe hidden achievements…", lambda: self.describe_hidden(appid))
        if self.db.q("SELECT 1 FROM learned_descriptions WHERE appid = ? LIMIT 1", (appid,)):
            menu.addAction("Forget looked-up descriptions", lambda: self.forget_descriptions(appid))
        menu.addAction("Refresh achievement data", lambda: self.request_refresh(appid))
        menu.addAction("Edit game…", lambda: self.edit_game(appid))
        sources = self.db.sources_for(appid)
        if sources:
            menu.addAction("Open achievement file location",
                           lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(sources[0]))))
        if game["game_dir"]:
            menu.addAction("Open game folder", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(game["game_dir"])))
        menu.addAction("View on Steam store",
                       lambda: QDesktopServices.openUrl(QUrl(f"https://store.steampowered.com/app/{appid}/")))
        menu.addSeparator()
        if game["hidden"]:
            menu.addAction("Restore to library", lambda: self._set_hidden(appid, False))
        else:
            menu.addAction("Remove from library", lambda: self._set_hidden(appid, True))
        menu.exec(self.games.mapToGlobal(pos))

    def _set_hidden(self, appid: int, hidden: bool) -> None:
        self.db.update_game(appid, hidden=1 if hidden else 0)
        self.reload(force=True)

    def open_settings(self) -> None:
        SettingsDialog(self).exec()

    def backup_saves(self, appid: int | None = None) -> None:
        self.statusBar().showMessage("Backing up save files…", 20000)
        self.worker.request("saves_backup", appid)

    def restore_saves(self, appid: int) -> None:
        self._restore_dialog = RestoreSavesDialog(self, appid)
        self._restore_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._restore_dialog.destroyed.connect(lambda *_: setattr(self, "_restore_dialog", None))
        self._restore_dialog.show()

    def saves_done(self, status: dict) -> None:
        """A save backup or restore the engine has finished."""
        if status["action"] == "restore":
            dialog = getattr(self, "_restore_dialog", None)
            if dialog is not None:
                dialog.finished_restore(status)
            self.reload(force=True)
            waiting = getattr(self, "_play_after_restore", None)
            if waiting and waiting[0] == status["appid"]:
                self._play_after_restore = None
                if status["error"]:
                    QMessageBox.warning(self, APP_NAME, f"The save wasn't brought over, so the game wasn't "
                                                        f"started: {status['error']}.")
                else:
                    self._start_game(*waiting)
            return
        done = status["done"]
        if status["error"]:
            QMessageBox.information(self, APP_NAME, f"Couldn't back up the saves: {status['error']}.")
        elif not done:
            self.statusBar().showMessage("No save files to back up yet - AchTrack learns where a game "
                                         "keeps them the first time you play and save.", 15000)
        elif len(done) == 1:
            where = "the shared folder" if self.cfg.sync_dir.strip() else "your backups folder"
            self.statusBar().showMessage(f"Backed up {done[0]['files']} save files "
                                         f"({fmt_size(done[0]['bytes'])}) to {where}.", 15000)
        else:
            self.statusBar().showMessage(f"Backed up the saves of {len(done)} games.", 15000)

    def make_reader_kit(self, appid: int) -> None:
        """Writes the brief for a save reader and shows where it is."""
        try:
            kit = readerkit.build(self.db, self.cfg, BACKUP_DIR, appid, DATA_DIR / "reader-kits")
        except (ValueError, OSError) as e:
            QMessageBox.information(self, APP_NAME, f"Couldn't make a reader kit: {e}.")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(kit["zip"])))
        QMessageBox.information(
            self, APP_NAME,
            f"<p>The kit is ready - its folder is open:<br><b>{os.path.basename(kit['zip'])}</b></p>"
            f"<p><b>1.</b> Give that zip to an AI assistant and say:<br><i>Read INSTRUCTIONS.md in the attached kit "
            f"and do what it asks. Reply with the finished Python file.</i></p>"
            f"<p><b>2.</b> Save its answer as <b>{kit['reader_file']}</b>.</p>"
            f"<p><b>3.</b> Come back to <b>Library → Save readers…</b> and choose <b>Install from a file…</b>, "
            f"or drop the file on that window.</p>"
            f"<p>The kit holds copies of this game's save files ({kit['files']} now"
            + (f", and {kit['history']} older sets" if kit["history"] else "")
            + "), its achievement list and the full instructions.</p>")

    def open_readers(self) -> None:
        self._readers_dialog = ReadersDialog(self)
        self._readers_dialog.show()

    def check_updates(self) -> None:
        existing = getattr(self, "_update_dialog", None)
        if existing is not None and existing.proc is not None:
            existing.show()                 # an install is still running in it
            existing.raise_()
            return
        self._update_dialog = UpdateDialog(self)
        self._update_dialog.show()

    def _about(self) -> None:
        QMessageBox.about(self, f"About {APP_NAME}",
                          f"<h3>{APP_NAME} {__version__}</h3><p>Steam achievements, unlock popups and playtime "
                          "for games running on Steam emulators under Linux.</p>")

    def closeEvent(self, event) -> None:
        # Quitting closes this window too - only a plain close should keep the app running.
        if self._quitting or QApplication.instance().closingDown():
            event.accept()
            return
        # Tracking has to keep running while games are played, so closing only hides the library.
        event.ignore()
        self.hide()
        if not self.has_tray and not self._told_background and self.on_hidden_without_tray:
            self._told_background = True
            self.on_hidden_without_tray()

    def quit_app(self) -> None:
        self._quitting = True
        QApplication.instance().quit()

    def bring_up(self) -> None:
        self.show()
        self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        self.raise_()
        self.activateWindow()
