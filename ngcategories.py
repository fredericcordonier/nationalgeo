"""Category tree (catdb) and a title-based correlation between leaf categories and articles.

The real category -> article links are believed to live in the undecoded searchdb.
Until it is decoded, leaf category labels are matched against article titles as
text, and every match is stored with a method and a confidence score.
"""
from __future__ import annotations

import json
import re
import sqlite3
import struct
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from ngcatalog import _read_unit
from ngconfig import DEFAULT_CONFIG_FILE, load_data_root

# Field order of ngctdt00; THIS (index 0) is implicitly at text offset 0.
CAT_FIELDS = ("THIS", "NTHIS", "NPARENT", "NUMCHILD")
CAT_HEADER_SIZE = 0x200
ROOT_ID = 1
BIOGRAPHIES_LABEL = "Biographies"

# Longest label phrase (in tokens) looked up in the title n-gram index.
MAX_PHRASE_TOKENS = 8
STOPWORDS = frozenset(
    "a an and at by for from in of on the to with new old great north south east west".split()
)
CONNECTORS = frozenset("of the de la le les du del des da di van von".split())
ABBREVIATIONS = {"mt": "mount", "mts": "mount", "mtn": "mountain", "ft": "fort", "saint": "st"}
REGIONS_LABEL = "Regions"

# Scores: higher means more confident that the article is about the category.
SCORE_EXACT = 1.0       # full natural name: "Charles Darwin", "Gulf of Mexico", acronym
SCORE_QUALIFIED = 0.9   # head and qualifier both in title: "Hubbard Bay" + "Greenland"
SCORE_HEAD = 0.7        # head only, and no other category shares this head
SCORE_AMBIGUOUS = 0.4   # head only, shared by several distinct categories
SCORE_SURNAME = 0.3     # surname only for a person
DEFAULT_MIN_SCORE = 0.5
# A typed label ("X (type)") whose head occurs in at least this many titles is a homonym.
TYPED_HEAD_MAX_TITLES = 10


@dataclass(frozen=True)
class Category:
    id: int
    parent_id: int
    num_children: int
    label: str
    source_parent_id: int


def decode_cat_record(data: bytes, trailer: int) -> dict[str, str] | None:
    """Decode the ngctdd00 record whose trailer starts at ``trailer``.

    Same trailer layout as ngnvdd00: (u16 field_count, u16 padding),
    (u16 reserved, u16 text_length), then (field_index, bytes_to_text_end) pairs.
    """
    header, cursor = _read_unit(data, trailer, 4)
    sizes, cursor = _read_unit(data, cursor, 4)
    if len(sizes) < 4:
        return None
    field_count, padding = struct.unpack("<HH", header)
    reserved, length = struct.unpack("<HH", sizes)
    if not 1 <= field_count <= len(CAT_FIELDS) or reserved or padding > 3:
        return None
    offsets = [(0, 0)]
    for _ in range(field_count - 1):
        raw_pair, cursor = _read_unit(data, cursor, 4)
        if len(raw_pair) < 4:
            return None
        field, remaining = struct.unpack("<HH", raw_pair)
        if not 1 <= field < len(CAT_FIELDS) or not 0 < remaining <= length:
            return None
        offsets.append((field, length - remaining))
    text_end = trailer - padding
    start = text_end - length
    if start < CAT_HEADER_SIZE:
        return None
    text = data[start:text_end]
    record: dict[str, str] = {}
    for position, (field, offset) in enumerate(offsets):
        end = offsets[position + 1][1] if position + 1 < len(offsets) else length
        record[CAT_FIELDS[field]] = text[offset:end].decode("latin-1")
    return record


def parse_catdb(catdb_dir: Path) -> list[Category]:
    """Read every category from ``ngctdd00`` using the offsets in ``ngctdi00``."""
    data = (catdb_dir / "ngctdd00").read_bytes()
    index = (catdb_dir / "ngctdi00").read_bytes()
    (count,) = struct.unpack_from("<I", index, 0)
    categories = []
    for trailer in struct.unpack_from(f"<{count}I", index, 8):
        record = decode_cat_record(data, trailer)
        if record is None or not record.get("NTHIS", "").isdigit():
            raise ValueError(f"Undecodable catdb record at 0x{trailer:x}")
        parent = int(record.get("NPARENT") or 0)
        categories.append(
            Category(
                id=int(record["NTHIS"]),
                parent_id=parent,
                num_children=int(record.get("NUMCHILD") or 0),
                label=record["THIS"],
                source_parent_id=parent,
            )
        )
    return repair_self_parents(categories)


def repair_self_parents(categories: list[Category]) -> list[Category]:
    """Reattach records whose NPARENT is their own NTHIS.

    The one known case is "Apollo 14" (8464): it and its five "children" are
    obviously siblings of "Apollo 11" under "Apollo missions". The broken node
    takes the parent of the record stored just before it, and its children move
    up to that parent too. ``source_parent_id`` keeps the original value.
    """
    new_parents = {
        category.id: categories[position - 1].parent_id
        for position, category in enumerate(categories)
        if category.parent_id == category.id and position > 0
    }
    parents = {
        category.id: new_parents.get(category.parent_id, category.parent_id) for category in categories
    }
    parents.update(new_parents)
    child_counts: dict[int, int] = defaultdict(int)
    for parent in parents.values():
        child_counts[parent] += 1
    return [
        Category(c.id, parents[c.id], child_counts[c.id], c.label, c.source_parent_id)
        for c in categories
    ]


def category_paths(categories: Iterable[Category]) -> dict[int, list[int]]:
    """Ancestor chain from the first top-tier category down to each category (root excluded)."""
    by_id = {category.id: category for category in categories}
    paths: dict[int, list[int]] = {}
    for category in by_id.values():
        chain = []
        current = category
        while current.id != ROOT_ID and current.parent_id != 0 and len(chain) <= len(by_id):
            chain.append(current.id)
            current = by_id[current.parent_id]
        paths[category.id] = list(reversed(chain))
    return paths


def normalize(text: str) -> tuple[str, ...]:
    """Lower-case ASCII word tokens with a naive plural reduction, for matching."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    text = text.replace("'", "")
    tokens = []
    for token in re.findall(r"[a-z0-9]+", text):
        token = ABBREVIATIONS.get(token, token)
        if len(token) > 4 and token.endswith("ies"):
            token = token[:-3] + "y"
        elif len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
            token = token[:-1]
        tokens.append(token)
    return tuple(tokens)


def _is_usable(term: tuple[str, ...]) -> bool:
    if not term or all(token in STOPWORDS or token.isdigit() for token in term):
        return False
    return len(term) > 1 or len(term[0]) >= 3


def split_label(label: str) -> tuple[list[str], list[str]]:
    """Return (comma parts without parentheticals, upper-case acronyms in parentheses)."""
    acronyms = [m for m in re.findall(r"\(([^)]*)\)", label) if m.isupper() and len(m) >= 3]
    base = re.sub(r"\([^)]*\)", " ", label)
    parts = [re.sub(r"\s+", " ", part).strip() for part in base.split(",")]
    return [part for part in parts if part], acronyms


def label_head(label: str) -> tuple[str, ...]:
    parts, _ = split_label(label)
    return normalize(parts[0]) if parts else ()


def is_typed_label(label: str) -> bool:
    """True for labels disambiguated by a non-acronym parenthetical, e.g. "Komodo (island)"."""
    return any(not m.isupper() for m in re.findall(r"\(([^)]*)\)", label))


def label_variants(
    label: str, is_person: bool, ambiguous_heads: set[tuple[str, ...]]
) -> list[tuple[str, float, tuple[str, ...], tuple[str, ...]]]:
    """Search terms for one label: (method, score, phrase, qualifier tokens).

    A match requires ``phrase`` as consecutive title tokens and, when given, at
    least one ``qualifier`` token anywhere in the title.
    """
    parts, acronyms = split_label(label)
    variants: list[tuple[str, float, tuple[str, ...], tuple[str, ...]]] = []
    if not parts:
        return variants
    head = normalize(parts[0])
    rest = parts[1] if len(parts) > 1 else ""
    modifier = bool(rest) and rest[0].islower()
    ends_with_connector = normalize(rest)[-1:] in {(word,) for word in CONNECTORS}
    if is_person and rest:
        # "Darwin, Charles" -> "Charles Darwin"; "Aldrin, Edwin E., Jr." -> "Edwin E. Aldrin"
        variants.append(("name", SCORE_EXACT, normalize(f"{rest} {parts[0]}"), ()))
        given = [t for t in normalize(rest) if len(t) > 1]
        if given:
            variants.append(("name", SCORE_EXACT, (given[0],) + head, ()))
        variants.append(("surname", SCORE_SURNAME, head, ()))
    elif modifier or ends_with_connector:
        # Inverted heading: "Islands, newly-formed", "Mexico, Gulf of", "Kings, Valley of the"
        variants.append(("exact", SCORE_EXACT, normalize(f"{rest} {parts[0]}"), ()))
        if not modifier:
            # The bare head is rarely the subject: "Moon" for "Moon, Mountains of the".
            variants.append(("head", SCORE_AMBIGUOUS, head, ()))
    else:
        if rest:
            # "Malawi, Lake, Africa" -> "Lake Malawi"; "Joseph, Chief" -> "Chief Joseph"
            variants.append(("exact", SCORE_EXACT, normalize(f"{rest} {parts[0]}"), ()))
            qualifiers = tuple(
                token for part in parts[1:] for token in normalize(part)
                if token not in STOPWORDS and len(token) >= 3
            )
            if qualifiers:
                variants.append(("qualified", SCORE_QUALIFIED, head, qualifiers))
        score = SCORE_AMBIGUOUS if head in ambiguous_heads else SCORE_HEAD
        variants.append(("head", score, head, ()))
    for acronym in acronyms:
        variants.append(("acronym", SCORE_EXACT, normalize(acronym), ()))
    return [variant for variant in variants if _is_usable(variant[2])]


def person_labels(categories: Iterable[Category]) -> set[str]:
    """Labels that appear anywhere under the Biographies branch."""
    categories = list(categories)
    paths = category_paths(categories)
    by_id = {category.id: category for category in categories}
    biographies = {c.id for c in categories if c.label == BIOGRAPHIES_LABEL and c.parent_id == ROOT_ID}
    return {
        by_id[cid].label
        for cid, chain in paths.items()
        if chain and chain[0] in biographies and by_id[cid].num_children == 0
    }


def ambiguous_head_terms(categories: Iterable[Category]) -> set[tuple[str, ...]]:
    """Heads shared by more than one distinct (normalized) category label."""
    labels_by_head: dict[tuple[str, ...], set[tuple[str, ...]]] = defaultdict(set)
    for category in categories:
        head = label_head(category.label)
        if head:
            labels_by_head[head].add(normalize(category.label))
    return {head for head, labels in labels_by_head.items() if len(labels) > 1}


def region_group_labels(categories: Iterable[Category]) -> set[str]:
    """Labels of the continent/ocean groupings directly under "Regions"."""
    categories = list(categories)
    regions = {c.id for c in categories if c.label == REGIONS_LABEL and c.parent_id == ROOT_ID}
    return {c.label for c in categories if c.parent_id in regions and c.num_children}


def has_qualifier(tokens: set[str], qualifiers: tuple[str, ...]) -> bool:
    """True if a title token equals a qualifier, or shares a 4+ letter prefix-stem with it."""
    for qualifier in qualifiers:
        for token in tokens:
            if token == qualifier or (
                min(len(token), len(qualifier)) >= 4
                and (token.startswith(qualifier) or qualifier.startswith(token))
            ):
                return True
    return False


def correlate(
    categories: Iterable[Category], articles: Iterable[tuple[int, str]]
) -> Iterator[tuple[int, int, str, float, str]]:
    """Yield (article_id, category_id, method, score, matched_term) for leaf categories.

    Only the best-scoring variant per (article, category) pair is yielded.
    """
    categories = list(categories)
    by_id = {category.id: category for category in categories}
    people = person_labels(categories)
    ambiguous = ambiguous_head_terms(categories)
    region_groups = region_group_labels(categories)

    title_tokens: dict[int, set[str]] = {}
    phrases: dict[tuple[str, ...], set[int]] = defaultdict(set)
    for article_id, title in articles:
        tokens = normalize(title)
        title_tokens[article_id] = set(tokens)
        for start in range(len(tokens)):
            for end in range(start + 1, min(len(tokens), start + MAX_PHRASE_TOKENS) + 1):
                phrases[tokens[start:end]].add(article_id)

    Variant = tuple[str, float, tuple[str, ...], tuple[str, ...]]
    variants_cache: dict[tuple[str, str], list[Variant]] = {}
    for category in categories:
        if category.num_children:
            continue
        parent = by_id.get(category.parent_id)
        # A region grouping reused as a topic leaf ("Volcanoes > Indian Ocean")
        # means "<parent> in <region>": the parent's head must be in the title too.
        context = (
            parent.label
            if parent and category.label in region_groups and parent.label != REGIONS_LABEL
            else ""
        )
        variants = variants_cache.get((category.label, context))
        if variants is None:
            if context:
                variants = [("contextual", SCORE_QUALIFIED, normalize(category.label), label_head(context))]
            else:
                label_ambiguous = ambiguous
                head = label_head(category.label)
                # A "(type)" qualifier on a frequent title word marks a homonym:
                # "French (language)", "America (airplane)".
                if is_typed_label(category.label) and len(phrases.get(head, ())) >= TYPED_HEAD_MAX_TITLES:
                    label_ambiguous = ambiguous | {head}
                variants = label_variants(category.label, category.label in people, label_ambiguous)
            variants_cache[(category.label, context)] = variants
        best: dict[int, tuple[float, str, str]] = {}
        for method, score, phrase, qualifiers in variants:
            for article_id in phrases.get(phrase, ()):
                if qualifiers and not has_qualifier(title_tokens[article_id], qualifiers):
                    continue
                if article_id not in best or score > best[article_id][0]:
                    best[article_id] = (score, method, " ".join(phrase))
        for article_id, (score, method, term) in best.items():
            yield article_id, category.id, method, score, term


def build_category_index(catalog_file: Path, catdb_dir: Path) -> dict[str, int]:
    """Store the category tree and the leaf/title correlation in the catalogue."""
    categories = parse_catdb(catdb_dir)
    paths = category_paths(categories)
    by_id = {category.id: category for category in categories}

    connection = sqlite3.connect(catalog_file)
    connection.executescript(
        """
        DROP TABLE IF EXISTS article_categories;
        DROP TABLE IF EXISTS categories;

        CREATE TABLE categories (
            id INTEGER PRIMARY KEY,
            parent_id INTEGER,
            source_parent_id INTEGER NOT NULL,
            label TEXT NOT NULL,
            num_children INTEGER NOT NULL,
            depth INTEGER NOT NULL,
            path TEXT NOT NULL
        );
        CREATE INDEX categories_parent ON categories(parent_id);

        CREATE TABLE article_categories (
            article_id INTEGER NOT NULL REFERENCES articles(id),
            category_id INTEGER NOT NULL REFERENCES categories(id),
            method TEXT NOT NULL,
            score REAL NOT NULL,
            matched_term TEXT NOT NULL,
            PRIMARY KEY (article_id, category_id)
        );
        CREATE INDEX article_categories_category ON article_categories(category_id, score);
        """
    )
    connection.executemany(
        "INSERT INTO categories VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                c.id,
                c.parent_id or None,
                c.source_parent_id,
                c.label,
                c.num_children,
                len(paths[c.id]),
                " > ".join(by_id[i].label for i in paths[c.id]),
            )
            for c in categories
        ],
    )
    articles = connection.execute(
        "SELECT id, title FROM articles WHERE kind = 'article' AND title IS NOT NULL"
    ).fetchall()
    links = list(correlate(categories, articles))
    connection.executemany("INSERT INTO article_categories VALUES (?, ?, ?, ?, ?)", links)
    connection.commit()
    connection.close()
    return {
        "categories": len(categories),
        "leaves": sum(1 for c in categories if not c.num_children),
        "links": len(links),
        "articles": len(articles),
        "linked_articles": len({link[0] for link in links}),
    }


@dataclass(frozen=True)
class ArticleHit:
    article_id: int
    issue_id: int
    display_date: str
    title: str
    image_id: str
    printed_page: int | None
    score: float
    categories: tuple[str, ...]


class CategoryIndex:
    """In-memory category tree and links, for interactive browsing.

    A category's articles are those linked to it or to any descendant, so a
    non-leaf category gathers the articles of its whole subtree.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.labels: dict[int, str] = {}
        self.paths: dict[int, str] = {}
        self.children: dict[int, list[int]] = defaultdict(list)
        for category_id, parent_id, label, path in connection.execute(
            "SELECT id, parent_id, label, path FROM categories ORDER BY id"
        ):
            self.labels[category_id] = label
            self.paths[category_id] = path
            if parent_id:
                self.children[parent_id].append(category_id)
        self.links: dict[int, list[tuple[int, float]]] = defaultdict(list)
        for category_id, article_id, score in connection.execute(
            "SELECT category_id, article_id, score FROM article_categories"
        ):
            self.links[category_id].append((article_id, score))
        self._subtree_articles: dict[float, dict[int, frozenset[int]]] = {}

    @classmethod
    def load(cls, connection: sqlite3.Connection) -> "CategoryIndex | None":
        """None when the catalogue has no category tables (built without catdb)."""
        try:
            return cls(connection)
        except sqlite3.OperationalError:
            return None

    def subtree(self, category_id: int) -> list[int]:
        result, stack = [], [category_id]
        while stack:
            current = stack.pop()
            result.append(current)
            stack.extend(self.children.get(current, ()))
        return result

    def article_ids(self, category_id: int, min_score: float = DEFAULT_MIN_SCORE) -> frozenset[int]:
        cache = self._subtree_articles.setdefault(min_score, {})
        if category_id not in cache:
            # Post-order walk so every child set exists before its parent's union.
            order, stack = [], [category_id]
            while stack:
                current = stack.pop()
                if current not in cache:
                    order.append(current)
                    stack.extend(self.children.get(current, ()))
            for current in reversed(order):
                articles = {aid for aid, score in self.links.get(current, ()) if score >= min_score}
                for child in self.children.get(current, ()):
                    articles |= cache[child]
                cache[current] = frozenset(articles)
        return cache[category_id]

    def find(
        self, text: str, min_score: float = DEFAULT_MIN_SCORE
    ) -> list[tuple[int, str, str, int]]:
        """Categories whose label contains ``text`` and that lead to at least one
        article, as (id, label, path, article_count), sorted by path."""
        needle = text.strip().casefold()
        if not needle:
            return []
        found = []
        for category_id, label in self.labels.items():
            if needle in label.casefold():
                count = len(self.article_ids(category_id, min_score))
                if count:
                    found.append((category_id, label, self.paths[category_id], count))
        return sorted(found, key=lambda row: row[2].casefold())

    def articles(self, category_id: int, min_score: float = DEFAULT_MIN_SCORE) -> list[ArticleHit]:
        """All articles of a category and its descendants, one row each, by date."""
        best: dict[int, float] = {}
        matched_labels: dict[int, set[str]] = defaultdict(set)
        for current in self.subtree(category_id):
            for article_id, score in self.links.get(current, ()):
                if score >= min_score:
                    best[article_id] = max(score, best.get(article_id, 0.0))
                    matched_labels[article_id].add(self.labels[current])
        if not best:
            return []
        rows = self.connection.execute(
            """
            SELECT a.id, a.issue_id, i.display_date, a.title, p.image_id, p.printed_page
            FROM articles a
            JOIN issues i ON i.id = a.issue_id
            JOIN pages p ON p.id = a.page_id
            WHERE a.id IN (SELECT value FROM json_each(?))
            ORDER BY i.year, i.month, i.day, i.id, a.article_order
            """,
            (json.dumps(sorted(best)),),
        ).fetchall()
        return [
            ArticleHit(
                article_id, issue_id, display_date, title, image_id, printed_page,
                best[article_id], tuple(sorted(matched_labels[article_id])),
            )
            for article_id, issue_id, display_date, title, image_id, printed_page in rows
        ]


def search(
    catalog_file: Path, query: str, min_score: float = DEFAULT_MIN_SCORE, limit: int = 100
) -> tuple[list[tuple[int, str]], list[tuple]]:
    """Find categories whose label contains ``query`` and the articles linked to them.

    Matching a non-leaf category includes all its descendant leaves. Returns
    (matched categories as (id, path), article rows sorted by score then date).
    """
    connection = sqlite3.connect(catalog_file)
    matched = connection.execute(
        "SELECT id, path FROM categories WHERE label LIKE ? ORDER BY path",
        (f"%{query}%",),
    ).fetchall()
    rows = connection.execute(
        """
        WITH RECURSIVE selected(id) AS (
            SELECT id FROM categories WHERE label LIKE ?
            UNION
            SELECT c.id FROM categories c JOIN selected s ON c.parent_id = s.id
        )
        SELECT MAX(ac.score), i.display_date, p.image_id, a.title,
               GROUP_CONCAT(DISTINCT c.label), i.year, i.month, i.day
        FROM article_categories ac
        JOIN selected s ON s.id = ac.category_id
        JOIN categories c ON c.id = ac.category_id
        JOIN articles a ON a.id = ac.article_id
        JOIN issues i ON i.id = a.issue_id
        JOIN pages p ON p.id = a.page_id
        WHERE ac.score >= ?
        GROUP BY a.id
        ORDER BY MAX(ac.score) DESC, i.year, i.month, i.day, a.article_order
        LIMIT ?
        """,
        (f"%{query}%", min_score, limit),
    ).fetchall()
    connection.close()
    return matched, [row[:5] for row in rows]


def find_catdb(data_root: Path) -> Path:
    """catdb is identical in every CNG_* folder; use the first one found."""
    for candidate in sorted(data_root.glob("CNG_*/catdb")):
        if (candidate / "ngctdd00").is_file():
            return candidate
    raise FileNotFoundError(f"No CNG_*/catdb/ngctdd00 under {data_root}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="National Geographic category index and search")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_FILE)
    parser.add_argument(
        "--catalog", type=Path, default=Path(__file__).resolve().parent / "nationalgeo_all.sqlite"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    build_parser = commands.add_parser("build", help="Import catdb and correlate leaf categories with titles")
    build_parser.add_argument("--catdb", type=Path, help="catdb folder (default: first CNG_*/catdb)")
    search_parser = commands.add_parser("search", help="List articles for categories matching a text")
    search_parser.add_argument("query")
    search_parser.add_argument("--min-score", type=float, default=DEFAULT_MIN_SCORE)
    search_parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()

    if args.command == "build":
        catdb = args.catdb or find_catdb(load_data_root(args.config))
        for key, value in build_category_index(args.catalog, catdb).items():
            print(f"{key}: {value}")
    else:
        categories, results = search(args.catalog, args.query, args.min_score, args.limit)
        print(f"{len(categories)} matching categories")
        for _category_id, path in categories[:20]:
            print(f"  {path}")
        if len(categories) > 20:
            print("  ...")
        print(f"{len(results)} articles (score >= {args.min_score})")
        for score, display_date, image_id, title, labels in results:
            print(f"  {score:.1f}  {display_date:<16} {image_id}  {title}  [{labels}]")
