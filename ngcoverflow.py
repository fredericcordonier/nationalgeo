"""Cover-flow issue browser in the style of the original CNG "Browse issues" strip."""
from __future__ import annotations

import math
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from PyQt5.QtCore import QEasingCurve, QPointF, QRectF, QSize, Qt, QVariantAnimation, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QImageReader, QLinearGradient, QPainter, QPen, QPixmap, QPolygonF, QTransform
from PyQt5.QtWidgets import QSizePolicy, QWidget

from ngconfig import resolve_image_path

ACCENT = QColor("#ffcc00")
COVER_ASPECT = 0.7
THUMB_HEIGHT = 320
CACHE_SIZE = 240
ANIMATION_MS = 280
# Longer jumps (e.g. picking another decade) snap instead of decoding every cover on the way.
MAX_ANIMATED_JUMP = 24
TOP_MARGIN = 28
BOTTOM_MARGIN = 30
PAGE_STEP = 12


@dataclass(frozen=True)
class CoverIssue:
    issue_id: int
    display_date: str
    year: int
    cover_path: str | None


def load_cover_issues(connection: sqlite3.Connection) -> list[CoverIssue]:
    """All issues in reading order, each with the front cover the viewer shows first."""
    covers: dict[int, str] = {}
    for issue_id, image_path in connection.execute(
        """
        SELECT issue_id, image_path FROM pages
        WHERE image_role='cover' AND is_supplemental=0
        ORDER BY issue_id, reading_order
        """
    ):
        covers.setdefault(issue_id, image_path)
    return [
        CoverIssue(issue_id, display_date, year, covers.get(issue_id))
        for issue_id, display_date, year in connection.execute(
            "SELECT id, display_date, year FROM issues ORDER BY year, month, day, id"
        )
    ]


def cover_slot(t: float, cover_height: float) -> tuple[float, float, float, float]:
    """Placement of a cover ``t`` steps from the centre: (x offset, height, width factor, outer edge ratio).

    The first step leaves a gap around the centre cover; further covers stack up as
    narrowing, receding strips.
    """
    near = min(t, 1.0)
    far = max(t - 1.0, 0.0)
    centre_width = cover_height * COVER_ASPECT
    x = near * centre_width * 0.98 + far * centre_width * 0.3
    height = cover_height * max(0.6, 1 - 0.18 * near - 0.025 * far)
    width_factor = max(0.4, 1 - 0.25 * near - 0.05 * far)
    outer = max(0.8, 1 - 0.12 * near - 0.01 * far)
    return x, height, width_factor, outer


class CoverFlow(QWidget):
    issueActivated = pyqtSignal(int)

    def __init__(self, issues: list[CoverIssue], data_root: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.issues = issues
        self.data_root = data_root
        self.index_of = {issue.issue_id: index for index, issue in enumerate(issues)}
        self.position = 0.0
        self.target = 0
        self.current_issue_id: int | None = None
        self.cache: OrderedDict[int, QPixmap | None] = OrderedDict()
        self.hit_areas: list[tuple[int, QPolygonF]] = []
        self.wheel_remainder = 0

        self.animation = QVariantAnimation(self)
        self.animation.setDuration(ANIMATION_MS)
        self.animation.setEasingCurve(QEasingCurve.OutCubic)
        self.animation.valueChanged.connect(self._set_position)

        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumHeight(180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def sizeHint(self) -> QSize:
        return QSize(900, 270)

    def _set_position(self, value: float) -> None:
        self.position = float(value)
        self.update()

    def scroll_to(self, index: int, animate: bool = True) -> None:
        if not self.issues:
            return
        index = max(0, min(len(self.issues) - 1, index))
        self.target = index
        self.animation.stop()
        if animate and self.isVisible() and abs(index - self.position) <= MAX_ANIMATED_JUMP:
            self.animation.setStartValue(self.position)
            self.animation.setEndValue(float(index))
            self.animation.start()
        else:
            self._set_position(float(index))

    def set_current_issue(self, issue_id: int) -> None:
        """Mark ``issue_id`` as the issue being read and centre it."""
        self.current_issue_id = issue_id
        index = self.index_of.get(issue_id)
        if index is not None:
            self.scroll_to(index)
        self.update()

    def centered_issue(self) -> CoverIssue | None:
        return self.issues[self.target] if self.issues else None

    def activate(self, index: int) -> None:
        self.scroll_to(index)
        self.issueActivated.emit(self.issues[index].issue_id)

    def cover_pixmap(self, index: int) -> QPixmap | None:
        issue = self.issues[index]
        if issue.issue_id in self.cache:
            self.cache.move_to_end(issue.issue_id)
            return self.cache[issue.issue_id]

        pixmap = None
        if issue.cover_path:
            reader = QImageReader(str(resolve_image_path(self.data_root, issue.cover_path)))
            size = reader.size()
            if size.isValid() and size.height() > THUMB_HEIGHT:
                # Decoding at reduced size keeps JPEG loading fast.
                reader.setScaledSize(size.scaled(QSize(10**6, THUMB_HEIGHT), Qt.KeepAspectRatio))
            image = reader.read()
            if not image.isNull():
                pixmap = QPixmap.fromImage(image)
        self.cache[issue.issue_id] = pixmap
        if len(self.cache) > CACHE_SIZE:
            self.cache.popitem(last=False)
        return pixmap

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        background = QLinearGradient(0, 0, 0, self.height())
        background.setColorAt(0.0, QColor("#2b2f34"))
        background.setColorAt(0.5, QColor("#0f1113"))
        background.setColorAt(1.0, QColor("#1c1f22"))
        painter.fillRect(self.rect(), background)
        self.hit_areas = []
        if not self.issues:
            painter.setPen(QColor("#a0a4a8"))
            painter.drawText(self.rect(), Qt.AlignCenter, "No issues in this catalogue")
            return

        cover_height = max(60.0, self.height() - TOP_MARGIN - BOTTOM_MARGIN)
        half_width = self.width() / 2
        centre_y = TOP_MARGIN + cover_height / 2

        entries = []
        first = max(0, math.floor(self.position) - 60)
        last = min(len(self.issues) - 1, math.ceil(self.position) + 60)
        for index in range(first, last + 1):
            offset = index - self.position
            x, height, width_factor, outer = cover_slot(abs(offset), cover_height)
            if x - height * COVER_ASPECT / 2 > half_width:
                continue
            entries.append((abs(offset), index, offset, x, height, width_factor, outer))
        entries.sort(key=lambda entry: entry[0], reverse=True)

        year_marks: list[tuple[QPointF, int]] = []
        for t, index, offset, x, height, width_factor, outer in entries:
            pixmap = self.cover_pixmap(index)
            aspect = pixmap.width() / pixmap.height() if pixmap else COVER_ASPECT
            width = height * aspect * width_factor
            side = 1 if offset >= 0 else -1
            centre_x = half_width + side * x
            inner_x = centre_x - side * width / 2
            outer_x = centre_x + side * width / 2
            left_x, right_x = (inner_x, outer_x) if side > 0 else (outer_x, inner_x)
            left_h, right_h = (height, height * outer) if side > 0 else (height * outer, height)
            polygon = QPolygonF([
                QPointF(left_x, centre_y - left_h / 2),
                QPointF(right_x, centre_y - right_h / 2),
                QPointF(right_x, centre_y + right_h / 2),
                QPointF(left_x, centre_y + left_h / 2),
            ])
            self.draw_cover(painter, polygon, pixmap, self.issues[index], t)
            self.hit_areas.append((index, polygon))
            if index == 0 or self.issues[index - 1].year != self.issues[index].year:
                year_marks.append((polygon[0], self.issues[index].year))

        self.draw_year_marks(painter, year_marks)
        self.draw_caption(painter, TOP_MARGIN + cover_height)

    def draw_cover(self, painter: QPainter, polygon: QPolygonF, pixmap: QPixmap | None,
                   issue: CoverIssue, t: float) -> None:
        if pixmap is not None:
            w, h = pixmap.width(), pixmap.height()
            source = QPolygonF([QPointF(0, 0), QPointF(w, 0), QPointF(w, h), QPointF(0, h)])
            transform = QTransform()
            if QTransform.quadToQuad(source, polygon, transform):
                painter.save()
                painter.setTransform(transform)
                painter.drawPixmap(0, 0, pixmap)
                painter.restore()
        else:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#3a3e43"))
            painter.drawPolygon(polygon)
            painter.setPen(QColor("#d0d0d0"))
            painter.drawText(polygon.boundingRect(), Qt.AlignCenter | Qt.TextWordWrap, issue.display_date)

        shade = min(170, int(70 * min(t, 1.0) + 10 * max(t - 1.0, 0.0)))
        if shade:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, shade))
            painter.drawPolygon(polygon)

        frame = QColor(ACCENT)
        if t >= 0.5:
            frame.setAlpha(max(70, 220 - int(25 * t)))
        painter.setPen(QPen(frame, 4.0 if t < 0.5 else 1.5))
        painter.setBrush(Qt.NoBrush)
        painter.drawPolygon(polygon)

    def draw_year_marks(self, painter: QPainter, marks: list[tuple[QPointF, int]]) -> None:
        font = QFont(self.font())
        font.setBold(True)
        painter.setFont(font)
        for corner, year in marks:
            painter.setPen(QPen(ACCENT, 1, Qt.DotLine))
            painter.drawLine(QPointF(corner.x(), TOP_MARGIN - 8), QPointF(corner.x(), corner.y() - 2))
            painter.setPen(ACCENT)
            painter.drawText(QPointF(corner.x() + 4, TOP_MARGIN - 10), str(year))

    def draw_caption(self, painter: QPainter, covers_bottom: float) -> None:
        issue = self.issues[self.target]
        font = QFont(self.font())
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() + 1)
        painter.setFont(font)
        rect = QRectF(0, covers_bottom + 4, self.width(), BOTTOM_MARGIN - 6)
        if issue.issue_id == self.current_issue_id:
            hint, color = "NOW READING", ACCENT
        else:
            hint, color = "CLICK COVER TO READ", QColor("#9da2a8")
        metrics = painter.fontMetrics()
        date_text = f"{issue.display_date}   "
        total = metrics.horizontalAdvance(date_text) + metrics.horizontalAdvance(hint)
        x = (self.width() - total) / 2
        painter.setPen(QColor("#ffffff"))
        painter.drawText(QRectF(x, rect.y(), total, rect.height()), Qt.AlignLeft | Qt.AlignVCenter, date_text)
        painter.setPen(color)
        painter.drawText(QRectF(x, rect.y(), total, rect.height()), Qt.AlignRight | Qt.AlignVCenter, hint)

    def index_at(self, point: QPointF) -> int | None:
        for index, polygon in reversed(self.hit_areas):
            if polygon.containsPoint(point, Qt.OddEvenFill):
                return index
        return None

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return
        self.setFocus()
        index = self.index_at(QPointF(event.pos()))
        if index is None:
            return
        if index == self.target:
            self.activate(index)
        else:
            self.scroll_to(index)

    def mouseDoubleClickEvent(self, event) -> None:
        self.mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        index = self.index_at(QPointF(event.pos()))
        if index is None:
            self.unsetCursor()
            self.setToolTip("")
        else:
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip(self.issues[index].display_date)
        super().mouseMoveEvent(event)

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta()
        self.wheel_remainder += delta.y() or delta.x()
        steps = int(self.wheel_remainder / 120)
        if steps:
            self.wheel_remainder -= steps * 120
            self.scroll_to(self.target - steps)
        event.accept()

    def keyPressEvent(self, event) -> None:
        moves = {
            Qt.Key_Left: -1,
            Qt.Key_Right: 1,
            Qt.Key_PageUp: -PAGE_STEP,
            Qt.Key_PageDown: PAGE_STEP,
        }
        key = event.key()
        if key in moves:
            self.scroll_to(self.target + moves[key])
        elif key == Qt.Key_Home:
            self.scroll_to(0)
        elif key == Qt.Key_End:
            self.scroll_to(len(self.issues) - 1)
        elif key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space) and self.issues:
            self.activate(self.target)
        else:
            super().keyPressEvent(event)
