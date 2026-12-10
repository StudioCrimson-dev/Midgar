"""Chapter history: browse earlier saved versions of a chapter and bring one back."""

from __future__ import annotations

import datetime as dt
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from .reader import ReaderView  # noqa: E402
from .store import Revision, word_count  # noqa: E402
from .ui import confirm, plural  # noqa: E402


def when(ts: float, now: dt.datetime | None = None) -> str:
    """'Today 14:03', 'Yesterday 09:12', 'Mon 3 Mar 14:03' or '3 Mar 2025 14:03'."""
    t = dt.datetime.fromtimestamp(ts)
    now = now or dt.datetime.now()
    clock = t.strftime("%H:%M")
    days = (now.date() - t.date()).days
    if days == 0:
        return f"Today {clock}"
    if days == 1:
        return f"Yesterday {clock}"
    if 1 < days < 7:
        return f"{t.strftime('%a')} {t.day} {t.strftime('%b')} {clock}"
    if t.year == now.year:
        return f"{t.day} {t.strftime('%b')} {clock}"
    return f"{t.day} {t.strftime('%b %Y')} {clock}"


def _delta(words: int, current: int) -> str:
    d = words - current
    if d == 0:
        return "same length as now"
    return f"{'+' if d > 0 else '−'}{plural(abs(d), 'word')} vs. now"


class HistoryDialog(Adw.Dialog):
    """Lists ``chapter_id``'s revisions; ``on_restore(revision)`` is called for the one chosen."""

    def __init__(self, store, chapter_id: str, current_title: str, current_text: str,
                 on_restore: Callable[[Revision], None]):
        super().__init__(title="Version History", content_width=940, content_height=660)
        self.set_size_request(360, 320)       # needed for the narrow-width breakpoint
        self.store, self.chapter_id, self.on_restore = store, chapter_id, on_restore
        self.current_title = current_title
        self.current_words = word_count(current_text)
        self.revisions: list[Revision] = []
        self.selected: Revision | None = None

        # ── sidebar: the list of versions ──
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.list.add_css_class("navigation-sidebar")
        self.list.connect("row-selected", self._on_selected)
        self.list.connect("row-activated", lambda *_a: self.split.set_show_content(True))
        empty = Adw.StatusPage(icon_name="document-open-recent-symbolic", title="No Earlier Versions",
                               description="When you save, Midgar keeps the text you replaced — at most "
                                           "one version every ten minutes, plus one before any big change.")
        empty.add_css_class("compact")
        self.list_stack = Gtk.Stack()
        self.list_stack.add_named(Gtk.ScrolledWindow(child=self.list, vexpand=True,
                                                     hscrollbar_policy=Gtk.PolicyType.NEVER), "list")
        self.list_stack.add_named(empty, "empty")

        self.clear_btn = Gtk.Button(label="Clear History…", margin_start=12, margin_end=12,
                                    margin_top=8, margin_bottom=10,
                                    tooltip_text="Delete every earlier version of this chapter")
        self.clear_btn.add_css_class("destructive-action")
        self.clear_btn.connect("clicked", lambda *_a: self._clear())
        side = Adw.ToolbarView(content=self.list_stack)
        side.add_top_bar(Adw.HeaderBar(show_end_title_buttons=False))
        side.add_bottom_bar(self.clear_btn)

        # ── content: the selected version, typeset ──
        self.preview = ReaderView(store)
        self.restore_btn = Gtk.Button(label="Restore", sensitive=False,
                                      tooltip_text="Put this version in the editor (save to keep it)")
        self.restore_btn.add_css_class("suggested-action")
        self.restore_btn.connect("clicked", lambda *_a: self._restore())
        self.content_title = Adw.WindowTitle(title="Preview")
        header = Adw.HeaderBar(title_widget=self.content_title)
        header.pack_start(self.restore_btn)
        self.content_stack = Gtk.Stack()
        self.content_stack.add_named(self.preview, "preview")
        self.content_stack.add_named(Adw.StatusPage(icon_name="document-open-recent-symbolic",
                                                    title="Nothing to Show"), "none")
        content = Adw.ToolbarView(content=self.content_stack)
        content.add_top_bar(header)

        self.split = Adw.NavigationSplitView(
            sidebar=Adw.NavigationPage(child=side, title="Versions"),
            content=Adw.NavigationPage(child=content, title="Preview"),
            min_sidebar_width=240, max_sidebar_width=320)
        self.set_child(self.split)
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 640sp"))
        bp.add_setter(self.split, "collapsed", True)
        self.add_breakpoint(bp)

        self._reload()

    def _reload(self):
        self.revisions = self.store.list_revisions(self.chapter_id)
        self.list.remove_all()
        for rev in self.revisions:
            words = word_count(rev.content)
            sub = f"{plural(words, 'word')} · {_delta(words, self.current_words)}"
            if rev.title != self.current_title:
                sub = f"“{rev.title}” · " + sub
            row = Adw.ActionRow(title=when(rev.saved_at), subtitle=sub, activatable=True,
                                subtitle_lines=2)
            row.revision = rev
            self.list.append(row)
        has = bool(self.revisions)
        self.list_stack.set_visible_child_name("list" if has else "empty")
        self.clear_btn.set_sensitive(has)
        if has:
            self.list.select_row(self.list.get_row_at_index(0))
        else:
            self._on_selected(self.list, None)

    def _on_selected(self, _list, row):
        self.selected = row.revision if row else None
        self.restore_btn.set_sensitive(self.selected is not None)
        if self.selected is None:
            self.content_title.set_title("Preview")
            self.content_title.set_subtitle("")
            self.content_stack.set_visible_child_name("none")
            return
        rev = self.selected
        self.content_title.set_title(when(rev.saved_at))
        self.content_title.set_subtitle(rev.title)
        self.preview.show("Saved " + when(rev.saved_at), rev.title, rev.content)
        self.content_stack.set_visible_child_name("preview")

    def _restore(self):
        if self.selected is not None:
            rev = self.selected
            self.close()
            self.on_restore(rev)

    def _clear(self):
        def go():
            self.store.clear_revisions(self.chapter_id)
            self._reload()

        confirm(self, "Clear History?",
                "Every earlier version of this chapter will be deleted permanently. "
                "The chapter itself is not changed.", "Clear History", go)
