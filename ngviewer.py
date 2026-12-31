from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
import sys
from pathlib import Path

from PyQt5.QtCore import Qt, QUrl, pyqtSignal
from PIL import Image, ImageChops, ImageFilter, ImageStat

from ngbookmarks import Bookmark, BookmarkStore, default_bookmark_name, description_html, find_urls
from ngcategories import DEFAULT_MIN_SCORE, CategoryIndex
from ngconfig import (
    DEFAULT_BOOKMARKS_FILE,
    DEFAULT_CONFIG_FILE,
    DEFAULT_DATA_ROOT,
    DEFAULT_USER_CONFIG_FILE,
    application_dir,
    load_data_root,
    load_user_config,
    resolve_image_path,
    save_user_config,
)
from ngcoverflow import CoverFlow, load_cover_issues
from ngocr import DEFAULT_OCR_DB, WORD, matching_lines, page_paragraphs, parse_query, search as search_ocr
from ngstyle import apply_dark_theme
from PyQt5.QtGui import QBrush, QColor, QDesktopServices, QImage, QPainter, QPen, QPixmap, QTransform
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWIDGETSIZE_MAX,
    QWidget,
)


DEFAULT_ZOOM_SCALE = 1.2
# "Include weak matches" shows every stored category link, however low its score.
WEAK_MIN_SCORE = 0.0
MIN_CATEGORY_QUERY = 2
SEARCH_LIMIT = 200
# Text enhancement: ink tone curve and the fraction of the paper level mapped to pure white.
TEXT_GAMMA = 2.3
TEXT_WHITE_POINT = 0.95


def enhance_text_image(image: Image.Image) -> Image.Image:
    """Darken printed text on paper areas, leaving photographs untouched.

    The local background (brightest colour around each pixel) is compared with
    the page's paper colour to build a mask of paper regions. There, each channel
    is rescaled to the paper colour, near-paper JPEG noise is clipped to white and
    a gamma curve pulls grey ink towards black.
    """
    image = image.convert("RGB")
    # Max over ~20 px (at quarter scale) is wider than glyphs, so it yields the paper around text.
    background = image.reduce(4).filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(1.5))
    luminance = background.convert("L")
    histogram = luminance.histogram()
    target = sum(histogram) * 0.15
    cutoff = 255
    count = 0
    for value in range(255, -1, -1):
        count += histogram[value]
        if count >= target:
            cutoff = value
            break
    brightest = luminance.point(lambda value: 255 if value >= cutoff else 0)
    paper = tuple(max(1, round(channel)) for channel in ImageStat.Stat(background, brightest).median)

    distance = ImageChops.difference(background, Image.new("RGB", background.size, paper)).convert("L")
    mask = distance.point(lambda value: 255 if value <= 10 else 0 if value >= 23 else round(255 * (23 - value) / 13))
    mask = mask.resize(image.size, Image.BILINEAR)

    lut: list[int] = []
    for level in paper:
        white = level * TEXT_WHITE_POINT
        lut += [round(255 * min(1.0, value / white) ** TEXT_GAMMA) for value in range(256)]
    text = image.point(lut).filter(ImageFilter.UnsharpMask(radius=1.0, percent=50, threshold=4))
    return Image.composite(text, image, mask)


def page_text_html(paragraphs: list[str], terms: list[tuple[str, bool]]) -> str:
    """Paragraphs as HTML, with the words matching the search terms highlighted."""
    def highlight(paragraph: str) -> str:
        parts: list[str] = []
        end = 0
        for match in WORD.finditer(paragraph):
            word = match.group(0).lower()
            if any(word == term or (prefix and word.startswith(term)) for term, prefix in terms):
                parts.append(html.escape(paragraph[end:match.start()]))
                parts.append(f'<span style="background-color: #ffe066;">{html.escape(match.group(0))}</span>')
                end = match.end()
        parts.append(html.escape(paragraph[end:]))
        return "".join(parts)

    return "".join(f"<p>{highlight(paragraph)}</p>" for paragraph in paragraphs)


def section_title(text: str) -> QLabel:
    label = QLabel(text.upper())
    label.setObjectName("sectionTitle")
    return label


class CollapsibleSection(QWidget):
    """A titled panel whose body folds away under its header, for use in a vertical splitter."""

    expandedChanged = pyqtSignal(bool)

    def __init__(self, title: str, body: QWidget, expanded: bool = True) -> None:
        super().__init__()
        self.body = body
        self.header = QToolButton()
        self.header.setObjectName("sectionToggle")
        self.header.setText(title.upper())
        self.header.setCheckable(True)
        self.header.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.header.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.header.setFocusPolicy(Qt.NoFocus)
        self.header.toggled.connect(self.set_expanded)
        # Height to give back to the section when it is unfolded.
        self.expanded_height = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self.header)
        layout.addWidget(body, 1)
        self.header.setChecked(expanded)
        self.set_expanded(expanded)

    def is_expanded(self) -> bool:
        return self.header.isChecked()

    def set_expanded(self, expanded: bool) -> None:
        if expanded != self.header.isChecked():
            self.header.setChecked(expanded)  # Re-enters through the toggled signal.
            return
        if not expanded and self.body.isVisible():
            self.expanded_height = self.height()
        self.header.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.body.setVisible(expanded)
        self.setMaximumHeight(QWIDGETSIZE_MAX if expanded else self.header.sizeHint().height())
        self.expandedChanged.emit(expanded)


def load_zoom_scale(config_file: Path) -> float:
    if not config_file.is_file():
        return DEFAULT_ZOOM_SCALE

    with config_file.open("r", encoding="utf-8") as file:
        config = json.load(file)

    zoom_scale = config.get("zoom_scale", DEFAULT_ZOOM_SCALE)
    if zoom_scale not in (1.0, 1.2):
        raise ValueError("zoom_scale must be 1.0 or 1.2")
    return float(zoom_scale)


class ZoomGraphicsView(QGraphicsView):
    pageStepRequested = pyqtSignal(int)
    supplementReturnRequested = pyqtSignal()

    def __init__(self, scene: QGraphicsScene) -> None:
        super().__init__(scene)
        self.zoom_enabled = False
        self.zoom_scale = DEFAULT_ZOOM_SCALE
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        # Pages are only ~600 px wide: nearest-neighbour scaling makes small text uneven.
        self.setRenderHint(QPainter.SmoothPixmapTransform)

    def set_zoom(self, enabled: bool, scale: float) -> None:
        self.zoom_enabled = enabled
        self.zoom_scale = scale
        self.resetTransform()
        if enabled:
            self.scale(scale, scale)

    def mouseMoveEvent(self, event) -> None:
        if self.zoom_enabled:
            scene_point = self.mapToScene(event.pos())
            self.centerOn(scene_point)
        super().mouseMoveEvent(event)

    def keyPressEvent(self, event) -> None:
        steps = {Qt.Key_Left: -1, Qt.Key_Right: 1}
        if event.key() in steps:
            self.pageStepRequested.emit(steps[event.key()])
        elif event.key() == Qt.Key_Escape:
            self.supplementReturnRequested.emit()
        else:
            super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        self.supplementReturnRequested.emit()
        super().mouseDoubleClickEvent(event)


class BookmarkDialog(QDialog):
    """Ask for an optional bookmark name and description, pre-filled when editing."""

    def __init__(
        self,
        default_name: str,
        parent: QWidget | None = None,
        bookmark: Bookmark | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit bookmark" if bookmark else "Add bookmark")
        self.resize(420, 220)
        self.default_name = default_name
        self.name_edit = QLineEdit(bookmark.name if bookmark else "")
        self.name_edit.setPlaceholderText(default_name)
        self.description_edit = QPlainTextEdit(bookmark.description if bookmark else "")
        self.description_edit.setPlaceholderText("Optional description")

        form = QFormLayout()
        form.addRow("Name", self.name_edit)
        form.addRow("Description", self.description_edit)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def name(self) -> str:
        return self.name_edit.text().strip() or self.default_name

    def description(self) -> str:
        return self.description_edit.toPlainText().strip()


class Viewer(QMainWindow):
    def __init__(
        self,
        catalog_file: Path,
        zoom_scale: float = DEFAULT_ZOOM_SCALE,
        data_root: Path = DEFAULT_DATA_ROOT,
        ocr_file: Path | None = None,
        user_config_file: Path | None = None,
        bookmarks_file: Path | None = None,
    ) -> None:
        super().__init__()
        self.catalog_file = catalog_file
        self.data_root = data_root
        self.user_config_file = user_config_file
        self.user_config = load_user_config(user_config_file) if user_config_file is not None else {}
        self.bookmarks = BookmarkStore(bookmarks_file)
        self.connection = sqlite3.connect(str(catalog_file))
        self.ocr_connection = (
            sqlite3.connect(f"file:{ocr_file}?mode=ro", uri=True) if ocr_file and ocr_file.is_file() else None
        )
        # Words of the current text search, highlighted on every page shown.
        self.search_terms: list[tuple[str, bool]] = []
        self.ordinary_pages: list[tuple] = []
        self.supplements: list[tuple] = []
        self.current_supplement: tuple | None = None
        self.spreads: list[dict[str, tuple | None]] = []
        self.articles: list[tuple[str, str, str]] = []
        self.spread_of_image: dict[str, int] = {}
        self.page_index = 0
        # Side of the spread whose text the page text panel shows.
        self.text_side = "left"
        self.zoom_scale = zoom_scale
        self.zoom_enabled = bool(self.user_config.get("zoom_enabled", False))
        self.text_enhancement_enabled = bool(self.user_config.get("text_enhancement_enabled", False))
        self.landscape = bool(self.user_config.get("landscape", False))

        self.setWindowTitle("National Geographic Catalogue Viewer")
        self.resize(1360, 900)

        central = QWidget()
        outer_layout = QVBoxLayout(central)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)

        reading_panel = QWidget()
        reading_layout = QVBoxLayout(reading_panel)
        reading_layout.setContentsMargins(0, 0, 0, 0)
        reading_layout.setSpacing(0)

        reading_bar = QFrame()
        reading_bar.setObjectName("readingBar")
        bar_layout = QHBoxLayout(reading_bar)
        bar_layout.setContentsMargins(8, 6, 8, 6)
        bar_layout.setSpacing(4)

        self.issues_button = QPushButton("Browse issues")
        self.issues_button.setCheckable(True)
        self.issues_button.setChecked(True)
        self.issues_button.setToolTip("Show or hide the cover browser")
        bar_layout.addWidget(self.issues_button)
        bar_layout.addSpacing(12)

        self.previous_button = QPushButton("\u25c0  Previous")
        self.next_button = QPushButton("Next  \u25b6")
        self.previous_button.setToolTip("Previous pages (Left arrow)")
        self.next_button.setToolTip("Next pages (Right arrow)")
        self.previous_button.clicked.connect(self.previous_pages)
        self.next_button.clicked.connect(self.next_pages)
        bar_layout.addWidget(self.previous_button)
        bar_layout.addWidget(self.next_button)

        self.zoom_button = QPushButton("Zoom: Fit")
        self.zoom_button.setCheckable(True)
        self.zoom_button.clicked.connect(self.toggle_zoom)
        bar_layout.addWidget(self.zoom_button)

        self.landscape_button = QPushButton("Pages: Portrait")
        self.landscape_button.setCheckable(True)
        self.landscape_button.setToolTip("Turn pages printed sideways a quarter turn right and stack them")
        self.landscape_button.clicked.connect(self.toggle_landscape)
        bar_layout.addWidget(self.landscape_button)

        self.text_button = QPushButton("Text: Original")
        self.text_button.setCheckable(True)
        self.text_button.clicked.connect(self.toggle_text_enhancement)
        bar_layout.addWidget(self.text_button)
        bar_layout.addSpacing(12)

        self.bookmark_button = QPushButton("\u2605 Bookmark")
        self.bookmark_button.setToolTip("Bookmark the page being viewed")
        self.bookmark_button.clicked.connect(self.bookmark_current_page)
        bar_layout.addWidget(self.bookmark_button)

        self.page_text_button = QPushButton("\u00b6 Page text")
        self.page_text_button.setCheckable(True)
        self.page_text_button.setToolTip("Show the OCR text of a page in place of the side panels")
        bar_layout.addWidget(self.page_text_button)
        bar_layout.addSpacing(12)

        # Buttons must not keep the focus, so the arrow keys keep turning pages in the view.
        for button in (self.issues_button, self.previous_button, self.next_button,
                       self.zoom_button, self.landscape_button, self.text_button,
                       self.bookmark_button, self.page_text_button):
            button.setFocusPolicy(Qt.NoFocus)

        self.article_selector = QComboBox()
        self.article_selector.activated.connect(self.jump_to_article)
        bar_layout.addWidget(QLabel("ARTICLE"))
        bar_layout.addWidget(self.article_selector, 1)
        reading_layout.addWidget(reading_bar)

        self.issue_panel = QWidget()
        issue_layout = QVBoxLayout(self.issue_panel)
        issue_layout.setContentsMargins(0, 0, 0, 0)
        issue_layout.setSpacing(0)

        issue_bar = QFrame()
        issue_bar.setObjectName("sectionBar")
        issue_bar_layout = QHBoxLayout(issue_bar)
        issue_bar_layout.setContentsMargins(0, 3, 8, 3)
        issue_bar_layout.addWidget(section_title("All issues"))
        issue_bar_layout.addStretch(1)

        self.decade_selector = QComboBox()
        self.year_selector = QComboBox()
        self.issue_selector = QComboBox()

        self.decade_selector.currentIndexChanged.connect(lambda _index: self.populate_years())
        self.year_selector.currentIndexChanged.connect(lambda _index: self.populate_issues())
        self.issue_selector.currentIndexChanged.connect(lambda _index: self.load_issue())

        for label, selector in (
            ("DECADE", self.decade_selector),
            ("YEAR", self.year_selector),
            ("ISSUE", self.issue_selector),
        ):
            issue_bar_layout.addSpacing(8)
            issue_bar_layout.addWidget(QLabel(label))
            issue_bar_layout.addWidget(selector)
        self.issue_selector.setMinimumWidth(110)
        issue_layout.addWidget(issue_bar)

        self.cover_flow = CoverFlow(load_cover_issues(self.connection), data_root)
        self.cover_flow.issueActivated.connect(self.open_issue)
        issue_layout.addWidget(self.cover_flow, 1)
        self.issues_button.toggled.connect(self.issue_panel.setVisible)

        self.scene = QGraphicsScene(self)
        self.view = ZoomGraphicsView(self.scene)
        self.view.setAlignment(Qt.AlignCenter)
        self.view.setDragMode(QGraphicsView.ScrollHandDrag)
        self.view.pageStepRequested.connect(self.step_pages)
        self.view.supplementReturnRequested.connect(self.return_from_supplement)
        reading_layout.addWidget(self.view, 1)

        self.right_panel = QSplitter(Qt.Vertical)
        self.right_panel.setChildrenCollapsible(False)
        folded = self.user_config.get("folded_panels", [])
        folded = set(folded) if isinstance(folded, list) else set()
        self.sections: dict[str, CollapsibleSection] = {}
        for key, title, body in (
            ("bookmarks", "Bookmarks", self.build_bookmark_panel()),
            ("text_search", "Text search", self.build_search_panel()),
            ("categories", "Categories", self.build_category_panel()),
        ):
            section = CollapsibleSection(title, body, key not in folded)
            section.expandedChanged.connect(
                lambda expanded, section=section: self.rebalance_right_panel(section, expanded)
            )
            self.sections[key] = section
            self.right_panel.addWidget(section)

        supplement_panel = QWidget()
        supplement_layout = QVBoxLayout(supplement_panel)
        supplement_layout.setContentsMargins(0, 0, 0, 0)
        supplement_layout.setSpacing(0)
        supplement_layout.addWidget(section_title("Supplementary images"))
        self.supplement_list = QListWidget()
        self.supplement_list.itemActivated.connect(self.open_supplement)
        supplement_layout.addWidget(self.supplement_list)
        self.right_panel.addWidget(supplement_panel)
        self.right_panel.setSizes([190, 280, 280, 120])

        # The page text replaces the side panels while it is shown.
        self.side_stack = QStackedWidget()
        self.side_stack.addWidget(self.right_panel)
        self.side_stack.addWidget(self.build_page_text_panel())
        self.page_text_button.toggled.connect(self.show_page_text)

        reading_splitter = QSplitter(Qt.Horizontal)
        reading_splitter.addWidget(reading_panel)
        reading_splitter.addWidget(self.side_stack)
        reading_splitter.setStretchFactor(0, 1)
        reading_splitter.setSizes([1000, 340])

        main_splitter = QSplitter(Qt.Vertical)
        main_splitter.addWidget(self.issue_panel)
        main_splitter.addWidget(reading_splitter)
        main_splitter.setStretchFactor(1, 1)
        main_splitter.setSizes([290, 580])
        outer_layout.addWidget(main_splitter, 1)
        self.setCentralWidget(central)

        self.status = QStatusBar()
        self.setStatusBar(self.status)

        self.issues_button.setChecked(bool(self.user_config.get("browse_issues", True)))
        self.zoom_button.setChecked(self.zoom_enabled)
        self.zoom_button.setText(f"Zoom: {int(self.zoom_scale * 100)}%" if self.zoom_enabled else "Zoom: Fit")
        self.landscape_button.setChecked(self.landscape)
        self.landscape_button.setText("Pages: Landscape" if self.landscape else "Pages: Portrait")
        self.text_button.setChecked(self.text_enhancement_enabled)
        self.text_button.setText("Text: Enhanced" if self.text_enhancement_enabled else "Text: Original")
        self.page_text_button.setChecked(bool(self.user_config.get("page_text", False)))

        self.populate_decades()
        self.restore_user_page()

    def restore_user_page(self) -> None:
        issue_date = self.user_config.get("issue_date")
        image_id = self.user_config.get("page_image_id")
        if isinstance(issue_date, str):
            self.open_page(issue_date, image_id if isinstance(image_id, str) else None)

    def open_page(self, issue_date: str, image_id: str | None) -> bool:
        """Show the page ``image_id`` (ordinary or supplementary) of the issue dated ``issue_date``."""
        issue = self.connection.execute(
            "SELECT id FROM issues WHERE display_date=?", (issue_date,)
        ).fetchone()
        if issue is None:
            return False

        self.select_issue(issue[0])
        self.load_issue(image_id)
        supplement = next((page for page in self.supplements if page[0] == image_id), None)
        if supplement is not None:
            self.display_supplement(supplement)
        return True

    def current_page(self) -> tuple[str, str, str, int | None] | None:
        """(issue date, image id, article, printed page) of the page being viewed."""
        issue = self.connection.execute(
            "SELECT display_date FROM issues WHERE id=?", (self.issue_selector.currentData(),)
        ).fetchone()
        if issue is None:
            return None
        if self.current_supplement is not None:
            image_id, title, *_rest = self.current_supplement
            return issue[0], image_id, title or "Supplement", self.current_supplement[4]
        if not self.spreads:
            return None
        spread = self.spreads[self.page_index]
        page = spread["left"] or spread["right"]
        if page is None:
            return None
        article_index = self.current_article_index()
        article = self.articles[article_index][2] if article_index >= 0 else ""
        return issue[0], page[0], article, page[4]

    def add_bookmark(self, name: str = "", description: str = "") -> Bookmark | None:
        """Bookmark the current page; a blank name defaults to the article and page number."""
        page = self.current_page()
        if page is None:
            return None
        issue_date, image_id, article, printed_page = page
        name = name.strip() or default_bookmark_name(article, printed_page, image_id)
        bookmark = self.bookmarks.add(issue_date, image_id, article, printed_page, name, description.strip())
        self.populate_bookmarks(bookmark.id)
        self.status.showMessage(f"Bookmark added: {bookmark.name}", 5000)
        return bookmark

    def bookmark_current_page(self) -> None:
        page = self.current_page()
        if page is None:
            self.status.showMessage("No page to bookmark", 5000)
            return
        _issue_date, image_id, article, printed_page = page
        dialog = BookmarkDialog(default_bookmark_name(article, printed_page, image_id), self)
        if dialog.exec_() == QDialog.Accepted:
            self.add_bookmark(dialog.name(), dialog.description())

    def build_bookmark_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.bookmark_label = QLabel()
        self.bookmark_list = QListWidget()
        self.bookmark_list.setWordWrap(True)
        self.bookmark_list.itemActivated.connect(lambda item: self.open_bookmark(item.data(Qt.UserRole)))
        self.bookmark_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.bookmark_list.customContextMenuRequested.connect(self.show_bookmark_menu)
        self.bookmark_list.currentItemChanged.connect(self.show_bookmark_description)
        # Selectable description of the current bookmark, with clickable links.
        self.bookmark_description = QTextBrowser()
        self.bookmark_description.setOpenExternalLinks(True)
        self.bookmark_description.setMaximumHeight(90)
        self.bookmark_description.setPlaceholderText("Description of the selected bookmark")
        layout.addWidget(self.bookmark_label)
        layout.addWidget(self.bookmark_list, 1)
        layout.addWidget(self.bookmark_description)
        self.populate_bookmarks()
        return panel

    def show_bookmark_description(self, item: QListWidgetItem | None, _previous=None) -> None:
        bookmark: Bookmark | None = item.data(Qt.UserRole) if item is not None else None
        self.bookmark_description.setHtml(description_html(bookmark.description) if bookmark else "")

    def populate_bookmarks(self, current_id: int | None = None) -> None:
        self.bookmark_list.clear()
        bookmarks = self.bookmarks.list()
        for bookmark in bookmarks:
            page_text = f"p. {bookmark.printed_page}" if bookmark.printed_page is not None else bookmark.image_id
            details = " - ".join(part for part in (bookmark.issue_date, page_text, bookmark.article) if part)
            lines = [bookmark.name, details]
            if bookmark.description:
                lines.append(bookmark.description)
            item = QListWidgetItem("\n".join(lines))
            item.setData(Qt.UserRole, bookmark)
            item.setToolTip(f"Created {bookmark.created_at.replace('T', ' ')}")
            self.bookmark_list.addItem(item)
            if bookmark.id == current_id:
                self.bookmark_list.setCurrentItem(item)
        self.bookmark_label.setText(
            f"{len(bookmarks)} bookmark{'s' if len(bookmarks) != 1 else ''} - double-click to open"
            if bookmarks else "No bookmarks yet - use \u2605 Bookmark while reading"
        )

    def show_bookmark_menu(self, position) -> None:
        item = self.bookmark_list.itemAt(position)
        if item is None:
            return
        bookmark: Bookmark = item.data(Qt.UserRole)
        menu = QMenu(self.bookmark_list)
        menu.addAction("Go to page").triggered.connect(lambda: self.open_bookmark(bookmark))
        urls = find_urls(bookmark.description)
        if urls:
            menu.addSeparator()
        for url in urls:
            label = (url if len(url) <= 60 else url[:57] + "...").replace("&", "&&")
            menu.addAction(f"Open {label}").triggered.connect(
                lambda _checked=False, url=url: QDesktopServices.openUrl(QUrl(url))
            )
            menu.addAction(f"Copy {label}").triggered.connect(
                lambda _checked=False, url=url: QApplication.clipboard().setText(url)
            )
        if bookmark.description:
            menu.addAction("Copy description").triggered.connect(
                lambda: QApplication.clipboard().setText(bookmark.description)
            )
        menu.addSeparator()
        menu.addAction("Edit bookmark...").triggered.connect(lambda: self.edit_bookmark_dialog(bookmark))
        menu.addAction("Delete bookmark").triggered.connect(lambda: self.confirm_delete_bookmark(bookmark))
        menu.exec_(self.bookmark_list.viewport().mapToGlobal(position))

    def edit_bookmark_dialog(self, bookmark: Bookmark) -> None:
        default_name = default_bookmark_name(bookmark.article, bookmark.printed_page, bookmark.image_id)
        dialog = BookmarkDialog(default_name, self, bookmark)
        if dialog.exec_() == QDialog.Accepted:
            self.edit_bookmark(bookmark, dialog.name(), dialog.description())

    def edit_bookmark(self, bookmark: Bookmark, name: str, description: str) -> None:
        name = name.strip() or default_bookmark_name(bookmark.article, bookmark.printed_page, bookmark.image_id)
        self.bookmarks.update(bookmark.id, name, description.strip())
        self.populate_bookmarks(bookmark.id)

    def confirm_delete_bookmark(self, bookmark: Bookmark) -> None:
        answer = QMessageBox.question(self, "Delete bookmark", f"Delete the bookmark \u201c{bookmark.name}\u201d?")
        if answer == QMessageBox.Yes:
            self.delete_bookmark(bookmark)

    def delete_bookmark(self, bookmark: Bookmark) -> None:
        self.bookmarks.delete(bookmark.id)
        self.populate_bookmarks()

    def rebalance_right_panel(self, section: CollapsibleSection, expanded: bool) -> None:
        """Hand a folded section's height to the open panels, and take it back when it unfolds."""
        sizes = self.right_panel.sizes()
        if not any(sizes):
            return  # Not laid out yet: the initial sizes apply.
        index = self.right_panel.indexOf(section)
        others = [
            i for i in range(len(sizes))
            if i != index and not (isinstance(widget := self.right_panel.widget(i), CollapsibleSection)
                                   and not widget.is_expanded())
        ]
        if not others:
            return
        if expanded:
            target = max(section.expanded_height, 150)
            needed = target - sizes[index]
            for i in sorted(others, key=lambda i: -sizes[i]):
                taken = min(needed, max(0, sizes[i] - 80))
                sizes[i] -= taken
                sizes[index] += taken
                needed -= taken
                if needed <= 0:
                    break
        else:
            freed = sizes[index] - section.maximumHeight()
            sizes[index] -= freed
            total = sum(sizes[i] for i in others) or 1
            for i in others:
                sizes[i] += freed * sizes[i] // total
        self.right_panel.setSizes(sizes)

    def open_bookmark(self, bookmark: Bookmark) -> bool:
        if not self.open_page(bookmark.issue_date, bookmark.image_id):
            self.status.showMessage(f"Issue {bookmark.issue_date} is not in this catalogue", 5000)
            return False
        return True

    def populate_decades(self) -> None:
        issues = self.connection.execute(
            "SELECT DISTINCT year FROM issues ORDER BY year"
        ).fetchall()

        decades = sorted({f"{year // 10 * 10}s" for (year,) in issues})

        self.decade_selector.blockSignals(True)
        self.decade_selector.clear()
        for decade in decades:
            self.decade_selector.addItem(decade)
        self.decade_selector.blockSignals(False)

        oct_match = re.search(r"(18|19|20)\d{2}", "Oct. 1888")
        if oct_match:
            octave = int(oct_match.group(0))
            self.decade_selector.setCurrentText(f"{octave // 10 * 10}s")
        self.populate_years()

    def populate_years(self, load: bool = True) -> None:
        decade_text = self.decade_selector.currentText()
        if not decade_text:
            return
        decade = int(decade_text[:-1])

        issues = self.connection.execute(
            "SELECT DISTINCT year FROM issues WHERE year BETWEEN ? AND ? ORDER BY year",
            (decade, decade + 9),
        ).fetchall()

        self.year_selector.blockSignals(True)
        self.year_selector.clear()
        for (year,) in issues:
            self.year_selector.addItem(str(year))
        self.year_selector.blockSignals(False)

        if decade == 1880:
            self.year_selector.setCurrentText("1888")
        self.populate_issues(load)

    def populate_issues(self, load: bool = True) -> None:
        year_text = self.year_selector.currentText()
        if not year_text:
            return

        issues = self.connection.execute(
            "SELECT id, display_date FROM issues WHERE year=? ORDER BY month, day, id",
            (int(year_text),),
        ).fetchall()

        self.issue_selector.blockSignals(True)
        self.issue_selector.clear()
        for issue_id, display_date in issues:
            self.issue_selector.addItem(display_date, issue_id)
        self.issue_selector.blockSignals(False)

        oct_index = self.issue_selector.findText("Oct. 1888")
        if oct_index >= 0:
            self.issue_selector.setCurrentIndex(oct_index)
        elif self.issue_selector.count() > 0:
            self.issue_selector.setCurrentIndex(0)
        if load:
            self.load_issue()

    def load_issue(self, anchor_image_id: str | None = None) -> None:
        """Load the selected issue at its first spread, or at the spread showing ``anchor_image_id``."""
        issue_id = self.issue_selector.currentData()
        if issue_id is None:
            return

        self.ordinary_pages = self.connection.execute(
            """
            SELECT image_id, title, position, side, printed_page,
                   image_role, image_path, inferred
            FROM pages
            WHERE issue_id=? AND is_supplemental=0
            ORDER BY reading_order
            """,
            (issue_id,),
        ).fetchall()
        self.supplements = self.connection.execute(
            """
            SELECT image_id, title, position, side, printed_page,
                   image_role, image_path, inferred
            FROM pages
            WHERE issue_id=? AND is_supplemental=1
            ORDER BY id
            """,
            (issue_id,),
        ).fetchall()

        self.supplement_list.clear()
        for image_id, title, position, _side, _printed_page, _role, _path, _inferred in self.supplements:
            label = title or f"{image_id} ({position})"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, image_id)
            self.supplement_list.addItem(item)

        self.build_spreads()
        self.populate_articles(issue_id)
        self.page_index = self.spread_of_image.get(anchor_image_id, 0) if anchor_image_id else 0
        self.cover_flow.set_current_issue(issue_id)
        self.display_pair()

    def build_page_text_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        bar = QFrame()
        bar.setObjectName("sectionBar")
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(0, 3, 6, 3)
        bar_layout.setSpacing(4)
        bar_layout.addWidget(section_title("Page text"))
        bar_layout.addStretch(1)
        self.text_left_button = QPushButton("\u25c0")
        self.text_left_button.setToolTip("Text of the left page")
        self.text_left_button.clicked.connect(lambda: self.show_text_side("left"))
        self.text_page_label = QLabel()
        self.text_page_label.setAlignment(Qt.AlignCenter)
        self.text_page_label.setMinimumWidth(110)
        self.text_right_button = QPushButton("\u25b6")
        self.text_right_button.setToolTip("Text of the right page")
        self.text_right_button.clicked.connect(lambda: self.show_text_side("right"))
        for button in (self.text_left_button, self.text_right_button):
            button.setFocusPolicy(Qt.NoFocus)
        bar_layout.addWidget(self.text_left_button)
        bar_layout.addWidget(self.text_page_label)
        bar_layout.addWidget(self.text_right_button)
        layout.addWidget(bar)

        self.page_text = QTextBrowser()
        self.page_text.setObjectName("pageText")
        self.page_text.setOpenLinks(False)
        self.page_text.document().setDocumentMargin(16)
        layout.addWidget(self.page_text, 1)
        return panel

    def show_page_text(self, visible: bool) -> None:
        self.side_stack.setCurrentIndex(1 if visible else 0)
        self.update_page_text()

    def show_text_side(self, side: str) -> None:
        self.text_side = side
        self.update_page_text()

    def text_pages(self) -> list[tuple[str, tuple]]:
        """(side, page) of the pages being viewed whose text can be shown."""
        if self.current_supplement is not None:
            return [("supplement", self.current_supplement)]
        if not self.spreads:
            return []
        spread = self.spreads[self.page_index]
        return [(side, spread[side]) for side in ("left", "right") if spread[side] is not None]

    def update_page_text(self) -> None:
        if not self.page_text_button.isChecked():
            return
        pages = self.text_pages()
        sides = [side for side, _page in pages]
        index = sides.index(self.text_side) if self.text_side in sides else 0
        self.text_left_button.setEnabled(index > 0)
        self.text_right_button.setEnabled(index < len(pages) - 1)
        if not pages:
            self.text_page_label.clear()
            self.set_page_text_message("No page shown")
            return

        side, page = pages[index]
        image_id, printed_page = page[0], page[4]
        page_text = f"p. {printed_page}" if printed_page is not None else image_id
        self.text_page_label.setText(f"{side.upper()} \u00b7 {page_text}")
        self.text_page_label.setToolTip(image_id)
        if self.ocr_connection is None:
            self.set_page_text_message("No OCR text yet (run ngocr.py build)")
            return
        paragraphs = page_paragraphs(self.ocr_connection, image_id)
        if paragraphs is None:
            self.set_page_text_message("This page has not been OCRed yet")
        elif not paragraphs:
            self.set_page_text_message("No text found on this page")
        else:
            self.page_text.setHtml(page_text_html(paragraphs, self.search_terms))

    def set_page_text_message(self, message: str) -> None:
        self.page_text.setHtml(f'<p align="center" style="color: #777777;"><i>{html.escape(message)}</i></p>')

    def build_search_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.text_search = QLineEdit()
        self.text_search.setPlaceholderText('Search the text (e.g. glacier, "north pole", volcan*)')
        self.text_search.setClearButtonEnabled(True)
        self.text_search.returnPressed.connect(self.run_text_search)
        self.text_search.textChanged.connect(lambda text: None if text.strip() else self.clear_text_search())
        self.search_results_label = QLabel()
        self.search_results_label.setWordWrap(True)
        self.search_results = QListWidget()
        self.search_results.setWordWrap(True)
        self.search_results.itemActivated.connect(self.open_search_result)

        layout.addWidget(self.text_search)
        layout.addWidget(self.search_results_label)
        layout.addWidget(self.search_results, 1)
        if self.ocr_connection is None:
            self.text_search.setEnabled(False)
            self.search_results_label.setText("No OCR text yet (run ngocr.py build)")
        return panel

    def run_text_search(self) -> None:
        self.search_results.clear()
        query = self.text_search.text().strip()
        if self.ocr_connection is None or not query:
            return
        _expression, self.search_terms = parse_query(query)
        try:
            hits = search_ocr(self.ocr_connection, self.connection, query, SEARCH_LIMIT)
        except sqlite3.OperationalError as error:
            self.search_results_label.setText(f"Invalid search: {error}")
            return
        for hit in hits:
            page_text = f"p. {hit.printed_page}" if hit.printed_page is not None else hit.image_id
            heading = " - ".join(part for part in (hit.display_date, page_text, hit.article) if part)
            item = QListWidgetItem(f"{heading}\n{hit.snippet}")
            item.setData(Qt.UserRole, (hit.issue_id, hit.image_id))
            item.setToolTip(hit.snippet)
            self.search_results.addItem(item)
        more = " (first results only)" if len(hits) == SEARCH_LIMIT else ""
        self.search_results_label.setText(
            f"{len(hits)} page{'s' if len(hits) != 1 else ''} found{more} - double-click to open"
        )
        if self.spreads:
            self.display_pair()

    def clear_text_search(self) -> None:
        self.search_results.clear()
        if self.ocr_connection is not None:
            self.search_results_label.clear()
        if self.search_terms:
            self.search_terms = []
            if self.spreads:
                self.display_pair()

    def open_search_result(self, item: QListWidgetItem) -> None:
        issue_id, image_id = item.data(Qt.UserRole)
        self.open_article(issue_id, image_id)

    def add_search_highlights(self, item: QGraphicsPixmapItem, image_id: str) -> None:
        """Draw the lines of ``image_id`` matching the search terms over its page item."""
        if self.ocr_connection is None or not self.search_terms:
            return
        pixmap = item.pixmap()
        # OCR boxes are fractions of the unrotated page; landscape pages are turned 90° right.
        width, height = (pixmap.height(), pixmap.width()) if self.landscape else (pixmap.width(), pixmap.height())
        for x0, y0, x1, y1 in matching_lines(self.ocr_connection, image_id, self.search_terms):
            if self.landscape:
                rect = ((1 - y1) * height, x0 * width, (y1 - y0) * height, (x1 - x0) * width)
            else:
                rect = (x0 * width, y0 * height, (x1 - x0) * width, (y1 - y0) * height)
            highlight = QGraphicsRectItem(*rect, item)
            highlight.setBrush(QBrush(QColor(255, 204, 0, 90)))
            highlight.setPen(QPen(QColor(255, 204, 0, 200), 1))

    def build_category_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.category_index = CategoryIndex.load(self.connection)

        self.category_search = QLineEdit()
        self.category_search.setPlaceholderText("Search categories (e.g. volcano, Egypt)")
        self.category_search.textChanged.connect(self.populate_categories)
        self.category_browse = QPushButton("Browse categories")
        self.category_browse_menu = QMenu(self.category_browse)
        self.category_browse.setMenu(self.category_browse_menu)
        self.category_browse_menu.aboutToShow.connect(
            lambda: self.fill_category_menu(self.category_browse_menu, None)
        )
        self.weak_matches = QCheckBox("Include weak matches")
        self.weak_matches.setToolTip("Also show title matches scoring below 0.5 (mostly noise)")
        self.weak_matches.toggled.connect(self.populate_categories)
        self.weak_matches.toggled.connect(self.category_browse_menu.clear)
        self.category_list = QListWidget()
        self.category_list.currentItemChanged.connect(self.populate_category_articles)
        self.category_articles_label = QLabel()
        self.category_articles = QListWidget()
        self.category_articles.itemActivated.connect(self.open_category_article)

        layout.addWidget(self.category_browse)
        layout.addWidget(self.category_search)
        layout.addWidget(self.weak_matches)
        layout.addWidget(self.category_list, 2)
        layout.addWidget(self.category_articles_label)
        layout.addWidget(self.category_articles, 3)
        if self.category_index is None:
            self.category_browse.setEnabled(False)
            self.category_search.setEnabled(False)
            self.weak_matches.setEnabled(False)
            self.category_articles_label.setText("No categories in this catalogue (run ngcategories.py build)")
        return panel

    def category_min_score(self) -> float:
        return WEAK_MIN_SCORE if self.weak_matches.isChecked() else DEFAULT_MIN_SCORE

    def populate_categories(self) -> None:
        self.category_list.clear()
        self.category_articles.clear()
        self.category_articles_label.clear()
        text = self.category_search.text().strip()
        if self.category_index is None or len(text) < MIN_CATEGORY_QUERY:
            return
        found = self.category_index.find(text, self.category_min_score())
        for category_id, label, path, count in found:
            parent = path.rsplit(" > ", 2)[-2] if " > " in path else ""
            item = QListWidgetItem(f"{label} ({count})" + (f" - {parent}" if parent else ""))
            item.setData(Qt.UserRole, category_id)
            item.setToolTip(path)
            self.category_list.addItem(item)
        self.category_articles_label.setText(f"{len(found)} categories with articles")

    def category_menu_children(self, category_id: int | None) -> list[tuple[int, str, int]]:
        """Non-empty child categories as (id, label, article_count), by label;
        ``None`` gives the top tier (children of the catdb root)."""
        index = self.category_index
        if index is None:
            return []
        if category_id is None:
            roots = [row[0] for row in self.connection.execute("SELECT id FROM categories WHERE parent_id IS NULL")]
            child_ids = [child for root in roots for child in index.children.get(root, ())]
        else:
            child_ids = index.children.get(category_id, [])
        min_score = self.category_min_score()
        rows = [(child, index.labels[child], len(index.article_ids(child, min_score))) for child in child_ids]
        return sorted((row for row in rows if row[2]), key=lambda row: row[1].casefold())

    def fill_category_menu(self, menu: QMenu, category_id: int | None) -> None:
        """Populate one cascade level on first display."""
        if not menu.isEmpty():
            return
        if category_id is not None:
            count = len(self.category_index.article_ids(category_id, self.category_min_score()))
            menu.addAction(f"All of {self.category_index.labels[category_id]} ({count})").triggered.connect(
                lambda _checked=False, cid=category_id: self.show_category_articles(cid)
            )
            menu.addSeparator()
        for child, label, count in self.category_menu_children(category_id):
            text = f"{label} ({count})".replace("&", "&&")
            if self.category_menu_children(child):
                submenu = menu.addMenu(text)
                submenu.aboutToShow.connect(
                    lambda sub=submenu, cid=child: self.fill_category_menu(sub, cid)
                )
            else:
                menu.addAction(text).triggered.connect(
                    lambda _checked=False, cid=child: self.show_category_articles(cid)
                )

    def populate_category_articles(self, item: QListWidgetItem | None, _previous=None) -> None:
        self.category_articles.clear()
        if item is None or self.category_index is None:
            return
        self.show_category_articles(item.data(Qt.UserRole))

    def show_category_articles(self, category_id: int) -> None:
        self.category_articles.clear()
        if self.category_index is None:
            return
        min_score = self.category_min_score()
        hits = self.category_index.articles(category_id, min_score)
        for hit in hits:
            page_text = f" (p. {hit.printed_page})" if hit.printed_page is not None else ""
            weak = "? " if hit.score < DEFAULT_MIN_SCORE else ""
            row = QListWidgetItem(f"{weak}{hit.display_date} - {hit.title}{page_text}")
            row.setData(Qt.UserRole, (hit.issue_id, hit.image_id))
            row.setToolTip(f"Matched: {', '.join(hit.categories)} (score {hit.score:.1f})")
            self.category_articles.addItem(row)
        self.category_articles_label.setText(
            f"{self.category_index.paths[category_id]}: "
            f"{len(hits)} article{'s' if len(hits) != 1 else ''} - double-click to open"
        )

    def open_category_article(self, item: QListWidgetItem) -> None:
        issue_id, image_id = item.data(Qt.UserRole)
        self.open_article(issue_id, image_id)

    def open_article(self, issue_id: int, image_id: str) -> None:
        """Select the issue in the decade/year/issue chain and show the article's spread."""
        self.select_issue(issue_id)
        self.load_issue(image_id)

    def open_issue(self, issue_id: int) -> None:
        self.select_issue(issue_id)
        self.load_issue()

    def select_issue(self, issue_id: int) -> None:
        """Point the decade/year/issue selectors at ``issue_id`` without loading it."""
        (year,) = self.connection.execute("SELECT year FROM issues WHERE id=?", (issue_id,)).fetchone()
        self.decade_selector.blockSignals(True)
        self.decade_selector.setCurrentText(f"{year // 10 * 10}s")
        self.decade_selector.blockSignals(False)
        self.populate_years(load=False)
        self.year_selector.blockSignals(True)
        self.year_selector.setCurrentText(str(year))
        self.year_selector.blockSignals(False)
        self.populate_issues(load=False)
        self.issue_selector.blockSignals(True)
        self.issue_selector.setCurrentIndex(self.issue_selector.findData(issue_id))
        self.issue_selector.blockSignals(False)

    def populate_articles(self, issue_id: int) -> None:
        try:
            rows = self.connection.execute(
                """
                SELECT a.title, a.kind, p.image_id, p.printed_page
                FROM articles a JOIN pages p ON p.id = a.page_id
                WHERE a.issue_id=?
                ORDER BY a.article_order
                """,
                (issue_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []  # Catalogue built before the articles table existed.

        self.articles = []
        for title, kind, image_id, printed_page_number in rows:
            if image_id not in self.spread_of_image:
                continue
            name = title or ""
            if not title:
                page_text = f"page {printed_page_number}" if printed_page_number is not None else image_id
                title = f"Untitled article ({page_text})"
            elif kind == "article" and printed_page_number is not None:
                title = f"{title} (p. {printed_page_number})"
            self.articles.append((title, image_id, name))

        self.article_selector.blockSignals(True)
        self.article_selector.clear()
        for title, image_id, _name in self.articles:
            self.article_selector.addItem(title, image_id)
        self.article_selector.setEnabled(bool(self.articles))
        self.article_selector.blockSignals(False)

    def jump_to_article(self, index: int) -> None:
        image_id = self.article_selector.itemData(index)
        spread_index = self.spread_of_image.get(image_id)
        if spread_index is not None:
            self.page_index = spread_index
            self.display_pair()

    def current_article_index(self) -> int:
        """Index of the last article starting at or before the current spread."""
        current = -1
        for index, (_title, image_id, _name) in enumerate(self.articles):
            if self.spread_of_image[image_id] <= self.page_index:
                current = index
        return current

    def build_spreads(self) -> None:
        self.spreads = []

        cover = next(
            (page for page in self.ordinary_pages if page[5] == "cover"),
            None,
        )
        if cover:
            self.spreads.append({"left": None, "right": cover})

        pending_left: tuple | None = None
        pending_right: tuple | None = None

        for page in self.ordinary_pages:
            if page[5] == "cover":
                continue

            side = page[3]
            if side == "left":
                if pending_right:
                    self.spreads.append({"left": page, "right": pending_right})
                    pending_right = None
                elif pending_left:
                    self.spreads.append({"left": pending_left, "right": None})
                    pending_left = page
                else:
                    pending_left = page
            elif side == "right":
                if pending_left:
                    self.spreads.append({"left": pending_left, "right": page})
                    pending_left = None
                elif pending_right:
                    self.spreads.append({"left": None, "right": pending_right})
                    pending_right = page
                else:
                    pending_right = page
            else:
                if pending_left:
                    self.spreads.append({"left": pending_left, "right": None})
                    pending_left = None
                if pending_right:
                    self.spreads.append({"left": None, "right": pending_right})
                    pending_right = None
                self.spreads.append({"left": None, "right": page})

        if pending_left:
            self.spreads.append({"left": pending_left, "right": None})
        if pending_right:
            self.spreads.append({"left": None, "right": pending_right})

        self.spread_of_image = {
            page[0]: index
            for index, spread in enumerate(self.spreads)
            for page in (spread["left"], spread["right"])
            if page is not None
        }

    def step_pages(self, steps: int) -> None:
        if steps < 0:
            self.previous_pages()
        elif steps > 0:
            self.next_pages()

    def previous_pages(self) -> None:
        self.page_index = max(0, self.page_index - 1)
        self.display_pair()

    def next_pages(self) -> None:
        if self.page_index + 1 < len(self.spreads):
            self.page_index += 1
            self.display_pair()

    def load_pixmap(self, image_path: str) -> QPixmap:
        """Load a page image with text enhancement applied, turned right in landscape mode."""
        pixmap = self.load_unrotated_pixmap(image_path)
        if self.landscape and not pixmap.isNull():
            pixmap = pixmap.transformed(QTransform().rotate(90))
        return pixmap

    def load_unrotated_pixmap(self, image_path: str) -> QPixmap:
        image_path = str(resolve_image_path(self.data_root, image_path))
        pixmap = QPixmap(image_path)
        if not self.text_enhancement_enabled or pixmap.isNull():
            return pixmap

        with Image.open(image_path) as image:
            enhanced = enhance_text_image(image)
            data = enhanced.tobytes("raw", "RGB")
            qimage = QImage(data, enhanced.width, enhanced.height, enhanced.width * 3, QImage.Format_RGB888).copy()
            return QPixmap.fromImage(qimage)

    def display_pair(self) -> None:
        self.current_supplement = None
        self.scene.clear()
        if not self.spreads:
            self.status.showMessage("No ordinary pages in this issue")
            self.update_page_text()
            return

        page_count = len(self.spreads)
        spread = self.spreads[self.page_index]
        group = [page for page in (spread["left"], spread["right"]) if page is not None]
        x = 0
        widths: list[float] = []

        ordered_group = list(group)
        if spread["left"] is not None:
            ordered_group = [spread["left"]]
            if spread["right"] is not None:
                ordered_group.append(spread["right"])
        elif spread["right"] is not None:
            ordered_group = [spread["right"]]

        for image_id, title, position, side, printed_page_number, role, image_path, _inferred in ordered_group:
            pixmap = self.load_pixmap(image_path)
            if pixmap.isNull():
                label = QGraphicsPixmapItem(QPixmap())
                self.scene.addItem(label)
            else:
                item = QGraphicsPixmapItem(pixmap)
                # Landscape mode stacks the turned pages, left page on top, like a turned magazine.
                if self.landscape:
                    item.setPos(0, x)
                    x += pixmap.height()
                else:
                    item.setPos(x, 0)
                    x += pixmap.width()
                self.scene.addItem(item)
                self.add_search_highlights(item, image_id)
                widths.append(pixmap.width())

        if widths:
            self.apply_zoom_or_fit()

        page_numbers = [page[4] for page in ordered_group]
        if all(number is None for number in page_numbers):
            page_text = "page number unknown"
        else:
            page_text = ("pp. " if len(page_numbers) > 1 else "p. ") + " - ".join(
                "?" if number is None else str(number) for number in page_numbers
            )
        end = self.page_index + 1

        issue = self.connection.execute(
            "SELECT display_date, volume, number FROM issues WHERE id=?",
            (self.issue_selector.currentData(),),
        ).fetchone()
        issue_text = f"Vol. {issue[1]} No. {issue[2]} - " if issue and issue[1] and issue[2] else ""
        issue_text += issue[0] if issue else ""

        article_index = self.current_article_index()
        self.article_selector.blockSignals(True)
        self.article_selector.setCurrentIndex(article_index)
        self.article_selector.blockSignals(False)
        article_text = f" | {self.articles[article_index][0]}" if article_index >= 0 else ""

        self.status.showMessage(f"{issue_text} | Spread {end} of {page_count} | {page_text}{article_text}")

        self.previous_button.setEnabled(self.page_index > 0)
        self.next_button.setEnabled(self.page_index + 1 < page_count)
        self.update_page_text()

    def open_supplement(self, item: QListWidgetItem) -> None:
        image_id = item.data(Qt.UserRole)
        for supplement in self.supplements:
            if supplement[0] == image_id:
                self.display_supplement(supplement)
                return

    def return_from_supplement(self) -> None:
        if self.current_supplement is not None:
            self.display_pair()

    def display_supplement(self, supplement: tuple) -> None:
        image_id, title, position, _side, _printed_page_number, _role, image_path, inferred = supplement
        pixmap = self.load_pixmap(image_path)
        if pixmap.isNull():
            self.status.showMessage(f"Could not open {image_id}: {image_path}")
            return

        self.current_supplement = supplement
        self.scene.clear()
        item = QGraphicsPixmapItem(pixmap)
        self.scene.addItem(item)
        self.apply_zoom_or_fit()
        inferred_text = " (inferred)" if inferred else ""
        self.status.showMessage(
            f"Supplement {image_id}{inferred_text} ({position}) - {title or 'provisional supplement'} | "
            "Double-click or press Esc to return to page"
        )
        self.update_page_text()

    def toggle_landscape(self) -> None:
        self.landscape = self.landscape_button.isChecked()
        self.landscape_button.setText("Pages: Landscape" if self.landscape else "Pages: Portrait")
        if self.current_supplement is not None:
            self.display_supplement(self.current_supplement)
        elif self.spreads:
            self.display_pair()

    def toggle_text_enhancement(self) -> None:
        self.text_enhancement_enabled = self.text_button.isChecked()
        self.text_button.setText("Text: Enhanced" if self.text_enhancement_enabled else "Text: Original")
        if self.spreads:
            self.display_pair()

    def toggle_zoom(self) -> None:
        self.zoom_enabled = self.zoom_button.isChecked()
        if self.zoom_enabled:
            self.zoom_button.setText(f"Zoom: {int(self.zoom_scale * 100)}%")
        else:
            self.zoom_button.setText("Zoom: Fit")
        self.apply_zoom_or_fit()

    def apply_zoom_or_fit(self) -> None:
        if not self.scene.items():
            return

        # The scene rect only ever grows; shrink it so a narrower layout is centred.
        self.scene.setSceneRect(self.scene.itemsBoundingRect())
        self.view.set_zoom(self.zoom_enabled, self.zoom_scale)
        if self.zoom_enabled:
            self.view.centerOn(self.scene.itemsBoundingRect().center())
        else:
            self.view.fitInView(self.scene.itemsBoundingRect(), Qt.KeepAspectRatio)

    def closeEvent(self, event) -> None:
        issue_id = self.issue_selector.currentData()
        user_config = {
            "browse_issues": self.issues_button.isChecked(),
            "zoom_enabled": self.zoom_enabled,
            "landscape": self.landscape,
            "text_enhancement_enabled": self.text_enhancement_enabled,
            "page_text": self.page_text_button.isChecked(),
            "folded_panels": [key for key, section in self.sections.items() if not section.is_expanded()],
        }
        if issue_id is not None:
            issue = self.connection.execute(
                "SELECT display_date FROM issues WHERE id=?", (issue_id,)
            ).fetchone()
            if issue is not None:
                user_config["issue_date"] = issue[0]
                if self.current_supplement is not None:
                    user_config["page_image_id"] = self.current_supplement[0]
                elif self.spreads:
                    spread = self.spreads[self.page_index]
                    page = spread["left"] or spread["right"]
                    if page is not None:
                        user_config["page_image_id"] = page[0]
        if self.user_config_file is not None:
            save_user_config(user_config, self.user_config_file)
        self.bookmarks.close()
        self.connection.close()
        if self.ocr_connection is not None:
            self.ocr_connection.close()
        super().closeEvent(event)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Browse the National Geographic nav catalogue")
    parser.add_argument("--catalog", type=Path, default=application_dir() / "nationalgeo_all.sqlite")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_FILE)
    parser.add_argument("--data-root", type=Path, help="Override the configured data_root (folder containing CNG_*)")
    parser.add_argument("--zoom-scale", type=float, choices=(1.0, 1.2), help="Override the configured zoom scale")
    parser.add_argument("--ocr-db", type=Path, default=DEFAULT_OCR_DB, help="OCR text database built by ngocr.py")
    parser.add_argument(
        "--bookmarks-db", type=Path, default=DEFAULT_BOOKMARKS_FILE, help="Per-user bookmarks database"
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.catalog.is_file():
        print(f"Catalogue not found: {args.catalog}", file=sys.stderr)
        print("Run: python ngcatalog.py", file=sys.stderr)
        return 1

    zoom_scale = args.zoom_scale if args.zoom_scale is not None else load_zoom_scale(args.config)
    data_root = args.data_root if args.data_root is not None else load_data_root(args.config)

    if sys.platform == "win32":
        import ctypes

        # Own taskbar entry, so Windows shows the window icon rather than Python's.
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("nationalgeo.viewer")
    app = QApplication(sys.argv)
    apply_dark_theme(app)
    window = Viewer(args.catalog, zoom_scale, data_root, args.ocr_db, DEFAULT_USER_CONFIG_FILE, args.bookmarks_db)
    window.show()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
