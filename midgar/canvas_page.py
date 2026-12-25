"""Canvases: a grid of your canvases (like the library's books) and the board for one canvas."""

from __future__ import annotations

import datetime as dt
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import paths  # noqa: E402
from .canvas_backup import EXTENSION, CanvasBackupError, existing, export_canvases, read_backup, restore_canvases  # noqa: E402
from .canvas_view import CanvasView, draw_thumbnail, _accent  # noqa: E402
from .images import prepare_image  # noqa: E402
from .store import word_count  # noqa: E402
from .transfer import safe_name  # noqa: E402
from .ui import (CANVAS_BACKUP_FILTER, IMAGE_FILTER, add_controller, clear_children, confirm,  # noqa: E402
                 pick_files, pick_save, plural, read_file, release_when_gone, shortcut)

THUMB_W, THUMB_H = 236, 160
CHAPTER_W, CHAPTER_H = 260, 180


def edited(ts: float) -> str:
    t = dt.datetime.fromtimestamp(ts)
    days = (dt.date.today() - t.date()).days
    if days == 0:
        return f"edited today {t:%H:%M}"
    if days == 1:
        return "edited yesterday"
    return f"edited {t.day} {t:%b}" + ("" if t.year == dt.date.today().year else f" {t.year}")


def canvases_label(n: int) -> str:
    return "1 canvas" if n == 1 else f"{n} canvases"


def back_up(win, canvas_ids: list[str] | None, name: str):
    """Ask where to save a canvas backup (all canvases, or ``canvas_ids``), then write it."""
    stamp = dt.date.today().isoformat()

    def chosen(f: Gio.File):
        try:
            n = export_canvases(win.store, f.get_path(), canvas_ids)
        except Exception as err:  # noqa: BLE001
            win.toast(f"Backup failed: {err}")
            return
        win.toast(f"{canvases_label(n).capitalize()} backed up to {f.get_basename()}")

    if not win.store.list_canvases():
        win.toast("There are no canvases to back up yet")
        return
    pick_save(win, "Back Up Canvases" if canvas_ids is None else "Back Up Canvas",
              f"{safe_name(name, 'Canvases')} {stamp}{EXTENSION}", CANVAS_BACKUP_FILTER, chosen)


def ask_name(parent: Gtk.Widget, heading: str, initial: str, action: str, done: Callable[[str], None]):
    """A small dialog asking for a name."""
    dlg = Adw.AlertDialog(heading=heading)
    entry = Gtk.Entry(text=initial, placeholder_text="Name", activates_default=True)
    dlg.set_extra_child(entry)
    dlg.add_response("cancel", "Cancel")
    dlg.add_response("ok", action)
    dlg.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("ok")
    dlg.set_close_response("cancel")
    dlg.connect("response", lambda _d, r: done(entry.get_text()) if r == "ok" else None)
    dlg.present(parent)
    entry.grab_focus()


# ── the canvases grid ──────────────────────────────────────────
class CanvasTile(Gtk.Box):
    def __init__(self, page: "CanvasesPage", canvas):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.page, self.canvas = page, canvas
        self.add_css_class("book-card")
        store = page.store
        cards, links = store.list_cards(canvas.id), store.list_links(canvas.id)

        thumb = Gtk.DrawingArea(content_width=THUMB_W, content_height=THUMB_H)
        thumb.set_draw_func(lambda area, ctx, w, h: draw_thumbnail(ctx, w, h, cards, links,
                                                                   area.get_color(), _accent()))
        frame = Gtk.Overlay(child=thumb, halign=Gtk.Align.CENTER)
        frame.add_css_class("canvas-thumb")
        frame.set_overflow(Gtk.Overflow.HIDDEN)
        if not cards:
            empty = Gtk.Label(label="Empty")
            empty.add_css_class("dim-label")
            frame.add_overlay(empty)
        self.append(frame)

        row = Gtk.Box(spacing=4)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        title = Gtk.Label(label=canvas.title, xalign=0, ellipsize=Pango.EllipsizeMode.END,
                          max_width_chars=22, tooltip_text=canvas.title)
        title.add_css_class("card-title")
        meta = Gtk.Label(label=f"{plural(canvas.card_count, 'card')} · {edited(canvas.updated_at)}",
                         xalign=0, ellipsize=Pango.EllipsizeMode.END)
        meta.add_css_class("card-meta")
        meta.add_css_class("dim-label")
        text.append(title)
        text.append(meta)
        row.append(text)

        menu = Gio.Menu()
        s = Gio.Menu()
        s.append("Open", "tile.open")
        s.append("Rename…", "tile.rename")
        s.append("Back Up This Canvas…", "tile.backup")
        menu.append_section(None, s)
        s = Gio.Menu()
        s.append("Delete Canvas…", "tile.delete")
        menu.append_section(None, s)
        btn = Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=menu, valign=Gtk.Align.CENTER,
                             tooltip_text="Canvas options")
        btn.add_css_class("flat")
        btn.add_css_class("circular")
        row.append(btn)
        self.append(row)
        self.set_size_request(THUMB_W + 12, -1)
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.START)

        group = Gio.SimpleActionGroup()
        for name, cb in (("open", lambda: page.win.open_canvas(canvas.id)),
                         ("rename", lambda: page.rename(canvas)),
                         ("backup", lambda: back_up(page.win, [canvas.id], canvas.title)),
                         ("delete", lambda: page.delete(canvas))):
            act = Gio.SimpleAction(name=name)
            act.connect("activate", lambda _a, _p, cb=cb: cb())
            group.add_action(act)
        self.insert_action_group("tile", group)
        self._popover = Gtk.PopoverMenu(menu_model=menu, has_arrow=False)
        self._popover.set_parent(self)
        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", self._on_context)
        add_controller(self, click)

    def _on_context(self, _g, _n, x, y):
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        self._popover.set_pointing_to(rect)
        self._popover.popup()


class CanvasesPage(Adw.NavigationPage):
    def __init__(self, win):
        super().__init__(title="Canvases", tag="canvases")
        self.win, self.store = win, win.store

        header = Adw.HeaderBar()
        self.window_title = Adw.WindowTitle(title="Canvases")
        header.set_title_widget(self.window_title)
        new_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="list-add-symbolic", label="New Canvas"),
                             tooltip_text="New Canvas (Ctrl+N)")
        new_btn.add_css_class("suggested-action")
        new_btn.connect("clicked", lambda *_a: self.new_canvas())
        header.pack_start(new_btn)
        self.backup_content = Adw.ButtonContent(icon_name="document-save-symbolic", label="Back Up")
        backup_btn = Gtk.Button(child=self.backup_content, tooltip_text="Back Up All Canvases… (Ctrl+Shift+B)")
        backup_btn.connect("clicked", lambda *_a: self.backup())
        self.restore_content = Adw.ButtonContent(icon_name="document-revert-symbolic", label="Restore")
        restore_btn = Gtk.Button(child=self.restore_content, tooltip_text="Restore Canvases from a Backup…")
        restore_btn.connect("clicked", lambda *_a: self.restore())
        header.pack_start(backup_btn)
        header.pack_start(restore_btn)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        empty = Adw.StatusPage(icon_name="x-office-drawing-symbolic", title="No Canvases Yet",
                               description="A canvas is an open board for planning: notes, chapters and "
                                           "pictures you can arrange freely and connect with arrows.")
        btn = Gtk.Button(label="New Canvas", halign=Gtk.Align.CENTER)
        btn.add_css_class("pill")
        btn.add_css_class("suggested-action")
        btn.connect("clicked", lambda *_a: self.new_canvas())
        empty.set_child(btn)
        self.stack.add_named(empty, "empty")
        self.flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, column_spacing=18,
                                row_spacing=26, max_children_per_line=10, min_children_per_line=1,
                                valign=Gtk.Align.START, margin_top=24, margin_bottom=36, margin_start=24,
                                margin_end=24, activate_on_single_click=True)
        self.flow.connect("child-activated", lambda _f, child: win.open_canvas(child.get_child().canvas.id))
        self.stack.add_named(Gtk.ScrolledWindow(child=self.flow, hscrollbar_policy=Gtk.PolicyType.NEVER), "grid")

        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(header)
        bp_bin = Adw.BreakpointBin(child=view)
        bp_bin.set_size_request(360, 300)
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 640sp"))
        bp.add_setter(self.backup_content, "label", "")   # icons only when narrow
        bp.add_setter(self.restore_content, "label", "")
        bp_bin.add_breakpoint(bp)
        self.set_child(bp_bin)
        self.connect("showing", lambda *_a: self.reload())

    def teardown(self):
        clear_children(self.flow)

    def reload(self):
        canvases = self.store.list_canvases()
        clear_children(self.flow)
        for c in canvases:
            self.flow.append(CanvasTile(self, c))
        self.stack.set_visible_child_name("grid" if canvases else "empty")
        n = len(canvases)
        self.window_title.set_subtitle(canvases_label(n) if n else "")

    def new_canvas(self):
        def done(name):
            canvas = self.store.create_canvas(name)
            self.reload()
            self.win.open_canvas(canvas.id)

        ask_name(self, "New Canvas", "", "Create", done)

    # ── backup / restore (canvases only; the library backup includes them as well) ──
    def backup(self):
        back_up(self.win, None, "Midgar Canvases")

    def restore(self):
        def chosen(files):
            path = files[0].get_path()
            try:
                backup = read_backup(path)
            except CanvasBackupError as err:
                self.win.toast(str(err))
                return
            if not backup.canvases:
                self.win.toast("That backup has no canvases in it")
                return
            replace = existing(self.store, backup)
            n_new = len(backup.canvases) - len(replace)
            what = [f"This backup has {canvases_label(len(backup.canvases))}."]
            if replace:
                quoted = [f"“{t}”" for t in replace[:3]] + ([f"{len(replace) - 3} more"] if len(replace) > 3 else [])
                names = quoted[0] if len(quoted) == 1 else ", ".join(quoted[:-1]) + " and " + quoted[-1]
                what.append(f"{names} {'is' if len(replace) == 1 else 'are'} already here and will be "
                            "replaced by the backed-up version.")
            if n_new:
                what.append(f"{canvases_label(n_new).capitalize()} will be added.")
            what.append("Other canvases are not changed. A safety backup of your current canvases is "
                        "saved first.")

            def go():
                try:
                    res = restore_canvases(self.store, path, paths.safety_dir())
                except Exception as err:  # noqa: BLE001
                    self.win.toast(f"Restore failed: {err}")
                    return
                self.reload()
                msg = f"Restored {canvases_label(res.added + res.replaced)}"
                if res.unresolved:
                    msg += f" — {res.unresolved} chapter card{'s' if res.unresolved != 1 else ''} " \
                           "show chapters not in this library"
                elif res.safety:
                    msg += f". Your previous canvases were kept as {res.safety.name}"
                self.win.toast(msg, timeout=8)

            confirm(self, "Restore Canvases?", " ".join(what), "Restore", go, destructive=bool(replace))

        pick_files(self.win, "Restore Canvases from Backup", CANVAS_BACKUP_FILTER, chosen, multiple=False)

    def rename(self, canvas):
        ask_name(self, "Rename Canvas", canvas.title, "Rename",
                 lambda name: (self.store.rename_canvas(canvas.id, name), self.reload()))

    def delete(self, canvas, then: Callable[[], None] | None = None):
        def go():
            self.store.delete_canvas(canvas.id)
            self.reload()
            self.win.toast(f"Deleted “{canvas.title}”")
            if then:
                then()

        confirm(self, f"Delete “{canvas.title}”?",
                f"The canvas and its {plural(canvas.card_count, 'card')} will be removed permanently. "
                "Chapters shown on it are not affected.", "Delete Canvas", go)


# ── choosing chapters ──────────────────────────────────────────
class ChapterPicker(Adw.Dialog):
    """Pick a chapter, or a whole book to lay out as a chain of chapters.

    ``done(chapter_ids, chain)``: one id when a chapter was picked; every chapter of a book, in order,
    with ``chain`` True, for *Lay Out Book*.
    """

    def __init__(self, store, done: Callable[[list[str], bool], None]):
        super().__init__(title="Add a Chapter", content_width=460, content_height=600)
        self.done = done
        page = Adw.PreferencesPage()
        books = store.list_books()
        if not books:
            page.add(Adw.PreferencesGroup(description="Your library has no books yet."))
        group = Adw.PreferencesGroup(description="Pick a chapter, or lay out a whole book as a chain "
                                                 "of chapter cards to plan or rework its structure.")
        page.add(group)
        for book in books:
            chapters = store.list_chapters(book.id)
            exp = Adw.ExpanderRow(title=GLib.markup_escape_text(book.title),
                                  subtitle=plural(len(chapters), "chapter"))
            lay = Gtk.Button(label="Lay Out Book", valign=Gtk.Align.CENTER, sensitive=bool(chapters),
                             tooltip_text="Add every chapter, in order, joined by arrows")
            lay.add_css_class("flat")
            lay.connect("clicked", lambda _b, ids=[c.id for c in chapters]: self._pick(ids, True))
            exp.add_suffix(lay)
            for n, ch in enumerate(chapters, 1):
                row = Adw.ActionRow(title=GLib.markup_escape_text(ch.title), activatable=True,
                                    subtitle=("Information · " if ch.is_info else "") +
                                    plural(word_count(ch.content), "word"))
                row.add_suffix(Gtk.Image(icon_name="list-add-symbolic"))
                row.connect("activated", lambda _r, cid=ch.id: self._pick([cid], False))
                exp.add_row(row)
            group.add(exp)
        tv = Adw.ToolbarView(content=page)
        tv.add_top_bar(Adw.HeaderBar())
        self.set_child(tv)
        self.connect("closed", lambda *_a: release_when_gone(self))

    def _pick(self, ids, chain):
        self.close()
        self.done(ids, chain)


# ── one canvas ─────────────────────────────────────────────────
class CanvasPage(Adw.NavigationPage):
    def __init__(self, win, canvas_id: str):
        canvas = win.store.get_canvas(canvas_id)
        super().__init__(title=canvas.title, tag=f"canvas-{canvas_id}")
        self.win, self.store, self.canvas_id = win, win.store, canvas_id
        self._view_restored = False

        self.view = CanvasView(self.store, canvas_id, win.textures, on_open_chapter=self.open_chapter,
                               on_undo_toast=self.undo_toast, on_add=self.add_at)
        self.view.on_view_changed = self._update_zoom_label

        header = Adw.HeaderBar()
        self.title = Adw.WindowTitle(title=canvas.title)
        header.set_title_widget(self.title)
        adds = Gtk.Box(spacing=4)
        for icon, label, tip, cb in (
                ("list-add-symbolic", "Note", "New Note (Ctrl+Shift+N) — or double-click the board",
                 lambda: self.add_note()),
                ("x-office-document-symbolic", "Chapter", "Add a Chapter or a Whole Book (Ctrl+Shift+O)",
                 lambda: self.add_at("chapter", None, None)),
                ("insert-image-symbolic", "Picture", "Add Pictures (Ctrl+Shift+I)",
                 lambda: self.add_at("image", None, None))):
            content = Adw.ButtonContent(icon_name=icon, label=label)
            b = Gtk.Button(child=content, tooltip_text=tip)
            b.connect("clicked", lambda _b, cb=cb: cb())
            adds.append(b)
            setattr(self, f"_{label.lower()}_content", content)
        header.pack_start(adds)

        menu = Gio.Menu()
        s = Gio.Menu()
        s.append("Snap to Grid", "canvas.snap")
        s.append("Fit to View", "canvas.fit")
        menu.append_section(None, s)
        s = Gio.Menu()
        s.append("Rename Canvas…", "canvas.rename")
        s.append("Back Up This Canvas…", "canvas.backup")
        s.append("Delete Canvas…", "canvas.delete")
        menu.append_section(None, s)
        s = Gio.Menu()
        s.append("How to Use Canvases", "canvas.help")
        menu.append_section(None, s)
        header.pack_end(Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=menu,
                                       tooltip_text="Canvas Options"))
        zoom = Gtk.Box()
        zoom.add_css_class("linked")
        out_btn = Gtk.Button(icon_name="zoom-out-symbolic", tooltip_text="Zoom Out (Ctrl+−)")
        out_btn.connect("clicked", lambda *_a: self.view.zoom_at(1 / 1.2))
        self.zoom_btn = Gtk.Button(label="100%", tooltip_text="Fit to View (Ctrl+0)")
        self.zoom_btn.add_css_class("numeric")
        self.zoom_btn.connect("clicked", lambda *_a: self.view.fit())
        in_btn = Gtk.Button(icon_name="zoom-in-symbolic", tooltip_text="Zoom In (Ctrl+=)")
        in_btn.connect("clicked", lambda *_a: self.view.zoom_at(1.2))
        for b in (out_btn, self.zoom_btn, in_btn):
            zoom.append(b)
        header.pack_end(zoom)

        self.hint = Gtk.Label(label="Double-click anywhere to write a note.\n"
                                    "Drag the ⊕ on a card's edge to another card to connect them.",
                              justify=Gtk.Justification.CENTER, can_target=False,
                              halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.hint.add_css_class("dim-label")
        self.hint.add_css_class("canvas-hint")
        self._overlay = overlay = Gtk.Overlay(child=self.view)
        overlay.add_overlay(self.hint)

        tv = Adw.ToolbarView(content=overlay)
        tv.add_top_bar(header)
        bp_bin = Adw.BreakpointBin(child=tv)
        bp_bin.set_size_request(360, 300)
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        for content in (self._note_content, self._chapter_content, self._picture_content):
            bp.add_setter(content, "label", "")
        bp_bin.add_breakpoint(bp)
        self.set_child(bp_bin)

        group = Gio.SimpleActionGroup()
        for name, cb in (("fit", self.view.fit), ("rename", self.rename), ("delete", self.delete),
                         ("help", self.show_help), ("backup", self.backup)):
            a = Gio.SimpleAction(name=name)
            a.connect("activate", lambda _a, _p, cb=cb: cb())
            group.add_action(a)
        snap = Gio.SimpleAction.new_stateful("snap", None, GLib.Variant.new_boolean(self.view.snap))
        snap.connect("activate", self._toggle_snap)
        group.add_action(snap)
        self.insert_action_group("canvas", group)

        shortcut(self, "<Control><Shift>n", self.add_note)
        shortcut(self, "<Control><Shift>o", lambda: self.add_at("chapter", None, None))
        shortcut(self, "<Control><Shift>i", lambda: self.add_at("image", None, None))
        shortcut(self, "<Control>plus", lambda: self.view.zoom_at(1.2))
        shortcut(self, "<Control>equal", lambda: self.view.zoom_at(1.2))
        shortcut(self, "<Control>minus", lambda: self.view.zoom_at(1 / 1.2))
        shortcut(self, "<Control>0", self.view.fit)
        shortcut(self, "<Control>1", lambda: self.view.zoom_at(1 / self.view.zoom))

        self.connect("showing", lambda *_a: self._on_showing())
        self.connect("shown", lambda *_a: self.view.grab_focus())
        self.connect("hiding", lambda *_a: self._on_hiding())

    def teardown(self):
        """Called once the page has been closed: free the board and its cards."""
        self._overlay.set_child(None)
        self.view.run_dispose()

    # ── showing / hiding ──
    def _on_showing(self):
        canvas = self.store.get_canvas(self.canvas_id)
        if canvas is None:
            return
        self.set_title(canvas.title)
        self.title.set_title(canvas.title)
        self.view.reload()          # chapter cards show the chapters as they are now
        self._update_counts()
        if not self._view_restored:
            self._view_restored = True
            saved = (self.store.get_setting("canvas.view." + self.canvas_id) or "").split(",")
            try:
                self.view.set_view(float(saved[0]), float(saved[1]), float(saved[2]))
            except (ValueError, IndexError):
                GLib.idle_add(lambda: (self.view.fit(), False)[1])     # first visit: once it has a size

    def _on_hiding(self):
        self.view.finish_editing()
        if self.store.get_canvas(self.canvas_id):
            self.store.set_setting("canvas.view." + self.canvas_id,
                                   f"{self.view.pan[0]:.1f},{self.view.pan[1]:.1f},{self.view.zoom:.3f}")

    def _update_zoom_label(self):
        self.zoom_btn.set_label(f"{round(self.view.zoom * 100)}%")
        self._update_counts()

    def _update_counts(self):
        n = len(self.view.cards)
        self.title.set_subtitle(plural(n, "card") if n else "")
        self.hint.set_visible(n == 0)

    # ── adding ──
    def add_note(self):
        x, y = self.view.free_spot(220, 120)
        self.view.edit(self.view.add_card("note", x, y, 220, 120).id)
        self._update_counts()

    def add_at(self, kind: str, x: float | None, y: float | None):
        if kind == "chapter":
            ChapterPicker(self.store, lambda ids, chain: self._add_chapters(ids, chain, x, y)).present(self)
        elif kind == "image":
            pick_files(self.win, "Add Pictures", IMAGE_FILTER, lambda files: self._add_pictures(files, x, y))

    def _add_chapters(self, ids: list[str], chain: bool, x, y):
        if not chain:
            if x is None:
                x, y = self.view.free_spot(CHAPTER_W, CHAPTER_H)
            self.view.add_card("chapter", x, y, CHAPTER_W, CHAPTER_H, ref=ids[0])
        else:
            # a snake of rows, five chapters wide, joined in reading order
            per_row, gap = 5, 70
            width = min(len(ids), per_row) * (CHAPTER_W + gap) - gap
            rows = (len(ids) + per_row - 1) // per_row
            x0, y0 = self.view.free_spot(width, rows * (CHAPTER_H + gap) - gap) if x is None else (x, y)
            prev, new = None, set()
            for i, cid in enumerate(ids):
                r, c = divmod(i, per_row)
                if r % 2:
                    c = per_row - 1 - c
                card = self.view.add_card("chapter", x0 + c * (CHAPTER_W + gap), y0 + r * (CHAPTER_H + gap),
                                          CHAPTER_W, CHAPTER_H, ref=cid, select=False)
                new.add(card.id)
                if prev:
                    self.view.add_link(prev, card.id)
                prev = card.id
            self.view.select(new)
            self.view.fit()
        self._update_counts()

    def _add_pictures(self, files, x, y):
        failed, added = 0, set()
        for f in files:
            name, data = read_file(f)
            try:
                blob, mime = prepare_image(data, name)
            except ValueError:
                failed += 1
                continue
            iid = self.store.add_image(mime, blob)
            tex = self.win.textures.get(iid)
            w = 300
            h = w * tex.get_height() / tex.get_width() if tex and tex.get_width() else 200
            if x is None:
                px, py = self.view.free_spot(w, h)
            else:
                px, py = x + len(added) * 24, y + len(added) * 24
            added.add(self.view.add_card("image", px, py, w, h, ref=iid, select=False).id)
        if added:
            self.view.select(added)
        if failed:
            self.win.toast(f"{plural(failed, 'file')} couldn't be read as a picture")
        self._update_counts()

    # ── other ──
    def open_chapter(self, chapter_id: str):
        self.win.open_chapter_from_canvas(chapter_id)

    def undo_toast(self, message: str, undo: Callable[[], None] | None):
        """A toast; with ``undo``, one with an Undo button (which may be pressed after leaving the
        canvas — ``undo`` must cope with that)."""
        if undo is None:
            self.win.toast(message)
            return
        toast = Adw.Toast(title=GLib.markup_escape_text(message), button_label="Undo", timeout=6)
        toast.connect("button-clicked", lambda *_a: undo())
        self.win.toasts.add_toast(toast)
        self._update_counts()

    def _toggle_snap(self, action, _p):
        self.view.snap = not self.view.snap
        action.set_state(GLib.Variant.new_boolean(self.view.snap))
        self.store.set_setting("canvas.snap", "1" if self.view.snap else "0")

    def backup(self):
        self.view.finish_editing()          # a note being written goes in too
        canvas = self.store.get_canvas(self.canvas_id)
        if canvas:
            back_up(self.win, [canvas.id], canvas.title)

    def rename(self):
        canvas = self.store.get_canvas(self.canvas_id)

        def done(name):
            self.store.rename_canvas(self.canvas_id, name)
            title = self.store.get_canvas(self.canvas_id).title
            self.set_title(title)
            self.title.set_title(title)

        ask_name(self, "Rename Canvas", canvas.title, "Rename", done)

    def delete(self):
        canvas = self.store.get_canvas(self.canvas_id)
        page = self.win.nav.find_page("canvases")
        if canvas and page:
            page.delete(canvas, then=lambda: self.win.nav.pop_to_tag("canvases"))

    def show_help(self):
        dlg = Adw.Dialog(title="How to Use Canvases", content_width=480, content_height=560)
        pg = Adw.PreferencesPage()
        for title, items in (
            ("Cards", [("Double-click the board", "New note"),
                       ("Double-click a note", "Write in it (Esc to finish)"),
                       ("Double-click a chapter", "Open it to read"),
                       ("Drag a card", "Move it — selected cards move together"),
                       ("Drag the corner of a selected card", "Resize it"),
                       ("Right-click a card", "Colour, order, delete")]),
            ("Connections", [("Drag the ⊕ on a card's edge", "Connect it to another card"),
                             ("…and drop it on the board", "New note, already connected"),
                             ("Double-click an arrow", "Give it a label")]),
            ("Moving around", [("Drag the board, or scroll", "Pan"),
                               ("Ctrl + scroll, or pinch", "Zoom"),
                               ("Shift + drag the board", "Select several cards"),
                               ("Ctrl+0", "Fit everything in view"),
                               ("Arrow keys", "Nudge selected cards (Shift: finely)"),
                               ("Delete", "Delete selection (you can undo it)")])):
            group = Adw.PreferencesGroup(title=title)
            for action, what in items:
                row = Adw.ActionRow(title=GLib.markup_escape_text(action), subtitle=GLib.markup_escape_text(what))
                group.add(row)
            pg.add(group)
        tv = Adw.ToolbarView(content=pg)
        tv.add_top_bar(Adw.HeaderBar())
        dlg.set_child(tv)
        dlg.present(self)
