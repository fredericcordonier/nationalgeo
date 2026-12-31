"""Dark theme loosely modelled on the original Complete National Geographic software."""
from __future__ import annotations

from PyQt5.QtCore import QRectF, Qt
from PyQt5.QtGui import QColor, QFont, QIcon, QPainter, QPalette, QPixmap
from PyQt5.QtWidgets import QApplication, QStyleFactory

ACCENT = "#ffcc00"

STYLESHEET = f"""
QWidget {{
    font-family: "Segoe UI", "Helvetica Neue", Arial, sans-serif;
    font-size: 9pt;
}}
QMainWindow, QSplitter {{
    background: #1b1d20;
}}
QSplitter::handle {{
    background: #0c0d0f;
}}
QSplitter::handle:horizontal {{ width: 3px; }}
QSplitter::handle:vertical {{ height: 3px; }}

#readingBar, #sectionBar {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #565b61, stop:0.48 #3a3e43, stop:0.52 #2f3237, stop:1 #24272b);
    border-top: 1px solid #6a7076;
    border-bottom: 1px solid #0a0b0c;
}}
#sectionBar QLabel, #readingBar QLabel {{
    color: #c9cdd2;
    font-weight: bold;
    background: transparent;
}}
QLabel#sectionTitle {{
    color: #ffffff;
    font-weight: bold;
    padding: 6px 10px;
    border-left: 3px solid {ACCENT};
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #4b5056, stop:0.5 #33373c, stop:1 #26292d);
}}
#sectionBar QLabel#sectionTitle {{
    background: transparent;
}}
QToolButton#sectionToggle {{
    color: #ffffff;
    font-weight: bold;
    text-align: left;
    padding: 5px 8px;
    border: none;
    border-left: 3px solid {ACCENT};
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #4b5056, stop:0.5 #33373c, stop:1 #26292d);
}}
QToolButton#sectionToggle:hover {{
    color: {ACCENT};
}}
QToolButton#sectionToggle:!checked {{
    border-left: 3px solid #6b5a12;
}}

QPushButton {{
    color: #f2f2f2;
    font-weight: bold;
    padding: 6px 14px;
    border: 1px solid #0d0e10;
    border-bottom: 2px solid #6b5a12;
    border-radius: 2px;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #5c6268, stop:0.48 #3f4449, stop:0.52 #34383d, stop:1 #2a2d31);
}}
QPushButton:hover {{
    border-bottom: 2px solid {ACCENT};
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #6a7076, stop:0.48 #4a4f55, stop:0.52 #3e4247, stop:1 #313439);
}}
QPushButton:pressed, QPushButton:checked {{
    color: {ACCENT};
    border-bottom: 2px solid {ACCENT};
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #1d1f22, stop:1 #2e3236);
}}
QPushButton:disabled {{
    color: #686d73;
    border-bottom: 2px solid #33363a;
}}
QPushButton::menu-indicator {{
    subcontrol-origin: padding;
    subcontrol-position: right center;
    right: 6px;
}}

QComboBox {{
    padding: 3px 8px;
    min-width: 60px;
}}
QComboBox QAbstractItemView {{
    background: #1d2023;
    border: 1px solid #000000;
    selection-background-color: {ACCENT};
    selection-color: #000000;
    outline: 0;
}}

QLineEdit {{
    color: #f0f0f0;
    background: #121416;
    border: 1px solid #3a3e43;
    border-radius: 2px;
    padding: 5px;
    selection-background-color: {ACCENT};
    selection-color: #000000;
}}
QLineEdit:focus {{
    border: 1px solid {ACCENT};
}}

QListWidget {{
    color: #dcdfe3;
    background: #121416;
    border: 1px solid #2a2d31;
    outline: 0;
}}
QListWidget::item {{
    padding: 3px 4px;
}}
QListWidget::item:hover {{
    background: #2a2e33;
}}
QListWidget::item:selected {{
    background: {ACCENT};
    color: #000000;
}}

QCheckBox {{
    color: #c9cdd2;
    spacing: 6px;
    padding: 2px 4px;
}}
QCheckBox::indicator {{
    width: 11px;
    height: 11px;
    border: 1px solid #7a8087;
    border-radius: 2px;
    background: #121416;
}}
QCheckBox::indicator:hover {{
    border-color: {ACCENT};
}}
QCheckBox::indicator:checked {{
    border-color: {ACCENT};
    background: {ACCENT};
}}

QMenu {{
    color: #e8e8e8;
    background: #24272b;
    border: 1px solid #000000;
    padding: 4px 0;
}}
QMenu::item {{
    padding: 5px 26px 5px 14px;
}}
QMenu::item:selected {{
    background: {ACCENT};
    color: #000000;
}}
QMenu::separator {{
    height: 1px;
    background: #3a3e43;
    margin: 4px 8px;
}}

QGraphicsView {{
    background: #0b0c0d;
    border: none;
}}

QTextBrowser#pageText {{
    color: #000000;
    background: #ffffff;
    border: none;
    font-family: "Garamond", "EB Garamond", "Adobe Garamond Pro", "Times New Roman", "Times", serif;
    font-size: 12pt;
    selection-background-color: #b4d5fe;
    selection-color: #000000;
}}

QScrollBar:vertical {{
    background: #121416;
    width: 11px;
    margin: 0;
}}
QScrollBar:horizontal {{
    background: #121416;
    height: 11px;
    margin: 0;
}}
QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
    background: #4a4f55;
    border-radius: 4px;
    margin: 2px;
}}
QScrollBar::handle:vertical {{ min-height: 24px; }}
QScrollBar::handle:horizontal {{ min-width: 24px; }}
QScrollBar::handle:hover {{
    background: {ACCENT};
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    width: 0;
    height: 0;
}}
QScrollBar::add-page, QScrollBar::sub-page {{
    background: none;
}}

QStatusBar {{
    color: #bfc3c8;
    background: #111315;
    border-top: 1px solid #000000;
}}
QToolTip {{
    color: #f0f0f0;
    background: #2b2e32;
    border: 1px solid {ACCENT};
    padding: 3px;
}}
"""


def dark_palette() -> QPalette:
    palette = QPalette()
    colors = {
        QPalette.Window: "#1b1d20",
        QPalette.WindowText: "#e6e6e6",
        QPalette.Base: "#121416",
        QPalette.AlternateBase: "#1f2225",
        QPalette.ToolTipBase: "#2b2e32",
        QPalette.ToolTipText: "#f0f0f0",
        QPalette.Text: "#e6e6e6",
        QPalette.Button: "#34383d",
        QPalette.ButtonText: "#f0f0f0",
        QPalette.BrightText: ACCENT,
        QPalette.Highlight: ACCENT,
        QPalette.HighlightedText: "#000000",
        QPalette.Link: ACCENT,
        QPalette.PlaceholderText: "#868b92",
    }
    for role, color in colors.items():
        palette.setColor(role, QColor(color))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        palette.setColor(QPalette.Disabled, role, QColor("#686d73"))
    return palette


def app_icon() -> QIcon:
    """The yellow portrait frame, drawn at the usual icon sizes."""
    icon = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        width = size * 0.72
        border = max(2.0, round(size * 0.13))
        frame = QRectF((size - width) / 2, 0, width, size)
        painter.fillRect(frame, QColor(ACCENT))
        painter.setCompositionMode(QPainter.CompositionMode_Clear)
        painter.fillRect(frame.adjusted(border, border, -border, -border), Qt.transparent)
        painter.end()
        icon.addPixmap(pixmap)
    return icon


def apply_dark_theme(app: QApplication) -> None:
    app.setStyle(QStyleFactory.create("Fusion"))
    app.setPalette(dark_palette())
    app.setStyleSheet(STYLESHEET)
    app.setWindowIcon(app_icon())
    # Uppercase button captions like the original, without changing their text().
    button_font = QFont(app.font())
    button_font.setCapitalization(QFont.AllUppercase)
    app.setFont(button_font, "QPushButton")
