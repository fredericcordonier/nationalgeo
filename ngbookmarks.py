"""Per-user bookmarks, kept apart from the shared catalogue database."""
from __future__ import annotations

import html
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# http(s) or www. links; trailing punctuation is trimmed by ``find_urls``.
URL_PATTERN = re.compile(r"\b(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE)
URL_TRAILING = ".,;:!?)]}'\""

SCHEMA = """
CREATE TABLE IF NOT EXISTS bookmarks (
    id INTEGER PRIMARY KEY,
    issue_date TEXT NOT NULL,
    image_id TEXT NOT NULL,
    article TEXT NOT NULL DEFAULT '',
    printed_page INTEGER,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
)
"""


@dataclass(frozen=True)
class Bookmark:
    id: int
    issue_date: str
    image_id: str
    article: str
    printed_page: int | None
    name: str
    description: str
    created_at: str


def default_bookmark_name(article: str, printed_page: int | None, image_id: str) -> str:
    """Name used when the user leaves it blank: the article followed by the page number."""
    page_text = f"p. {printed_page}" if printed_page is not None else image_id
    return f"{article} - {page_text}" if article else page_text


def _url_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    for match in URL_PATTERN.finditer(text):
        end = match.end()
        while end > match.start() and text[end - 1] in URL_TRAILING:
            # Keep a closing parenthesis that belongs to the URL, e.g. wiki/Foo_(bar).
            if text[end - 1] == ")" and text[match.start():end].count("(") >= text[match.start():end].count(")"):
                break
            end -= 1
        spans.append((match.start(), end))
    return spans


def link_target(url: str) -> str:
    return url if "://" in url else f"https://{url}"


def find_urls(text: str) -> list[str]:
    """Links written in ``text``, in order, as openable URLs."""
    return [link_target(text[start:end]) for start, end in _url_spans(text)]


def description_html(text: str) -> str:
    """``text`` as HTML with its links made clickable and line breaks kept."""
    parts = []
    position = 0
    for start, end in _url_spans(text):
        url = text[start:end]
        parts.append(html.escape(text[position:start]))
        parts.append(f'<a href="{html.escape(link_target(url))}">{html.escape(url)}</a>')
        position = end
    parts.append(html.escape(text[position:]))
    return "".join(parts).replace("\n", "<br>")


class BookmarkStore:
    """SQLite store of bookmarks; ``None`` keeps them in memory only."""

    def __init__(self, db_file: Path | None) -> None:
        if db_file is None:
            self.connection = sqlite3.connect(":memory:")
        else:
            db_file.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(str(db_file))
        self.connection.execute(SCHEMA)
        self.connection.commit()

    def add(
        self,
        issue_date: str,
        image_id: str,
        article: str,
        printed_page: int | None,
        name: str,
        description: str = "",
    ) -> Bookmark:
        created_at = datetime.now().isoformat(timespec="seconds")
        cursor = self.connection.execute(
            """
            INSERT INTO bookmarks (issue_date, image_id, article, printed_page, name, description, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (issue_date, image_id, article, printed_page, name, description, created_at),
        )
        self.connection.commit()
        return Bookmark(cursor.lastrowid, issue_date, image_id, article, printed_page, name, description, created_at)

    def list(self) -> list[Bookmark]:
        """All bookmarks, newest first."""
        rows = self.connection.execute(
            """
            SELECT id, issue_date, image_id, article, printed_page, name, description, created_at
            FROM bookmarks ORDER BY created_at DESC, id DESC
            """
        ).fetchall()
        return [Bookmark(*row) for row in rows]

    def update(self, bookmark_id: int, name: str, description: str) -> None:
        self.connection.execute(
            "UPDATE bookmarks SET name=?, description=? WHERE id=?", (name, description, bookmark_id)
        )
        self.connection.commit()

    def delete(self, bookmark_id: int) -> None:
        self.connection.execute("DELETE FROM bookmarks WHERE id=?", (bookmark_id,))
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()
