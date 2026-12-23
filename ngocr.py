"""Full-text OCR of the page images, stored in a separate SQLite file with an FTS5 index.

The catalogue is only read (``mode=ro``). The OCR database is resumable: pages already
present are skipped, so ``build`` can be stopped and restarted at any time.

    python ngocr.py build --from-year 1930 --to-year 1939 --workers 4
    python ngocr.py search "glacier national park"
    python ngocr.py stats
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CATALOG = Path(__file__).with_name("nationalgeo_all.sqlite")
DEFAULT_OCR_DB = Path(__file__).with_name("nationalgeo_ocr.sqlite")
ENGINE_NAME = "rapidocr"
COMMIT_EVERY = 25

SCHEMA = """
CREATE TABLE IF NOT EXISTS ocr_pages (
    image_id TEXT PRIMARY KEY,
    issue_id INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    mean_confidence REAL,
    text TEXT NOT NULL,
    engine TEXT NOT NULL,
    ocr_at TEXT NOT NULL
);
-- Line boxes are stored as fractions of the unrotated page size.
CREATE TABLE IF NOT EXISTS ocr_lines (
    image_id TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    text TEXT NOT NULL,
    score REAL NOT NULL,
    x0 REAL NOT NULL, y0 REAL NOT NULL, x1 REAL NOT NULL, y1 REAL NOT NULL,
    PRIMARY KEY (image_id, line_no)
);
CREATE VIRTUAL TABLE IF NOT EXISTS ocr_fts USING fts5(
    text, content='ocr_pages', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2'
);
"""

TOKEN = re.compile(r'"([^"]+)"|(\S+)')
WORD = re.compile(r"\w+")


def open_ocr_db(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.executescript(SCHEMA)
    return connection


def column_order(boxes, page_width: int) -> list[int]:
    """Indices of the line boxes in reading order: column by column, top to bottom.

    Columns are separated where no narrow line covers the x position; lines wider than
    60% of the page (titles, wide captions) do not split columns.
    """
    spans = [(min(p[0] for p in box), max(p[0] for p in box), min(p[1] for p in box)) for box in boxes]
    covered = [False] * (page_width + 1)
    for left, right, _top in spans:
        if right - left < page_width * 0.6:
            for x in range(int(max(left, 0)), int(min(right, page_width)) + 1):
                covered[x] = True
    gaps = [x for x in range(1, page_width) if not covered[x] and covered[x - 1]]

    def key(index: int) -> tuple[int, float]:
        left, _right, top = spans[index]
        return sum(1 for gap in gaps if gap <= left), top

    return sorted(range(len(spans)), key=key)


# --- OCR worker (one engine per process) -------------------------------------------------

_engine = None


def _init_worker(threads: int) -> None:
    global _engine
    # Each library would otherwise start one thread per core in every worker and oversubscribe the CPU.
    for variable in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[variable] = str(threads)
    import cv2
    from rapidocr import RapidOCR

    cv2.setNumThreads(threads)
    _engine = RapidOCR(params={
        "Global.log_level": "warning",
        "EngineConfig.onnxruntime.intra_op_num_threads": threads,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    })


def ocr_image(job: tuple[str, int, str]) -> tuple:
    """OCR one page image; returns (image_id, issue_id, width, height, lines or error)."""
    import numpy as np
    from PIL import Image

    image_id, issue_id, file_path = job
    try:
        with Image.open(file_path) as image:
            image = image.convert("RGB")
            width, height = image.size
            result = _engine(np.array(image))
    except Exception as error:  # Unreadable file: reported, retried on the next run.
        return image_id, issue_id, 0, 0, f"{type(error).__name__}: {error}"
    texts = list(result.txts or ())
    if not texts:
        return image_id, issue_id, width, height, []
    lines = []
    for index in column_order(result.boxes, width):
        box = result.boxes[index]
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        lines.append((texts[index], float(result.scores[index]),
                      max(0.0, min(xs) / width), max(0.0, min(ys) / height),
                      min(1.0, max(xs) / width), min(1.0, max(ys) / height)))
    return image_id, issue_id, width, height, lines


def store_page(connection: sqlite3.Connection, image_id: str, issue_id: int,
               width: int, height: int, lines: list[tuple]) -> None:
    text = "\n".join(line[0] for line in lines)
    confidence = statistics.mean(line[1] for line in lines) if lines else None
    cursor = connection.execute(
        "INSERT INTO ocr_pages (image_id, issue_id, width, height, mean_confidence, text, engine, ocr_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (image_id, issue_id, width, height, confidence, text, ENGINE_NAME,
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    connection.execute("INSERT INTO ocr_fts (rowid, text) VALUES (?, ?)", (cursor.lastrowid, text))
    connection.executemany(
        "INSERT INTO ocr_lines (image_id, line_no, text, score, x0, y0, x1, y1) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(image_id, number, *line) for number, line in enumerate(lines)],
    )


def pending_pages(catalog: sqlite3.Connection, ocr: sqlite3.Connection,
                  from_year: int | None, to_year: int | None) -> list[tuple[str, int, str]]:
    """Editorial pages (content, not supplemental) not yet OCRed, in publication order."""
    rows = catalog.execute(
        """
        SELECT p.image_id, p.issue_id, p.image_path
        FROM pages p JOIN issues i ON i.id = p.issue_id
        WHERE p.content = 1 AND p.is_supplemental = 0 AND p.image_role IN ('page', 'article_start')
          AND i.year BETWEEN ? AND ?
        ORDER BY i.year, i.month, i.day, i.id, p.reading_order
        """,
        (from_year if from_year is not None else 0, to_year if to_year is not None else 9999),
    ).fetchall()
    done = {image_id for (image_id,) in ocr.execute("SELECT image_id FROM ocr_pages")}
    return [row for row in rows if row[0] not in done]


def build(catalog_file: Path, ocr_file: Path, data_root: Path, from_year: int | None,
          to_year: int | None, workers: int, limit: int | None) -> int:
    from ngconfig import resolve_image_path

    catalog = sqlite3.connect(f"file:{catalog_file}?mode=ro", uri=True)
    ocr = open_ocr_db(ocr_file)
    jobs = pending_pages(catalog, ocr, from_year, to_year)
    catalog.close()
    if limit is not None:
        jobs = jobs[:limit]
    total = len(jobs)
    print(f"{total} pages to OCR into {ocr_file}", flush=True)
    if not total:
        return 0

    jobs = [(image_id, issue_id, str(resolve_image_path(data_root, path))) for image_id, issue_id, path in jobs]
    threads = max(1, (os.cpu_count() or 4) // workers)
    start = time.time()
    errors = 0
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(threads,)) as pool:
        try:
            for done, (image_id, issue_id, width, height, lines) in enumerate(
                pool.map(ocr_image, jobs, chunksize=4), start=1
            ):
                if isinstance(lines, str):
                    errors += 1
                    print(f"  skipped {image_id}: {lines}", flush=True)
                else:
                    store_page(ocr, image_id, issue_id, width, height, lines)
                if done % COMMIT_EVERY == 0 or done == total:
                    ocr.commit()
                    rate = done / (time.time() - start)
                    remaining = (total - done) / rate if rate else 0
                    print(f"  [{datetime.now():%Y-%m-%d %H:%M:%S}] {done}/{total} pages, {rate:.2f} pages/s, "
                          f"about {remaining / 3600:.1f} h left", flush=True)
        except KeyboardInterrupt:
            ocr.commit()
            print("Interrupted; progress saved, run again to resume.", flush=True)
            pool.shutdown(cancel_futures=True)
            return 130
    ocr.execute("INSERT INTO ocr_fts (ocr_fts) VALUES ('optimize')")
    ocr.commit()
    ocr.close()
    print(f"Done in {(time.time() - start) / 60:.1f} min, {errors} unreadable pages", flush=True)
    return 0


# --- Search ---------------------------------------------------------------------------------

@dataclass
class SearchHit:
    image_id: str
    issue_id: int
    display_date: str
    printed_page: int | None
    article: str | None
    snippet: str


def parse_query(query: str) -> tuple[str, list[tuple[str, bool]]]:
    """Turn user text into an FTS5 expression (all terms required) and the terms to highlight.

    ``"two words"`` is a phrase, a trailing ``*`` a prefix; other punctuation is ignored.
    Terms are returned as (lowercase word, is_prefix).
    """
    parts: list[str] = []
    terms: list[tuple[str, bool]] = []
    for phrase, word in TOKEN.findall(query):
        if phrase:
            words = WORD.findall(phrase.lower())
            if words:
                parts.append('"' + " ".join(words) + '"')
                terms.extend((w, False) for w in words)
            continue
        words = WORD.findall(word.lower())
        for index, w in enumerate(words):
            prefix = word.endswith("*") and index == len(words) - 1
            parts.append(f'"{w}"' + ("*" if prefix else ""))
            terms.append((w, prefix))
    return " ".join(parts), terms


def search(ocr: sqlite3.Connection, catalog: sqlite3.Connection, query: str, limit: int = 200) -> list[SearchHit]:
    expression, _terms = parse_query(query)
    if not expression:
        return []
    rows = ocr.execute(
        """
        SELECT p.image_id, p.issue_id, snippet(ocr_fts, 0, '[', ']', '…', 10)
        FROM ocr_fts JOIN ocr_pages p ON p.rowid = ocr_fts.rowid
        WHERE ocr_fts MATCH ?
        ORDER BY rank
        LIMIT ?
        """,
        (expression, limit),
    ).fetchall()
    hits = []
    for image_id, issue_id, snippet in rows:
        page = catalog.execute(
            """
            SELECT i.display_date, p.printed_page,
                   (SELECT a.title FROM articles a JOIN pages s ON s.id = a.page_id
                    WHERE a.issue_id = p.issue_id AND s.reading_order <= p.reading_order
                    ORDER BY s.reading_order DESC LIMIT 1)
            FROM pages p JOIN issues i ON i.id = p.issue_id
            WHERE p.image_id = ?
            """,
            (image_id,),
        ).fetchone()
        if page is None:
            continue
        snippet = " ".join(snippet.split())
        hits.append(SearchHit(image_id, issue_id, page[0], page[1], page[2], snippet))
    return hits


def matching_lines(ocr: sqlite3.Connection, image_id: str,
                   terms: list[tuple[str, bool]]) -> list[tuple[float, float, float, float]]:
    """Normalised boxes (x0, y0, x1, y1) of the lines on ``image_id`` containing a search term."""
    boxes = []
    for text, x0, y0, x1, y1 in ocr.execute(
        "SELECT text, x0, y0, x1, y1 FROM ocr_lines WHERE image_id = ? ORDER BY line_no", (image_id,)
    ):
        words = WORD.findall(text.lower())
        if any(w == term or (prefix and w.startswith(term)) for term, prefix in terms for w in words):
            boxes.append((x0, y0, x1, y1))
    return boxes


def stats(ocr_file: Path) -> None:
    ocr = open_ocr_db(ocr_file)
    count, words, confidence = ocr.execute(
        "SELECT count(*), sum(length(text) - length(replace(text, ' ', '')) + 1), avg(mean_confidence)"
        " FROM ocr_pages"
    ).fetchone()
    print(f"{count} pages, about {words or 0} words, mean confidence {confidence or 0:.3f}")


def main() -> int:
    from ngconfig import load_data_root

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--ocr-db", type=Path, default=DEFAULT_OCR_DB)
    commands = parser.add_subparsers(dest="command", required=True)
    build_parser = commands.add_parser("build", help="OCR pages not yet in the OCR database")
    build_parser.add_argument("--from-year", type=int)
    build_parser.add_argument("--to-year", type=int)
    build_parser.add_argument("--workers", type=int, default=4)
    build_parser.add_argument("--limit", type=int, help="Stop after this many pages")
    build_parser.add_argument("--data-root", type=Path, help="Override the configured data_root")
    search_parser = commands.add_parser("search", help="Search the OCR text")
    search_parser.add_argument("query")
    search_parser.add_argument("--limit", type=int, default=20)
    commands.add_parser("stats", help="Summary of the OCR database")
    args = parser.parse_args()

    if args.command == "build":
        data_root = args.data_root or load_data_root()
        return build(args.catalog, args.ocr_db, data_root, args.from_year, args.to_year, args.workers, args.limit)
    if args.command == "search":
        sys.stdout.reconfigure(errors="replace")
        ocr = open_ocr_db(args.ocr_db)
        catalog = sqlite3.connect(f"file:{args.catalog}?mode=ro", uri=True)
        for hit in search(ocr, catalog, args.query, args.limit):
            print(f"{hit.display_date:<18} {hit.image_id:<10} {hit.article or ''}\n    {hit.snippet}")
        return 0
    stats(args.ocr_db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
