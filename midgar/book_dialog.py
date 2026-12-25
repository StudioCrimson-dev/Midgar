"""New / Edit Book dialog."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from .images import prepare_image  # noqa: E402
from .library_page import make_cover  # noqa: E402
from .store import Book, normalize_tags  # noqa: E402
from .ui import IMAGE_FILTER, clear_children, pick_files, read_file, release_when_gone, shortcut  # noqa: E402


class BookDialog(Adw.Dialog):
    def __init__(self, win, book: Book | None, on_saved: Callable[[Book], None]):
        super().__init__(title="Edit Book" if book else "New Book", content_width=600)
        self.win, self.store, self.book, self.on_saved = win, win.store, book, on_saved
        self.cover_id = book.cover_id if book else None
        self.session_images: set[str] = set()
        self.saved = False
        self.tags: list[str] = list(book.tags) if book else []

        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_a: self.close())
        header.pack_start(cancel)
        self.save_btn = Gtk.Button(label="Save" if book else "Create")
        self.save_btn.add_css_class("suggested-action")
        self.save_btn.connect("clicked", lambda *_a: self.save())
        header.pack_end(self.save_btn)

        # cover
        self.cover_btn = Gtk.Button(tooltip_text="Choose a cover picture", valign=Gtk.Align.START)
        self.cover_btn.add_css_class("flat")
        self.cover_btn.add_css_class("cover-picker")
        self.cover_btn.connect("clicked", lambda *_a: self.pick_cover())
        self.remove_btn = Gtk.Button(label="Remove Cover", halign=Gtk.Align.CENTER)
        self.remove_btn.add_css_class("flat")
        self.remove_btn.connect("clicked", lambda *_a: self.set_cover(None))
        change = Gtk.Button(label="Choose Cover…", halign=Gtk.Align.CENTER)
        change.connect("clicked", lambda *_a: self.pick_cover())
        cover_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        cover_col.append(self.cover_btn)
        cover_col.append(change)
        cover_col.append(self.remove_btn)

        # fields
        group = Adw.PreferencesGroup()
        self.title_row = Adw.EntryRow(title="Title")
        self.title_row.set_text(book.title if book else "")
        self.title_row.connect("entry-activated", lambda *_a: self.save())
        self.title_row.connect("changed", lambda *_a: self._validate())
        group.add(self.title_row)
        self.completed_check = Gtk.CheckButton(active=bool(book and book.completed), valign=Gtk.Align.CENTER)
        completed_row = Adw.ActionRow(title="Completed", subtitle="Marks the book with a green tick",
                                      activatable_widget=self.completed_check)
        completed_row.add_prefix(self.completed_check)
        group.add(completed_row)

        # tags
        tags_group = Adw.PreferencesGroup(title="Tags", description="Your own labels — filter the library by them")
        self.tag_entry = Adw.EntryRow(title="Add a tag", show_apply_button=True)
        self.tag_entry.connect("entry-activated", lambda *_a: self._add_from_entry())
        self.tag_entry.connect("apply", lambda *_a: self._add_from_entry())
        tags_group.add(self.tag_entry)
        self.tag_flow = self._chip_flow()
        self.suggest_label = Gtk.Label(label="Tags you've used", xalign=0, margin_top=4)
        self.suggest_label.add_css_class("dim-label")
        self.suggest_label.add_css_class("caption")
        self.suggest_flow = self._chip_flow()
        tags_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        tags_box.append(tags_group)
        tags_box.append(self.tag_flow)
        tags_box.append(self.suggest_label)
        tags_box.append(self.suggest_flow)
        self.all_tags = self.store.list_tags()

        desc_group = Adw.PreferencesGroup(title="Description", description="Optional — shown in the book's sidebar")
        self.desc = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=10, bottom_margin=10,
                                 left_margin=12, right_margin=12, accepts_tab=False)
        self.desc.get_buffer().set_text(book.description if book else "")
        frame = Gtk.ScrolledWindow(child=self.desc, min_content_height=130, max_content_height=220,
                                   propagate_natural_height=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        frame.add_css_class("card")
        frame.set_overflow(Gtk.Overflow.HIDDEN)
        desc_group.add(frame)

        fields = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, hexpand=True)
        fields.append(group)
        fields.append(tags_box)
        fields.append(desc_group)

        body = Gtk.Box(spacing=24, margin_top=12, margin_bottom=24, margin_start=24, margin_end=24)
        body.append(cover_col)
        body.append(fields)

        scroller = Gtk.ScrolledWindow(child=body, propagate_natural_height=True,
                                      hscrollbar_policy=Gtk.PolicyType.NEVER)
        tv = Adw.ToolbarView(content=scroller)
        tv.add_top_bar(header)
        self.set_child(tv)
        self.set_default_widget(self.save_btn)
        self.set_focus(self.title_row)
        shortcut(self, "<Control>Return", self.save)
        self._refresh_cover()
        self._refresh_tags()
        self._validate()
        self.connect("closed", self._on_closed)

    # ── tags ────────────────────────────────────────────────
    @staticmethod
    def _chip_flow() -> Gtk.FlowBox:
        return Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=6, row_spacing=6,
                           max_children_per_line=20, homogeneous=False, valign=Gtk.Align.START)

    def _add_from_entry(self):
        # commas separate several tags typed at once
        self.add_tags(self.tag_entry.get_text().split(","))
        self.tag_entry.set_text("")

    def add_tags(self, tags):
        self.tags = normalize_tags([*self.tags, *tags])
        self._refresh_tags()

    def remove_tag(self, tag: str):
        self.tags = [t for t in self.tags if t != tag]
        self._refresh_tags()

    def _refresh_tags(self):
        clear_children(self.tag_flow)
        for t in self.tags:
            chip = Gtk.Box(spacing=2, halign=Gtk.Align.START)
            chip.add_css_class("tag-chip")
            chip.append(Gtk.Label(label=t))
            rm = Gtk.Button(icon_name="window-close-symbolic", tooltip_text=f"Remove “{t}”",
                            valign=Gtk.Align.CENTER)
            rm.add_css_class("flat")
            rm.add_css_class("circular")
            rm.connect("clicked", lambda _b, t=t: self.remove_tag(t))
            chip.append(rm)
            self.tag_flow.append(chip)
        self.tag_flow.set_visible(bool(self.tags))

        have = {t.casefold() for t in self.tags}
        unused = [t for t in self.all_tags if t.casefold() not in have]
        clear_children(self.suggest_flow)
        for t in unused:
            btn = Gtk.Button(label=t, tooltip_text=f"Add “{t}”", halign=Gtk.Align.START)
            btn.add_css_class("tag-suggestion")
            btn.connect("clicked", lambda _b, t=t: self.add_tags([t]))
            self.suggest_flow.append(btn)
        self.suggest_label.set_visible(bool(unused))
        self.suggest_flow.set_visible(bool(unused))

    def _validate(self):
        self.save_btn.set_sensitive(bool(self.title_row.get_text().strip()))

    def _refresh_cover(self):
        preview = Book("", self.title_row.get_text().strip() or "New Book", "", self.cover_id, 0, 0)
        self.cover_btn.set_child(make_cover(self.win.textures, preview, 132, 198))
        self.remove_btn.set_visible(bool(self.cover_id))

    def set_cover(self, image_id):
        self.cover_id = image_id
        self._refresh_cover()

    def pick_cover(self):
        def chosen(files):
            name, data = read_file(files[0])
            try:
                blob, mime = prepare_image(data, name, max_dim=1200)
            except ValueError:
                self.win.toast("That file couldn't be read as a picture")
                return
            iid = self.store.add_image(mime, blob)
            self.session_images.add(iid)
            self.set_cover(iid)

        pick_files(self.win, "Choose Cover", IMAGE_FILTER, chosen, multiple=False)

    def save(self):
        title = self.title_row.get_text().strip()
        if not title:
            return
        buf = self.desc.get_buffer()
        desc = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        if self.tag_entry.get_text().strip():      # a tag typed but not yet added
            self._add_from_entry()
        if self.book:
            self.store.update_book(self.book.id, title, desc, self.cover_id)
            book_id = self.book.id
        else:
            book_id = self.store.create_book(title, desc, self.cover_id).id
        self.store.set_completed(book_id, self.completed_check.get_active())
        self.store.set_tags(book_id, self.tags)
        book = self.store.get_book(book_id)
        self.saved = True
        self.close()
        self.on_saved(book)

    def _on_closed(self, *_a):
        # release uploads from this session; GC keeps whichever one became the cover
        self.store.discard_pending(self.session_images)
        release_when_gone(self)
