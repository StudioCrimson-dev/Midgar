import os
import stat
import zipfile

import pytest

from midgar import markdown
from midgar.store import LibraryError, Store
from midgar.transfer import export_zip, import_markdown, import_zip, split_markdown_doc


def passthrough(data, name):
    return data, "image/png"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "data" / "library.db")
    yield s
    s.close()


def test_file_is_private(store):
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(store.path.parent).st_mode) == 0o700


def test_books_chapters_and_counts(store):
    b = store.create_book("  Dune ", "Sand")
    store.create_chapter(b.id, "One", "text")
    store.create_chapter(b.id, "Glossary", "words", is_info=True)
    got = store.get_book(b.id)
    assert (got.title, got.chapter_count, got.info_count, got.regular_count) == ("Dune", 2, 1, 1)
    store.delete_book(b.id)
    assert store.list_books() == []
    assert store.stats()["chapters"] == 0   # cascade


def test_reorder(store):
    a, b, c = (store.create_book(t) for t in "abc")
    store.reorder_books([c.id, a.id, b.id])
    assert [x.title for x in store.list_books()] == ["c", "a", "b"]
    ch = [store.create_chapter(a.id, t) for t in "xyz"]
    store.reorder_chapters(a.id, [ch[2].id, ch[0].id, ch[1].id])
    assert [x.title for x in store.list_chapters(a.id)] == ["z", "x", "y"]


def test_image_gc_respects_pending_and_refs(store):
    b = store.create_book("B")
    used = store.add_image("image/png", b"1")
    orphan = store.add_image("image/png", b"2")
    store.gc_images()
    assert store.get_image(orphan)          # still pending → kept
    store.create_chapter(b.id, "c", f"![x](img:{used})")
    store.discard_pending([orphan])
    assert store.get_image(orphan) is None
    assert store.get_image(used)


def test_search(store):
    b = store.create_book("Atlas", "maps of the world")
    store.create_chapter(b.id, "North", "The **glacier** was 100% blue")
    hits = store.search("glacier")
    assert hits[0].kind == "chapter" and "glacier" in hits[0].snippet
    assert store.search("100%")[0].chapter_id   # LIKE wildcards escaped
    assert store.search("_") == []
    assert store.search("maps")[0].kind == "book"


def test_backup_restore_roundtrip(store, tmp_path):
    b = store.create_book("Keep me")
    store.create_chapter(b.id, "c", "hello")
    backup = tmp_path / "b.midgar"
    store.backup_to(backup)
    store.delete_book(b.id)
    store.create_book("Temp")
    safety = store.restore_from(backup, tmp_path / "safety")
    assert [x.title for x in store.list_books()] == ["Keep me"]
    assert safety and safety.exists()
    store.create_book("after restore still writable")
    assert len(store.list_books()) == 2


def test_validate_rejects_junk(tmp_path):
    p = tmp_path / "junk"
    p.write_bytes(b"not a database at all" * 100)
    with pytest.raises(LibraryError):
        Store.validate_backup(p)


def test_snapshot_rotation(store, tmp_path):
    d = tmp_path / "snaps"
    d.mkdir()
    for day in range(1, 10):
        (d / f"library-2020-01-0{day}.db").write_bytes(b"")
    store.snapshot(d, keep=3)
    assert len(list(d.glob("library-*.db"))) == 3


def test_markdown_escapes_and_blocks_remote():
    html = markdown.render("<script>alert(1)</script>\n\n![x](https://evil.example/p.png)\n\n[l](javascript:alert(1))")
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "evil.example" not in html and "Remote image not loaded" in html
    assert "javascript" not in html.split("<p>l")[0] and 'href="javascript' not in html


def test_markdown_features():
    md = "# T\n\n- a\n  - b\n\n1. x\n2. y\n\n| a | b |\n|---|:-:|\n| 1 | 2 |\n\n```py\n<x>\n```\n\n> q\n\n**b** *i* ~~s~~ `c`"
    html = markdown.render(md, resolver=lambda i: None)
    for frag in ("<h1>T</h1>", "<ul><li>a\n<ul><li>b</li></ul></li></ul>", "<ol><li>x</li><li>y</li></ol>",
                 'style="text-align:center"', '<code class="lang-py">&lt;x&gt;</code>', "<blockquote>",
                 "<strong>b</strong>", "<em>i</em>", "<del>s</del>", "<code>c</code>"):
        assert frag in html, frag
    assert "1999. It" in markdown.render("back in\n1999. It was")


def test_markdown_local_images():
    html = markdown.render("![cat](img:abc123)", resolver=lambda i: "data:image/png;base64,AAAA")
    assert '<img src="data:image/png;base64,AAAA" alt="cat">' in html


def test_split_doc():
    assert split_markdown_doc('---\ntitle: "A: B"\ninfo: true\n---\n# A: B\nbody', "f.md") == ("A: B", "body", True)
    assert split_markdown_doc("# Head\ntext", "x.md")[:2] == ("Head", "text")
    assert split_markdown_doc("text", "my-file_name.md")[0] == "my file name"


def test_import_export_roundtrip(store, tmp_path):
    b = store.create_book("Book/One", "desc")
    files = [("02-two.md", b"# Two\n![p](pics/Cat.PNG)"), ("10-ten.md", b"ten"), ("01-one.md", b"one"),
             ("cat.png", b"PNGDATA"), ("unused.png", b"X")]
    res = import_markdown(store, b.id, files, passthrough)
    assert [c.title for c in res.chapters] == ["01 one", "Two", "10 ten"]
    assert res.unmatched_images == 0
    assert store.stats()["images"] == 1            # unused.png garbage-collected
    out = tmp_path / "export.zip"
    assert export_zip(store, out) == 1
    names = zipfile.ZipFile(out).namelist()
    assert any(n.startswith("Book One/images/") for n in names)
    books, r2 = import_zip(store, out, passthrough)
    assert books[0].title == "Book/One" and books[0].description == "desc"
    assert [c.title for c in store.list_chapters(books[0].id)] == ["01 one", "Two", "10 ten"]
    assert "img:" in store.list_chapters(books[0].id)[1].content
    assert r2.unmatched_images == 0


def test_completed_and_tags(store, tmp_path):
    a, b = store.create_book("A"), store.create_book("B")
    assert not a.completed and a.tags == []
    store.set_completed(a.id, True)
    store.set_tags(a.id, ["  Sci  Fi ", "sci fi", "Done", "", "x" * 100])
    got = store.get_book(a.id)
    assert got.completed
    assert got.tags == ["Done", "Sci Fi", "x" * 40]       # trimmed, de-duplicated, capped, sorted
    store.set_tags(b.id, ["SCI FI", "Draft"])
    # one entry per tag, case-insensitively ("Sci Fi" and "SCI FI" are the same tag)
    assert [t.casefold() for t in store.list_tags()] == ["done", "draft", "sci fi", "x" * 40]
    store.set_tags(a.id, [])
    assert store.get_book(a.id).tags == []
    store.delete_book(b.id)
    assert store.list_tags() == []                          # cascade


def test_completed_and_tags_survive_export_and_backup(store, tmp_path):
    a = store.create_book("A")
    store.set_completed(a.id, True)
    store.set_tags(a.id, ["Poetry", "Mine"])
    out = tmp_path / "e.zip"
    export_zip(store, out)
    books, _ = import_zip(store, out, passthrough)
    assert books[0].completed and books[0].tags == ["Mine", "Poetry"]
    backup = tmp_path / "b.midgar"
    store.backup_to(backup)
    store.set_tags(a.id, [])
    store.restore_from(backup)
    assert store.get_book(a.id).tags == ["Mine", "Poetry"]


def test_v1_library_upgrades(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    s = Store(path)
    s.create_book("Old")
    s.close()
    conn = sqlite3.connect(path)                       # turn it back into a v1 library
    conn.executescript("CREATE TABLE b2 AS SELECT id, title, description, cover_id, position, created_at, "
                       "updated_at FROM books; DROP TABLE books; ALTER TABLE b2 RENAME TO books; "
                       "DROP TABLE book_tags; UPDATE meta SET value='1' WHERE key='schema_version';")
    conn.close()
    s = Store(path)
    b = s.list_books()[0]
    assert b.title == "Old" and not b.completed and b.tags == []
    s.set_completed(b.id, True)
    assert s.get_book(b.id).completed
    s.close()


# ── chapter history ──────────────────────────────────────────
def _age(store, chapter_id, seconds):
    """Pretend the chapter's current text was saved ``seconds`` ago."""
    store._conn.execute("UPDATE chapters SET updated_at = updated_at - ? WHERE id=?", (seconds, chapter_id))


def test_revision_kept_once_per_gap(store):
    from midgar.store import REVISION_GAP
    b = store.create_book("B")
    ch = store.create_chapter(b.id, "One", "first draft")
    store.update_chapter(ch.id, "One", "second draft", False)      # first save keeps the original
    assert [r.content for r in store.list_revisions(ch.id)] == ["first draft"]
    store.update_chapter(ch.id, "One", "third draft", False)       # within the gap: not kept
    assert len(store.list_revisions(ch.id)) == 1
    _age(store, ch.id, -REVISION_GAP)                              # ten minutes later…
    store.update_chapter(ch.id, "One", "fourth draft", False)
    assert [r.content for r in store.list_revisions(ch.id)] == ["third draft", "first draft"]


def test_revision_on_big_change_and_force(store):
    b = store.create_book("B")
    ch = store.create_chapter(b.id, "One", "x" * 2000)
    store.update_chapter(ch.id, "One", "x" * 2001, False)
    store.update_chapter(ch.id, "One", "short", False)              # big cut: kept despite the gap
    assert [len(r.content) for r in store.list_revisions(ch.id)] == [2001, 2000]
    store.update_chapter(ch.id, "One", "shorter", False, keep_revision=True)
    assert store.list_revisions(ch.id)[0].content == "short"
    store.update_chapter(ch.id, "One", "shorter", False, keep_revision=True)   # unchanged: nothing new
    assert len(store.list_revisions(ch.id)) == 3


def test_no_revision_for_empty_or_unchanged(store):
    b = store.create_book("B")
    ch = store.create_chapter(b.id, "New")
    store.update_chapter(ch.id, "New", "hello", False)
    store.update_chapter(ch.id, "New", "hello", True)               # only the INFO flag changed
    assert store.list_revisions(ch.id) == []


def test_revisions_keep_pictures_and_cascade(store):
    b = store.create_book("B")
    iid = store.add_image("image/png", b"1")
    ch = store.create_chapter(b.id, "c", f"![p](img:{iid})")
    store.update_chapter(ch.id, "c", "picture removed", False)
    assert store.get_image(iid)                  # an older version still shows it
    store.clear_revisions(ch.id)
    assert store.get_image(iid) is None
    store.update_chapter(ch.id, "c", "again", True, keep_revision=True)
    store.delete_chapter(ch.id)
    assert store.stats()["revisions"] == 0


def test_thin_revisions():
    from midgar.store import thin_revisions
    day = 86_400
    now = 1_800_000_000.0
    stamps = [(1, now - 60), (2, now - 120),                     # today: all kept
              (3, now - 3 * day), (4, now - 3 * day - 60),        # same day: newest kept
              (5, now - 100 * day), (6, now - 101 * day)]         # old: one per week (same ISO week or not)
    keep = thin_revisions(stamps, now)
    assert {1, 2, 3} <= keep and 4 not in keep and 5 in keep


def test_migrates_v2_library(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    s = Store(path)
    b = s.create_book("Old")
    s.create_chapter(b.id, "c", "text")
    s.close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE chapter_revisions")
    conn.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    s = Store(path)
    ch = s.list_chapters(b.id)[0]
    s.update_chapter(ch.id, "c", "new text", False)
    assert len(s.list_revisions(ch.id)) == 1
    s.close()


def test_reading_prefs_forgotten_with_chapter_and_book(store):
    b = store.create_book("B")
    one, two = store.create_chapter(b.id, "1"), store.create_chapter(b.id, "2")
    store.set_setting("read." + one.id, "0.5")
    store.set_setting("read." + two.id, "0.25")
    store.set_setting("book.last." + b.id, two.id)
    store.delete_chapter(one.id)
    assert store.get_setting("read." + one.id) is None
    store.delete_book(b.id)
    assert store.get_setting("read." + two.id) is None
    assert store.get_setting("book.last." + b.id) is None


# ── crash recovery ───────────────────────────────────────────
def test_draft_survives_restart_with_pictures(tmp_path):
    path = tmp_path / "library.db"
    s = Store(path)
    ch = s.create_chapter(s.create_book("B").id, "One", "saved")
    iid = s.add_image("image/png", b"1")
    s.save_draft(ch.id, "One", f"unsaved ![p](img:{iid})", False)
    s.close()                                   # nothing saved or discarded: a crash
    s = Store(path)
    s.gc_images()                               # what startup does; "pending" is empty now
    d = s.list_drafts()[0]
    assert d.content.startswith("unsaved") and d.book_id == ch.book_id
    assert s.get_image(iid) and s.get_chapter(ch.id).content == "saved"
    s.update_chapter(ch.id, d.title, d.content, d.is_info, keep_revision=True)
    assert s.list_drafts() == [] and s.get_image(iid)
    assert s.list_revisions(ch.id)[0].content == "saved"
    s.close()


def test_discard_draft_removes_pictures_and_placeholder(store):
    b = store.create_book("B")
    ch, tmp = store.create_chapter(b.id, "One", "saved"), store.create_chapter(b.id, "")
    iid = store.add_image("image/png", b"1")
    store.save_draft(ch.id, "One", f"![p](img:{iid})", False)
    store.save_draft(tmp.id, "", "text before a title", False, placeholder=True)
    store.pending.clear()
    store.discard_draft(ch.id)
    store.discard_draft(tmp.id)
    assert store.get_image(iid) is None
    assert [c.content for c in store.list_chapters(b.id)] == ["saved"]


def test_drafts_go_with_their_chapter(store):
    b = store.create_book("B")
    ch = store.create_chapter(b.id, "One")
    store.save_draft(ch.id, "One", "x", False)
    store.delete_book(b.id)
    assert store._conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0


def test_version_is_the_same_everywhere():
    import re
    import tomllib
    from pathlib import Path
    from midgar import VERSION
    root = Path(__file__).parent.parent
    assert tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"] == VERSION
    metainfo = next((root / "data").glob("*.metainfo.xml")).read_text()
    assert re.search(r'<release version="([^"]+)"', metainfo)[1] == VERSION


def test_pictures_freed_when_edited_out_but_shared_ones_kept(store):
    b = store.create_book("B")
    own, shared = store.add_image("image/png", b"1"), store.add_image("image/png", b"2")
    one = store.create_chapter(b.id, "one", f"![a](img:{own}) ![b](img:{shared})")
    store.create_chapter(b.id, "two", f"![b](img:{shared})")
    store.pending.clear()
    store.update_chapter(one.id, "one", "no pictures now", False)
    assert store.get_image(own)                  # the revision just kept still shows it
    store.clear_revisions(one.id)
    assert store.get_image(own) is None          # nothing else used it
    assert store.get_image(shared)               # the other chapter still does


def test_replaced_cover_is_freed(store):
    old, new = store.add_image("image/png", b"1"), store.add_image("image/png", b"2")
    b = store.create_book("B", cover_id=old)
    store.pending.clear()
    store.update_book(b.id, "B", "", new)
    assert store.get_image(old) is None and store.get_image(new)


def test_export_folder_names_stay_unique(store, tmp_path):
    for _ in range(3):
        store.create_book("Same")
    dest = tmp_path / "out.zip"
    store_books = store.list_books()
    # same title everywhere: the numbered prefixes keep them apart; a single book has none
    assert export_zip(store, dest) == 3
    with zipfile.ZipFile(dest) as zf:
        roots = {n.split("/")[0] for n in zf.namelist()}
    assert len(roots) == 3
    assert export_zip(store, dest, [store_books[0].id]) == 1
