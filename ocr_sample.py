"""Estimate OCR quality on a random sample of pages per decade.

Read-only: the catalogue is opened with ``mode=ro`` and only the report folder is written.
Without ground truth, quality is estimated from the engine confidence and the share of
recognised words found in an English word list (wordfreq).
"""
from __future__ import annotations

import argparse
import csv
import random
import re
import sqlite3
import statistics
import time
from pathlib import Path

import numpy as np
from PIL import Image
from rapidocr import RapidOCR
from wordfreq import zipf_frequency

from ngconfig import load_data_root, resolve_image_path
from ngocr import reading_order as layout_order

WORD = re.compile(r"[A-Za-z][A-Za-z'’-]*[A-Za-z]|[A-Za-z]")


def sample_pages(connection: sqlite3.Connection, per_decade: int, seed: int) -> list[tuple]:
    rows = connection.execute(
        """
        SELECT (i.year / 10) * 10, i.display_date, p.image_id, p.image_path
        FROM pages p JOIN issues i ON i.id = p.issue_id
        WHERE p.image_role = 'page' AND p.content = 1 AND p.is_supplemental = 0
        """
    ).fetchall()
    by_decade: dict[int, list[tuple]] = {}
    for row in rows:
        by_decade.setdefault(row[0], []).append(row)
    rng = random.Random(seed)
    sample = []
    for decade in sorted(by_decade):
        pages = by_decade[decade]
        sample.extend(sorted(rng.sample(pages, min(per_decade, len(pages))), key=lambda r: r[2]))
    return sample


def reading_order(boxes, texts, page_width: int) -> list[str]:
    rects = [(min(p[0] for p in box), min(p[1] for p in box), max(p[0] for p in box), max(p[1] for p in box))
             for box in boxes]
    # Gaps are fractions of the page width; scaling both axes by it keeps the boxes' proportions.
    rects = [tuple(value / page_width for value in rect) for rect in rects]
    return [texts[index] for index in layout_order(rects)]


def dictionary_rate(text: str) -> tuple[int, int]:
    words = [w.strip("'’-") for w in WORD.findall(text)]
    words = [w for w in words if len(w) > 1]
    known = sum(1 for w in words if zipf_frequency(w.lower(), "en") > 0)
    return known, len(words)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="nationalgeo_all.sqlite")
    parser.add_argument("--per-decade", type=int, default=3)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--out", default="ocr_report")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(exist_ok=True)
    connection = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    data_root = load_data_root()
    engine = RapidOCR()

    results = []
    for decade, date, image_id, image_path in sample_pages(connection, args.per_decade, args.seed):
        image = Image.open(resolve_image_path(data_root, image_path)).convert("RGB")
        start = time.time()
        result = engine(np.array(image))
        seconds = time.time() - start
        texts = list(result.txts or [])
        scores = list(result.scores or [])
        lines = reading_order(result.boxes, texts, image.width) if texts else []
        text = "\n".join(lines)
        known, total = dictionary_rate(text)
        row = {
            "decade": decade,
            "issue": date,
            "image_id": image_id,
            "lines": len(lines),
            "words": total,
            "dictionary_rate": round(known / total, 3) if total else "",
            "mean_confidence": round(statistics.mean(scores), 3) if scores else "",
            "seconds": round(seconds, 1),
        }
        results.append(row)
        (out / f"{decade}_{image_id}.txt").write_text(f"{date} - {image_id}\n\n{text}\n", encoding="utf-8")
        print(f"{decade}  {image_id:<10} {date:<18} words={total:<5} "
              f"dict={row['dictionary_rate']!s:<6} conf={row['mean_confidence']!s:<6} {seconds:.1f}s")

    with (out / "summary.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(results[0]))
        writer.writeheader()
        writer.writerows(results)

    print("\nDecade  pages  words  dictionary  confidence")
    for decade in sorted({r["decade"] for r in results}):
        rows = [r for r in results if r["decade"] == decade and r["words"]]
        words = sum(r["words"] for r in rows)
        rate = sum(r["dictionary_rate"] * r["words"] for r in rows) / words if words else 0
        conf = statistics.mean(r["mean_confidence"] for r in rows) if rows else 0
        print(f"{decade}s  {len(rows):>5}  {words:>5}  {rate:>10.1%}  {conf:>10.3f}")


if __name__ == "__main__":
    main()
