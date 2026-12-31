import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
from PyQt5.QtCore import QPointF, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QGraphicsPixmapItem

from ngbookmarks import default_bookmark_name, description_html, find_urls
from ngcatalog import build_catalog
from ngconfig import application_dir, load_data_root
from ngocr import layout_blocks, open_ocr_db, parse_query, reflow_lines, reorder, store_page
from ngviewer import Viewer, enhance_text_image, load_zoom_scale


class NationalGeoViewerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls.catalog_directory = tempfile.TemporaryDirectory()
        cls.catalog = Path(cls.catalog_directory.name) / "catalog.sqlite"
        cls.data_root = load_data_root()
        collection = cls.data_root / "CNG_88_00"
        build_catalog(collection, cls.catalog)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.catalog_directory.cleanup()

    def test_application_dir_uses_executable_when_frozen(self) -> None:
        executable = Path(tempfile.gettempdir()) / "release" / "nationalgeo-viewer"
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(executable)):
            self.assertEqual(application_dir(), executable.parent)

    def test_load_zoom_scale_defaults_and_configures(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            missing = Path(temp_dir) / "missing.json"
            self.assertEqual(load_zoom_scale(missing), 1.2)

            config = Path(temp_dir) / "nationalgeo.json"
            config.write_text('{"zoom_scale": 1.0}', encoding="utf-8")
            self.assertEqual(load_zoom_scale(config), 1.0)

    def test_issue_hierarchy_defaults_to_october_1888(self) -> None:
        window = Viewer(self.catalog, 1.2, self.data_root)
        window.show()

        self.assertEqual(
            [window.decade_selector.itemText(index) for index in range(window.decade_selector.count())],
            ["1880s", "1890s", "1900s"],
        )
        self.assertEqual(window.decade_selector.currentText(), "1880s")
        self.assertEqual(window.year_selector.currentText(), "1888")
        self.assertEqual(window.issue_selector.currentText(), "Oct. 1888")
        self.assertEqual(window.issue_selector.currentData(), 1)
        window.close()

    def test_user_preferences_restore_page_and_toggles(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            user_config = Path(temp_dir) / "user.json"
            window = Viewer(self.catalog, 1.2, self.data_root, user_config_file=user_config)
            window.issues_button.click()
            window.zoom_button.click()
            window.landscape_button.click()
            window.text_button.click()
            window.next_pages()
            expected_page = next(
                page[0] for page in window.spreads[window.page_index].values() if page is not None
            )
            window.close()

            restored = Viewer(self.catalog, 1.2, self.data_root, user_config_file=user_config)
            self.assertEqual(restored.issue_selector.currentText(), "Oct. 1888")
            self.assertEqual(restored.spreads[restored.page_index]["left"][0], expected_page)
            self.assertFalse(restored.issues_button.isChecked())
            self.assertTrue(restored.zoom_enabled)
            self.assertTrue(restored.landscape)
            self.assertTrue(restored.text_enhancement_enabled)
            restored.close()

    def test_bookmarks_persist_and_jump_to_page(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            bookmarks_file = Path(temp_dir) / "bookmarks.sqlite"
            window = Viewer(self.catalog, 1.2, self.data_root, bookmarks_file=bookmarks_file)
            window.next_pages()
            window.next_pages()
            expected_issue = window.issue_selector.currentText()
            expected_page = window.current_page()
            article_index = window.current_article_index()
            article = window.articles[article_index][2] if article_index >= 0 else ""

            default = window.add_bookmark("  ", "")
            self.assertEqual(default.name, default_bookmark_name(article, expected_page[3], expected_page[1]))
            self.assertEqual(default.description, "")
            window.add_bookmark("Mine", "A note")
            window.close()

            reopened = Viewer(self.catalog, 1.2, self.data_root, bookmarks_file=bookmarks_file)
            self.assertEqual(reopened.page_index, 0)
            bookmarks = reopened.bookmarks.list()
            self.assertEqual({(b.name, b.description) for b in bookmarks}, {(default.name, ""), ("Mine", "A note")})
            mine = next(b for b in bookmarks if b.name == "Mine")
            self.assertEqual((mine.issue_date, mine.image_id, mine.article), (expected_issue, expected_page[1], article))

            self.assertEqual(reopened.bookmark_list.count(), 2)
            self.assertIn("A note", reopened.bookmark_list.item(0).text())
            reopened.bookmark_list.itemActivated.emit(reopened.bookmark_list.item(0))
            self.assertEqual(reopened.current_page(), expected_page)
            reopened.edit_bookmark(mine, "  ", "New note https://example.com")
            edited = next(b for b in reopened.bookmarks.list() if b.id == mine.id)
            self.assertEqual((edited.name, edited.description), (default.name, "New note https://example.com"))
            self.assertIn('href="https://example.com"', reopened.bookmark_description.toHtml())
            reopened.delete_bookmark(mine)
            self.assertEqual([b.name for b in reopened.bookmarks.list()], [default.name])
            self.assertEqual(reopened.bookmark_list.count(), 1)
            reopened.close()

    def test_bookmark_description_links_are_clickable(self) -> None:
        text = "See https://example.com/a?b=1&c=2, (www.nationalgeographic.com) and\nen.wikipedia.org/wiki/X_(y)."
        self.assertEqual(
            find_urls(text), ["https://example.com/a?b=1&c=2", "https://www.nationalgeographic.com"]
        )
        self.assertEqual(find_urls("https://en.wikipedia.org/wiki/Foo_(bar)."), ["https://en.wikipedia.org/wiki/Foo_(bar)"])
        rendered = description_html("<b>x</b>\nhttps://example.com/a?b=1&c=2")
        self.assertEqual(
            rendered,
            '&lt;b&gt;x&lt;/b&gt;<br><a href="https://example.com/a?b=1&amp;c=2">https://example.com/a?b=1&amp;c=2</a>',
        )

        window = Viewer(self.catalog, 1.2, self.data_root)
        window.add_bookmark("Links", "Read https://example.com/page")
        self.assertIn('href="https://example.com/page"', window.bookmark_description.toHtml())
        self.assertTrue(window.bookmark_description.openExternalLinks())
        window.close()

    def test_right_panel_sections_fold_and_persist(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            user_config = Path(temp_dir) / "user.json"
            window = Viewer(self.catalog, 1.2, self.data_root, user_config_file=user_config)
            window.resize(1360, 900)
            window.show()
            self.app.processEvents()
            self.assertEqual(list(window.sections), ["bookmarks", "text_search", "categories"])
            categories = window.sections["categories"]
            open_height = window.right_panel.sizes()[2]

            sizes_before = window.right_panel.sizes()
            categories.header.click()
            self.app.processEvents()
            self.assertFalse(categories.body.isVisible())
            self.assertLess(window.right_panel.sizes()[2], 40)
            self.assertGreater(window.right_panel.sizes()[1], sizes_before[1])
            # The supplementary images stay visible and are not foldable.
            self.assertTrue(window.supplement_list.isVisible())

            categories.header.click()
            self.app.processEvents()
            self.assertTrue(categories.body.isVisible())
            self.assertGreaterEqual(window.right_panel.sizes()[2], min(open_height, 150))

            window.sections["text_search"].header.click()
            window.close()

            restored = Viewer(self.catalog, 1.2, self.data_root, user_config_file=user_config)
            self.assertFalse(restored.sections["text_search"].is_expanded())
            self.assertTrue(restored.sections["bookmarks"].is_expanded())
            self.assertTrue(restored.sections["categories"].is_expanded())
            restored.close()

    def test_decade_selector_deduplicates_full_catalogue_years(self) -> None:
        window = Viewer(Path(__file__).with_name("nationalgeo_all.sqlite"), 1.2, self.data_root)
        window.show()
        decades = [
            window.decade_selector.itemText(index)
            for index in range(window.decade_selector.count())
        ]
        self.assertEqual(decades, [f"{decade}s" for decade in range(1880, 2000, 10)])
        window.close()

    def test_cover_and_left_right_spreads(self) -> None:
        window = Viewer(self.catalog, 1.2, self.data_root)
        window.show()

        first = window.spreads[0]
        self.assertIsNone(first["left"])
        self.assertEqual(first["right"][0], "188AC01A")

        toc = window.spreads[1]
        self.assertEqual(toc["left"][0], "188AA02A")
        self.assertEqual(toc["left"][3], "left")
        self.assertEqual(toc["right"][0], "188AA03A")
        self.assertEqual(toc["right"][3], "right")

        intro_spread = next(
            spread for spread in window.spreads
            if any(page and page[0] == "188J0003" for page in (spread["left"], spread["right"]))
        )
        self.assertEqual(intro_spread["left"][0], "188AA06A")
        self.assertEqual(intro_spread["left"][3], "left")
        self.assertEqual(intro_spread["right"][0], "188J0003")
        self.assertEqual(intro_spread["right"][3], "right")

        following_spread = next(
            spread for spread in window.spreads
            if any(page and page[0] == "188J0004" for page in (spread["left"], spread["right"]))
        )
        self.assertEqual(following_spread["left"][0], "188J0004")
        self.assertEqual(following_spread["left"][3], "left")
        self.assertEqual(following_spread["right"][0], "188J0005")
        self.assertEqual(following_spread["right"][3], "right")
        window.close()

    def test_text_enhancement_toggle_and_output(self) -> None:
        window = Viewer(self.catalog, 1.2, self.data_root)
        window.show()

        image_path = "CNG_88_00/images/188j/188j0003.jpg"
        original = window.load_pixmap(image_path)

        window.text_button.click()
        enhanced = window.load_pixmap(image_path)

        self.assertTrue(window.text_enhancement_enabled)
        self.assertEqual(window.text_button.text(), "Text: Enhanced")
        self.assertEqual(original.size(), enhanced.size())

        original_image = original.toImage()
        enhanced_image = enhanced.toImage()
        differences = sum(
            original_image.pixel(x, y) != enhanced_image.pixel(x, y)
            for x in range(100, original.width(), 100)
            for y in range(100, original.height(), 100)
        )
        self.assertGreater(differences, 0)

        window.text_button.click()
        restored = window.load_pixmap(image_path)
        self.assertFalse(window.text_enhancement_enabled)
        self.assertEqual(window.text_button.text(), "Text: Original")
        self.assertEqual(original.toImage().pixel(100, 100), restored.toImage().pixel(100, 100))
        window.close()

    def test_enhance_text_image_darkens_ink_and_keeps_photos(self) -> None:
        page = Image.new("RGB", (400, 400), (250, 248, 240))
        draw = ImageDraw.Draw(page)
        for y in range(20, 180, 8):
            draw.line((20, y, 180, y), fill=(130, 130, 125), width=2)
        draw.rectangle((220, 0, 399, 399), fill=(60, 110, 170))
        draw.rectangle((260, 200, 360, 300), fill=(140, 90, 40))

        enhanced = enhance_text_image(page)

        ink = enhanced.getpixel((100, 21))
        self.assertLess(max(ink), 80)
        self.assertEqual(enhanced.getpixel((100, 190)), (255, 255, 255))
        self.assertEqual(enhanced.getpixel((300, 100)), page.getpixel((300, 100)))
        self.assertEqual(enhanced.getpixel((310, 250)), page.getpixel((310, 250)))

    def test_article_selector_jumps_and_follows_navigation(self) -> None:
        window = Viewer(self.catalog, 1.2, self.data_root)
        window.show()

        titles = [window.article_selector.itemText(i) for i in range(window.article_selector.count())]
        index = titles.index("The Survey Of The Coast (p. 59)")
        window.article_selector.activated.emit(index)

        spread = window.spreads[window.page_index]
        self.assertIn("188J0059", [page[0] for page in (spread["left"], spread["right"]) if page])
        self.assertIn("| pp. 58 - 59 | The Survey Of The Coast", window.status.currentMessage())
        self.assertNotIn("188J0059", window.status.currentMessage())

        window.next_pages()
        self.assertEqual(window.article_selector.currentIndex(), index)
        window.page_index = 0
        window.display_pair()
        self.assertEqual(window.article_selector.currentIndex(), 0)
        window.close()

    def test_category_search_lists_articles_and_opens_one(self) -> None:
        window = Viewer(Path(__file__).with_name("nationalgeo_all.sqlite"), 1.2, self.data_root)
        window.show()

        window.category_search.setText("Penguins")
        labels = [window.category_list.item(i).text() for i in range(window.category_list.count())]
        window.category_list.setCurrentRow(next(i for i, text in enumerate(labels) if text.startswith("Penguins (")))
        self.assertGreater(window.category_articles.count(), 1)

        last = window.category_articles.item(window.category_articles.count() - 1)
        window.category_articles.itemActivated.emit(last)
        issue_id, image_id = last.data(Qt.UserRole)
        self.assertEqual(window.issue_selector.currentData(), issue_id)
        spread = window.spreads[window.page_index]
        self.assertIn(image_id, [page[0] for page in (spread["left"], spread["right"]) if page])

        # Apr. 1903 has supplements, which must not change the target spread.
        (april_1903,) = window.connection.execute(
            "SELECT id FROM issues WHERE display_date = 'Apr. 1903'"
        ).fetchone()
        window.open_article(april_1903, "203D0158")
        self.assertTrue(window.supplements)
        spread = window.spreads[window.page_index]
        self.assertIn("203D0158", [page[0] for page in (spread["left"], spread["right"]) if page])
        window.close()

    def test_category_browse_menu_cascades_and_lists_articles(self) -> None:
        window = Viewer(Path(__file__).with_name("nationalgeo_all.sqlite"), 1.2, self.data_root)
        menu = window.category_browse_menu
        window.fill_category_menu(menu, None)
        top = {action.text().rsplit(" (", 1)[0]: action for action in menu.actions()}
        self.assertIn("Animals", top)
        self.assertNotIn("###TOPTIER###", top)

        animals = top["Animals"].menu()
        animals_id = next(cid for cid, path in window.category_index.paths.items() if path == "Animals")
        window.fill_category_menu(animals, animals_id)
        first = animals.actions()[0]
        self.assertTrue(first.text().startswith("All of Animals ("))
        # Every listed sub-category leads to at least one article.
        self.assertTrue(all(not action.text().endswith("(0)") for action in animals.actions()))

        first.trigger()
        self.assertGreater(window.category_articles.count(), 1)
        self.assertTrue(window.category_articles_label.text().startswith("Animals: "))
        window.close()

    def test_category_panel_disabled_without_category_tables(self) -> None:
        window = Viewer(self.catalog, 1.2, self.data_root)
        self.assertIsNone(window.category_index)
        self.assertFalse(window.category_search.isEnabled())
        self.assertFalse(window.category_browse.isEnabled())
        window.close()

    def test_cover_flow_opens_issue_and_follows_selection(self) -> None:
        window = Viewer(Path(__file__).with_name("nationalgeo_all.sqlite"), 1.2, self.data_root)
        flow = window.cover_flow
        self.assertEqual(flow.current_issue_id, window.issue_selector.currentData())

        index = next(i for i, issue in enumerate(flow.issues) if issue.display_date == "Apr. 1903")
        flow.activate(index)
        issue = flow.issues[index]
        self.assertEqual(window.issue_selector.currentText(), "Apr. 1903")
        self.assertEqual(window.year_selector.currentText(), "1903")
        self.assertEqual(flow.current_issue_id, issue.issue_id)
        # The carousel thumbnail is the cover the viewer opens on.
        self.assertEqual(window.spreads[0]["right"][6], issue.cover_path)

        window.year_selector.setCurrentText("1905")
        self.assertEqual(flow.centered_issue().issue_id, window.issue_selector.currentData())
        window.close()

    def test_zoom_toggle_changes_state_and_button_label(self) -> None:
        window = Viewer(self.catalog, 1.2, self.data_root)
        window.show()

        self.assertFalse(window.zoom_enabled)
        window.zoom_button.click()

        self.assertTrue(window.zoom_enabled)
        self.assertEqual(window.zoom_button.text(), "Zoom: 120%")
        self.assertAlmostEqual(window.view.transform().m11(), 1.2)

        window.zoom_button.click()
        self.assertFalse(window.zoom_enabled)
        self.assertEqual(window.zoom_button.text(), "Zoom: Fit")
        window.close()

    def test_landscape_toggle_turns_pages_right_and_stacks_them(self) -> None:
        window = Viewer(self.catalog, 1.2, self.data_root)
        window.page_index = 1
        window.display_pair()
        left_page, right_page = window.spreads[1]["left"], window.spreads[1]["right"]
        upright = window.load_pixmap(left_page[6]).toImage()

        window.landscape_button.click()
        self.assertEqual(window.landscape_button.text(), "Pages: Landscape")
        turned = window.load_pixmap(left_page[6]).toImage()
        self.assertEqual((turned.width(), turned.height()), (upright.height(), upright.width()))
        # Clockwise: the upright top-left corner ends up top-right.
        self.assertEqual(turned.pixel(turned.width() - 1, 0), upright.pixel(0, 0))

        # Left page on top, right page directly below it.
        items = sorted(window.scene.items(), key=lambda item: item.pos().y())
        self.assertEqual([item.pos().x() for item in items], [0, 0])
        self.assertEqual(items[1].pos().y(), items[0].pixmap().height())
        self.assertEqual(items[0].pixmap().toImage(), window.load_pixmap(left_page[6]).toImage())
        self.assertEqual(items[1].pixmap().toImage(), window.load_pixmap(right_page[6]).toImage())

        window.landscape_button.click()
        self.assertFalse(window.landscape)
        self.assertEqual(window.landscape_button.text(), "Pages: Portrait")
        items = sorted(window.scene.items(), key=lambda item: item.pos().x())
        self.assertEqual(items[1].pos(), items[0].pos() + QPointF(items[0].pixmap().width(), 0))
        window.close()

    def test_landscape_toggle_keeps_supplement_visible(self) -> None:
        catalog = Path(__file__).with_name("nationalgeo_all.sqlite")
        window = Viewer(catalog, 1.2, self.data_root)
        window.show()
        issue_id = window.connection.execute(
            "SELECT id FROM issues WHERE display_date = 'Apr. 1903'"
        ).fetchone()[0]
        window.open_article(issue_id, "203D0158")
        supplement_item = window.supplement_list.item(0)
        supplement = next(row for row in window.supplements if row[0] == supplement_item.data(Qt.UserRole))
        window.open_supplement(supplement_item)

        portrait = window.load_pixmap(supplement[6])
        self.assertEqual(window.scene.items()[0].pixmap().toImage(), portrait.toImage())
        self.assertIn("Supplement", window.status.currentMessage())

        window.landscape_button.click()

        landscape = window.load_pixmap(supplement[6])
        self.assertEqual(window.scene.items()[0].pixmap().toImage(), landscape.toImage())
        self.assertEqual((landscape.width(), landscape.height()), (portrait.height(), portrait.width()))
        self.assertIn("Supplement", window.status.currentMessage())
        window.close()

    def test_supplement_double_click_returns_to_underlying_spread(self) -> None:
        catalog = Path(__file__).with_name("nationalgeo_all.sqlite")
        window = Viewer(catalog, 1.2, self.data_root)
        window.show()
        issue_id = window.connection.execute(
            "SELECT id FROM issues WHERE display_date = 'Apr. 1903'"
        ).fetchone()[0]
        window.open_article(issue_id, "203D0158")
        page_before = window.current_page()
        spread_index = window.page_index
        window.open_supplement(window.supplement_list.item(0))

        QTest.mouseDClick(window.view.viewport(), Qt.LeftButton)

        self.assertIsNone(window.current_supplement)
        self.assertEqual(window.page_index, spread_index)
        self.assertEqual(window.current_page(), page_before)
        self.assertNotIn("Double-click", window.status.currentMessage())

        window.open_supplement(window.supplement_list.item(0))
        QTest.keyClick(window.view, Qt.Key_Escape)
        self.assertIsNone(window.current_supplement)
        self.assertEqual(window.current_page(), page_before)
        window.close()

    def test_arrow_keys_in_page_view_turn_pages(self) -> None:
        window = Viewer(self.catalog, 1.2, self.data_root)
        QTest.keyClick(window.view, Qt.Key_Right)
        QTest.keyClick(window.view, Qt.Key_Right)
        self.assertEqual(window.page_index, 2)
        QTest.keyClick(window.view, Qt.Key_Left)
        self.assertEqual(window.page_index, 1)
        window.close()

    def test_parse_query_phrases_and_prefixes(self) -> None:
        expression, terms = parse_query('Volcan* "North  Pole" coast,')
        self.assertEqual(expression, '"volcan"* "north pole" "coast"')
        self.assertEqual(terms, [("volcan", True), ("north", False), ("pole", False), ("coast", False)])

    def test_text_search_opens_page_and_highlights_matching_lines(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            ocr_file = Path(temp_dir) / "ocr.sqlite"
            ocr = open_ocr_db(ocr_file)
            store_page(ocr, "188J0059", 1, 600, 900, [
                ("THE SURVEY OF THE COAST", 0.99, 0.1, 0.1, 0.9, 0.15),
                ("of the Atlantic coastline and", 0.98, 0.1, 0.5, 0.5, 0.52),
                ("unrelated words here", 0.97, 0.1, 0.6, 0.5, 0.62),
            ])
            ocr.commit()
            ocr.close()

            window = Viewer(self.catalog, 1.2, self.data_root, ocr_file)
            window.text_search.setText("coast*")
            window.run_text_search()
            self.assertEqual(window.search_results.count(), 1)
            item = window.search_results.item(0)
            self.assertIn("Oct. 1888 - p. 59 - The Survey Of The Coast", item.text())
            self.assertIn("[COAST]", item.text())

            window.open_search_result(item)
            page = next(item for item in window.scene.items()
                        if isinstance(item, QGraphicsPixmapItem) and item.childItems())
            boxes = [child.rect() for child in page.childItems()]
            width, height = page.pixmap().width(), page.pixmap().height()
            self.assertEqual(len(boxes), 2)
            self.assertAlmostEqual(boxes[0].x(), 0.1 * width)
            self.assertAlmostEqual(boxes[0].y(), 0.1 * height)

            window.landscape_button.click()
            page = next(item for item in window.scene.items()
                        if isinstance(item, QGraphicsPixmapItem) and item.childItems())
            box = page.childItems()[0].rect()
            # Turned right: the top line of the page becomes a column near the right edge.
            self.assertAlmostEqual(box.x(), (1 - 0.15) * height)
            self.assertAlmostEqual(box.y(), 0.1 * width)
            self.assertAlmostEqual(box.height(), 0.8 * width)

            window.text_search.clear()
            self.assertFalse(any(item.childItems() for item in window.scene.items()
                                 if isinstance(item, QGraphicsPixmapItem)))
            window.close()

    def test_text_search_disabled_without_ocr_database(self) -> None:
        window = Viewer(self.catalog, 1.2, self.data_root, Path("missing_ocr.sqlite"))
        self.assertFalse(window.text_search.isEnabled())
        window.close()

    def test_page_text_panel_shows_left_or_right_page(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            ocr_file = Path(temp_dir) / "ocr.sqlite"
            user_config = Path(temp_dir) / "user.json"
            ocr = open_ocr_db(ocr_file)
            store_page(ocr, "188AA02A", 1, 600, 900, [("Contents of the volume", 0.99, 0.1, 0.1, 0.9, 0.12)])
            ocr.commit()
            ocr.close()

            window = Viewer(self.catalog, 1.2, self.data_root, ocr_file, user_config)
            window.next_pages()
            self.assertIs(window.side_stack.currentWidget(), window.right_panel)
            window.page_text_button.click()
            self.assertIsNot(window.side_stack.currentWidget(), window.right_panel)
            self.assertIn("Contents of the volume", window.page_text.toPlainText())
            self.assertFalse(window.text_left_button.isEnabled())

            window.text_right_button.click()
            self.assertIn("not been OCRed", window.page_text.toPlainText())
            self.assertTrue(window.text_left_button.isEnabled())
            self.assertFalse(window.text_right_button.isEnabled())

            window.text_left_button.click()
            window.text_search.setText("volume")
            window.run_text_search()
            self.assertIn('background-color:#ffe066;">volume</span>', window.page_text.toHtml())
            window.close()

            restored = Viewer(self.catalog, 1.2, self.data_root, ocr_file, user_config)
            self.assertTrue(restored.page_text_button.isChecked())
            self.assertIsNot(restored.side_stack.currentWidget(), restored.right_panel)
            restored.close()


class OcrLayoutTests(unittest.TestCase):
    def test_reflow_lines_into_paragraphs(self) -> None:
        right = [("umn, where it continues", 0.52, 0.10, 0.9, 0.12)]
        right += [(f"line {n} of the second column", 0.52, 0.10 + 0.02 * n, 0.9, 0.12 + 0.02 * n)
                  for n in range(1, 25)]
        right += [("to the end.", 0.52, 0.60, 0.7, 0.62)]
        lines = [
            ("A Wide Title", 0.1, 0.05, 0.9, 0.07),
            ("The first column starts", 0.1, 0.10, 0.48, 0.12),
            ("here and goes on to the", 0.1, 0.12, 0.48, 0.14),
            ("foot of the col-", 0.1, 0.14, 0.48, 0.16),
            # A caption under a picture, beside the second column.
            ("Photo caption on its own.", 0.1, 0.40, 0.48, 0.42),
            *right,
        ]
        paragraphs = reflow_lines(lines)
        self.assertEqual(paragraphs[0], "A Wide Title")
        self.assertTrue(paragraphs[1].startswith("The first column starts here and goes on to the "
                                                 "foot of the column, where it continues line 1 of"))
        self.assertTrue(paragraphs[1].endswith("line 24 of the second column to the end."))
        self.assertEqual(paragraphs[2:], ["Photo caption on its own."])

    def test_layout_splits_columns_bridged_across_a_narrow_gutter(self) -> None:
        rects = []
        for row in range(12):
            y = 0.1 + 0.02 * row
            rects.append((0.1, y, 0.51 if row == 3 else 0.495, y + 0.02))  # One box bridges the gutter.
            rects.append((0.5 if row == 7 else 0.505, y, 0.9, y + 0.02))
        blocks = layout_blocks(rects)
        self.assertEqual([sorted(block) for block in blocks],
                         [list(range(0, 24, 2)), list(range(1, 24, 2))])

    def test_skewed_column_stays_one_paragraph(self) -> None:
        # The scan drifts right down the column; only the indented line starts a paragraph.
        lines = [(f"word{n} and more words", 0.1 + 0.002 * n + (0.03 if n == 6 else 0), 0.1 + 0.02 * n,
                  0.48 + 0.002 * n, 0.12 + 0.02 * n) for n in range(12)]
        self.assertEqual(len(reflow_lines(lines)), 2)

    def test_reorder_puts_stored_lines_in_reading_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            ocr_file = Path(temp_dir) / "ocr.sqlite"
            ocr = open_ocr_db(ocr_file)
            # Stored row by row across both columns, as by an older layout analysis.
            store_page(ocr, "188J0059", 1, 600, 900, [
                ("the quick brown", 0.99, 0.1, 0.10, 0.45, 0.12),
                ("another column", 0.99, 0.55, 0.10, 0.9, 0.12),
                ("fox jumps over", 0.99, 0.1, 0.12, 0.45, 0.14),
                ("of the page", 0.99, 0.55, 0.12, 0.9, 0.14),
            ])
            ocr.commit()
            phrase = "SELECT count(*) FROM ocr_fts WHERE ocr_fts MATCH '\"brown fox\"'"
            self.assertEqual(ocr.execute(phrase).fetchone()[0], 0)
            ocr.close()

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(reorder(ocr_file), 0)

            ocr = open_ocr_db(ocr_file)
            self.assertEqual(
                [text for (text,) in ocr.execute("SELECT text FROM ocr_lines ORDER BY line_no")],
                ["the quick brown", "fox jumps over", "another column", "of the page"],
            )
            self.assertEqual(ocr.execute(phrase).fetchone()[0], 1)
            ocr.close()


if __name__ == "__main__":
    unittest.main()
