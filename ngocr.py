"""Full-text OCR of the page images, stored in a separate SQLite file with an FTS5 index.

The catalogue is only read (``mode=ro``). The OCR database is resumable: pages already
present are skipped, so ``build`` can be stopped and restarted at any time.

    python ngocr.py build --from-year 1930 --to-year 1939 --workers 4
    python ngocr.py search "glacier national park"
    python ngocr.py stats
    python ngocr.py reorder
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

from ngconfig import application_dir

DEFAULT_CATALOG = application_dir() / "nationalgeo_all.sqlite"
DEFAULT_OCR_DB = application_dir() / "nationalgeo_ocr.sqlite"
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


Rect = tuple[float, float, float, float]
# Narrowest blank strip that separates two columns, as a fraction of the page width.
COLUMN_GAP = 0.004
# Narrowest blank band that separates two layout regions, in median line heights.
BAND_GAP = 0.5
# Lines wider than this share of their region are headings or captions spanning its columns.
SPANNING_WIDTH = 0.6
# Spanning lines are set apart only if they are a few headings among columns.
SPANNING_SHARE = 0.2
# Longest trailing paragraph taken for a footnote after a sentence continued in another column.
FOOTNOTE_LENGTH = 200
# A gutter bridged by a few boxes: coverage at most this share of the densest stretch on
# each side, itself covered by at least VALLEY_PEAK lines.
VALLEY_DEPTH = 0.45
VALLEY_PEAK = 3
# Indentation, as a fraction of the page width, that starts a paragraph.
INDENT = 0.012


def _cuts(spans: list[tuple[float, float]], min_gap: float) -> list[float]:
    """Middle of every blank stretch wider than ``min_gap`` between the (start, end) spans."""
    spans = sorted(spans)
    cuts = []
    end = spans[0][1]
    for start, stop in spans[1:]:
        if start - end > min_gap:
            cuts.append((end + start) / 2)
        end = max(end, stop)
    return cuts


def _valleys(spans: list[tuple[float, float]]) -> list[float]:
    """Positions where few spans overlap compared with the densest stretches on both sides.

    Old two-column pages have gutters so narrow that the line boxes of both columns, or
    words read in a picture, bridge them; the gutter is still a deep dip in coverage.
    """
    events = sorted([(start, 1) for start, _end in spans] + [(end, -1) for _start, end in spans])
    segments: list[tuple[float, float, int]] = []  # (from, to, number of spans covering)
    depth = 0
    for (position, step), (following, _step) in zip(events, events[1:]):
        depth += step
        if following > position:
            segments.append((position, following, depth))
    left_peaks, right_peaks = [], []
    peak = 0
    for _start, _end, depth in segments:
        left_peaks.append(peak)
        peak = max(peak, depth)
    peak = 0
    for _start, _end, depth in reversed(segments):
        right_peaks.append(peak)
        peak = max(peak, depth)
    right_peaks.reverse()

    cuts: list[float] = []
    lowest: tuple[int, float] | None = None  # Shallowest point of the current valley.
    for (start, end, depth), left, right in zip(segments, left_peaks, right_peaks):
        if min(left, right) >= VALLEY_PEAK and depth <= VALLEY_DEPTH * min(left, right):
            if lowest is None or depth < lowest[0]:
                lowest = (depth, (start + end) / 2)
        elif lowest is not None:
            cuts.append(lowest[1])
            lowest = None
    return cuts


def _rows(rects: list[Rect], indices: list[int]) -> list[int]:
    """``indices`` top to bottom, boxes sharing a printed line left to right."""
    rows: list[list[int]] = []
    for index in sorted(indices, key=lambda i: rects[i][1]):
        x0, y0, x1, y1 = rects[index]
        if rows:
            first = rects[rows[-1][0]]
            if min(y1, first[3]) - max(y0, first[1]) > 0.5 * min(y1 - y0, first[3] - first[1]):
                rows[-1].append(index)
                continue
        rows.append([index])
    return [index for row in rows for index in sorted(row, key=lambda i: rects[i][0])]


def layout_blocks(rects: list[Rect]) -> list[list[int]]:
    """Group line boxes (x0, y0, x1, y1) into text blocks, both in reading order.

    Recursive XY-cut: a region is cut into bands at blank horizontal strips, then a band
    into columns at blank vertical strips, and so on. A heading or caption spanning the
    columns with no clear gap around it is set apart so the columns are still found, and
    a gutter bridged by a few boxes is found as a dip in coverage.
    """
    if not rects:
        return []
    heights = sorted(y1 - y0 for _x0, y0, _x1, y1 in rects)
    band_gap = BAND_GAP * heights[len(heights) // 2]

    def cut(indices: list[int], start: int, end: int, cuts: list[float]) -> list[list[int]] | None:
        parts: list[list[int]] = [[] for _ in range(len(cuts) + 1)]
        for i in indices:
            parts[sum(1 for position in cuts if position < (rects[i][start] + rects[i][end]) / 2)].append(i)
        parts = [part for part in parts if part]
        return parts if len(parts) > 1 else None

    def split(indices: list[int]) -> list[list[int]]:
        rows = [(rects[i][1], rects[i][3]) for i in indices]
        columns = [(rects[i][0], rects[i][2]) for i in indices]
        parts = cut(indices, 1, 3, _cuts(rows, band_gap)) or cut(indices, 0, 2, _cuts(columns, COLUMN_GAP))
        if parts:
            return [block for part in parts for block in split(part)]

        left = min(rects[i][0] for i in indices)
        width = max(rects[i][2] for i in indices) - left
        spanning = sorted((i for i in indices if rects[i][2] - rects[i][0] > SPANNING_WIDTH * width),
                          key=lambda i: rects[i][1])
        narrow = [i for i in indices if i not in spanning]
        narrow_columns = [(rects[i][0], rects[i][2]) for i in narrow]
        if (not spanning or len(spanning) > SPANNING_SHARE * len(indices)
                or not (_cuts(narrow_columns, COLUMN_GAP) or _valleys(narrow_columns))):
            parts = cut(indices, 0, 2, _valleys(columns))
            if parts:
                return [block for part in parts for block in split(part)]
            return [_rows(rects, indices)]
        blocks: list[list[int]] = []
        for line in spanning + [None]:
            limit = rects[line][1] if line is not None else float("inf")
            above = [i for i in narrow if (rects[i][1] + rects[i][3]) / 2 < limit]
            narrow = [i for i in narrow if i not in above]
            if above:
                blocks.extend(split(above))
            if line is not None:
                blocks.append([line])
        return blocks

    return split(list(range(len(rects))))


def reading_order(rects: list[Rect]) -> list[int]:
    return [index for block in layout_blocks(rects) for index in block]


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
    for index, box in enumerate(result.boxes):
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        lines.append((texts[index], float(result.scores[index]),
                      max(0.0, min(xs) / width), max(0.0, min(ys) / height),
                      min(1.0, max(xs) / width), min(1.0, max(ys) / height)))
    return image_id, issue_id, width, height, [lines[i] for i in reading_order([line[2:] for line in lines])]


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
                    remaining = round((total - done) / rate) if rate else 0
                    hours, rest = divmod(remaining, 3600)
                    print(f"  [{datetime.now():%Y-%m-%d %H:%M:%S}] {done}/{total} pages, {rate:.2f} pages/s, "
                          f"about {hours}:{rest // 60:02d}:{rest % 60:02d} left", flush=True)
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


def _block_paragraphs(lines: list[tuple[str, float, float, float, float]]) -> list[str]:
    """Paragraphs of one text block, its lines in reading order.

    A paragraph starts after a vertical gap, on a line indented from its neighbours, after
    a centred heading, or after a line ending short of its neighbours when the next one
    starts with a capital. Neighbouring lines are the reference because skewed scans drift
    across a column.
    """
    width = max(line[3] for line in lines) - min(line[1] for line in lines)
    paragraphs: list[str] = []
    for index, (text, x0, y0, x1, y1) in enumerate(lines):
        if index == 0:
            paragraphs.append(text)
            continue
        _text, px0, py0, px1, py1 = lines[index - 1]
        height = max(py1 - py0, 1e-6)
        full_width = max(line[3] for line in lines[max(0, index - 3):index + 2])
        margin = min(px0, lines[index + 1][1]) if index + 1 < len(lines) else px0
        centred_above = px0 > x0 + INDENT and px1 < full_width - INDENT
        if x0 >= px1 - 0.005 and abs(y0 - py0) < 0.5 * height:
            paragraphs[-1] += " " + text  # Another box on the same printed line.
        elif (y0 - py1 > 0.5 * height or x0 - margin > INDENT or centred_above
              or (px1 < full_width - 0.1 * width and text[0].isupper())):
            paragraphs.append(text)
        else:
            paragraphs[-1] = _join(paragraphs[-1], text)
    return paragraphs


def _join(text: str, following: str) -> str:
    """Append ``following`` to ``text``, rejoining a word hyphenated at the line end."""
    if text.endswith("-") and text[-2:-1].isalpha() and following[0].islower():
        return text[:-1] + following
    return text + " " + following


def _unfinished(paragraph: str) -> bool:
    """Whether ``paragraph`` stops mid-sentence (labels in capitals or figures do not count)."""
    return paragraph[-1].islower() or paragraph[-1] in ",;-"


def _open_paragraph(block: list[str]) -> int | None:
    """Index of the paragraph a block leaves unfinished, possibly before a short footnote."""
    if _unfinished(block[-1]):
        return len(block) - 1
    if len(block) > 1 and _unfinished(block[-2]) and len(block[-1]) < FOOTNOTE_LENGTH:
        return len(block) - 2
    return None


def reflow_lines(lines: list[tuple[str, float, float, float, float]]) -> list[str]:
    """Rebuild the paragraphs of a page from its OCR lines (text, x0, y0, x1, y1).

    Lines are grouped into blocks (columns, captions, headings) in reading order. A block
    starting with a lowercase letter continues the nearest earlier block left mid-sentence,
    even across captions, headings or a footnote; words hyphenated at a line end are rejoined.
    """
    lines = [(" ".join(text.split()), *rect) for text, *rect in lines]
    lines = [line for line in lines if line[0]]
    blocks = [_block_paragraphs([lines[i] for i in block]) for block in layout_blocks([line[1:] for line in lines])]

    continuation: dict[int, int] = {}
    for index, block in enumerate(blocks):
        if block[0][0].islower():
            earlier = (b for b in range(index - 1, -1, -1)
                       if b not in continuation and _open_paragraph(blocks[b]) is not None)
            previous = next(earlier, None)
            if previous is not None:
                continuation[previous] = index

    paragraphs: list[str] = []
    continued = set(continuation.values())
    for index, block in enumerate(blocks):
        if index in continued:
            continue
        chain = list(block)
        offset = 0  # Position in ``chain`` of the current block's first paragraph.
        while index in continuation:
            open_at = offset + _open_paragraph(blocks[index])
            index = continuation[index]
            chain[open_at] = _join(chain[open_at], blocks[index][0])
            chain[open_at + 1:open_at + 1] = blocks[index][1:]
            offset = open_at
        paragraphs.extend(chain)
    return paragraphs


def page_paragraphs(ocr: sqlite3.Connection, image_id: str) -> list[str] | None:
    """Reflowed text of ``image_id``, or ``None`` if the page has not been OCRed."""
    if ocr.execute("SELECT 1 FROM ocr_pages WHERE image_id = ?", (image_id,)).fetchone() is None:
        return None
    return reflow_lines(ocr.execute(
        "SELECT text, x0, y0, x1, y1 FROM ocr_lines WHERE image_id = ? ORDER BY line_no", (image_id,)
    ).fetchall())


def reorder(ocr_file: Path) -> int:
    """Renumber the stored lines of every page in reading order and rebuild the text index.

    Pages OCRed before the layout analysis kept a plain column order. Pages already in
    reading order are left alone, so the command can be stopped and run again.
    """
    ocr = open_ocr_db(ocr_file)
    image_ids = [image_id for (image_id,) in ocr.execute("SELECT image_id FROM ocr_pages ORDER BY rowid")]
    total = len(image_ids)
    changed = 0
    print(f"Checking the line order of {total} pages in {ocr_file}", flush=True)
    try:
        for done, image_id in enumerate(image_ids, start=1):
            lines = ocr.execute(
                "SELECT text, score, x0, y0, x1, y1 FROM ocr_lines WHERE image_id = ? ORDER BY line_no",
                (image_id,),
            ).fetchall()
            order = reading_order([line[2:] for line in lines])
            if order != list(range(len(lines))):
                lines = [lines[i] for i in order]
                ocr.execute("DELETE FROM ocr_lines WHERE image_id = ?", (image_id,))
                ocr.executemany(
                    "INSERT INTO ocr_lines (image_id, line_no, text, score, x0, y0, x1, y1)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [(image_id, number, *line) for number, line in enumerate(lines)],
                )
                ocr.execute("UPDATE ocr_pages SET text = ? WHERE image_id = ?",
                            ("\n".join(line[0] for line in lines), image_id))
                changed += 1
            if done % 1000 == 0 or done == total:
                ocr.commit()
                print(f"  {done}/{total} pages checked, {changed} reordered", flush=True)
    except KeyboardInterrupt:
        ocr.commit()
        print("Interrupted; progress saved, run again to finish and rebuild the index.", flush=True)
        return 130
    # The index holds word positions of the old text: rebuild it from ocr_pages, also after
    # an interrupted run whose reordered pages are not counted again.
    print("Rebuilding the text index...", flush=True)
    ocr.execute("INSERT INTO ocr_fts (ocr_fts) VALUES ('rebuild')")
    ocr.execute("INSERT INTO ocr_fts (ocr_fts) VALUES ('optimize')")
    ocr.commit()
    ocr.close()
    print(f"Done: {changed} of {total} pages reordered", flush=True)
    return 0


def stats(ocr_file: Path, catalog_file: Path, from_year: int | None = None, to_year: int | None = None) -> None:
    ocr = open_ocr_db(ocr_file)
    count, words, confidence = ocr.execute(
        "SELECT count(*), sum(length(text) - length(replace(text, ' ', '')) + 1), avg(mean_confidence)"
        " FROM ocr_pages"
    ).fetchone()
    print(f"{count} pages, about {words or 0} words, mean confidence {confidence or 0:.3f}")
    if not catalog_file.exists():
        print(f"Catalogue {catalog_file} not found; remaining pages unknown")
        return
    catalog = sqlite3.connect(f"file:{catalog_file}?mode=ro", uri=True)
    remaining = len(pending_pages(catalog, ocr, from_year, to_year))
    catalog.close()
    scope = ""
    if from_year is not None or to_year is not None:
        scope = f" for {from_year if from_year is not None else '…'}-{to_year if to_year is not None else '…'}"
    print(f"{remaining} pages remaining to OCR{scope}")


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
    stats_parser = commands.add_parser("stats", help="Summary of the OCR database and pages remaining")
    stats_parser.add_argument("--from-year", type=int)
    stats_parser.add_argument("--to-year", type=int)
    commands.add_parser("reorder", help="Put the lines of pages already OCRed in reading order")
    args = parser.parse_args()

    if args.command == "reorder":
        return reorder(args.ocr_db)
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
    stats(args.ocr_db, args.catalog, args.from_year, args.to_year)
    return 0


if __name__ == "__main__":
    sys.exit(main())
