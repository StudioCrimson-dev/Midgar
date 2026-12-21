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
