from midgar import textdiff
from midgar.textdiff import Gap, diff, to_html, word_diff


def test_identical():
    d = diff("a\nb", "a\nb")
    assert d.identical
    assert "No changes" in to_html(d, "x", "y")


def test_added_and_removed_lines():
    d = diff("one\ntwo\nthree", "one\nthree\nfour")
    kinds = [(r.kind, r.old_no, r.new_no) for r in d.rows]
    assert ("del", 2, None) in kinds and ("add", None, 3) in kinds
    assert (d.lines_added, d.lines_removed, d.words_added, d.words_removed) == (1, 1, 1, 1)


def test_word_highlights_inside_an_edited_line():
    old, new = word_diff("The quick brown fox jumps.", "The quick red fox leaps.")
    assert [t for t, c in old if c] == ["brown", "jumps"]
    assert [t for t, c in new if c] == ["red", "leaps"]
    # spaces between two changed words belong to the change
    _, new = word_diff("the old brown dog", "the new red dog")
    assert [t for t, c in new if c] == ["new red"]


def test_unrelated_lines_are_not_paired():
    d = diff("Completely different sentence here.", "Nothing alike at all, honestly!")
    assert all(not c for r in d.rows for _t, c in r.parts)
    assert (d.words_removed, d.words_added) == (4, 5)


def test_long_unchanged_runs_fold():
    old = "\n".join(f"line {i}" for i in range(40))
    new = old.replace("line 20", "line twenty")
    d = diff(old, new)
    gaps = [r.count for r in d.rows if isinstance(r, Gap)]
    assert gaps == [20 - textdiff.CONTEXT, 40 - 21 - textdiff.CONTEXT]
    shown = [r for r in d.rows if not isinstance(r, Gap)]
    assert len(shown) == 2 * textdiff.CONTEXT + 2


def test_from_nothing_and_html_escaping():
    d = diff("", "<b>bold</b> & more")
    assert [r.kind for r in d.rows] == ["add"]
    out = to_html(d, "Nothing earlier kept", "Today 10:00", ("Old", "New <title>"))
    assert "<b>" not in out and "&lt;b&gt;" in out and "New &lt;title&gt;" in out
    assert "+4 words" in out


def test_highlight_excludes_edge_spaces():
    _, new = word_diff("into the valley.", "into the quiet valley.")
    assert [t for t, c in new if c] == ["quiet"]
    assert "".join(t for t, _c in new) == "into the quiet valley."
