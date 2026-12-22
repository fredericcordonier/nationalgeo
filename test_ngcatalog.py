import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path

from ngcatalog import (
    build_articles,
    build_catalog,
    decoded_side,
    image_path,
    is_supplemental,
    issue_date,
    nav_trailer_offsets,
    nav_flags,
    parse_navdb,
    printed_page,
    issue_year_month,
    relativize_image_paths,
)
from ngconfig import load_data_root, resolve_image_path


def nav_record(image_id: str, code: str, display_date: str, title: str = "") -> bytes:
    """Encode one ngnvdd00 record (text + trailer); ``code`` is e.g. ``R111``."""
    fields = [image_id, title, code[0], code[1], code[2], code[3], display_date]
    text = "".join(fields).encode("latin-1")
    pairs = []
    offset = len(image_id)
    for index, value in enumerate(fields[1:], start=1):
        if value:
            pairs.append(struct.pack("<HH", index, len(text) - offset))
        offset += len(value)
    return text + struct.pack("<H4xH", len(pairs) + 1, len(text)) + b"".join(pairs)


def navdb_bytes(*records: bytes) -> bytes:
    return bytes(0x200) + b"".join(records)


class NationalGeoCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.collection = load_data_root() / "CNG_88_00"

    def test_october_1888_records_and_known_images_resolve(self) -> None:
        records = list(parse_navdb(self.collection / "navdb/ngnvdd00"))
        october = [record for record in records if record["display_date"] == "Oct. 1888"]

        self.assertEqual(len(october), 120)
        by_id = {record["image_id"]: record for record in october}
        self.assertEqual(by_id["188J0003"]["title"], "Introductory Address")
        self.assertEqual(by_id["188J0003"]["position"], "R111")
        self.assertTrue(image_path(self.collection, "188J0003").is_file())

    def test_catalog_has_issue_pages_and_supplements(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            catalog = Path(temp_dir) / "catalog.sqlite"
            issues = build_catalog(self.collection, catalog)

            self.assertIn("Oct. 1888", issues)
            connection = sqlite3.connect(catalog)
            issue_id = issues["Oct. 1888"]
            ordinary = connection.execute(
                "SELECT COUNT(*) FROM pages WHERE issue_id=? AND is_supplemental=0",
                (issue_id,),
            ).fetchone()[0]
            supplements = connection.execute(
                "SELECT COUNT(*) FROM pages WHERE issue_id=? AND is_supplemental=1",
                (issue_id,),
            ).fetchone()[0]
            missing = connection.execute(
                """
                SELECT COUNT(*) FROM pages
                WHERE issue_id=?
                """,
                (issue_id,),
            ).fetchall()

            missing_paths = [
                row[0]
                for row in connection.execute(
                    "SELECT image_path FROM pages WHERE issue_id=?",
                    (issue_id,),
                )
                if not resolve_image_path(self.collection.parent, row[0]).is_file()
            ]
            connection.close()

            self.assertEqual(ordinary, 108)
            self.assertEqual(supplements, 12)
            self.assertEqual(missing[0][0], 120)
            self.assertEqual(missing_paths, [])

    def test_nav_issue_and_page_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            catalog = Path(temp_dir) / "catalog.sqlite"
            issues = build_catalog(self.collection, catalog)
            connection = sqlite3.connect(catalog)

            issue_id = issues["Oct. 1888"]
            issue = connection.execute(
                "SELECT display_date, volume, number, title FROM issues WHERE id=?",
                (issue_id,),
            ).fetchone()
            cover = connection.execute(
                "SELECT image_role, side, printed_page FROM pages WHERE image_id='188AC01A'"
            ).fetchone()
            intro = connection.execute(
                "SELECT image_role, side, printed_page FROM pages WHERE image_id='188J0003'"
            ).fetchone()
            supplement = connection.execute(
                "SELECT image_role, side, printed_page FROM pages WHERE image_id='188J058A'"
            ).fetchone()
            connection.close()

            self.assertEqual(issue, ("Oct. 1888", 1, 1, "1888, Volume 1 Number 1 Cover Page"))
            self.assertEqual(cover, ("cover", "cover", None))
            self.assertEqual(intro, ("article_start", "right", 3))
            self.assertEqual(supplement, ("supplement", "right", 58))

    def test_position_and_printed_page_decoding(self) -> None:
        self.assertEqual(decoded_side("L100"), "left")
        self.assertEqual(decoded_side("R111"), "right")
        self.assertEqual(decoded_side("C010"), "cover")
        self.assertEqual(printed_page("188J0003"), 3)
        self.assertEqual(printed_page("188J058A"), 58)
        self.assertEqual(printed_page("189D0182"), 182)
        self.assertEqual(printed_page("200E0170"), 170)
        self.assertIsNone(printed_page("188AA02A"))
        self.assertIsNone(printed_page("188AZ01Z"))

    def test_suffix_letter_after_digit_is_supplemental(self) -> None:
        self.assertTrue(is_supplemental("188J058A"))
        self.assertFalse(is_supplemental("188J0003"))

    def test_records_crossing_8k_block_boundaries_are_decoded(self) -> None:
        navdb = self.collection / "navdb/ngnvdd00"
        records = {record["image_id"]: record for record in parse_navdb(navdb)}
        expected = len(nav_trailer_offsets((self.collection / "navdb/ngnvdi00").read_bytes()))

        self.assertEqual(len(records), expected)
        # Pair pushed to the next block (3 padding bytes before 0x2000).
        self.assertEqual(records["189D0119"]["position"], "R100")
        # Trailer moved to a new block, 1 padding byte after the text.
        self.assertEqual(records["192B0218"]["display_date"], "February 19, 1892")
        # (reserved, length) unit pushed across 0x10000.
        self.assertEqual(records["192C0031"]["display_date"], "March 21, 1892")

    def test_trailer_parser_handles_irregular_display_dates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            navdb = Path(temp_dir) / "ngnvdd00"
            navdb.write_bytes(navdb_bytes(
                nav_record("293MC01A", "C010", "(Water Issue) Jan. 1993", "Special 1993 Cover Page"),
                nav_record("293MA02A", "L000", "(Water Issue) Jan. 1993"),
                nav_record("200FC01A", "C010", "June 1900", "June 1900 Cover Page"),
                nav_record("294AC01A", "C010", "Jan. 1994", "January 1994 Cover Page"),
            ))
            records = [
                (r["image_id"], r["title"], r["position"], r["display_date"])
                for r in parse_navdb(navdb)
            ]

        self.assertEqual(
            records,
            [
                ("293MC01A", "Special 1993 Cover Page", "C010", "(Water Issue) Jan. 1993"),
                ("293MA02A", None, "L000", "(Water Issue) Jan. 1993"),
                ("200FC01A", "June 1900 Cover Page", "C010", "June 1900"),
                ("294AC01A", "January 1994 Cover Page", "C010", "Jan. 1994"),
            ],
        )

    def test_real_navdb_includes_june_issues(self) -> None:
        dates = {record["display_date"] for record in parse_navdb(self.collection / "navdb/ngnvdd00")}
        self.assertTrue(any(date.startswith("June ") for date in dates))

    def test_issue_date_variants(self) -> None:
        self.assertEqual(issue_date("Sept. 1900"), (1900, 9, 0))
        self.assertEqual(issue_date("March 21, 1892"), (1892, 3, 21))
        self.assertEqual(issue_date("Nov.-Dec. 1917"), (1917, 11, 0))
        self.assertEqual(issue_date("(Water Issue) Jan. 1993"), (1993, 1, 0))
        with self.assertRaises(ValueError):
            issue_date("Spring 1993")

    def test_images_without_nav_record_are_inferred_in_reading_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "CNG_00_06"
            folder = root / "images" / "203b"
            folder.mkdir(parents=True)
            for name in ("203bc01a", "203b0080", "203b0081", "203b080a", "203b0082", "203b0083", "203bb10z", "copyof22"):
                (folder / f"{name}.jpg").touch()
            (root / "navdb").mkdir()
            (root / "navdb" / "ngnvdd00").write_bytes(navdb_bytes(
                nav_record("203B0080", "L100", "Feb. 1903"),
                nav_record("203B0082", "L100", "Feb. 1903"),
                nav_record("203B0083", "R100", "Feb. 1903"),
            ))

            catalog = Path(temp_dir) / "catalog.sqlite"
            build_catalog([root], catalog)
            connection = sqlite3.connect(catalog)
            rows = connection.execute(
                "SELECT image_id, position, side, image_role, is_supplemental, inferred FROM pages ORDER BY id"
            ).fetchall()
            connection.close()

        self.assertEqual(
            rows,
            [
                ("203BC01A", "C000", "cover", "cover", 0, 1),
                ("203B0080", "L100", "left", "page", 0, 0),
                ("203B0081", "R100", "right", "page", 0, 1),
                ("203B080A", "L100", "left", "supplement", 1, 1),
                ("203B0082", "L100", "left", "page", 0, 0),
                ("203B0083", "R100", "right", "page", 0, 0),
                ("203BB10Z", "C000", "cover", "cover", 0, 1),
            ],
        )

    def test_nav_flags_split_content_titlepage_articlestart(self) -> None:
        self.assertEqual(nav_flags("C010"), (0, 1, 0))
        self.assertEqual(nav_flags("L101"), (1, 0, 1))
        self.assertEqual(nav_flags("R000"), (0, 0, 0))

    def test_build_articles_merges_opening_pages_with_title_page(self) -> None:
        pages = [
            (1, "C010", "Cover Page"),
            (2, "L000", None),
            (3, "R010", "Table Of Contents"),
            (4, "L101", None),  # opening illustration
            (5, "R110", "Sun And Sea"),  # printed title
            (6, "L100", None),
            (7, "R101", None),  # frontispiece
            (8, "L111", "Isle Of Frankincense"),
            (9, "R110", "Flag Missing"),  # titled start without ARTICLESTRT
            (10, "L101", None),  # never titled
            *[(page_id, "R100", None) for page_id in range(11, 16)],
            (16, "L111", "Last Article"),
        ]
        self.assertEqual(
            build_articles(pages),
            [
                (1, "Cover Page", "cover"),
                (3, "Table Of Contents", "front_matter"),
                (4, "Sun And Sea", "article"),
                (7, "Isle Of Frankincense", "article"),
                (9, "Flag Missing", "article"),
                (10, None, "article"),
                (16, "Last Article", "article"),
            ],
        )

    def test_catalog_articles_for_october_1888(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            catalog = Path(temp_dir) / "catalog.sqlite"
            issues = build_catalog(self.collection, catalog)
            connection = sqlite3.connect(catalog)
            articles = connection.execute(
                """
                SELECT p.image_id, a.title, a.kind FROM articles a
                JOIN pages p ON p.id = a.page_id
                WHERE a.issue_id=? ORDER BY a.article_order
                """,
                (issues["Oct. 1888"],),
            ).fetchall()
            connection.close()

            self.assertEqual(articles[0], ("188AC01A", "1888, Volume 1 Number 1 Cover Page", "cover"))
            self.assertIn(("188J0003", "Introductory Address", "article"), articles)
            self.assertIn(("188J0078", "The Survey And Map Of Massachusetts", "article"), articles)

    def test_multi_root_import_orders_dates_and_preserves_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            roots = [base / "CNG_88_00", base / "CNG_00_06"]
            records = (
                ("188J0003", "R111", "Oct. 1888"),
                ("190J0001", "L100", "May 1900"),
            )
            for root, (image_id, position, display_date) in zip(roots, records):
                (root / "images").mkdir(parents=True)
                nav_dir = root / "navdb"
                nav_dir.mkdir()
                (nav_dir / "ngnvdd00").write_bytes(navdb_bytes(nav_record(image_id, position, display_date)))

            catalog = base / "all.sqlite"
            issue_ids = build_catalog(roots, catalog)
            connection = sqlite3.connect(catalog)
            ordered_issues = connection.execute(
                "SELECT display_date, year, month, source_collection "
                "FROM issues ORDER BY year, month"
            ).fetchall()
            page_sources = connection.execute(
                "SELECT image_id, source_collection FROM pages ORDER BY image_id"
            ).fetchall()
            connection.close()

            self.assertEqual(issue_year_month("May 1900"), (1900, 5))
            self.assertEqual(len(issue_ids), 2)
            self.assertEqual(
                ordered_issues,
                [
                    ("Oct. 1888", 1888, 10, "CNG_88_00"),
                    ("May 1900", 1900, 5, "CNG_00_06"),
                ],
            )
            self.assertEqual(
                page_sources,
                [("188J0003", "CNG_88_00"), ("190J0001", "CNG_00_06")],
            )

    def test_image_paths_are_stored_relative_and_legacy_paths_migrate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            root = base / "CNG_88_00"
            (root / "images").mkdir(parents=True)
            (root / "navdb").mkdir()
            (root / "navdb" / "ngnvdd00").write_bytes(navdb_bytes(nav_record("188J0003", "R111", "Oct. 1888")))

            catalog = base / "all.sqlite"
            build_catalog([root], catalog)
            connection = sqlite3.connect(catalog)
            (stored,) = connection.execute("SELECT image_path FROM pages").fetchone()
            self.assertEqual(stored, "CNG_88_00/images/188j/188j0003.jpg")
            self.assertEqual(
                resolve_image_path(Path("D:/data"), stored),
                Path("D:/data/CNG_88_00/images/188j/188j0003.jpg"),
            )

            connection.execute(
                "UPDATE pages SET image_path = '/home/frederic/Images/NationalGeographic/' || image_path"
            )
            connection.commit()
            connection.close()

            self.assertEqual(
                relativize_image_paths(catalog, "/home/frederic/Images/NationalGeographic/"), 1
            )
            connection = sqlite3.connect(catalog)
            (migrated,) = connection.execute("SELECT image_path FROM pages").fetchone()
            connection.close()
            self.assertEqual(migrated, stored)


if __name__ == "__main__":
    unittest.main()
