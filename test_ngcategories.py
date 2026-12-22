import sqlite3
import struct
import unittest
from pathlib import Path

from ngcategories import (
    SCORE_AMBIGUOUS,
    SCORE_EXACT,
    Category,
    CategoryIndex,
    correlate,
    decode_cat_record,
    find_catdb,
    label_variants,
    parse_catdb,
    repair_self_parents,
)
from ngconfig import load_data_root


def cat_record(label: str, this: int, parent: int, children: int) -> bytes:
    """Encode one ngctdd00 record: text + trailer with the field boundaries."""
    fields = [label, str(this), str(parent), str(children)]
    text = "".join(fields).encode("latin-1")
    pairs = []
    offset = len(label)
    for index, value in enumerate(fields[1:], start=1):
        pairs.append(struct.pack("<HH", index, len(text) - offset))
        offset += len(value)
    return text + struct.pack("<H4xH", len(pairs) + 1, len(text)) + b"".join(pairs)


def tree(*rows: tuple[int, int, str]) -> list[Category]:
    counts = {cid: sum(1 for _, parent, _ in rows if parent == cid) for cid, _, _ in rows}
    return [Category(cid, parent, counts[cid], label, parent) for cid, parent, label in rows]


class CatdbDecodingTests(unittest.TestCase):
    def test_trailer_splits_label_ending_in_digits(self) -> None:
        data = bytes(0x200) + cat_record("Bryostatin 1", 12581, 2, 56)
        record = decode_cat_record(data, len(data) - 20)
        self.assertEqual(
            record, {"THIS": "Bryostatin 1", "NTHIS": "12581", "NPARENT": "2", "NUMCHILD": "56"}
        )

    def test_self_parent_is_reattached_with_its_children(self) -> None:
        categories = repair_self_parents([
            Category(8462, 8461, 1, "Apollo missions", 8461),
            Category(8463, 8462, 0, "Apollo 11", 8462),
            Category(8464, 8464, 2, "Apollo 14", 8464),
            Category(8465, 8464, 0, "Apollo 15", 8464),
        ])
        by_id = {c.id: c for c in categories}
        self.assertEqual([by_id[i].parent_id for i in (8463, 8464, 8465)], [8462] * 3)
        self.assertEqual(by_id[8462].num_children, 3)
        self.assertEqual(by_id[8464].num_children, 0)
        self.assertEqual(by_id[8464].source_parent_id, 8464)

    def test_real_catdb_tree_is_consistent(self) -> None:
        categories = parse_catdb(find_catdb(load_data_root()))
        by_id = {c.id: c for c in categories}
        self.assertEqual(len(by_id), 13005)
        self.assertEqual(by_id[43].label, "Polar expeditions")
        self.assertEqual(by_id[5161].parent_id, 4990)
        for category in categories:
            self.assertEqual(category.num_children, sum(1 for c in categories if c.parent_id == category.id))
            self.assertNotEqual(category.parent_id, category.id)


class LabelMatchingTests(unittest.TestCase):
    def phrases(self, label: str, person: bool = False) -> dict[str, float]:
        return {" ".join(phrase): score for _, score, phrase, _ in label_variants(label, person, set())}

    def test_inverted_headings_use_natural_order(self) -> None:
        self.assertEqual(self.phrases("Islands, newly-formed"), {"newly formed island": SCORE_EXACT})
        variants = self.phrases("Mexico, Gulf of")
        self.assertEqual(variants["gulf of mexico"], SCORE_EXACT)
        self.assertEqual(variants["mexico"], SCORE_AMBIGUOUS)

    def test_person_name_and_surname(self) -> None:
        variants = self.phrases("Aldrin, Edwin E., Jr.", person=True)
        self.assertEqual(variants["edwin aldrin"], SCORE_EXACT)
        self.assertLess(variants["aldrin"], SCORE_AMBIGUOUS)

    def test_correlate_scores_and_context(self) -> None:
        categories = tree(
            (1, 0, "###TOPTIER###"),
            (2, 1, "Regions"),
            (3, 2, "Indian Ocean"),
            (4, 3, "Madagascar"),
            (5, 1, "Geography"),
            (6, 5, "Volcanoes"),
            (7, 6, "Indian Ocean"),
            (8, 5, "Lakes"),
            (9, 8, "Malawi, Lake, Africa"),
            (10, 5, "Mount St. Helens, Washington"),
        )
        articles = [
            (100, "Fishing For Pearls In The Indian Ocean"),
            (101, "Volcanoes Of The Indian Ocean"),
            (102, "Living Jewels Of Lake Malawi"),
            (103, "Mt. St. Helens: Mountain With A Death Wish"),
        ]
        links = {(a, c): (method, score) for a, c, method, score, _ in correlate(categories, articles)}
        self.assertNotIn((100, 7), links)
        self.assertEqual(links[(101, 7)][0], "contextual")
        self.assertEqual(links[(102, 9)], ("exact", SCORE_EXACT))
        self.assertIn((103, 10), links)


class CategoryIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.connection = sqlite3.connect(Path(__file__).with_name("nationalgeo_all.sqlite"))
        self.index = CategoryIndex(self.connection)

    def tearDown(self) -> None:
        self.connection.close()

    def test_category_lists_all_its_articles_by_date(self) -> None:
        (penguins,) = [row for row in self.index.find("penguins") if row[1] == "Penguins"]
        hits = self.index.articles(penguins[0])
        self.assertEqual(penguins[3], len(hits))
        self.assertGreater(len(hits), 1)
        self.assertEqual(hits[0].display_date, "Sept. 1952")
        self.assertEqual(hits[0].image_id, "252I0405")

    def test_parent_category_gathers_descendants_once(self) -> None:
        (volcanoes,) = [
            row for row in self.index.find("volcanoes") if row[2] == "Geography > Geographic environment > Volcanoes"
        ]
        hits = self.index.articles(volcanoes[0])
        titles = [hit.title for hit in hits]
        self.assertIn("Mount Vesuvius", titles)
        self.assertIn("Paricutin, The Cornfield That Grew A Volcano", titles)
        self.assertEqual(len({hit.article_id for hit in hits}), len(hits))
        self.assertEqual(volcanoes[3], len(hits))

    def test_weak_matches_only_with_lower_threshold(self) -> None:
        self.assertEqual(self.index.find("Darwin, Charles"), [])
        (darwin,) = self.index.find("Darwin, Charles", min_score=0.0)
        self.assertTrue(all(hit.score < 0.5 for hit in self.index.articles(darwin[0], 0.0)))


if __name__ == "__main__":
    unittest.main()
