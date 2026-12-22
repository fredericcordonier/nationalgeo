from __future__ import annotations

import re
import sqlite3
import struct
from pathlib import Path
from typing import Iterable, Iterator

from ngconfig import DEFAULT_CONFIG_FILE, load_data_root, resolve_image_path


NAV_FIELDS = ("FNAME", "TITLE", "POSITION", "CONTENT", "TITLEPAGE", "ARTICLESTRT", "DISPDATE")
# Each ngnvdd00 record is its concatenated field text followed by a trailer of
# 4-byte units: (u16 field_count, u16 padding), (u16 reserved, u16 text_length),
# then (field_count - 1) x (u16 field_index, u16 bytes from field start to text end).
# ``padding`` counts the zero bytes between the text and a trailer that was moved
# to the next block. FNAME is implicitly at offset 0; empty fields are omitted.
TRAILER_PATTERN = re.compile(rb"([\x01-\x07])\x00[\x00-\x03]\x00\x00\x00")
# ngnvdd00 is stored in 8 KB blocks. Record text flows across block boundaries,
# but the trailer is made of 4-byte units that are never split: a unit that does
# not fit is moved to the next block and the gap is zero-padded.
NAV_BLOCK_SIZE = 0x2000
ID_FULL_PATTERN = re.compile(rb"^[0-9]{3}[A-Za-z][A-Za-z0-9]{4}$")
MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}
DISPLAY_DATE_PATTERN = re.compile(
    r"(?:\([^)]*\)\s*)?([A-Za-z]+)\.?(?:-[A-Za-z]+\.?)?\s+(?:(\d{1,2}),\s+)?(\d{4})"
)


def image_path(collection_root: Path, image_id: str) -> Path:
    folder = image_id[:4].lower()
    return collection_root / "images" / folder / f"{image_id.lower()}.jpg"


def clean_title(raw: bytes) -> str | None:
    text = raw.decode("latin-1", errors="replace")
    text = "".join(ch if ch.isprintable() or ch in " .,-&/'" else " " for ch in text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _read_unit(data: bytes, offset: int, size: int) -> tuple[bytes, int]:
    """Read a trailer unit that is never split across an 8 KB block boundary."""
    if offset % NAV_BLOCK_SIZE + size > NAV_BLOCK_SIZE:
        offset += NAV_BLOCK_SIZE - offset % NAV_BLOCK_SIZE
    return data[offset:offset + size], offset + size


def decode_nav_record(data: bytes, trailer: int) -> dict[str, str] | None:
    """Decode the ngnvdd00 record whose trailer starts at ``trailer``."""
    header, cursor = _read_unit(data, trailer, 4)
    sizes, cursor = _read_unit(data, cursor, 4)
    if len(sizes) < 4:
        return None
    field_count, padding = struct.unpack("<HH", header)
    reserved, length = struct.unpack("<HH", sizes)
    if not 1 <= field_count <= len(NAV_FIELDS) or reserved or padding > 3:
        return None
    pairs = []
    for _ in range(field_count - 1):
        raw_pair, cursor = _read_unit(data, cursor, 4)
        if len(raw_pair) < 4:
            return None
        pairs.append(struct.unpack("<HH", raw_pair))
    indexes = [field for field, _ in pairs]
    if indexes != sorted(set(indexes)) or any(
        not 1 <= field < len(NAV_FIELDS) or not 0 < remaining <= length
        for field, remaining in pairs
    ):
        return None
    text_end = trailer - padding
    start = text_end - length
    if length < 8 or start < 0x200:
        return None
    text = data[start:text_end]
    if not ID_FULL_PATTERN.match(text[:8]):
        return None
    offsets = [(0, 0)] + [(field, length - remaining) for field, remaining in pairs]
    record: dict[str, str] = {}
    for position, (field, offset) in enumerate(offsets):
        end = offsets[position + 1][1] if position + 1 < len(offsets) else length
        record[NAV_FIELDS[field]] = text[offset:end].decode("latin-1")
    return record


def nav_trailer_offsets(index_data: bytes) -> list[int]:
    """Trailer offsets from ngnvdi00: u32 record count, u32 data end, u32 offsets."""
    (count,) = struct.unpack_from("<I", index_data, 0)
    return list(struct.unpack_from(f"<{count}I", index_data, 8))


def parse_nav_records(data: bytes, trailers: Iterable[int] | None = None) -> Iterator[dict[str, str]]:
    """Yield the raw fields of every ngnvdd00 record.

    ``trailers`` are the authoritative offsets from ngnvdi00; without them the
    trailers are located by scanning for their fixed header.
    """
    if trailers is None:
        trailers = (match.start() for match in TRAILER_PATTERN.finditer(data, 0x200))
    for trailer in trailers:
        record = decode_nav_record(data, trailer)
        if record is not None:
            yield record


def parse_navdb(navdb_file: Path) -> Iterator[dict[str, str | None]]:
    index_file = navdb_file.with_name("ngnvdi00")
    trailers = nav_trailer_offsets(index_file.read_bytes()) if index_file.is_file() else None
    for record in parse_nav_records(navdb_file.read_bytes(), trailers):
        flags = "".join(record.get(field, "") for field in ("CONTENT", "TITLEPAGE", "ARTICLESTRT"))
        if "DISPDATE" not in record or "POSITION" not in record or len(flags) != 3:
            continue
        yield {
            "image_id": record["FNAME"],
            "title": clean_title(record["TITLE"].encode("latin-1")) if "TITLE" in record else None,
            # POSITION + CONTENT + TITLEPAGE + ARTICLESTRT, e.g. "R111".
            "position": record["POSITION"] + flags,
            "display_date": record["DISPDATE"],
        }


SUPPLEMENT_PATTERN = re.compile(rb"^[0-9]{3}[A-Z][0-9]{3}[A-Z]$", re.ASCII)


def is_supplemental(image_id: str) -> bool:
    return SUPPLEMENT_PATTERN.fullmatch(image_id.encode("ascii")) is not None


def decoded_side(position: str | None) -> str:
    if not position:
        return "unknown"
    if position.startswith("L"):
        return "left"
    if position.startswith("R"):
        return "right"
    if position.startswith("C"):
        return "cover"
    return "unknown"


def nav_flags(position: str | None) -> tuple[int, int, int]:
    """Split a nav code such as ``R111`` into (CONTENT, TITLEPAGE, ARTICLESTRT).

    ngnvdt00 declares POSITION, CONTENT, TITLEPAGE and ARTICLESTRT as
    consecutive one-character fields.
    """
    if not position or len(position) != 4:
        return 0, 0, 0
    return tuple(int(flag == "1") for flag in position[1:])  # type: ignore[return-value]


# An article may open with illustration pages before the page carrying its
# printed title (e.g. L101 -> R110, or a foldout); observed gaps are <= 4 records.
ARTICLE_TITLE_WINDOW = 4


def build_articles(
    pages: Iterable[tuple[int, str | None, str | None]],
) -> list[tuple[int, str | None, str]]:
    """Derive an issue's article list from its ordinary pages in reading order.

    ``pages`` holds ``(page_id, position, title)``; returns
    ``(anchor_page_id, title, kind)`` with kind ``cover``, ``front_matter`` or
    ``article``. An untitled ARTICLESTRT page takes the title of the next
    titled page within ``ARTICLE_TITLE_WINDOW`` records.
    """
    articles: list[tuple[int, str | None, str]] = []
    pending: tuple[int, int] | None = None
    for index, (page_id, position, title) in enumerate(pages):
        content, title_page, article_start = nav_flags(position)
        if pending is not None and index - pending[0] > ARTICLE_TITLE_WINDOW:
            articles.append((pending[1], None, "article"))
            pending = None
        if title_page and title:
            if pending is not None:
                articles.append((pending[1], title, "article"))
                pending = None
            elif position and position.startswith("C"):
                articles.append((page_id, title, "cover"))
            elif not content:
                articles.append((page_id, title, "front_matter"))
            else:
                articles.append((page_id, title, "article"))
        elif article_start:
            if pending is not None:
                articles.append((pending[1], None, "article"))
            pending = (index, page_id)
    if pending is not None:
        articles.append((pending[1], None, "article"))
    return articles


def printed_page(image_id: str) -> int | None:
    # YYY + issue letter (A-M) + page digits, optionally a supplement suffix letter.
    match = re.match(r"^[0-9]{3}[A-M]([0-9]{3,4})(?:[A-Z])?$", image_id)
    if match:
        return int(match.group(1))
    return None


def issue_metadata(records: list[dict[str, str | None]], display_date: str) -> dict[str, str | int | None]:
    metadata: dict[str, str | int | None] = {
        "volume": None,
        "number": None,
        "title": None,
    }
    for record in records:
        if record["display_date"] != display_date:
            continue
        title = record["title"]
        if not isinstance(title, str):
            continue
        match = re.search(r"(\d{4}),\s+Volume\s+(\d+)\s+Number\s+(\d+)", title, re.IGNORECASE)
        if match:
            metadata["volume"] = int(match.group(2))
            metadata["number"] = int(match.group(3))
            metadata["title"] = title
            break
    return metadata


def issue_date(display_date: str) -> tuple[int, int, int]:
    """Return (year, month, day) for labels such as ``Sept. 1900``,
    ``March 21, 1892``, ``Nov.-Dec. 1917`` or ``(Water Issue) Jan. 1993``.
    ``day`` is 0 when the label has none."""
    match = DISPLAY_DATE_PATTERN.fullmatch(display_date.strip())
    month = MONTHS.get(match.group(1)[:3].lower()) if match else None
    if not match or month is None:
        raise ValueError(f"Unsupported issue display date: {display_date!r}")
    return int(match.group(3)), month, int(match.group(2) or 0)


def issue_year_month(display_date: str) -> tuple[int, int]:
    year, month, _day = issue_date(display_date)
    return year, month


SEQUENCE_PATTERN = re.compile(r"^(\d{3}[A-Z])(\d{4})$")
SECTION_PATTERN = re.compile(r"^(\d{3}[A-Z])([ABCZV])(\d{2})([AZV])$")
SUFFIX_PATTERN = re.compile(r"^(\d{3}[A-Z])(\d{3})([A-Z])$")
OPPOSITE_SIDE = {"L": "R", "R": "L"}


def _sequence_neighbours(image_id: str) -> tuple[str, str] | None:
    match = SEQUENCE_PATTERN.match(image_id)
    if match:
        prefix, number = match.group(1), int(match.group(2))
        return f"{prefix}{number - 1:04d}", f"{prefix}{number + 1:04d}"
    match = SECTION_PATTERN.match(image_id)
    if match:
        prefix, section, number, end = match.group(1), match.group(2), int(match.group(3)), match.group(4)
        return f"{prefix}{section}{number - 1:02d}{end}", f"{prefix}{section}{number + 1:02d}{end}"
    return None


def infer_missing_records(
    collection_root: Path, records: list[dict[str, str | None]]
) -> list[dict[str, str | None]]:
    """Merge images that have no nav record into ``records`` (in reading order).

    About 500 nav records were lost from ngnvdd00: the orphan image sits
    between two neighbours on the same side, so it takes the side opposite to
    its neighbour and that neighbour's CONTENT flag. Covers without neighbours
    go to the start (front) or end (back) of the issue sharing their prefix.
    Inferred records carry ``"inferred": "1"``.
    """
    images_dir = collection_root / "images"
    by_id = {str(record["image_id"]): record for record in records}
    orphans = sorted(
        stem
        for stem in (path.stem.upper() for path in images_dir.glob("*/*.jpg"))
        if stem not in by_id and ID_FULL_PATTERN.match(stem.encode("ascii", "replace"))
    )
    before: dict[str, list[dict[str, str | None]]] = {}
    after: dict[str, list[dict[str, str | None]]] = {}

    def inferred(image_id: str, anchor: dict[str, str | None], position: str) -> dict[str, str | None]:
        record = {
            "image_id": image_id,
            "title": None,
            "position": position,
            "display_date": anchor["display_date"],
            "inferred": "1",
        }
        by_id[image_id] = record
        return record

    remaining = list(orphans)
    while remaining:
        unresolved = []
        for image_id in remaining:
            neighbours = _sequence_neighbours(image_id)
            suffix = SUFFIX_PATTERN.match(image_id)
            if suffix:
                base = by_id.get(f"{suffix.group(1)}0{suffix.group(2)}")
                if base is None:
                    unresolved.append(image_id)
                    continue
                position = str(base["position"])
                after.setdefault(str(base["image_id"]), []).append(
                    inferred(image_id, base, f"{position[0]}{position[1]}00")
                )
            elif neighbours and (neighbours[0] in by_id or neighbours[1] in by_id):
                previous = by_id.get(neighbours[0])
                anchor = previous if previous is not None else by_id[neighbours[1]]
                code = str(anchor["position"])
                side = OPPOSITE_SIDE.get(code[0], code[0])
                target = after if previous is not None else before
                target.setdefault(str(anchor["image_id"]), []).append(
                    inferred(image_id, anchor, f"{side}{code[1]}00")
                )
            else:
                unresolved.append(image_id)
        if len(unresolved) == len(remaining):
            break
        remaining = unresolved

    for image_id in remaining:
        section = SECTION_PATTERN.match(image_id)
        if not section or section.group(2) not in "BC":
            continue
        dates = {
            record["display_date"]
            for record in records
            if str(record["image_id"]).startswith(section.group(1))
        }
        if len(dates) != 1:
            continue
        issue_records = [record for record in records if record["display_date"] in dates]
        if section.group(2) == "C":
            anchor = issue_records[0]
            before.setdefault(str(anchor["image_id"]), []).append(inferred(image_id, anchor, "C000"))
        else:
            anchor = issue_records[-1]
            after.setdefault(str(anchor["image_id"]), []).append(inferred(image_id, anchor, "C000"))

    merged: list[dict[str, str | None]] = []

    def emit(record: dict[str, str | None]) -> None:
        image_id = str(record["image_id"])
        for child in sorted(before.get(image_id, []), key=lambda item: str(item["image_id"])):
            emit(child)
        merged.append(record)
        for child in sorted(after.get(image_id, []), key=lambda item: str(item["image_id"])):
            emit(child)

    for record in records:
        emit(record)
    return merged


def build_catalog(collection_roots: Path | Iterable[Path], catalog_file: Path) -> dict[str, int]:
    if isinstance(collection_roots, Path):
        roots = [collection_roots]
    else:
        roots = sorted(Path(root) for root in collection_roots)

    sources: list[tuple[Path, Path, list[dict[str, str | None]]]] = []
    for collection_root in roots:
        navdb_file = collection_root / "navdb" / "ngnvdd00"
        if not navdb_file.is_file():
            continue
        if not (collection_root / "images").is_dir():
            raise FileNotFoundError(f"Image directory not found for {navdb_file}")
        sources.append((collection_root, navdb_file, infer_missing_records(collection_root, list(parse_navdb(navdb_file)))))

    if not sources:
        raise FileNotFoundError("No navdb/ngnvdd00 files found in the supplied roots")

    catalog_file.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(catalog_file)
    connection.executescript(
        """
        PRAGMA foreign_keys = ON;
        DROP TABLE IF EXISTS article_categories;
        DROP TABLE IF EXISTS articles;
        DROP TABLE IF EXISTS pages;
        DROP TABLE IF EXISTS issues;

        CREATE TABLE issues (
            id INTEGER PRIMARY KEY,
            display_date TEXT NOT NULL UNIQUE,
            year INTEGER NOT NULL,
            month INTEGER NOT NULL,
            day INTEGER NOT NULL DEFAULT 0,
            volume INTEGER,
            number INTEGER,
            title TEXT,
            source_collection TEXT NOT NULL
        );

        CREATE TABLE pages (
            id INTEGER PRIMARY KEY,
            issue_id INTEGER NOT NULL REFERENCES issues(id),
            reading_order INTEGER NOT NULL,
            image_id TEXT NOT NULL,
            title TEXT,
            position TEXT,
            side TEXT NOT NULL,
            content INTEGER NOT NULL DEFAULT 0,
            title_page INTEGER NOT NULL DEFAULT 0,
            article_start INTEGER NOT NULL DEFAULT 0,
            printed_page INTEGER,
            image_role TEXT NOT NULL,
            is_supplemental INTEGER NOT NULL DEFAULT 0,
            inferred INTEGER NOT NULL DEFAULT 0,
            image_path TEXT NOT NULL,
            source_collection TEXT NOT NULL
        );

        CREATE INDEX pages_issue_order ON pages(issue_id, reading_order);

        CREATE TABLE articles (
            id INTEGER PRIMARY KEY,
            issue_id INTEGER NOT NULL REFERENCES issues(id),
            article_order INTEGER NOT NULL,
            page_id INTEGER NOT NULL REFERENCES pages(id),
            title TEXT,
            kind TEXT NOT NULL
        );

        CREATE INDEX articles_issue_order ON articles(issue_id, article_order);
        """
    )

    issues: dict[str, int] = {}
    seen_image_ids: dict[str, tuple[str, str, str | None]] = {}
    for collection_root, _navdb_file, records in sources:
        for record in records:
            display_date = record["display_date"]
            image_id = record["image_id"]
            assert isinstance(display_date, str)
            assert isinstance(image_id, str)

            duplicate = seen_image_ids.get(image_id)
            signature = (display_date, str(record["position"]), record["title"])
            if duplicate is not None:
                if duplicate == signature:
                    continue
                raise ValueError(f"Conflicting nav records for image ID {image_id}")
            seen_image_ids[image_id] = signature

            existing = issues.get(display_date)
            if existing is None:
                year, month, day = issue_date(display_date)
                cursor = connection.execute(
                    """INSERT INTO issues(
                        display_date, year, month, day, source_collection
                    ) VALUES (?, ?, ?, ?, ?)""",
                    (display_date, year, month, day, collection_root.name),
                )
                existing = int(cursor.lastrowid)
                issues[display_date] = existing

            title = record["title"]
            if title:
                metadata_match = re.search(
                    r"(\d{4}),\s+Volume\s+(\d+)\s+Number\s+(\d+)",
                    title,
                    re.IGNORECASE,
                )
                if metadata_match:
                    connection.execute(
                        "UPDATE issues SET volume=?, number=?, title=? WHERE id=? AND volume IS NULL",
                        (
                            int(metadata_match.group(2)),
                            int(metadata_match.group(3)),
                            title,
                            existing,
                        ),
                    )

            supplemental = is_supplemental(image_id)
            position = record["position"]
            content, title_page, article_start = nav_flags(position)
            role = "supplement"
            if position and position.startswith("C"):
                role = "cover"
            elif article_start:
                role = "article_start"
            elif not supplemental:
                role = "page"

            # Stored relative to the data root (parent of the CNG_* folder), POSIX-style.
            path = image_path(collection_root, image_id).relative_to(collection_root.parent).as_posix()
            connection.execute(
                """INSERT INTO pages(
                    issue_id, reading_order, image_id, title, position, side,
                    content, title_page, article_start,
                    printed_page, image_role, is_supplemental, inferred, image_path,
                    source_collection
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    existing,
                    0,
                    image_id,
                    title,
                    position,
                    decoded_side(position),
                    content,
                    title_page,
                    article_start,
                    printed_page(image_id),
                    role,
                    int(supplemental),
                    int(bool(record.get("inferred"))),
                    path,
                    collection_root.name,
                ),
            )

    for issue_id in issues.values():
        ordinary = connection.execute(
            """
            SELECT id, position, title FROM pages
            WHERE issue_id = ? AND is_supplemental = 0
            ORDER BY id
            """,
            (issue_id,),
        ).fetchall()
        for reading_order, (page_id, _position, _title) in enumerate(ordinary, start=1):
            connection.execute(
                "UPDATE pages SET reading_order = ? WHERE id = ?",
                (reading_order, page_id),
            )
        connection.executemany(
            "INSERT INTO articles(issue_id, article_order, page_id, title, kind) VALUES (?, ?, ?, ?, ?)",
            [
                (issue_id, article_order, page_id, title, kind)
                for article_order, (page_id, title, kind) in enumerate(build_articles(ordinary), start=1)
            ],
        )

    connection.commit()
    connection.close()
    return issues


def relativize_image_paths(catalog_file: Path, old_root: str) -> int:
    """Strip ``old_root`` from absolute ``pages.image_path`` values; returns rows changed."""
    prefix = old_root.replace("\\", "/").rstrip("/") + "/"
    connection = sqlite3.connect(catalog_file)
    rows = connection.execute("SELECT id, image_path FROM pages").fetchall()
    updates = []
    for page_id, stored in rows:
        normalized = stored.replace("\\", "/")
        if normalized.startswith(prefix):
            updates.append((normalized[len(prefix):], page_id))
    connection.executemany("UPDATE pages SET image_path = ? WHERE id = ?", updates)
    connection.commit()
    connection.execute("VACUUM")
    connection.close()
    return len(updates)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Build a National Geographic SQLite catalogue")
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_FILE,
        help="JSON config file providing data_root",
    )
    parser.add_argument(
        "--source-root",
        type=Path,
        help="Directory containing CNG_* collection folders (default: data_root from config)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / "nationalgeo_all.sqlite",
    )
    parser.add_argument(
        "--relativize",
        metavar="OLD_ROOT",
        help="Do not rebuild: convert absolute image paths starting with OLD_ROOT "
        "in --output to paths relative to the data root",
    )
    args = parser.parse_args()
    if args.relativize:
        changed = relativize_image_paths(args.output, args.relativize)
        print(f"Catalog: {args.output}")
        print(f"Paths relativized: {changed}")
        raise SystemExit(0)
    if args.source_root is None:
        args.source_root = load_data_root(args.config)
    collections = sorted(
        path for path in args.source_root.glob("CNG_*")
        if (path / "navdb" / "ngnvdd00").is_file()
    )
    issue_ids = build_catalog(collections, args.output)
    connection = sqlite3.connect(args.output)
    page_count = connection.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
    missing_count = sum(
        1
        for (image_file,) in connection.execute("SELECT image_path FROM pages")
        if not resolve_image_path(args.source_root, image_file).is_file()
    )
    connection.close()
    print(f"Catalog: {args.output}")
    print(f"Issues: {len(issue_ids)}")
    print(f"Page records: {page_count}")
    print(f"Missing images: {missing_count}")
    from ngcategories import build_category_index, find_catdb

    try:
        catdb = find_catdb(args.source_root)
    except FileNotFoundError:
        print("Categories: no catdb found, skipped")
    else:
        stats = build_category_index(args.output, catdb)
        print(f"Categories: {stats['categories']} ({stats['leaves']} leaves)")
        print(f"Category links: {stats['links']} ({stats['linked_articles']} of {stats['articles']} articles)")
