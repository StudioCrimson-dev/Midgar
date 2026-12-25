"""The chapter editor: Markdown source with highlighting, live preview, pictures."""

from __future__ import annotations

import re
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GtkSource", "5")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, GtkSource  # noqa: E402

from .goal_dialog import goal  # noqa: E402
from .history_dialog import HistoryDialog, when  # noqa: E402
from .images import prepare_image  # noqa: E402
from .reader import ReaderView  # noqa: E402
from .store import image_refs, word_count  # noqa: E402
from . import attachments  # noqa: E402
from .ui import ATTACH_FILTER, add_controller, follow_style, pick_files, plural, read_file, shortcut  # noqa: E402

# Crash recovery: unsaved text is copied to a draft once typing pauses this
# long, or at least this often while it doesn't (seconds).
DRAFT_PAUSE = 2
DRAFT_MAX_WAIT = 10


class EditorPage(Adw.NavigationPage):
    def __init__(self, win, book_id: str, chapter_id: str | None):
        super().__init__(title="Editor", tag="editor", can_pop=False)
        self.win, self.store = win, win.store
        self.book_id, self.chapter_id = book_id, chapter_id
        self.session_images: set[str] = set()
        self.dirty = False
        self._restored = False      # an older version was restored and not yet saved
        self._loading = True
        self._closing = False       # leaving, or asking whether to
        self._left = False          # gone for good: nothing may be saved any more
        self._placeholder = False   # the chapter exists only to hold a draft; never saved or named
        self._recovered = False     # started from a draft left by a crash, not yet saved
        self._draft_timer = 0
        self._last_change = self._first_change = 0.0
        self._draft_failed = False
        self.book = self.store.get_book(book_id)
        chapter = self.store.get_chapter(chapter_id) if chapter_id else None
        draft = self.store.get_draft(chapter_id) if chapter_id else None
        source = draft or chapter       # unsaved text left by a crash wins over the saved chapter
        self._saved_words = word_count(chapter.content) if chapter else 0     # for the writing goal
        self._today = self.store.words_written(1)[0][1]
        self._goal = goal(self.store)
        self._status_timer = 0

        # ── header ──
        header = Adw.HeaderBar(show_back_button=False)
        back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Close Editor (Esc)",
                          focus_on_click=False)     # leaving the title would save a new chapter
        back.connect("clicked", lambda *_a: self.request_close())
        header.pack_start(back)

        self.view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.view_stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        self.save_btn = Gtk.Button(label="Save", tooltip_text="Save Chapter (Ctrl+S)")
        self.save_btn.add_css_class("suggested-action")
        self.save_btn.connect("clicked", lambda *_a: self.save())
        header.pack_end(self.save_btn)

        opts = Gio.Menu()
        s = Gio.Menu()
        s.append("Information Chapter", "editor.info")
        s.append("Monospace Font", "editor.mono")
        opts.append_section(None, s)
        s = Gio.Menu()
        s.append("Version History…", "editor.history")
        opts.append_section(None, s)
        header.pack_end(Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=opts,
                                       tooltip_text="Editor Options"))

        # ── write tab ──
        self.title_entry = Gtk.Text(placeholder_text="Chapter title", hexpand=True)
        self.title_entry.add_css_class("editor-title")
        self.title_entry.set_text(source.title if source else "")
        self.title_entry.connect("changed", lambda *_a: self._mark_dirty())
        self.title_entry.connect("activate", lambda *_a: self.view.grab_focus())
        title_focus = Gtk.EventControllerFocus()
        title_focus.connect("leave", lambda *_a: GLib.idle_add(self._title_written))
        add_controller(self.title_entry, title_focus)

        self.buffer = GtkSource.Buffer()
        lang = GtkSource.LanguageManager.get_default().get_language("markdown")
        if lang:
            self.buffer.set_language(lang)
        self.buffer.set_highlight_matching_brackets(False)
        self._sync_scheme()
        follow_style(self.view_stack, self._sync_scheme)
        self.buffer.set_text(source.content if source else "")
        self.buffer.set_modified(False)
        self.buffer.connect("changed", lambda *_a: self._mark_dirty())

        self.view = GtkSource.View(buffer=self.buffer, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                   top_margin=12, bottom_margin=160, left_margin=4, right_margin=4,
                                   pixels_below_lines=2, pixels_inside_wrap=1, auto_indent=True,
                                   insert_spaces_instead_of_tabs=True, tab_width=4,
                                   smart_home_end=GtkSource.SmartHomeEndType.BEFORE, vexpand=True)
        self.view.add_css_class("writing")
        self.mono = (self.store.get_setting("editor.mono", "0") == "1")
        if self.mono:
            self.view.add_css_class("monospace")
        self.view.connect("paste-clipboard", self._on_paste)
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop_files)
        add_controller(self.view, drop)

        title_clamp = Adw.Clamp(maximum_size=780, tightening_threshold=600,
                                child=self.title_entry, margin_top=22, margin_start=24, margin_end=24)
        self.info_check = Gtk.CheckButton(label="Information chapter",
                                          tooltip_text="Notes, glossaries, worldbuilding — listed and counted "
                                                       "separately from story chapters")
        self.info_check.set_active(bool(source and source.is_info))
        self.info_check.connect("toggled", lambda *_a: self._mark_dirty())
        info_clamp = Adw.Clamp(maximum_size=780, tightening_threshold=600, child=self.info_check,
                               margin_start=20, margin_end=24, margin_bottom=4)
        text_clamp = Adw.ClampScrollable(maximum_size=780, tightening_threshold=600, child=self.view)
        scroller = Gtk.ScrolledWindow(child=text_clamp, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroller.set_margin_start(20)
        scroller.set_margin_end(20)

        write = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        write.append(title_clamp)
        write.append(info_clamp)
        write.append(self._format_bar())
        write.append(Gtk.Separator())
        write.append(scroller)
        page = self.view_stack.add_titled_with_icon(write, "write", "Write", "document-edit-symbolic")
        page.set_use_underline(False)

        # ── preview tab ──
        self.preview = ReaderView(self.store)
        self.view_stack.add_titled_with_icon(self.preview, "preview", "Preview", "x-office-document-symbolic")
        self.view_stack.connect("notify::visible-child-name", self._on_tab)

        # ── status bar ──
        status = Gtk.Box(spacing=12)
        status.add_css_class("status-bar")
        self.state_label = Gtk.Label(xalign=0, hexpand=True)
        self.state_label.add_css_class("dim-label")
        self.count_label = Gtk.Label(xalign=1)
        self.count_label.add_css_class("dim-label")
        self.count_label.add_css_class("numeric")
        self.goal_box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER,
                                tooltip_text="Today's writing goal — set it in the main menu (Writing Goal…)")
        self.goal_label = Gtk.Label()
        self.goal_label.add_css_class("dim-label")
        self.goal_label.add_css_class("numeric")
        self.goal_bar = Gtk.LevelBar(min_value=0, max_value=1, valign=Gtk.Align.CENTER)
        self.goal_bar.add_css_class("goal-bar")
        self.goal_bar.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_LOW)
        self.goal_bar.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_HIGH)
        self.goal_bar.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_FULL)
        self.goal_box.append(self.goal_bar)
        self.goal_box.append(self.goal_label)
        status.append(self.state_label)
        status.append(self.goal_box)
        status.append(self.count_label)

        tv = Adw.ToolbarView(content=self.view_stack, bottom_bar_style=Adw.ToolbarStyle.RAISED)
        tv.add_top_bar(header)
        tv.add_bottom_bar(status)
        self.set_child(tv)

        # ── actions & shortcuts ──
        group = Gio.SimpleActionGroup()
        info = Gio.SimpleAction.new_stateful("info", None, GLib.Variant.new_boolean(self.info_check.get_active()))
        info.connect("activate", lambda a, _p: self.info_check.set_active(not self.info_check.get_active()))
        self.info_check.connect("toggled", lambda c: info.set_state(GLib.Variant.new_boolean(c.get_active())))
        group.add_action(info)
        mono = Gio.SimpleAction.new_stateful("mono", None, GLib.Variant.new_boolean(self.mono))
        mono.connect("activate", self._toggle_mono)
        group.add_action(mono)
        self.history_action = Gio.SimpleAction(name="history", enabled=chapter is not None)
        self.history_action.connect("activate", lambda *_a: self.show_history())
        group.add_action(self.history_action)
        self.insert_action_group("editor", group)

        shortcut(self, "<Control>s", self.save)
        shortcut(self, "Escape", self.request_close)
        shortcut(self, "<Control>w", self.request_close)
        shortcut(self, "<Control>b", lambda: self.wrap("**", "**", "bold text"))
        shortcut(self, "<Control>i", lambda: self.wrap("*", "*", "italic text"))
        shortcut(self, "<Control>k", self.insert_link)
        shortcut(self, "<Control><Shift>i", self.pick_images)
        shortcut(self, "<Control>p", lambda: self.view_stack.set_visible_child_name(
            "write" if self.view_stack.get_visible_child_name() == "preview" else "preview"))

        self._loading = False
        if draft:
            self._placeholder, self._recovered, self.dirty = draft.placeholder, True, True
            self._hold_images(draft.content)
            self.win.toast(f"Recovered unsaved changes from {when(draft.saved_at)} — save to keep them", timeout=6)
        self._update_status()
        self._update_title()
        GLib.idle_add(self._initial_focus, chapter is None)

    def teardown(self):
        """Called once the editor has been closed (see ui.release_when_gone)."""
        self._stop_draft_timer()
        if self._status_timer:
            GLib.source_remove(self._status_timer)
            self._status_timer = 0
        self.preview.teardown()

    def _initial_focus(self, new: bool):
        if new:
            self.title_entry.grab_focus()
        else:
            self.view.grab_focus()
            self.buffer.place_cursor(self.buffer.get_start_iter())
        self.title_entry.select_region(0, 0)
        return False

    # ── toolbar ──────────────────────────────────────────────
    def _format_bar(self) -> Gtk.Widget:
        bar = Gtk.Box(spacing=2)
        bar.add_css_class("format-bar")

        def btn(icon=None, label=None, tip="", cb=None, css=None):
            b = Gtk.Button(icon_name=icon) if icon else Gtk.Button(label=label)
            b.set_tooltip_text(tip)
            b.add_css_class("flat")
            if css:
                b.add_css_class(css)
            b.set_focus_on_click(False)
            b.connect("clicked", lambda *_a: cb())
            bar.append(b)

        def sep():
            s = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL, margin_start=6, margin_end=6,
                              margin_top=6, margin_bottom=6)
            bar.append(s)

        btn(label="H1", tip="Heading", cb=lambda: self.line_prefix("# "), css="heading-btn")
        btn(label="H2", tip="Subheading", cb=lambda: self.line_prefix("## "), css="heading-btn")
        sep()
        btn("format-text-bold-symbolic", tip="Bold (Ctrl+B)", cb=lambda: self.wrap("**", "**", "bold text"))
        btn("format-text-italic-symbolic", tip="Italic (Ctrl+I)", cb=lambda: self.wrap("*", "*", "italic text"))
        btn("format-text-strikethrough-symbolic", tip="Strikethrough", cb=lambda: self.wrap("~~", "~~", "text"))
        sep()
        btn("format-indent-more-symbolic", tip="Quote", cb=lambda: self.line_prefix("> "))
        btn("view-list-bullet-symbolic", tip="Bulleted List", cb=lambda: self.line_prefix("- "))
        btn("view-list-ordered-symbolic", tip="Numbered List", cb=lambda: self.line_prefix("1. "))
        btn(label="—", tip="Scene Break", cb=lambda: self.insert_block("---"))
        sep()
        btn("insert-link-symbolic", tip="Link (Ctrl+K)", cb=self.insert_link)
        btn("insert-image-symbolic", tip="Insert Pictures or PDFs (Ctrl+Shift+I) — you can also paste or drop them",
            cb=self.pick_images)
        clamp = Adw.Clamp(maximum_size=780, tightening_threshold=600, child=bar, margin_start=16, margin_end=20)
        return clamp

    # ── state ────────────────────────────────────────────────
    def _sync_scheme(self):
        sm = GtkSource.StyleSchemeManager.get_default()
        scheme = sm.get_scheme("Adwaita-dark" if Adw.StyleManager.get_default().get_dark() else "Adwaita")
        if scheme:
            self.buffer.set_style_scheme(scheme)

    def _toggle_mono(self, action, _p):
        self.mono = not self.mono
        action.set_state(GLib.Variant.new_boolean(self.mono))
        (self.view.add_css_class if self.mono else self.view.remove_css_class)("monospace")
        self.store.set_setting("editor.mono", "1" if self.mono else "0")

    def _mark_dirty(self):
        if self._loading:
            return
        if not self.dirty:
            self.dirty = True
            self._update_title()
            self._update_status()
        else:
            self._schedule_status()
        self._last_change = time.monotonic()
        if not self._draft_timer:
            self._first_change = self._last_change
            self._draft_timer = GLib.timeout_add(500, self._draft_tick)

    # ── crash recovery ───────────────────────────────────────
    def _draft_tick(self) -> bool:
        now = time.monotonic()
        if now - self._last_change < DRAFT_PAUSE and now - self._first_change < DRAFT_MAX_WAIT:
            return True
        self._draft_timer = 0
        self._keep_draft()
        return False

    def _stop_draft_timer(self):
        if self._draft_timer:
            GLib.source_remove(self._draft_timer)
            self._draft_timer = 0

    def _keep_draft(self):
        """Copy the unsaved text to the library's drafts, where it survives a crash."""
        if not self.dirty:
            return
        title, content, is_info = self.title_entry.get_text(), self._text(), self.info_check.get_active()
        try:
            if not self.chapter_id:
                if not content.strip():
                    return              # a title alone is saved as soon as it is written
                # text before a title: give the draft an (empty) chapter to belong to
                self.chapter_id = self.store.create_chapter(self.book_id, "", "", is_info).id
                self._placeholder = True
            self.store.save_draft(self.chapter_id, title, content, is_info, self._placeholder)
            self._draft_failed = False
        except Exception as err:  # noqa: BLE001 — keep writing; a normal save may still work
            if not self._draft_failed:
                self._draft_failed = True
                self.win.toast(f"Couldn't keep a recovery copy: {err}")

    def _title_written(self) -> bool:
        """A new chapter is saved as soon as its title is written, so it exists in the library."""
        new = not self.chapter_id or (self._placeholder and not self._recovered)
        title = self.title_entry.get_text().strip()
        # focus also "leaves" when the whole window loses it; the title isn't finished then
        if new and title and not self._closing and self.win.get_focus() is not self.title_entry:
            if self.save(quiet=True):
                self.win.toast(f"Chapter “{title}” created")
        return False

    def refresh_goal(self):
        self._today = self.store.words_written(1)[0][1]
        self._goal = goal(self.store)
        self._update_status()

    def _celebrate(self):
        """A toast the first time today's goal is reached."""
        before, self._today = self._today, self.store.words_written(1)[0][1]
        g = self._goal
        day = str(self.store.words_written(1)[0][0])
        if g and before < g <= self._today and self.store.get_setting("goal.reached") != day:
            self.store.set_setting("goal.reached", day)
            self.win.toast(f"Daily goal reached — {self._today:,} words today", timeout=5)

    def _hold_images(self, content: str):
        """Keep the pictures in ``content`` for this session, even if nothing saved refers to them."""
        refs = image_refs(content)
        self.store.pending |= refs
        self.session_images |= refs

    def _update_title(self):
        name = self.title_entry.get_text().strip() or ("New Chapter" if not self.chapter_id else "Untitled Chapter")
        self.set_title(("• " if self.dirty else "") + name)

    def _text(self) -> str:
        return self.buffer.get_text(self.buffer.get_start_iter(), self.buffer.get_end_iter(), True)

    def _schedule_status(self):
        """Counting words means reading the whole chapter: while typing, do it once a pause comes."""
        if self._status_timer:
            GLib.source_remove(self._status_timer)
        self._status_timer = GLib.timeout_add(150, self._status_due)

    def _status_due(self) -> bool:
        self._status_timer = 0
        self._update_status()
        return False

    def _update_status(self):
        if self._status_timer:
            GLib.source_remove(self._status_timer)
            self._status_timer = 0
        text = self._text()
        words = word_count(text)
        self.count_label.set_label(f"{plural(words, 'word')}  ·  {plural(len(text), 'character')}")
        g = self._goal
        self.goal_box.set_visible(g > 0)
        if g:
            today = self._today + (0 if self._restored else max(0, words - self._saved_words))
            self.goal_label.set_label(f"{today:,} / {g:,} today")
            self.goal_bar.set_value(min(1.0, today / g))
            (self.goal_box.add_css_class if today >= g else self.goal_box.remove_css_class)("goal-met")
        if self.dirty:
            self.state_label.set_markup('<span weight="bold" foreground="#e5a50a">●</span>  Unsaved changes')
        else:
            self.state_label.set_label(f"{self.book.title}" if self.book else "")

    def _on_tab(self, *_a):
        if self.view_stack.get_visible_child_name() == "preview":
            title = self.title_entry.get_text().strip() or "Untitled Chapter"
            self.preview.show("Information" if self.info_check.get_active() else "Preview", title, self._text())

    # ── text helpers ─────────────────────────────────────────
    def wrap(self, before: str, after: str, placeholder: str):
        buf = self.buffer
        if buf.get_has_selection():
            start, end = buf.get_selection_bounds()
            text = buf.get_text(start, end, True)
            buf.begin_user_action()
            buf.delete(start, end)
            buf.insert(start, before + text + after)
            buf.end_user_action()
        else:
            buf.begin_user_action()
            buf.insert_at_cursor(before + placeholder + after)
            buf.end_user_action()
            it = buf.get_iter_at_mark(buf.get_insert())
            end = it.copy()
            end.backward_chars(len(after))
            start = end.copy()
            start.backward_chars(len(placeholder))
            buf.select_range(start, end)
        self.view.grab_focus()

    def line_prefix(self, prefix: str):
        buf = self.buffer
        if buf.get_has_selection():
            start, end = buf.get_selection_bounds()
        else:
            start = end = buf.get_iter_at_mark(buf.get_insert())
        first, last = start.get_line(), end.get_line()
        if last > first and end.starts_line():
            last -= 1                   # a selection ending at a line's start doesn't include it
        buf.begin_user_action()
        for line in range(first, last + 1):
            _ok, it = buf.get_iter_at_line(line)
            line_end = it.copy()
            if not line_end.ends_line():
                line_end.forward_to_line_end()
            current = buf.get_text(it, line_end, True)
            stripped = re.sub(r"^(#{1,6} |> |- |\d+\. )", "", current)
            if current.startswith(prefix):
                new = current[len(prefix):]
            else:
                new = prefix + stripped
            buf.delete(it, line_end)
            buf.insert(it, new)
        buf.end_user_action()
        self.view.grab_focus()

    def insert_block(self, text: str):
        buf = self.buffer
        it = buf.get_iter_at_mark(buf.get_insert())
        lead = "" if it.starts_line() else "\n"
        buf.begin_user_action()
        buf.insert_at_cursor(f"{lead}\n{text}\n\n")
        buf.end_user_action()
        self.view.grab_focus()

    def insert_link(self):
        buf = self.buffer
        if buf.get_has_selection():
            start, end = buf.get_selection_bounds()
            label = buf.get_text(start, end, True)
            buf.begin_user_action()
            buf.delete(start, end)
            buf.insert(start, f"[{label}](https://)")
            buf.end_user_action()
            it = buf.get_iter_at_mark(buf.get_insert())
            it.backward_char()
            s = it.copy()
            s.backward_chars(len("https://"))
            buf.select_range(s, it)
        else:
            self.wrap("[", "](https://)", "link text")
        self.view.grab_focus()

    # ── pictures ─────────────────────────────────────────────
    def _insert_images(self, items: list[tuple[str, bytes]]):
        refs, failed = [], 0
        for name, data in items:
            if attachments.is_pdf(data):          # PDFs are kept exactly as they are
                blob, mime = data, attachments.PDF_MIME
            else:
                try:
                    blob, mime = prepare_image(data, name)
                except ValueError:
                    failed += 1
                    continue
            iid = self.store.add_image(mime, blob)
            self.session_images.add(iid)
            alt = re.sub(r"\.[^.]+$", "", name).replace("_", " ").replace("-", " ").strip()
            alt = "" if alt.lower() in ("image", "pasted", "") else alt
            refs.append(f"![{alt}](img:{iid})")
        if refs:
            buf = self.buffer
            it = buf.get_iter_at_mark(buf.get_insert())
            lead = "" if it.starts_line() else "\n"
            buf.begin_user_action()
            buf.insert_at_cursor(lead + "\n\n".join(refs) + "\n")
            buf.end_user_action()
            self._keep_draft()          # right away: pictures nothing refers to are removed at startup
        if failed:
            self.win.toast(f"{plural(failed, 'file')} couldn't be read as a picture or PDF")

    def pick_images(self):
        pick_files(self.win, "Insert Pictures or PDFs", ATTACH_FILTER,
                   lambda files: self._insert_images([read_file(f) for f in files]))

    def _on_paste(self, view):
        clip = view.get_clipboard()
        formats = clip.get_formats()
        if formats.contain_gtype(Gdk.Texture.__gtype__) and not formats.contain_gtype(GObject.TYPE_STRING):
            view.stop_emission_by_name("paste-clipboard")

            def done(c, res):
                try:
                    tex = c.read_texture_finish(res)
                except GLib.Error:
                    return
                if tex:
                    self._insert_images([("pasted.png", bytes(tex.save_to_png_bytes().get_data()))])

            clip.read_texture_async(None, done)
        elif formats.contain_gtype(Gdk.FileList.__gtype__):
            view.stop_emission_by_name("paste-clipboard")

            def got(c, res):
                try:
                    value = c.read_value_finish(res)
                except GLib.Error:
                    return
                self._insert_images([read_file(f) for f in value.get_files()])

            clip.read_value_async(Gdk.FileList, GLib.PRIORITY_DEFAULT, None, got)

    def _on_drop_files(self, _target, value, _x, _y):
        files = value.get_files() if value else []
        if not files:
            return False
        self._insert_images([read_file(f) for f in files])
        return True

    # ── history ──────────────────────────────────────────────
    def show_history(self):
        if not self.chapter_id:
            return
        HistoryDialog(self.store, self.chapter_id, self.title_entry.get_text().strip() or "Untitled Chapter",
                      self._text(), self._restore_revision).present(self)

    def _restore_revision(self, rev):
        """Put an older version in the editor. It is an ordinary (undoable) edit until saved."""
        # keep its pictures alive even if the history is cleared before saving
        self._hold_images(rev.content)
        self.title_entry.set_text(rev.title)
        self.info_check.set_active(rev.is_info)
        buf = self.buffer
        buf.begin_user_action()
        buf.delete(buf.get_start_iter(), buf.get_end_iter())
        buf.insert(buf.get_start_iter(), rev.content)
        buf.end_user_action()
        buf.place_cursor(buf.get_start_iter())
        self._restored = True
        self._mark_dirty()
        self._on_tab()
        self.view.grab_focus()
        self.win.toast(f"Restored the version from {when(rev.saved_at)} — save to keep it", timeout=5)

    # ── save / close ─────────────────────────────────────────
    def save(self, quiet: bool = False) -> bool:
        title = self.title_entry.get_text().strip() or "Untitled Chapter"
        content = self._text()
        is_info = self.info_check.get_active()
        try:
            if self.chapter_id:
                self.store.update_chapter(self.chapter_id, title, content, is_info,
                                          keep_revision=self._restored or self._recovered,
                                          log_words=not self._restored)
            else:
                self.chapter_id = self.store.create_chapter(self.book_id, title, content, is_info,
                                                            log_words=True).id
            self._saved_words = word_count(content)
            self._celebrate()
            self.history_action.set_enabled(True)
            self._restored = self._recovered = self._placeholder = False
            self._stop_draft_timer()
            # anything uploaded but no longer in the text is garbage now
            self.store.discard_pending(self.session_images)
            self.session_images.clear()
        except Exception as err:  # noqa: BLE001
            self.win.toast(f"Couldn't save: {err}")
            return False
        self.dirty = False
        self._update_title()
        self._update_status()
        if not quiet:
            self.win.toast("Chapter saved")
        return True

    def discard(self):
        self._stop_draft_timer()
        if self.chapter_id:
            placeholder = self._placeholder
            self.store.discard_draft(self.chapter_id)
            if placeholder:             # its chapter is gone too
                self.chapter_id, self._placeholder = None, False
        self.store.discard_pending(self.session_images)
        self.session_images.clear()
        self.dirty = False

    def request_close(self, then=None):
        """Leave the editor, asking first if there are unsaved changes."""
        self._closing = True

        def leave():
            self._left = True
            self.win.close_editor(self.chapter_id)
            if then:
                then()

        if not self.dirty:
            self.discard()
            leave()
            return True
        dlg = Adw.AlertDialog(heading="Save Changes?",
                              body="This chapter has unsaved changes. Changes you don't save are lost.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("discard", "Discard")
        dlg.add_response("save", "Save")
        dlg.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("save")
        dlg.set_close_response("cancel")

        def on_response(_d, r):
            if r == "save" and self.save(quiet=True):
                leave()
            elif r == "discard":
                self.discard()
                leave()
            else:                       # cancelled, or the save failed: carry on editing
                self._closing = self._left

        dlg.connect("response", on_response)
        dlg.present(self)
        return True

