"""SQLite-backed storage for the Midgar library.

Everything lives in a single database file inside the user's data directory
(``$XDG_DATA_HOME/midgar/library.db``). The file is created with owner-only
permissions and opened with WAL journalling + ``synchronous=FULL`` so that a
crash or power loss can never leave a half-written chapter behind: every
change is a transaction that either fully lands or doesn't land at all.

Chapter text refers to pictures as ``![alt](img:<id>)``; the bytes live in the
``images`` table, so chapter text stays plain, portable Markdown.

This module has no GTK dependency so it can be tested headlessly.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

APP_MARKER = "midgar"
SCHEMA_VERSION = 5
TAG_MAX = 40
IMG_REF = re.compile(r"img:([A-Za-z0-9]+)")
WORD = re.compile(r"[\w'’-]+")

# Chapter history: a save keeps the text it replaces as a revision when the
# newest revision is at least this old, or when the save changes a lot.
REVISION_GAP = 10 * 60          # seconds
REVISION_BIG_CHANGE = 500       # characters added or removed (or 20 % of the chapter)

CARD_KINDS = ("note", "chapter", "image")
CARD_COLORS = ("", "red", "orange", "yellow", "green", "blue", "purple")
CARD_MIN_W, CARD_MIN_H = 120, 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    id         TEXT PRIMARY KEY,
    mime       TEXT NOT NULL,
    data       BLOB NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS books (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    cover_id    TEXT,
    position    INTEGER NOT NULL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chapters (
    id         TEXT PRIMARY KEY,
    book_id    TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    title      TEXT NOT NULL,
    content    TEXT NOT NULL DEFAULT '',
    is_info    INTEGER NOT NULL DEFAULT 0,
    position   INTEGER NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS chapters_by_book ON chapters(book_id, position);
CREATE TABLE IF NOT EXISTS book_tags (
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    tag     TEXT NOT NULL COLLATE NOCASE,
    PRIMARY KEY (book_id, tag)
);
CREATE INDEX IF NOT EXISTS book_tags_by_tag ON book_tags(tag);
CREATE TABLE IF NOT EXISTS chapter_revisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chapter_id TEXT NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
    title      TEXT NOT NULL,
    content    TEXT NOT NULL,
    is_info    INTEGER NOT NULL DEFAULT 0,
    saved_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS revisions_by_chapter ON chapter_revisions(chapter_id, saved_at);
CREATE TABLE IF NOT EXISTS drafts (
    chapter_id  TEXT PRIMARY KEY REFERENCES chapters(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    content     TEXT NOT NULL,
    is_info     INTEGER NOT NULL DEFAULT 0,
    placeholder INTEGER NOT NULL DEFAULT 0,
    saved_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS canvases (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS canvas_cards (
    id        TEXT PRIMARY KEY,
    canvas_id TEXT NOT NULL REFERENCES canvases(id) ON DELETE CASCADE,
    kind      TEXT NOT NULL,              -- note | chapter | image
    x REAL NOT NULL, y REAL NOT NULL, w REAL NOT NULL, h REAL NOT NULL,
    z         INTEGER NOT NULL DEFAULT 0,
    color     TEXT NOT NULL DEFAULT '',
    text      TEXT NOT NULL DEFAULT '',   -- a note's text
    ref       TEXT                        -- a chapter id, or an image id
);
CREATE INDEX IF NOT EXISTS cards_by_canvas ON canvas_cards(canvas_id);
CREATE TABLE IF NOT EXISTS canvas_links (
    id        TEXT PRIMARY KEY,
    canvas_id TEXT NOT NULL REFERENCES canvases(id) ON DELETE CASCADE,
    src       TEXT NOT NULL REFERENCES canvas_cards(id) ON DELETE CASCADE,
    dst       TEXT NOT NULL REFERENCES canvas_cards(id) ON DELETE CASCADE,
    label     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS links_by_canvas ON canvas_links(canvas_id);
CREATE TABLE IF NOT EXISTS writing_log (
    day   TEXT PRIMARY KEY,                -- YYYY-MM-DD, local time
    words INTEGER NOT NULL
);
"""


class LibraryError(Exception):
    """A user-presentable storage error."""


@dataclass
class Book:
    id: str
    title: str
    description: str
    cover_id: str | None
    position: int
    updated_at: float
    chapter_count: int = 0
    info_count: int = 0
    completed: bool = False
    tags: list[str] = field(default_factory=list)

    @property
    def regular_count(self) -> int:
        return self.chapter_count - self.info_count


@dataclass
class Chapter:
    id: str
    book_id: str
    title: str
    content: str
    is_info: bool
    position: int
    updated_at: float


@dataclass
class Revision:
    """An earlier saved state of a chapter. ``saved_at`` is when that text was saved."""
    id: int
    chapter_id: str
    title: str
    content: str
    is_info: bool
    saved_at: float


@dataclass
class Canvas:
    id: str
    title: str
    updated_at: float
    card_count: int = 0


@dataclass
class Card:
    id: str
    canvas_id: str
    kind: str
    x: float
    y: float
    w: float
    h: float
    z: int = 0
    color: str = ""
    text: str = ""
    ref: str | None = None


@dataclass
class Link:
    id: str
    canvas_id: str
    src: str
    dst: str
    label: str = ""


@dataclass
class Draft:
    """Unsaved editor text, kept so a crash can't lose it. Saving or discarding removes it, so
    one that is still there when no editor is open was left behind by a crash."""
    chapter_id: str
    book_id: str
    title: str
    content: str
    is_info: bool
    placeholder: bool    # the chapter was only created to hold this draft; discarding removes it
    saved_at: float


@dataclass
class SearchHit:
    kind: str            # "book" or "chapter"
    book_id: str
    book_title: str
    chapter_id: str | None
    title: str
    snippet: str


def new_id() -> str:
    return uuid.uuid4().hex


def image_refs(text: str | None) -> set[str]:
    return set(IMG_REF.findall(text or ""))


def word_count(text: str | None) -> int:
    """Words in Markdown text, not counting picture / PDF embeds."""
    return len(WORD.findall(re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text or "")))


def _big_change(old: str, new: str) -> bool:
    diff = abs(len(new) - len(old))
    return diff >= REVISION_BIG_CHANGE or (len(old) >= 200 and diff >= 0.2 * len(old))


def thin_revisions(stamps: list[tuple[int, float]], now: float) -> set[int]:
    """Which revisions to keep, given ``(id, saved_at)`` pairs.

    Everything from the last 24 hours; then the newest of each day for 30
    days; then the newest of each week.
    """
    keep: set[int] = set()
    seen: set[tuple] = set()
    for rid, at in sorted(stamps, key=lambda r: r[1], reverse=True):
        age = now - at
        if age < 86_400:
            keep.add(rid)
            continue
        day = _dt.date.fromtimestamp(at)
        bucket = ("d", day) if age < 30 * 86_400 else ("w",) + tuple(day.isocalendar()[:2])
        if bucket not in seen:
            seen.add(bucket)
            keep.add(rid)
    return keep


def normalize_tags(tags: Iterable[str]) -> list[str]:
    """Trim, collapse spaces, cap length and drop case-insensitive duplicates (first spelling wins)."""
    out: list[str] = []
    seen: set[str] = set()
    for t in tags:
        t = re.sub(r"\s+", " ", str(t)).strip()[:TAG_MAX].strip()
        if t and t.casefold() not in seen:
            seen.add(t.casefold())
            out.append(t)
    return out


def _now() -> float:
    return time.time()


def _like_pattern(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _plain(md: str) -> str:
    """Rough Markdown → plain text, for search snippets."""
    s = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", md)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"(?m)^\s*(?:[-*+]|\d+[.)])\s+", "", s)        # list markers
    s = re.sub(r"(?m)^\s*\|?[\s:|-]*-{3,}[\s:|-]*$", "", s)    # table rules / hr
    s = re.sub(r"[`*_~#>|]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


plain_text = _plain


def _snippet(text: str, query: str, width: int = 120) -> str:
    plain = _plain(text)
    idx = plain.lower().find(query.lower())
    if idx < 0:
        return plain[:width] + ("…" if len(plain) > width else "")
    start = max(0, idx - width // 3)
    end = min(len(plain), start + width)
    return ("…" if start else "") + plain[start:end] + ("…" if end < len(plain) else "")


def _secure_create(path: Path) -> None:
    """Create ``path`` (if missing) readable only by the current user."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def _connect(path: Path | str, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    else:
        conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


class Store:
    """All library reads and writes go through here."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        # Images added during an open editor/dialog session that are not yet
        # referenced by saved text. Garbage collection never deletes these.
        self.pending: set[str] = set()
        try:
            _secure_create(self.path)
            self._conn = _connect(self.path)
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")
            self._migrate()
        except sqlite3.DatabaseError as err:
            raise LibraryError(f"Could not open the library at {self.path}: {err}") from err

    # ── plumbing ───────────────────────────────────────────────
    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._conn.execute("PRAGMA optimize")
        self._conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def _migrate(self) -> None:
        # executescript() commits implicitly, so the idempotent DDL runs on its own.
        self._conn.executescript("BEGIN;" + _SCHEMA + "COMMIT;")
        with self.transaction() as c:
            row = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row and int(row["value"]) > SCHEMA_VERSION:
                raise LibraryError("This library was created by a newer version of Midgar.")
            # v1 → v2: books gain a "completed" flag (tags live in their own table above)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(books)")}
            if "completed" not in cols:
                c.execute("ALTER TABLE books ADD COLUMN completed INTEGER NOT NULL DEFAULT 0")
            # v2 → v3: chapter_revisions (created above). The version bump matters: an older
            # Midgar would garbage-collect pictures that only revisions still refer to.
            # v3 → v4: drafts (created above); bumped for the same reason.
            # v4 → v5: canvases and writing_log (created above); canvas pictures must not be collected.
            c.execute("INSERT OR REPLACE INTO meta VALUES ('app', ?)", (APP_MARKER,))
            c.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))

    # ── settings (tiny key/value store, kept with the data) ─────
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", ("pref." + key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.transaction() as c:
            c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", ("pref." + key, str(value)))

    # ── books ──────────────────────────────────────────────────
    _BOOK_SELECT = """
        SELECT b.*,
               (SELECT COUNT(*) FROM chapters c WHERE c.book_id = b.id) AS chapter_count,
               (SELECT COUNT(*) FROM chapters c WHERE c.book_id = b.id AND c.is_info) AS info_count,
               (SELECT group_concat(tag, char(31)) FROM
                   (SELECT tag FROM book_tags t WHERE t.book_id = b.id ORDER BY tag)) AS tag_list
        FROM books b
    """

    @staticmethod
    def _book(row: sqlite3.Row) -> Book:
        return Book(row["id"], row["title"], row["description"], row["cover_id"],
                    row["position"], row["updated_at"], row["chapter_count"], row["info_count"],
                    bool(row["completed"]), row["tag_list"].split("\x1f") if row["tag_list"] else [])

    def list_books(self) -> list[Book]:
        rows = self._conn.execute(self._BOOK_SELECT + " ORDER BY b.position, b.created_at")
        return [self._book(r) for r in rows]

    def get_book(self, book_id: str) -> Book | None:
        row = self._conn.execute(self._BOOK_SELECT + " WHERE b.id = ?", (book_id,)).fetchone()
        return self._book(row) if row else None

    def create_book(self, title: str, description: str = "", cover_id: str | None = None) -> Book:
        bid, now = new_id(), _now()
        with self.transaction() as c:
            pos = c.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM books").fetchone()[0]
            c.execute("INSERT INTO books (id, title, description, cover_id, position, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (bid, title.strip() or "Untitled Book", description.strip(), cover_id, pos, now, now))
        self.pending.discard(cover_id)
        return self.get_book(bid)

    def update_book(self, book_id: str, title: str, description: str, cover_id: str | None) -> None:
        with self.transaction() as c:
            old = c.execute("SELECT cover_id FROM books WHERE id=?", (book_id,)).fetchone()
            c.execute("UPDATE books SET title=?, description=?, cover_id=?, updated_at=? WHERE id=?",
                      (title.strip() or "Untitled Book", description.strip(), cover_id, _now(), book_id))
        self.pending.discard(cover_id)
        self.gc_images({old["cover_id"]} if old else set())

    def set_completed(self, book_id: str, completed: bool) -> None:
        with self.transaction() as c:
            c.execute("UPDATE books SET completed=? WHERE id=?", (int(bool(completed)), book_id))

    def set_tags(self, book_id: str, tags: Iterable[str]) -> None:
        """Replace a book's tags with ``tags`` (normalised)."""
        with self.transaction() as c:
            c.execute("DELETE FROM book_tags WHERE book_id=?", (book_id,))
            c.executemany("INSERT INTO book_tags (book_id, tag) VALUES (?, ?)",
                          [(book_id, t) for t in normalize_tags(tags)])

    def list_tags(self) -> list[str]:
        """Every tag in use, once each (case-insensitively), alphabetical."""
        return [r["tag"] for r in self._conn.execute(
            "SELECT MIN(tag) AS tag FROM book_tags GROUP BY tag ORDER BY tag")]

    def delete_book(self, book_id: str) -> None:
        with self.transaction() as c:
            for row in c.execute("SELECT id FROM chapters WHERE book_id=?", (book_id,)).fetchall():
                c.execute("DELETE FROM meta WHERE key=?", ("pref.read." + row["id"],))
            c.execute("DELETE FROM meta WHERE key=?", ("pref.book.last." + book_id,))
            c.execute("DELETE FROM books WHERE id=?", (book_id,))
            # chapter cards on canvases stay (shown as "deleted"), like a dangling link
        self.gc_images()

    def reorder_books(self, ordered_ids: Iterable[str]) -> None:
        with self.transaction() as c:
            c.executemany("UPDATE books SET position=? WHERE id=?",
                          [(i, bid) for i, bid in enumerate(ordered_ids)])

    # ── chapters ───────────────────────────────────────────────
    @staticmethod
    def _chapter(row: sqlite3.Row) -> Chapter:
        return Chapter(row["id"], row["book_id"], row["title"], row["content"],
                       bool(row["is_info"]), row["position"], row["updated_at"])

    def list_chapters(self, book_id: str) -> list[Chapter]:
        rows = self._conn.execute(
            "SELECT * FROM chapters WHERE book_id=? ORDER BY position, created_at", (book_id,))
        return [self._chapter(r) for r in rows]

    def get_chapter(self, chapter_id: str) -> Chapter | None:
        row = self._conn.execute("SELECT * FROM chapters WHERE id=?", (chapter_id,)).fetchone()
        return self._chapter(row) if row else None

    def create_chapter(self, book_id: str, title: str, content: str = "", is_info: bool = False,
                       log_words: bool = False) -> Chapter:
        """``log_words`` counts the text towards today's writing (not for imports)."""
        cid, now = new_id(), _now()
        with self.transaction() as c:
            if log_words:
                self._log_words(c, word_count(content))
            pos = c.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM chapters WHERE book_id=?",
                            (book_id,)).fetchone()[0]
            c.execute("INSERT INTO chapters VALUES (?,?,?,?,?,?,?,?)",
                      (cid, book_id, title.strip() or "Untitled Chapter", content, int(is_info), pos, now, now))
            c.execute("UPDATE books SET updated_at=? WHERE id=?", (now, book_id))
        self.pending -= image_refs(content)
        return self.get_chapter(cid)

    def update_chapter(self, chapter_id: str, title: str, content: str, is_info: bool,
                       keep_revision: bool = False, log_words: bool = False) -> None:
        """Save a chapter. The text it replaces may be kept as a revision (see ``REVISION_GAP``);
        ``keep_revision`` always keeps it, e.g. when saving a restored older version."""
        now = _now()
        title = title.strip() or "Untitled Chapter"
        with self.transaction() as c:
            old = c.execute("SELECT content FROM chapters WHERE id=?", (chapter_id,)).fetchone()
            old_text = old["content"] if old else ""
            if log_words:
                self._log_words(c, word_count(content) - word_count(old_text))
            dropped = self._keep_revision(c, chapter_id, title, content, keep_revision, now)
            draft = c.execute("SELECT content FROM drafts WHERE chapter_id=?", (chapter_id,)).fetchone()
            c.execute("UPDATE chapters SET title=?, content=?, is_info=?, updated_at=? WHERE id=?",
                      (title, content, int(is_info), now, chapter_id))
            c.execute("DELETE FROM drafts WHERE chapter_id=?", (chapter_id,))    # saved: no longer needed
            c.execute("UPDATE books SET updated_at=? WHERE id=(SELECT book_id FROM chapters WHERE id=?)",
                      (now, chapter_id))
        self.pending -= image_refs(content)
        self.gc_images(image_refs(old_text) | dropped | image_refs(draft["content"] if draft else ""))

    def _keep_revision(self, c: sqlite3.Connection, chapter_id: str, title: str, content: str,
                       force: bool, now: float) -> set[str]:
        """Maybe keep the chapter's current text as a revision, thinning old ones. Returns the
        picture ids the thinned-out revisions referred to (they may be garbage now)."""
        old = c.execute("SELECT title, content, is_info, updated_at FROM chapters WHERE id=?",
                        (chapter_id,)).fetchone()
        if old is None or (old["title"] == title and old["content"] == content):
            return set()
        if not old["content"].strip():
            return set()                # nothing worth going back to
        last = c.execute("SELECT title, content, saved_at FROM chapter_revisions WHERE chapter_id=? "
                         "ORDER BY saved_at DESC, id DESC LIMIT 1", (chapter_id,)).fetchone()
        if last and last["title"] == old["title"] and last["content"] == old["content"]:
            return set()                # already kept
        due = last is None or old["updated_at"] - last["saved_at"] >= REVISION_GAP
        if not (force or due or _big_change(old["content"], content)):
            return set()
        c.execute("INSERT INTO chapter_revisions (chapter_id, title, content, is_info, saved_at) "
                  "VALUES (?,?,?,?,?)", (chapter_id, old["title"], old["content"], old["is_info"],
                                         old["updated_at"]))
        stamps = [(r["id"], r["saved_at"]) for r in c.execute(
            "SELECT id, saved_at FROM chapter_revisions WHERE chapter_id=?", (chapter_id,))]
        keep = thin_revisions(stamps, now)
        gone = [(i,) for i, _ in stamps if i not in keep]
        refs: set[str] = set()
        for (i,) in gone:
            refs |= image_refs(c.execute("SELECT content FROM chapter_revisions WHERE id=?", (i,)).fetchone()[0])
        c.executemany("DELETE FROM chapter_revisions WHERE id=?", gone)
        return refs

    def list_revisions(self, chapter_id: str) -> list[Revision]:
        """A chapter's earlier versions, newest first."""
        rows = self._conn.execute("SELECT * FROM chapter_revisions WHERE chapter_id=? "
                                  "ORDER BY saved_at DESC, id DESC", (chapter_id,))
        return [Revision(r["id"], r["chapter_id"], r["title"], r["content"], bool(r["is_info"]),
                         r["saved_at"]) for r in rows]

    def clear_revisions(self, chapter_id: str) -> None:
        refs = self._refs_in("SELECT content FROM chapter_revisions WHERE chapter_id=?", chapter_id)
        with self.transaction() as c:
            c.execute("DELETE FROM chapter_revisions WHERE chapter_id=?", (chapter_id,))
        self.gc_images(refs)

    # ── drafts (crash recovery) ────────────────────────────────
    def save_draft(self, chapter_id: str, title: str, content: str, is_info: bool,
                   placeholder: bool = False) -> None:
        """Keep the editor's unsaved text. The chapter itself is not touched."""
        with self.transaction() as c:
            c.execute("INSERT OR REPLACE INTO drafts VALUES (?,?,?,?,?,?)",
                      (chapter_id, title, content, int(is_info), int(placeholder), _now()))

    def list_drafts(self) -> list[Draft]:
        """Every draft, newest first."""
        rows = self._conn.execute("SELECT d.*, c.book_id FROM drafts d JOIN chapters c ON c.id = d.chapter_id "
                                  "ORDER BY d.saved_at DESC")
        return [Draft(r["chapter_id"], r["book_id"], r["title"], r["content"], bool(r["is_info"]),
                      bool(r["placeholder"]), r["saved_at"]) for r in rows]

    def get_draft(self, chapter_id: str) -> Draft | None:
        return next((d for d in self.list_drafts() if d.chapter_id == chapter_id), None)

    def discard_draft(self, chapter_id: str) -> None:
        """Drop a draft, its unused pictures, and its chapter if that only existed to hold it."""
        draft = self.get_draft(chapter_id)
        if draft and draft.placeholder:
            self.delete_chapter(chapter_id)
            return
        with self.transaction() as c:
            c.execute("DELETE FROM drafts WHERE chapter_id=?", (chapter_id,))
        self.gc_images(image_refs(draft.content) if draft else set())

    def delete_chapter(self, chapter_id: str) -> None:
        refs = self._refs_in("SELECT content FROM chapters WHERE id=:id UNION ALL "
                             "SELECT content FROM chapter_revisions WHERE chapter_id=:id UNION ALL "
                             "SELECT content FROM drafts WHERE chapter_id=:id", chapter_id)
        with self.transaction() as c:
            c.execute("DELETE FROM meta WHERE key=?", ("pref.read." + chapter_id,))
            c.execute("DELETE FROM chapters WHERE id=?", (chapter_id,))
        self.gc_images(refs)

    def reorder_chapters(self, book_id: str, ordered_ids: Iterable[str]) -> None:
        with self.transaction() as c:
            c.executemany("UPDATE chapters SET position=? WHERE id=? AND book_id=?",
                          [(i, cid, book_id) for i, cid in enumerate(ordered_ids)])

    # ── images (and other attachments, e.g. PDFs — stored byte-for-byte) ──
    def add_image(self, mime: str, data: bytes) -> str:
        iid = new_id()
        with self.transaction() as c:
            c.execute("INSERT INTO images VALUES (?,?,?,?)", (iid, mime, sqlite3.Binary(data), _now()))
        self.pending.add(iid)
        return iid

    def get_image(self, image_id: str) -> tuple[str, bytes] | None:
        row = self._conn.execute("SELECT mime, data FROM images WHERE id=?", (image_id,)).fetchone()
        return (row["mime"], bytes(row["data"])) if row else None

    def image_info(self, image_id: str) -> tuple[str, int] | None:
        """(mime, size in bytes) without loading the data — cheap enough for list rows."""
        row = self._conn.execute("SELECT mime, length(data) AS n FROM images WHERE id=?", (image_id,)).fetchone()
        return (row["mime"], row["n"]) if row else None

    def discard_pending(self, ids: Iterable[str]) -> None:
        """Forget about uploads from a cancelled session and delete them if unused."""
        ids = set(ids)
        self.pending -= ids
        self.gc_images(ids)

    def _refs_in(self, query: str, key: str) -> set[str]:
        refs: set[str] = set()
        for row in self._conn.execute(query, {"id": key} if ":id" in query else (key,)):
            refs |= image_refs(row[0])
        return refs

    def _referenced(self, image_id: str) -> bool:
        """Does anything (text, revision, draft, cover or canvas card) refer to this picture?"""
        return self._conn.execute(
            "SELECT EXISTS(SELECT 1 FROM chapters WHERE instr(content, :ref)) "
            "OR EXISTS(SELECT 1 FROM chapter_revisions WHERE instr(content, :ref)) "
            "OR EXISTS(SELECT 1 FROM drafts WHERE instr(content, :ref)) "
            "OR EXISTS(SELECT 1 FROM books WHERE cover_id = :id) "
            "OR EXISTS(SELECT 1 FROM canvas_cards WHERE kind = 'image' AND ref = :id)",
            {"ref": "img:" + image_id, "id": image_id}).fetchone()[0] == 1

    def gc_images(self, candidates: Iterable[str] | None = None) -> int:
        """Delete images no chapter, revision, draft, cover or canvas refers to. Returns count removed.

        With ``candidates`` only those are checked: the cheap way after a change that can only have
        orphaned them. (The check errs towards keeping: ``img:<id>`` anywhere in the text counts.)
        Without, every image in the library is — done at startup, so nothing is missed for long."""
        if candidates is not None:
            doomed = [(i,) for i in set(candidates) - self.pending
                      if i and not self._referenced(i)]
            if doomed:
                with self.transaction() as c:
                    c.executemany("DELETE FROM images WHERE id=?", doomed)
            return len(doomed)
        keep = set(self.pending)
        for row in self._conn.execute("SELECT content FROM chapters UNION ALL "
                                      "SELECT content FROM chapter_revisions UNION ALL "
                                      "SELECT content FROM drafts"):
            keep |= image_refs(row["content"])
        for row in self._conn.execute("SELECT cover_id FROM books WHERE cover_id IS NOT NULL UNION ALL "
                                      "SELECT ref FROM canvas_cards WHERE kind='image' AND ref IS NOT NULL"):
            keep.add(row[0])
        all_ids = [r["id"] for r in self._conn.execute("SELECT id FROM images")]
        doomed = [(i,) for i in all_ids if i not in keep]
        if doomed:
            with self.transaction() as c:
                c.executemany("DELETE FROM images WHERE id=?", doomed)
        return len(doomed)

    # ── canvases ───────────────────────────────────────────────
    def list_canvases(self) -> list[Canvas]:
        """Most recently changed first."""
        rows = self._conn.execute(
            "SELECT v.*, (SELECT COUNT(*) FROM canvas_cards c WHERE c.canvas_id = v.id) AS n "
            "FROM canvases v ORDER BY v.updated_at DESC")
        return [Canvas(r["id"], r["title"], r["updated_at"], r["n"]) for r in rows]

    def get_canvas(self, canvas_id: str) -> Canvas | None:
        return next((v for v in self.list_canvases() if v.id == canvas_id), None)

    def create_canvas(self, title: str) -> Canvas:
        vid, now = new_id(), _now()
        with self.transaction() as c:
            c.execute("INSERT INTO canvases VALUES (?,?,?,?)", (vid, title.strip() or "Untitled Canvas", now, now))
        return self.get_canvas(vid)

    def rename_canvas(self, canvas_id: str, title: str) -> None:
        with self.transaction() as c:
            c.execute("UPDATE canvases SET title=?, updated_at=? WHERE id=?",
                      (title.strip() or "Untitled Canvas", _now(), canvas_id))

    def delete_canvas(self, canvas_id: str) -> None:
        refs = {r[0] for r in self._conn.execute(
            "SELECT ref FROM canvas_cards WHERE canvas_id=? AND kind='image' AND ref IS NOT NULL", (canvas_id,))}
        with self.transaction() as c:
            c.execute("DELETE FROM meta WHERE key=?", ("pref.canvas.view." + canvas_id,))
            c.execute("DELETE FROM canvases WHERE id=?", (canvas_id,))
        self.gc_images(refs)

    def put_canvas(self, canvas_id: str, title: str, updated_at: float, cards: list[Card],
                   links: list[Link]) -> bool:
        """Create the canvas ``canvas_id`` with exactly these cards and links, replacing it whole if it
        exists (all in one transaction). Returns True if it replaced one. Used by canvas restores."""
        with self.transaction() as c:
            existed = c.execute("SELECT 1 FROM canvases WHERE id=?", (canvas_id,)).fetchone() is not None
            c.execute("DELETE FROM canvases WHERE id=?", (canvas_id,))          # its cards and links go too
            # a card id used by another canvas (a backup from elsewhere, restored twice…) gets a new one
            taken = {r[0] for r in c.execute("SELECT id FROM canvas_cards")}
            new_ids = {k.id: (new_id() if k.id in taken else k.id) for k in cards}
            c.execute("INSERT INTO canvases VALUES (?,?,?,?)",
                      (canvas_id, title.strip() or "Untitled Canvas", _now(), updated_at))
            for k in cards:
                self._insert_card(c, Card(new_ids[k.id], canvas_id, k.kind, k.x, k.y, max(k.w, CARD_MIN_W),
                                          max(k.h, CARD_MIN_H), k.z, k.color if k.color in CARD_COLORS else "",
                                          k.text, k.ref))
            for ln in links:
                if ln.src in new_ids and ln.dst in new_ids and ln.src != ln.dst:
                    c.execute("INSERT OR IGNORE INTO canvas_links VALUES (?,?,?,?,?)",
                              (new_id(), canvas_id, new_ids[ln.src], new_ids[ln.dst], ln.label))
        self.pending -= {k.ref for k in cards if k.kind == "image" and k.ref}
        self.gc_images()
        return existed

    @staticmethod
    def _touch(c: sqlite3.Connection, canvas_id: str) -> None:
        c.execute("UPDATE canvases SET updated_at=? WHERE id=?", (_now(), canvas_id))

    @staticmethod
    def _card(r: sqlite3.Row) -> Card:
        return Card(r["id"], r["canvas_id"], r["kind"], r["x"], r["y"], r["w"], r["h"], r["z"],
                    r["color"], r["text"], r["ref"])

    def list_cards(self, canvas_id: str) -> list[Card]:
        """Back to front."""
        rows = self._conn.execute("SELECT * FROM canvas_cards WHERE canvas_id=? ORDER BY z, rowid", (canvas_id,))
        return [self._card(r) for r in rows]

    def add_card(self, canvas_id: str, kind: str, x: float, y: float, w: float, h: float,
                 text: str = "", ref: str | None = None, color: str = "") -> Card:
        if kind not in CARD_KINDS:
            raise ValueError(f"unknown card kind {kind!r}")
        card = Card(new_id(), canvas_id, kind, x, y, max(w, CARD_MIN_W), max(h, CARD_MIN_H), 0,
                    color if color in CARD_COLORS else "", text, ref)
        with self.transaction() as c:
            card.z = c.execute("SELECT COALESCE(MAX(z), 0) + 1 FROM canvas_cards WHERE canvas_id=?",
                               (canvas_id,)).fetchone()[0]
            self._insert_card(c, card)
            self._touch(c, canvas_id)
        if kind == "image":
            self.pending.discard(ref)
        return card

    @staticmethod
    def _insert_card(c: sqlite3.Connection, k: Card) -> None:
        c.execute("INSERT INTO canvas_cards VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (k.id, k.canvas_id, k.kind, k.x, k.y, k.w, k.h, k.z, k.color, k.text, k.ref))

    def update_cards(self, cards: Iterable[Card]) -> None:
        """Save the position, size, colour, stacking and text of ``cards``."""
        cards = list(cards)
        if not cards:
            return
        with self.transaction() as c:
            c.executemany("UPDATE canvas_cards SET x=?, y=?, w=?, h=?, z=?, color=?, text=? WHERE id=?",
                          [(k.x, k.y, max(k.w, CARD_MIN_W), max(k.h, CARD_MIN_H), k.z,
                            k.color if k.color in CARD_COLORS else "", k.text, k.id) for k in cards])
            for vid in {k.canvas_id for k in cards}:
                self._touch(c, vid)

    def delete_cards(self, card_ids: Iterable[str]) -> tuple[list[Card], list[Link]]:
        """Delete cards (and their links). Returns what was deleted, for ``restore_cards``."""
        ids = list(card_ids)
        if not ids:
            return [], []
        marks = ",".join("?" * len(ids))
        cards = [self._card(r) for r in self._conn.execute(
            f"SELECT * FROM canvas_cards WHERE id IN ({marks})", ids)]
        links = [self._link(r) for r in self._conn.execute(
            f"SELECT * FROM canvas_links WHERE src IN ({marks}) OR dst IN ({marks})", ids + ids)]
        with self.transaction() as c:
            c.execute(f"DELETE FROM canvas_cards WHERE id IN ({marks})", ids)
            for vid in {k.canvas_id for k in cards}:
                self._touch(c, vid)
        # pictures stay until the next start, so Undo can bring them back
        self.pending |= {k.ref for k in cards if k.kind == "image" and k.ref}
        return cards, links

    def restore_cards(self, cards: Iterable[Card], links: Iterable[Link]) -> None:
        with self.transaction() as c:
            for k in cards:
                self._insert_card(c, k)
                self._touch(c, k.canvas_id)
            for ln in links:
                c.execute("INSERT OR IGNORE INTO canvas_links VALUES (?,?,?,?,?)",
                          (ln.id, ln.canvas_id, ln.src, ln.dst, ln.label))

    @staticmethod
    def _link(r: sqlite3.Row) -> Link:
        return Link(r["id"], r["canvas_id"], r["src"], r["dst"], r["label"])

    def list_links(self, canvas_id: str) -> list[Link]:
        return [self._link(r) for r in self._conn.execute(
            "SELECT * FROM canvas_links WHERE canvas_id=? ORDER BY rowid", (canvas_id,))]

    def add_link(self, canvas_id: str, src: str, dst: str, label: str = "") -> Link | None:
        """Connect two cards. None if that would connect a card to itself or repeat a connection."""
        if src == dst:
            return None
        if self._conn.execute("SELECT 1 FROM canvas_links WHERE src=? AND dst=?", (src, dst)).fetchone():
            return None
        link = Link(new_id(), canvas_id, src, dst, label.strip())
        with self.transaction() as c:
            c.execute("INSERT INTO canvas_links VALUES (?,?,?,?,?)", (link.id, canvas_id, src, dst, link.label))
            self._touch(c, canvas_id)
        return link

    def reverse_link(self, link_id: str) -> bool:
        """Point a connection the other way. False (and nothing changes) if the cards are already
        connected that way too — reversing would only repeat that connection."""
        with self.transaction() as c:
            row = c.execute("SELECT canvas_id, src, dst FROM canvas_links WHERE id=?", (link_id,)).fetchone()
            if row is None or c.execute("SELECT 1 FROM canvas_links WHERE src=? AND dst=?",
                                        (row["dst"], row["src"])).fetchone():
                return False
            c.execute("UPDATE canvas_links SET src=?, dst=? WHERE id=?", (row["dst"], row["src"], link_id))
            self._touch(c, row["canvas_id"])
        return True

    def set_link_label(self, link_id: str, label: str) -> None:
        with self.transaction() as c:
            c.execute("UPDATE canvas_links SET label=? WHERE id=?", (label.strip(), link_id))

    def delete_link(self, link_id: str) -> None:
        with self.transaction() as c:
            c.execute("DELETE FROM canvas_links WHERE id=?", (link_id,))

    # ── writing goal ───────────────────────────────────────────
    @staticmethod
    def _log_words(c: sqlite3.Connection, added: int) -> None:
        """Count words added to a chapter today. Cuts are not subtracted: rewriting isn't punished."""
        if added > 0:
            c.execute("INSERT INTO writing_log VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET words = words + ?",
                      (_dt.date.today().isoformat(), added, added))

    def words_written(self, days: int = 1, today: _dt.date | None = None) -> list[tuple[_dt.date, int]]:
        """(day, words added) for the last ``days`` days, oldest first, today last."""
        today = today or _dt.date.today()
        first = today - _dt.timedelta(days=days - 1)
        got = {r["day"]: r["words"] for r in self._conn.execute(
            "SELECT day, words FROM writing_log WHERE day >= ?", (first.isoformat(),))}
        return [(d, got.get(d.isoformat(), 0))
                for d in (first + _dt.timedelta(days=i) for i in range(days))]

    def writing_streak(self, goal: int, today: _dt.date | None = None) -> int:
        """Days in a row the goal was met, up to today (or yesterday, if today isn't done yet)."""
        if goal <= 0:
            return 0
        met = {r["day"] for r in self._conn.execute("SELECT day FROM writing_log WHERE words >= ?", (goal,))}
        day = today or _dt.date.today()
        if day.isoformat() not in met:
            day -= _dt.timedelta(days=1)
        streak = 0
        while day.isoformat() in met:
            streak += 1
            day -= _dt.timedelta(days=1)
        return streak

    # ── search ─────────────────────────────────────────────────
    def search(self, query: str, limit: int = 100) -> list[SearchHit]:
        q = query.strip()
        if not q:
            return []
        pat = _like_pattern(q)
        hits: list[SearchHit] = []
        for r in self._conn.execute(
                "SELECT id, title, description FROM books "
                "WHERE title LIKE :pat ESCAPE '\\' OR description LIKE :pat ESCAPE '\\' "
                "ORDER BY position LIMIT :lim", {"pat": pat, "lim": limit}):
            hits.append(SearchHit("book", r["id"], r["title"], None, r["title"],
                                  _snippet(r["description"], q) if r["description"] else ""))
        for r in self._conn.execute(
                "SELECT c.id, c.title, c.content, b.id AS bid, b.title AS btitle FROM chapters c "
                "JOIN books b ON b.id = c.book_id "
                "WHERE c.title LIKE :pat ESCAPE '\\' OR c.content LIKE :pat ESCAPE '\\' "
                "ORDER BY b.position, c.position LIMIT :lim", {"pat": pat, "lim": limit}):
            hits.append(SearchHit("chapter", r["bid"], r["btitle"], r["id"], r["title"],
                                  _snippet(r["content"], q)))
        return hits

    # ── backup / restore ───────────────────────────────────────
    def backup_to(self, dest: Path | str) -> None:
        """Write a consistent, self-contained copy of the library to ``dest``."""
        dest = Path(dest)
        tmp = dest.with_name(dest.name + ".part")
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        os.close(fd)
        try:
            out = sqlite3.connect(str(tmp))
            try:
                self._conn.backup(out)
                out.execute("PRAGMA journal_mode = DELETE")
            finally:
                out.close()
            os.replace(tmp, dest)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
            raise

    @staticmethod
    def validate_backup(path: Path | str) -> None:
        """Raise LibraryError unless ``path`` is an intact Midgar library."""
        try:
            conn = _connect(path, readonly=True)
        except sqlite3.Error as err:
            raise LibraryError("That file could not be opened.") from err
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='app'").fetchone()
            if not row or row["value"] != APP_MARKER:
                raise LibraryError("That file is not a Midgar library backup.")
            ver = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not ver or int(ver["value"]) > SCHEMA_VERSION:
                raise LibraryError("That backup was made by a newer version of Midgar.")
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise LibraryError("That backup is damaged and cannot be restored.")
        except sqlite3.DatabaseError as err:
            raise LibraryError("That file is not a Midgar library backup.") from err
        finally:
            conn.close()

    def restore_from(self, src: Path | str, safety_dir: Path | str | None = None) -> Path | None:
        """Replace the whole library with the backup at ``src``.

        The current library is first saved to ``safety_dir`` (if given) so a
        mistaken restore can always be undone. Returns that safety copy's path.
        """
        self.validate_backup(src)
        safety = None
        if safety_dir is not None:
            safety_dir = Path(safety_dir)
            safety_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            safety = safety_dir / f"before-restore-{stamp}.db"
            self.backup_to(safety)
        source = _connect(src, readonly=True)
        try:
            source.backup(self._conn)   # atomic page-level copy into the live database
        finally:
            source.close()
        self.pending.clear()
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._migrate()
        return safety

    def snapshot(self, directory: Path | str, keep: int = 7) -> Path | None:
        """Keep one automatic snapshot per day, pruning to the newest ``keep``."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        today = directory / f"library-{_dt.date.today().isoformat()}.db"
        made = None
        if not today.exists():
            self.backup_to(today)
            made = today
        snaps = sorted(directory.glob("library-????-??-??.db"))
        for old in snaps[:-keep] if keep > 0 else snaps:
            with contextlib.suppress(OSError):
                old.unlink()
        return made

    def stats(self) -> dict[str, int]:
        c = self._conn
        return {
            "books": c.execute("SELECT COUNT(*) FROM books").fetchone()[0],
            "chapters": c.execute("SELECT COUNT(*) FROM chapters").fetchone()[0],
            "images": c.execute("SELECT COUNT(*) FROM images").fetchone()[0],
            "revisions": c.execute("SELECT COUNT(*) FROM chapter_revisions").fetchone()[0],
            "canvases": c.execute("SELECT COUNT(*) FROM canvases").fetchone()[0],
            "bytes": self.path.stat().st_size if self.path.exists() else 0,
        }
