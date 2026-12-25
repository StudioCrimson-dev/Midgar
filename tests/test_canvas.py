import datetime as dt

import pytest

from midgar.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "library.db")
    yield s
    s.close()


def test_canvas_cards_and_links(store):
    v = store.create_canvas("  Plot ")
    a = store.add_card(v.id, "note", 0, 0, 10, 10, text="hi")          # too small: grows to the minimum
    b = store.add_card(v.id, "note", 300, 0, 200, 100)
    assert (a.w, a.h) == (120, 60) and b.z > a.z
    assert store.add_link(v.id, a.id, b.id)
    assert store.add_link(v.id, a.id, b.id) is None                    # no duplicates
    assert store.add_link(v.id, a.id, a.id) is None                    # nor loops
    a.x, a.color = 50, "red"
    store.update_cards([a])
    got = store.list_cards(v.id)[0]
    assert (got.x, got.color) == (50, "red")
    assert store.get_canvas(v.id).title == "Plot" and store.get_canvas(v.id).card_count == 2
    with pytest.raises(ValueError):
        store.add_card(v.id, "video", 0, 0, 100, 100)


def test_delete_and_undo_cards(store):
    v = store.create_canvas("V")
    a, b = (store.add_card(v.id, "note", i * 300, 0, 200, 100) for i in range(2))
    store.add_link(v.id, a.id, b.id)
    cards, links = store.delete_cards([a.id])
    assert len(store.list_cards(v.id)) == 1 and store.list_links(v.id) == []
    store.restore_cards(cards, links)
    assert len(store.list_cards(v.id)) == 2 and len(store.list_links(v.id)) == 1


def test_canvas_pictures_are_kept_and_collected(store):
    v = store.create_canvas("V")
    iid = store.add_image("image/png", b"1")
    card = store.add_card(v.id, "image", 0, 0, 200, 200, ref=iid)
    store.pending.clear()
    store.gc_images()
    assert store.get_image(iid)                                         # a canvas uses it
    store.delete_cards([card.id])
    store.gc_images()
    assert store.get_image(iid)                                         # kept for Undo this session
    store.pending.clear()
    store.gc_images()
    assert store.get_image(iid) is None


def test_deleting_a_canvas_or_chapter(store):
    b = store.create_book("B")
    ch = store.create_chapter(b.id, "One")
    v = store.create_canvas("V")
    store.add_card(v.id, "chapter", 0, 0, 260, 180, ref=ch.id)
    store.set_setting("canvas.view." + v.id, "0,0,1")
    store.delete_chapter(ch.id)
    assert store.list_cards(v.id)[0].ref == ch.id                       # the card stays, shown as deleted
    store.delete_canvas(v.id)
    assert store.list_canvases() == [] and store.get_setting("canvas.view." + v.id) is None
    assert store._conn.execute("SELECT COUNT(*) FROM canvas_cards").fetchone()[0] == 0


def test_writing_log_and_streak(store):
    b = store.create_book("B")
    ch = store.create_chapter(b.id, "One", "one two three", log_words=True)
    store.update_chapter(ch.id, "One", "one two", False, log_words=True)         # a cut: not negative
    store.update_chapter(ch.id, "One", "one two three four five", False, log_words=True)
    store.create_chapter(b.id, "Imported", "many words " * 50)                    # imports don't count
    assert store.words_written(1)[0][1] == 3 + 3
    today = dt.date.today()
    for back in (1, 2, 4):
        store._conn.execute("INSERT INTO writing_log VALUES (?, 500)", ((today - dt.timedelta(days=back)).isoformat(),))
    assert store.writing_streak(400) == 2          # today isn't done yet: yesterday and the day before
    assert store.writing_streak(6) == 3            # today counts once met
    assert store.writing_streak(0) == 0
    week = store.words_written(7)
    assert len(week) == 7 and week[-1][0] == today


# ── canvas backups ───────────────────────────────────────────
import json  # noqa: E402
import zipfile  # noqa: E402

from midgar.canvas_backup import (CanvasBackupError, existing, export_canvases,  # noqa: E402
                                  read_backup, restore_canvases)


def _sample(store):
    b = store.create_book("Ridge")
    ch = store.create_chapter(b.id, "Arrival", "text")
    v = store.create_canvas("Plot")
    iid = store.add_image("image/png", b"\x89PNG-bytes")
    note = store.add_card(v.id, "note", 0, 0, 200, 100, text="# Mara", color="red")
    chap = store.add_card(v.id, "chapter", 300, 0, 260, 180, ref=ch.id)
    store.add_card(v.id, "image", 0, 300, 300, 200, ref=iid)
    store.add_link(v.id, note.id, chap.id, "causes")
    return v, ch, iid


def test_backup_roundtrip_into_a_fresh_library(store, tmp_path):
    v, ch, iid = _sample(store)
    store.create_canvas("Other")
    dest = tmp_path / "c.midgar-canvases"
    assert export_canvases(store, dest, [v.id]) == 1
    assert oct(dest.stat().st_mode & 0o777) == "0o600"

    other = Store(tmp_path / "other.db")
    try:
        b = other.create_book("Ridge")
        same_title = other.create_chapter(b.id, "Arrival", "re-imported")      # another id, same titles
        res = restore_canvases(other, dest, tmp_path / "safety")
        assert (res.added, res.replaced, res.relinked, res.unresolved) == (1, 0, 1, 0)
        assert res.safety is None                                                 # nothing to keep yet
        cards = {k.kind: k for k in other.list_cards(v.id)}
        assert cards["chapter"].ref == same_title.id
        assert cards["note"].text == "# Mara" and cards["note"].color == "red"
        assert other.get_image(cards["image"].ref)[1] == b"\x89PNG-bytes"
        assert [ln.label for ln in other.list_links(v.id)] == ["causes"]
        other.pending.clear()
        other.gc_images()
        assert other.get_image(cards["image"].ref)                                # kept: a canvas uses it
    finally:
        other.close()


def test_restore_replaces_only_canvases_in_the_backup(store, tmp_path):
    v, ch, iid = _sample(store)
    keep = store.create_canvas("Not in the backup")
    dest = tmp_path / "c.midgar-canvases"
    export_canvases(store, dest, [v.id])
    store.delete_cards([k.id for k in store.list_cards(v.id)])                    # change the canvas
    store.add_card(v.id, "note", 0, 0, 200, 100, text="later")
    assert existing(store, read_backup(dest)) == ["Plot"]
    res = restore_canvases(store, dest, tmp_path / "safety")
    assert (res.added, res.replaced) == (0, 1) and res.safety.exists()
    assert sorted(k.kind for k in store.list_cards(v.id)) == ["chapter", "image", "note"]
    assert store.get_canvas(keep.id)                                              # untouched
    # the safety copy holds the canvas as it was just before
    safety = read_backup(res.safety)
    plot = next(c for c in safety.canvases if c["id"] == v.id)
    assert [k["text"] for k in plot["cards"]] == ["later"]
    # restoring twice is harmless
    restore_canvases(store, dest)
    assert len(store.list_cards(v.id)) == 3 and len(store.list_links(v.id)) == 1


def test_unknown_chapters_stay_as_deleted_cards(store, tmp_path):
    v, ch, iid = _sample(store)
    dest = tmp_path / "c.midgar-canvases"
    export_canvases(store, dest)
    store.delete_book(store.get_chapter(ch.id).book_id)
    res = restore_canvases(store, dest)
    assert res.unresolved == 1
    assert next(k for k in store.list_cards(v.id) if k.kind == "chapter").ref == ch.id


def test_bad_backups_are_refused(tmp_path):
    junk = tmp_path / "junk.midgar-canvases"
    junk.write_bytes(b"not a zip")
    with pytest.raises(CanvasBackupError, match="not a Midgar canvas backup"):
        read_backup(junk)

    def zipped(name, data):
        p = tmp_path / name
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("canvases.json", json.dumps(data))
        return p

    with pytest.raises(CanvasBackupError, match="not a Midgar"):
        read_backup(zipped("a.zip", {"format": "something-else", "version": 1}))
    with pytest.raises(CanvasBackupError, match="newer version"):
        read_backup(zipped("b.zip", {"format": "midgar-canvases", "version": 99, "canvases": []}))
    with pytest.raises(CanvasBackupError, match="damaged"):
        read_backup(zipped("c.zip", {"format": "midgar-canvases", "version": 1,
                                     "canvases": [{"id": "x", "title": "t", "cards": [{"id": "k", "kind": "video"}],
                                                   "links": []}]}))
    with pytest.raises(CanvasBackupError, match="damaged"):     # a picture listed but not in the file
        read_backup(zipped("d.zip", {"format": "midgar-canvases", "version": 1, "canvases": [],
                                     "images": {"i": {"file": "images/i.png", "mime": "image/png"}}}))


def test_reverse_link(store):
    v = store.create_canvas("V")
    a, b = (store.add_card(v.id, "note", i * 300, 0, 200, 100) for i in range(2))
    link = store.add_link(v.id, a.id, b.id)
    assert store.reverse_link(link.id)
    got = store.list_links(v.id)
    assert [(x.src, x.dst) for x in got] == [(b.id, a.id)]
    store.add_link(v.id, a.id, b.id)                 # now connected both ways
    assert not store.reverse_link(link.id)           # reversing would repeat a connection
    assert len(store.list_links(v.id)) == 2
