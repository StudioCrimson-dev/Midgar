"""PDF viewing, modelled on Obsidian's PDF viewer (which is PDF.js).

The PDF is shown exactly as stored — rendered by Poppler, never converted. Features:
continuous scrolling, a sidebar with page thumbnails and the document outline, page
entry, zoom (fit width / fit page / percentages, Ctrl+scroll, pinch), search with
highlighted matches, text selection and copy, clickable links (internal links jump;
web links open in your browser only when clicked), password-protected files, and the
last page and zoom are remembered per PDF.

Poppler never runs JavaScript in PDFs and never fetches anything from the network.
"""

from __future__ import annotations

import bisect
import math
import os
import tempfile
from collections import OrderedDict

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Poppler", "0.18")
gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gtk, Pango, Poppler  # noqa: E402

from .attachments import PDF_MIME  # noqa: E402
from .ui import add_controller, clear_children, shortcut  # noqa: E402

PAGE_GAP = 18
MARGIN = 24
MAX_PIXELS = 14_000_000           # cap per rendered page (≈ A4 at 4.5× on a HiDPI screen)
ZOOM_STEPS = [0.25, 0.33, 0.5, 0.67, 0.75, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0]


def rgba(r: float, g: float, b: float, a: float = 1.0) -> Gdk.RGBA:
    """Gdk.RGBA(red=…) keyword arguments are silently ignored by PyGObject; set fields instead."""
    c = Gdk.RGBA()
    c.red, c.green, c.blue, c.alpha = r, g, b, a
    return c


WHITE = rgba(1, 1, 1)
MATCH = rgba(1.0, 0.84, 0.0, 0.38)
CURRENT_MATCH = rgba(1.0, 0.55, 0.0, 0.55)


class PdfError(Exception):
    pass


class NeedsPassword(PdfError):
    pass


def open_document(data: bytes, password: str | None = None) -> Poppler.Document:
    try:
        return Poppler.Document.new_from_bytes(GLib.Bytes.new(data), password)
    except GLib.Error as err:
        if err.matches(Poppler.error_quark(), Poppler.Error.ENCRYPTED):
            raise NeedsPassword(str(err)) from err
        raise PdfError(err.message) from err


def document_title(data: bytes, name: str = "") -> str | None:
    """The title stored in the PDF's metadata, if it's a real one."""
    try:
        title = (open_document(data).get_title() or "").strip()
    except PdfError:
        return None
    junk = {"untitled", "microsoft word", "document", "pdf"}
    if not title or title.lower() in junk or title.lower().endswith((".doc", ".docx", ".pdf", ".tex")):
        return None
    return title


def render_png(page: Poppler.Page, width_px: int) -> bytes:
    """Render a page to PNG bytes at the given pixel width (used for previews)."""
    w, h = page.get_size()
    scale = width_px / w
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, max(1, round(w * scale)), max(1, round(h * scale)))
    cr = cairo.Context(surf)
    cr.set_source_rgb(1, 1, 1)
    cr.paint()
    cr.scale(scale, scale)
    page.render(cr)
    import io
    buf = io.BytesIO()
    surf.write_to_png(buf)
    return buf.getvalue()


def page_texture(page: Poppler.Page, scale: float) -> tuple[Gdk.Texture, float]:
    """Render a page to a texture. Returns (texture, actual scale) — scale is capped for huge pages."""
    w, h = page.get_size()
    if w * h * scale * scale > MAX_PIXELS:
        scale = math.sqrt(MAX_PIXELS / (w * h))
    pw, ph = max(1, math.ceil(w * scale)), max(1, math.ceil(h * scale))
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, pw, ph)
    cr = cairo.Context(surf)
    cr.set_source_rgb(1, 1, 1)
    cr.paint()
    cr.scale(scale, scale)
    page.render(cr)
    surf.flush()
    tex = Gdk.MemoryTexture.new(pw, ph, Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
                                GLib.Bytes.new(bytes(surf.get_data())), surf.get_stride())
    return tex, scale


def _rect(x: float, y: float, w: float, h: float) -> Graphene.Rect:
    return Graphene.Rect().init(x, y, w, h)


# ── a single page ─────────────────────────────────────────────────

class PageWidget(Gtk.Widget):
    """One page: draws its rendered texture plus search/selection highlights; handles
    text selection and link clicks. Sized from the page's size in points × zoom."""

    def __init__(self, view: "PdfView", index: int):
        super().__init__()
        self.view, self.index = view, index
        self.page: Poppler.Page = view.doc.get_page(index)
        self.w_pt, self.h_pt = self.page.get_size()
        self.texture: Gdk.Texture | None = None
        self.texture_scale = 0.0
        self._layout = None          # (text, [rect…]) in points, top-left origin
        self._links = None           # [(x1, y1, x2, y2, action)] top-left origin
        self.add_css_class("pdf-page")
        self.set_halign(Gtk.Align.CENTER)
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.set_cursor_from_name("text")

        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        drag.connect("drag-end", self._drag_end)
        add_controller(self, drag)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        add_controller(self, motion)
        self._drag_start = (0.0, 0.0)
        self._dragged = False

    # size
    def do_measure(self, orientation, for_size):
        z = self.view.zoom
        size = round((self.w_pt if orientation == Gtk.Orientation.HORIZONTAL else self.h_pt) * z)
        return size, size, -1, -1

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.CONSTANT_SIZE

    # drawing
    def wanted_scale(self) -> float:
        return self.view.zoom * self.get_scale_factor()

    def do_snapshot(self, snapshot):
        w, h = self.get_width(), self.get_height()
        snapshot.append_color(WHITE, _rect(0, 0, w, h))
        if self.texture is not None:
            snapshot.append_texture(self.texture, _rect(0, 0, w, h))
        if self.texture is None or abs(self.texture_scale - min(self.wanted_scale(), self._max_scale())) > 1e-3:
            self.view.request_render(self)
        z = self.view.zoom
        for i, (pi, r) in enumerate(self.view.matches):
            if pi == self.index:
                colour = CURRENT_MATCH if i == self.view.match_index else MATCH
                snapshot.append_color(colour, _rect(r[0] * z, r[1] * z, (r[2] - r[0]) * z, (r[3] - r[1]) * z))
        sel = self.view.selection
        if sel and sel[0] == self.index:
            accent = self.view.selection_colour()
            for r in self.selection_rects(sel[1], sel[2]):
                snapshot.append_color(accent, _rect(r[0] * z, r[1] * z, (r[2] - r[0]) * z, (r[3] - r[1]) * z))

    def _max_scale(self) -> float:
        return math.sqrt(MAX_PIXELS / (self.w_pt * self.h_pt))

    def render_now(self):
        self.texture, self.texture_scale = page_texture(self.page, self.wanted_scale())
        self.queue_draw()

    def drop_texture(self):
        self.texture = None
        self.texture_scale = 0.0

    # text
    def layout(self):
        if self._layout is None:
            ok, rects = self.page.get_text_layout()
            text = self.page.get_text() or ""
            rects = [(r.x1, r.y1, r.x2, r.y2) for r in (rects or [])] if ok else []
            n = min(len(text), len(rects))
            self._layout = (text[:n], rects[:n])
        return self._layout

    def char_at(self, x_pt: float, y_pt: float) -> int | None:
        text, rects = self.layout()
        best, best_d = None, float("inf")
        for i, (x1, y1, x2, y2) in enumerate(rects):
            if text[i] == "\n":
                continue
            dy = 0 if y1 <= y_pt <= y2 else min(abs(y_pt - y1), abs(y_pt - y2))
            dx = 0 if x1 <= x_pt <= x2 else min(abs(x_pt - x1), abs(x_pt - x2))
            d = dy * 4 + dx          # stay on the same line first
            if d < best_d:
                best, best_d = i, d
                if d == 0:
                    break
        return best

    def selection_rects(self, a: int, b: int):
        text, rects = self.layout()
        lo, hi = min(a, b), max(a, b)
        merged = []
        for i in range(lo, min(hi + 1, len(rects))):
            if text[i] == "\n":
                continue
            x1, y1, x2, y2 = rects[i]
            if merged and abs(merged[-1][1] - y1) < 0.5 and abs(merged[-1][3] - y2) < 0.5 and x1 - merged[-1][2] < 6:
                merged[-1] = (merged[-1][0], y1, max(merged[-1][2], x2), y2)
            else:
                merged.append((x1, y1, x2, y2))
        return merged

    def selected_text(self, a: int, b: int) -> str:
        text, _ = self.layout()
        lo, hi = min(a, b), max(a, b)
        return text[lo:hi + 1]

    # links
    def links(self):
        if self._links is None:
            self._links = []
            for m in self.page.get_link_mapping() or []:
                a = m.area
                # link areas use a bottom-left origin; convert to top-left
                self._links.append((a.x1, self.h_pt - a.y2, a.x2, self.h_pt - a.y1, m.action))
        return self._links

    def link_at(self, x_pt: float, y_pt: float):
        for x1, y1, x2, y2, action in self.links():
            if x1 <= x_pt <= x2 and y1 <= y_pt <= y2:
                return action
        return None

    # input
    def _to_pt(self, x: float, y: float) -> tuple[float, float]:
        z = self.view.zoom
        return x / z, y / z

    def _motion(self, _c, x, y):
        self.set_cursor_from_name("pointer" if self.link_at(*self._to_pt(x, y)) else "text")

    def _drag_begin(self, _g, x, y):
        self._drag_start = (x, y)
        self._dragged = False
        self.view.grab_focus_for_keys()

    def _drag_update(self, _g, dx, dy):
        if not self._dragged and abs(dx) + abs(dy) < 3:
            return
        self._dragged = True
        x0, y0 = self._drag_start
        a = self.char_at(*self._to_pt(x0, y0))
        b = self.char_at(*self._to_pt(x0 + dx, y0 + dy))
        if a is not None and b is not None:
            self.view.set_selection((self.index, a, b))

    def _drag_end(self, _g, dx, dy):
        if self._dragged:
            return
        x, y = self._to_pt(*self._drag_start)
        self.view.set_selection(None)
        action = self.link_at(x, y)
        if action is not None:
            self.view.follow(action)


# ── the viewer ────────────────────────────────────────────────────

class PdfView(Gtk.Box):
    """Shows one PDF. Call :meth:`load` with the attachment id from the library."""

    __gsignals__ = {"status": (GObject.SignalFlags.RUN_FIRST, None, (str,))}

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win, self.store = win, win.store
        self.doc: Poppler.Document | None = None
        self.data: bytes = b""
        self.attachment_id: str | None = None
        self.title = "PDF"
        self.pages: list[PageWidget] = []
        self.zoom = 1.0
        self.zoom_mode = "fit-width"       # "fit-width", "fit-page" or "custom"
        self.matches: list[tuple[int, tuple[float, float, float, float]]] = []
        self.match_index = -1
        self.selection: tuple[int, int, int] | None = None
        self._render_queue: OrderedDict[int, PageWidget] = OrderedDict()
        self._render_source = 0
        self._textures: OrderedDict[int, PageWidget] = OrderedDict()
        self._current_page = 0
        self._save_source = 0
        self._search_source = 0
        self._search_gen = 0
        self._last_width = 0
        self._thumb_widgets: list[Gtk.Picture] = []
        self._thumbs_rendered: set[int] = set()
        # page positions, worked out once per layout: (last page's bounds, tops, bottoms, ends)
        self._spans: tuple | None = None
        self._later_ids: dict[str, int] = {}
        self.add_css_class("pdf-view")

        self._build_toolbar()
        self._build_search()

        # pages
        self.pages_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=PAGE_GAP, halign=Gtk.Align.CENTER,
                                 margin_top=MARGIN, margin_bottom=MARGIN * 2, margin_start=MARGIN, margin_end=MARGIN)
        self.scroller = Gtk.ScrolledWindow(child=self.pages_box, hexpand=True, vexpand=True)
        self.scroller.add_css_class("pdf-scroller")
        self.vadj = self.scroller.get_vadjustment()
        self.vadj.connect("value-changed", lambda *_a: self._on_scrolled())
        self.vadj.connect("changed", lambda *_a: self._on_scrolled())
        # GTK has no "resized" signal, but the scroller's horizontal adjustment is set to the
        # viewport's width whenever it changes (a per-frame tick kept the frame clock running).
        self.scroller.get_hadjustment().connect("changed", lambda *_a: self._later("resized", self._on_resized))
        self.pages_box.set_focusable(True)

        zoom_scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        zoom_scroll.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        zoom_scroll.connect("scroll", self._on_ctrl_scroll)
        add_controller(self.scroller, zoom_scroll)
        pinch = Gtk.GestureZoom()
        pinch.connect("begin", lambda *_a: setattr(self, "_pinch_base", self.zoom))
        pinch.connect("scale-changed", lambda _g, s: self.set_zoom(self._pinch_base * s, keep_anchor=True))
        add_controller(self.scroller, pinch)

        # sidebar: thumbnails | outline
        self.thumbs = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.thumbs.add_css_class("navigation-sidebar")
        self.thumbs.connect("row-activated", lambda _l, row: self.go_to_page(row.get_index()))
        thumbs_scroll = Gtk.ScrolledWindow(child=self.thumbs, hscrollbar_policy=Gtk.PolicyType.NEVER)
        thumbs_scroll.get_vadjustment().connect("value-changed", lambda *_a: self._render_visible_thumbs())
        # once the thumbnails are laid out (or the list changes size), render the ones in view
        thumbs_scroll.get_vadjustment().connect("changed", lambda *_a: self._later("thumbs", self._render_visible_thumbs))
        self.thumbs_scroll = thumbs_scroll
        self.outline = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.outline.add_css_class("navigation-sidebar")
        self.outline.connect("row-activated", lambda _l, row: self.follow(row.action))
        self.side_stack = Adw.ViewStack()
        self.side_stack.add_titled_with_icon(thumbs_scroll, "thumbs", "Pages", "view-paged-symbolic")
        self.side_stack.add_titled_with_icon(Gtk.ScrolledWindow(child=self.outline), "outline", "Outline",
                                             "view-list-bullet-symbolic")
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        side.append(Adw.ViewSwitcher(stack=self.side_stack, policy=Adw.ViewSwitcherPolicy.WIDE,
                                     margin_top=6, margin_bottom=6, margin_start=6, margin_end=6))
        side.append(self.side_stack)
        self.side_stack.set_vexpand(True)
        side.add_css_class("pdf-sidebar")
        side.set_size_request(200, -1)

        self.paned = Gtk.Paned(start_child=side, end_child=self.scroller, shrink_start_child=False,
                               resize_start_child=False, position=214, vexpand=True)
        self.content = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.content.add_named(self.paned, "doc")
        self.content.add_named(self._password_page(), "password")
        self.content.add_named(Adw.StatusPage(icon_name="dialog-error-symbolic", title="Can't Open This PDF"), "error")
        self.append(self.content)
        self._sidebar_wanted = self.store.get_setting("pdf.sidebar", "1") == "1"
        self._narrow = False
        self.set_sidebar_visible(self._sidebar_wanted)

        for accel, fn in (("<Control>f", self.start_search), ("<Control>g", lambda: self.step_match(1)),
                          ("<Control><Shift>g", lambda: self.step_match(-1)), ("<Control>c", self.copy_selection),
                          ("<Control>plus", self.zoom_in), ("<Control>equal", self.zoom_in),
                          ("<Control>minus", self.zoom_out), ("<Control>0", lambda: self.set_zoom_mode("fit-width")),
                          ("Home", lambda: self.go_to_page(0)),
                          ("End", lambda: self.go_to_page(len(self.pages) - 1)),
                          ("<Control>Home", lambda: self.go_to_page(0)),
                          ("<Control>End", lambda: self.go_to_page(len(self.pages) - 1))):
            shortcut(self, accel, fn)

    def _later(self, key: str, fn) -> None:
        """Run ``fn`` once at the next idle moment, however often this is asked before then.
        (Adjustments change in the middle of a layout; the pages are only placed after it.)"""
        if key not in self._later_ids:
            def run():
                del self._later_ids[key]
                fn()
                return False
            self._later_ids[key] = GLib.idle_add(run)

    # ── building blocks ──────────────────────────────────────────
    def _build_toolbar(self):
        bar = Gtk.Box(spacing=4, margin_start=8, margin_end=8, margin_top=4, margin_bottom=4)
        bar.add_css_class("pdf-toolbar")

        self.sidebar_btn = Gtk.ToggleButton(icon_name="view-paged-symbolic", tooltip_text="Show Pages and Outline")
        self.sidebar_btn.add_css_class("flat")
        self.sidebar_btn.connect("toggled", lambda b: self.set_sidebar_visible(b.get_active()))
        bar.append(self.sidebar_btn)
        bar.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL, margin_start=4, margin_end=4))

        nav = Gtk.Box()
        nav.add_css_class("linked")
        self.prev_btn = Gtk.Button(icon_name="go-up-symbolic", tooltip_text="Previous Page")
        self.prev_btn.connect("clicked", lambda *_a: self.go_to_page(self._current_page - 1))
        self.next_btn = Gtk.Button(icon_name="go-down-symbolic", tooltip_text="Next Page")
        self.next_btn.connect("clicked", lambda *_a: self.go_to_page(self._current_page + 1))
        nav.append(self.prev_btn)
        nav.append(self.next_btn)
        bar.append(nav)
        self.page_entry = Gtk.Entry(width_chars=4, max_width_chars=5, xalign=0.5, tooltip_text="Go to page",
                                    input_purpose=Gtk.InputPurpose.DIGITS)
        self.page_entry.connect("activate", self._on_page_entry)
        bar.append(self.page_entry)
        self.page_total = Gtk.Label(label="/ 0")
        self.page_total.add_css_class("dim-label")
        self.page_total.add_css_class("numeric")
        bar.append(self.page_total)

        bar.append(Gtk.Box(hexpand=True))

        zoom_box = Gtk.Box()
        zoom_box.add_css_class("linked")
        out_btn = Gtk.Button(icon_name="zoom-out-symbolic", tooltip_text="Zoom Out (Ctrl+−)")
        out_btn.connect("clicked", lambda *_a: self.zoom_out())
        in_btn = Gtk.Button(icon_name="zoom-in-symbolic", tooltip_text="Zoom In (Ctrl++)")
        in_btn.connect("clicked", lambda *_a: self.zoom_in())
        menu = Gio.Menu()
        modes = Gio.Menu()
        modes.append("Fit Width", "pdf.zoom::fit-width")
        modes.append("Fit Page", "pdf.zoom::fit-page")
        menu.append_section(None, modes)
        steps = Gio.Menu()
        for pct in (50, 75, 100, 125, 150, 200, 300, 400):
            steps.append(f"{pct}%", f"pdf.zoom::{pct}")
        menu.append_section(None, steps)
        self.zoom_btn = Gtk.MenuButton(label="100%", menu_model=menu, tooltip_text="Zoom")
        self.zoom_btn.set_size_request(76, -1)
        zoom_box.append(out_btn)
        zoom_box.append(self.zoom_btn)
        zoom_box.append(in_btn)
        bar.append(zoom_box)

        bar.append(Gtk.Box(hexpand=True))

        self.search_btn = Gtk.ToggleButton(icon_name="edit-find-symbolic", tooltip_text="Find in PDF (Ctrl+F)")
        self.search_btn.add_css_class("flat")
        bar.append(self.search_btn)
        more = Gio.Menu()
        s1 = Gio.Menu()
        s1.append("Save a Copy…", "pdf.save")
        s1.append("Open in Another App", "pdf.external")
        more.append_section(None, s1)
        s2 = Gio.Menu()
        s2.append("Document Properties", "pdf.properties")
        more.append_section(None, s2)
        more_btn = Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=more, tooltip_text="PDF Options")
        more_btn.add_css_class("flat")
        bar.append(more_btn)
        self.append(bar)
        self.append(Gtk.Separator())

        group = Gio.SimpleActionGroup()
        zoom_act = Gio.SimpleAction(name="zoom", parameter_type=GLib.VariantType.new("s"))
        zoom_act.connect("activate", lambda _a, v: self.set_zoom_mode(v.get_string()))
        group.add_action(zoom_act)
        for name, cb in (("save", self.save_copy), ("external", self.open_external), ("properties", self.show_properties)):
            act = Gio.SimpleAction(name=name)
            act.connect("activate", lambda _a, _p, cb=cb: cb())
            group.add_action(act)
        self.insert_action_group("pdf", group)

    def _build_search(self):
        self.search_entry = Gtk.SearchEntry(placeholder_text="Find in PDF", hexpand=True)
        self.search_entry.connect("search-changed", lambda *_a: self._schedule_search())
        self.search_entry.connect("activate", lambda *_a: self.step_match(1))
        self.search_entry.connect("previous-match", lambda *_a: self.step_match(-1))
        self.search_entry.connect("next-match", lambda *_a: self.step_match(1))
        self.search_entry.connect("stop-search", lambda *_a: self.search_btn.set_active(False))
        self.search_count = Gtk.Label(width_chars=10)
        self.search_count.add_css_class("dim-label")
        self.search_count.add_css_class("numeric")
        up = Gtk.Button(icon_name="go-up-symbolic", tooltip_text="Previous Match (Shift+Enter)")
        up.connect("clicked", lambda *_a: self.step_match(-1))
        down = Gtk.Button(icon_name="go-down-symbolic", tooltip_text="Next Match (Enter)")
        down.connect("clicked", lambda *_a: self.step_match(1))
        nav = Gtk.Box()
        nav.add_css_class("linked")
        nav.append(up)
        nav.append(down)
        row = Gtk.Box(spacing=8)
        row.append(self.search_entry)
        row.append(self.search_count)
        row.append(nav)
        self.search_bar = Gtk.SearchBar(child=Adw.Clamp(maximum_size=560, child=row), show_close_button=True)
        self.search_bar.connect_entry(self.search_entry)
        self.search_btn.bind_property("active", self.search_bar, "search-mode-enabled",
                                      GObject.BindingFlags.BIDIRECTIONAL)
        self.search_bar.connect("notify::search-mode-enabled", self._on_search_mode)
        self.append(self.search_bar)

    def _password_page(self) -> Gtk.Widget:
        self.password_entry = Gtk.PasswordEntry(show_peek_icon=True, placeholder_text="Password", width_chars=24)
        self.password_entry.connect("activate", lambda *_a: self._unlock())
        unlock = Gtk.Button(label="Unlock")
        unlock.add_css_class("suggested-action")
        unlock.connect("clicked", lambda *_a: self._unlock())
        self.password_error = Gtk.Label(label="")
        self.password_error.add_css_class("error")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER)
        box.append(self.password_entry)
        box.append(unlock)
        box.append(self.password_error)
        page = Adw.StatusPage(icon_name="system-lock-screen-symbolic", title="This PDF Is Password-Protected",
                              description="The password is only used to open it now; it isn't saved.", child=box)
        return page

    # ── loading ──────────────────────────────────────────────────
    def load(self, attachment_id: str, title: str | None = None) -> bool:
        """Show the PDF stored under ``attachment_id``. Returns False if it isn't a PDF."""
        if attachment_id == self.attachment_id and self.doc is not None:
            return True
        img = self.store.get_image(attachment_id)
        if not img or img[0] != PDF_MIME:
            return False
        self._save_position()
        self.attachment_id = attachment_id
        self.data = img[1]
        self.title = title or "PDF"
        self.doc = None
        self._clear()
        try:
            self._open(open_document(self.data))
        except NeedsPassword:
            self.password_error.set_label("")
            self.password_entry.set_text("")
            self.content.set_visible_child_name("password")
            GLib.idle_add(lambda: self.password_entry.grab_focus() and False)
        except PdfError as err:
            page = self.content.get_child_by_name("error")
            page.set_description(f"The file may be damaged. ({err})")
            self.content.set_visible_child_name("error")
        return True

    def _unlock(self):
        try:
            doc = open_document(self.data, self.password_entry.get_text())
        except NeedsPassword:
            self.password_error.set_label("That password didn't work.")
            return
        except PdfError as err:
            self.password_error.set_label(str(err))
            return
        self.password_entry.set_text("")
        self._open(doc)

    def _clear(self):
        if self._render_source:
            GLib.source_remove(self._render_source)
            self._render_source = 0
        self._render_queue.clear()
        self._textures.clear()
        for p in self.pages:
            p.drop_texture()                # the old document's pages go now, not at the next GC
        clear_children(self.pages_box)
        self.pages = []
        self._spans = None
        for source in self._later_ids.values():
            GLib.source_remove(source)
        self._later_ids.clear()
        clear_children(self.thumbs)
        clear_children(self.outline)
        self._thumb_widgets = []
        self._thumbs_rendered.clear()
        self.matches, self.match_index, self.selection = [], -1, None

    def _open(self, doc: Poppler.Document):
        self.doc = doc
        if doc.get_title() and self.title == "PDF":
            self.title = doc.get_title()
        n = doc.get_n_pages()
        for i in range(n):
            pw = PageWidget(self, i)
            self.pages.append(pw)
            self.pages_box.append(pw)
        for i in range(n):
            pic = Gtk.Picture(can_shrink=False, halign=Gtk.Align.CENTER)
            pic.add_css_class("pdf-thumb")
            w, h = self.pages[i].w_pt, self.pages[i].h_pt
            pic.set_size_request(110, round(110 * h / w))
            label = Gtk.Label(label=str(i + 1))
            label.add_css_class("caption")
            label.add_css_class("dim-label")
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=6, margin_bottom=6)
            box.append(pic)
            box.append(label)
            self.thumbs.append(box)
            self._thumb_widgets.append(pic)
        self._fill_outline()
        self.page_total.set_label(f"/ {n}")
        mode = self.store.get_setting(f"pdf.{self.attachment_id}.zoom", "fit-width") or "fit-width"
        start = int(self.store.get_setting(f"pdf.{self.attachment_id}.page", "0") or 0)
        self.content.set_visible_child_name("doc")
        self.zoom_mode = "custom"
        if mode in ("fit-width", "fit-page"):
            self.zoom_mode = mode
            self._apply_fit()
        else:
            try:
                self.set_zoom(float(mode))
            except ValueError:
                self.zoom_mode = "fit-width"
                self._apply_fit()
        self._update_zoom_label()
        self._current_page = min(max(0, start), n - 1)
        GLib.timeout_add(60, lambda: (self.go_to_page(self._current_page, animate=False), False)[1])
        GLib.idle_add(lambda: (self._render_visible_thumbs(), False)[1])

    def _fill_outline(self):
        added = 0

        def walk(it, depth):
            nonlocal added
            while it:
                action = it.get_action()
                title = getattr(action.any, "title", None) or ""
                row = Gtk.ListBoxRow()
                row.action = action
                lab = Gtk.Label(label=title, xalign=0, ellipsize=Pango.EllipsizeMode.END, tooltip_text=title,
                                margin_start=6 + depth * 14, margin_top=3, margin_bottom=3)
                row.set_child(lab)
                self.outline.append(row)
                added += 1
                child = it.get_child()
                if child:
                    walk(child, depth + 1)
                if not it.next():
                    break

        try:
            # NULL (no outline) comes back as None in older PyGObject, a TypeError in newer ones
            root = Poppler.IndexIter.new(self.doc)
        except TypeError:
            root = None
        walk(root, 0)
        if not added:
            empty = Gtk.Label(label="This PDF has no outline.", wrap=True, margin_top=24, margin_start=12, margin_end=12)
            empty.add_css_class("dim-label")
            row = Gtk.ListBoxRow(activatable=False, selectable=False, child=empty)
            row.action = None
            self.outline.append(row)

    # ── sidebar ──────────────────────────────────────────────────
    def set_sidebar_visible(self, visible: bool, remember: bool = True):
        self.paned.get_start_child().set_visible(visible)
        if self.sidebar_btn.get_active() != visible:
            self.sidebar_btn.set_active(visible)
        if remember and not self._narrow:
            self._sidebar_wanted = visible
            self.store.set_setting("pdf.sidebar", "1" if visible else "0")
        if visible:
            GLib.idle_add(lambda: (self._render_visible_thumbs(), False)[1])

    def _render_visible_thumbs(self):
        if not getattr(self, "doc", None) or not self.paned.get_start_child().get_visible():
            return
        adj = self.thumbs_scroll.get_vadjustment()
        top, bottom = adj.get_value() - 300, adj.get_value() + adj.get_page_size() + 300
        for i, pic in enumerate(self._thumb_widgets):
            if i in self._thumbs_rendered:
                continue
            ok, bounds = pic.compute_bounds(self.thumbs)
            if i > 3:
                # Before the list is laid out every thumbnail seems to be at the top, "in view":
                # rendering them all then froze the app on a long PDF. Wait for the layout.
                if not ok or bounds.get_height() <= 0:
                    continue
                if bounds.get_y() > bottom:
                    break                       # the rest are further down
                if bounds.get_y() + bounds.get_height() < top:
                    continue
            tex, _ = page_texture(self.pages[i].page, 110 * self.get_scale_factor() / self.pages[i].w_pt)
            pic.set_paintable(tex)
            self._thumbs_rendered.add(i)

    # ── zoom ─────────────────────────────────────────────────────
    def _viewport(self) -> tuple[int, int]:
        return self.scroller.get_width(), self.scroller.get_height()

    def _apply_fit(self):
        if not self.pages:
            return
        vw, vh = self._viewport()
        if vw <= 1:
            return
        widest = max(p.w_pt for p in self.pages)
        z = (vw - 2 * MARGIN - 16) / widest
        if self.zoom_mode == "fit-page":
            tallest = max(p.h_pt for p in self.pages)
            z = min(z, (vh - 2 * MARGIN) / tallest)
        self._set_zoom_raw(max(0.1, z))

    def _on_resized(self):
        w = self.scroller.get_width()
        if w != self._last_width:
            self._last_width = w
            # In narrow windows (e.g. a tiled Hyprland column) the thumbnails make way for the page,
            # and come back when there's room. The user's own show/hide choice is remembered.
            narrow = self.get_width() < 640
            if narrow != self._narrow:
                self._narrow = narrow
                self.set_sidebar_visible(False if narrow else self._sidebar_wanted, remember=False)
            if self.zoom_mode != "custom":
                self._apply_fit()

    def set_zoom_mode(self, mode: str):
        if mode in ("fit-width", "fit-page"):
            self.zoom_mode = mode
            anchor = self._anchor()
            self._apply_fit()
            self._restore_anchor(anchor)
        else:
            self.set_zoom(int(mode) / 100, keep_anchor=True)
        self._save_position()

    def set_zoom(self, z: float, keep_anchor: bool = False):
        self.zoom_mode = "custom"
        anchor = self._anchor() if keep_anchor else None
        self._set_zoom_raw(min(5.0, max(0.1, z)))
        if anchor:
            self._restore_anchor(anchor)

    def _set_zoom_raw(self, z: float):
        if abs(z - self.zoom) < 1e-4:
            self._update_zoom_label()
            return
        self.zoom = z
        for p in self.pages:
            p.queue_resize()
            p.queue_draw()
        self._update_zoom_label()

    def zoom_in(self):
        nxt = next((s for s in ZOOM_STEPS if s > self.zoom + 0.01), ZOOM_STEPS[-1])
        self.set_zoom(nxt, keep_anchor=True)
        self._save_position()

    def zoom_out(self):
        prev = next((s for s in reversed(ZOOM_STEPS) if s < self.zoom - 0.01), ZOOM_STEPS[0])
        self.set_zoom(prev, keep_anchor=True)
        self._save_position()

    def _update_zoom_label(self):
        label = {"fit-width": "Fit Width", "fit-page": "Fit Page"}.get(self.zoom_mode, f"{round(self.zoom * 100)}%")
        self.zoom_btn.set_label(label)

    def _on_ctrl_scroll(self, ctrl, _dx, dy):
        if not ctrl.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK:
            return False
        (self.zoom_out if dy > 0 else self.zoom_in)()
        return True

    def _anchor(self):
        """(page index, fraction down that page) at the top of the viewport."""
        if not self.pages:
            return None
        i = self._page_at(self.vadj.get_value() + 1)
        span = self._page_span(i)
        if not span or span[1] <= 0:
            return (i, 0.0)
        return (i, (self.vadj.get_value() - span[0]) / span[1])

    def _restore_anchor(self, anchor):
        if not anchor:
            return

        def apply():
            i, frac = anchor
            span = self._page_span(i) if getattr(self, "pages", None) else None
            if span:
                self.vadj.set_value(span[0] + frac * span[1])
            return False

        GLib.idle_add(apply)

    # ── navigation ───────────────────────────────────────────────
    def _layout(self) -> tuple | None:
        """Every page's place, (tops, bottoms, ends) in scroll coordinates; None before the pages
        are laid out. Measuring all pages on every scroll step was slow for long PDFs, so this is
        kept until the layout changes — which moves (or resizes) the last page."""
        if not self.pages:
            return None
        ok, b = self.pages[-1].compute_bounds(self.pages_box)
        if not ok or b.get_height() <= 0:
            return None
        key = (b.get_y(), b.get_height())
        if self._spans is None or self._spans[0] != key:
            tops, bottoms = [], []
            for p in self.pages:
                ok, pb = p.compute_bounds(self.pages_box)
                if not ok:
                    return None
                tops.append(pb.get_y() + MARGIN)
                bottoms.append(pb.get_y() + MARGIN + pb.get_height())
            self._spans = (key, tops, bottoms, [y + PAGE_GAP / 2 for y in bottoms])
        return self._spans[1:]

    def _page_span(self, i: int) -> tuple[float, float] | None:
        """(top, height) of page ``i`` in scroll coordinates."""
        lay = self._layout()
        return (lay[0][i], lay[1][i] - lay[0][i]) if lay else None

    def _page_at(self, y: float) -> int:
        lay = self._layout()
        if lay is None:
            return min(self._current_page, max(0, len(self.pages) - 1))
        return min(bisect.bisect_right(lay[2], y), len(self.pages) - 1)

    def go_to_page(self, index: int, y_pt: float | None = None, animate: bool = True, _tries: int = 0):
        if not getattr(self, "pages", None):    # nothing open (or the view was closed meanwhile)
            return
        index = max(0, min(index, len(self.pages) - 1))
        span = self._page_span(index)
        if not span:
            # not laid out yet: try again shortly (not forever — e.g. if the view is never shown)
            if _tries < 100:
                GLib.timeout_add(20, lambda: (self.go_to_page(index, y_pt, animate, _tries + 1), False)[1])
            return
        y = span[0] - 10 if y_pt is None else span[0] + y_pt * self.zoom - 40
        self.vadj.set_value(max(0.0, y))
        self._set_current(index)

    def _on_page_entry(self, entry):
        try:
            self.go_to_page(int(entry.get_text()) - 1)
        except ValueError:
            self._set_current(self._current_page)

    def _set_current(self, index: int):
        changed = index != self._current_page
        self._current_page = index
        if not self.page_entry.has_focus():
            self.page_entry.set_text(str(index + 1))
        self.prev_btn.set_sensitive(index > 0)
        self.next_btn.set_sensitive(index < len(self.pages) - 1)
        row = self.thumbs.get_row_at_index(index)
        if row is not None and self.thumbs.get_selected_row() is not row:
            self.thumbs.select_row(row)
        if changed:
            self._schedule_save()

    def _on_scrolled(self):
        if not self.pages:
            return
        top = self.vadj.get_value()
        self._set_current(self._page_at(top + self.vadj.get_page_size() * 0.35))
        # pages near the viewport get rendered; far-away textures are freed
        lay = self._layout()
        if lay is None:
            return
        tops, bottoms, _ends = lay
        bottom = top + self.vadj.get_page_size()
        for p in self.pages[bisect.bisect_right(bottoms, top - 800):bisect.bisect_left(tops, bottom + 800)]:
            p.queue_draw()

    def follow(self, action):
        if action is None:
            return
        t = action.type
        if t == Poppler.ActionType.GOTO_DEST:
            dest = action.goto_dest.dest
            if dest.type == Poppler.DestType.NAMED:
                dest = self.doc.find_dest(dest.named_dest)
                if dest is None:
                    return
            page = max(0, dest.page_num - 1)
            y = None
            if dest.change_top and 0 <= page < len(self.pages):
                y = self.pages[page].h_pt - dest.top      # destinations use a bottom-left origin
            self.go_to_page(page, y)
        elif t == Poppler.ActionType.URI:
            uri = action.uri.uri or ""
            if uri.split(":", 1)[0].lower() in ("http", "https", "mailto"):
                Gtk.UriLauncher(uri=uri).launch(self.get_root(), None, None, None)
        elif t == Poppler.ActionType.NAMED:
            name = (action.named.named_dest or "").lower()
            target = {"nextpage": self._current_page + 1, "prevpage": self._current_page - 1,
                      "firstpage": 0, "lastpage": len(self.pages) - 1}.get(name)
            if target is not None:
                self.go_to_page(target)

    # ── rendering queue (one page per idle tick, nearest pages first) ──
    def request_render(self, page: PageWidget):
        self._render_queue[page.index] = page
        if not self._render_source:
            self._render_source = GLib.idle_add(self._render_next, priority=GLib.PRIORITY_DEFAULT_IDLE)

    def _render_next(self):
        if not self._render_queue:
            self._render_source = 0
            return False
        cur = self._current_page
        index = min(self._render_queue, key=lambda i: abs(i - cur))
        page = self._render_queue.pop(index)
        span = self._page_span(index)
        top = self.vadj.get_value()
        if span and span[0] + span[1] > top - 1200 and span[0] < top + self.vadj.get_page_size() + 1200:
            page.render_now()
            self._textures[index] = page
            self._textures.move_to_end(index)
            if len(self._textures) > 14:               # keep memory bounded: free pages far from view
                for old_index in [i for i in self._textures if abs(i - cur) > 6]:
                    self._textures.pop(old_index).drop_texture()
        return True

    # ── selection & clipboard ────────────────────────────────────
    def selection_colour(self) -> Gdk.RGBA:
        sm = Adw.StyleManager.get_default()
        c = sm.get_accent_color_rgba() if hasattr(sm, "get_accent_color_rgba") else rgba(0.21, 0.52, 0.89)
        return rgba(c.red, c.green, c.blue, 0.3)

    def set_selection(self, sel):
        old = self.selection
        self.selection = sel
        for s in (old, sel):
            if s and 0 <= s[0] < len(self.pages):
                self.pages[s[0]].queue_draw()

    def copy_selection(self):
        if not self.selection:
            return False
        i, a, b = self.selection
        text = self.pages[i].selected_text(a, b).strip()
        if text:
            self.get_clipboard().set(text)
            self.emit("status", "Copied")
        return True

    def grab_focus_for_keys(self):
        self.pages_box.grab_focus()

    # ── search ───────────────────────────────────────────────────
    def start_search(self):
        self.search_btn.set_active(True)
        self.search_entry.grab_focus()

    def _on_search_mode(self, *_a):
        if not self.search_bar.get_search_mode():
            self.matches, self.match_index = [], -1
            self.search_count.set_label("")
            for p in self.pages:
                p.queue_draw()

    def _schedule_search(self):
        if self._search_source:
            GLib.source_remove(self._search_source)
        self._search_source = GLib.timeout_add(250, self._run_search)

    def _run_search(self):
        self._search_source = 0
        self._search_gen += 1
        gen = self._search_gen
        query = self.search_entry.get_text().strip()
        self.matches, self.match_index = [], -1
        for p in self.pages:
            p.queue_draw()
        if not query or not self.pages:
            self.search_count.set_label("")
            return False
        self.search_count.set_label("Searching…")
        order = list(range(self._current_page, len(self.pages))) + list(range(0, self._current_page))
        found: list[tuple[int, tuple]] = []

        def step(it=iter(order)):
            if gen != self._search_gen:
                return False
            for _ in range(8):                          # a few pages per tick keeps the UI responsive
                i = next(it, None)
                if i is None:
                    found.sort(key=lambda m: (m[0], m[1][1], m[1][0]))
                    self.matches = found
                    self.match_index = -1
                    if found:
                        first = next((k for k, m in enumerate(found) if m[0] >= self._current_page), 0)
                        self._show_match(first)
                    else:
                        self.search_count.set_label("No matches")
                    return False
                page = self.pages[i]
                for r in page.page.find_text(query) or []:
                    # find_text uses a bottom-left origin; convert to top-left
                    found.append((i, (r.x1, page.h_pt - r.y2, r.x2, page.h_pt - r.y1)))
            return True

        GLib.idle_add(step)
        return False

    def step_match(self, delta: int):
        if not self.matches:
            if self.search_entry.get_text().strip():
                self._run_search()
            return
        self._show_match((self.match_index + delta) % len(self.matches))

    def _show_match(self, k: int):
        self.match_index = k
        page, r = self.matches[k]
        self.search_count.set_label(f"{k + 1} of {len(self.matches)}")
        span = self._page_span(page)
        if span:
            self.vadj.set_value(max(0.0, span[0] + r[1] * self.zoom - self.vadj.get_page_size() / 3))
        for p in self.pages:
            p.queue_draw()

    # ── persistence & actions ────────────────────────────────────
    def _schedule_save(self):
        if self._save_source:
            GLib.source_remove(self._save_source)
        self._save_source = GLib.timeout_add(800, lambda: (self._save_position(), False)[1])

    def _save_position(self):
        self._save_source = 0
        if not self.attachment_id or not self.doc:
            return
        self.store.set_setting(f"pdf.{self.attachment_id}.page", str(self._current_page))
        self.store.set_setting(f"pdf.{self.attachment_id}.zoom",
                               self.zoom_mode if self.zoom_mode != "custom" else f"{self.zoom:.3f}")

    def _file_name(self) -> str:
        from .transfer import safe_name
        return safe_name(self.title, "Document") + ".pdf"

    def save_copy(self):
        if not self.data:
            return
        dlg = Gtk.FileDialog(title="Save a Copy", modal=True, initial_name=self._file_name())

        def done(d, res):
            try:
                f = d.save_finish(res)
            except GLib.Error:
                return
            if f is None:
                return
            try:
                with open(f.get_path(), "wb") as out:
                    out.write(self.data)          # the original bytes, unchanged
                self.emit("status", f"Saved {f.get_basename()}")
            except OSError as err:
                self.emit("status", f"Couldn't save: {err.strerror or err}")

        dlg.save(self.get_root(), None, done)

    def open_external(self):
        if not self.data:
            return
        base = GLib.get_user_runtime_dir() or tempfile.gettempdir()
        folder = os.path.join(base, "midgar")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        path = os.path.join(folder, self._file_name())
        with open(path, "wb") as out:
            out.write(self.data)
        os.chmod(path, 0o600)
        Gtk.FileLauncher(file=Gio.File.new_for_path(path)).launch(self.get_root(), None, None, None)

    def show_properties(self):
        if not self.doc:
            return
        d = self.doc
        w, h = (self.pages[0].w_pt, self.pages[0].h_pt) if self.pages else (0, 0)
        rows = [
            ("Title", d.get_title() or "—"), ("Author", d.get_author() or "—"),
            ("Subject", d.get_subject() or "—"), ("Pages", str(d.get_n_pages())),
            ("Page size", f"{w / 72 * 25.4:.0f} × {h / 72 * 25.4:.0f} mm"),
            ("PDF version", d.get_pdf_version_string() or "—"),
            ("Made with", d.get_producer() or d.get_creator() or "—"),
            ("File size", f"{len(self.data) / 1_048_576:.1f} MiB" if len(self.data) > 1_048_576
             else f"{max(1, len(self.data) // 1024)} KiB"),
        ]
        group = Adw.PreferencesGroup()
        for k, v in rows:
            row = Adw.ActionRow(title=k, subtitle=GLib.markup_escape_text(v), subtitle_selectable=True)
            row.add_css_class("property")
            group.add(row)
        page = Adw.PreferencesPage()
        page.add(group)
        tv = Adw.ToolbarView(content=page)
        tv.add_top_bar(Adw.HeaderBar())
        dlg = Adw.Dialog(title="Document Properties", content_width=420, content_height=560, child=tv)
        dlg.present(self)

    def close(self):
        self._save_position()

    def teardown(self):
        """Let go of the document, its rendered pages and pending work (the page showing it closed)."""
        self._save_position()
        for attr in ("_save_source", "_search_source"):
            if getattr(self, attr):
                GLib.source_remove(getattr(self, attr))
                setattr(self, attr, 0)
        self._search_gen += 1
        self._clear()
        self.doc, self.data, self.attachment_id = None, b"", None


class PdfPage(Adw.NavigationPage):
    """A PDF embedded in a chapter, opened on its own (Back returns to where you were)."""

    def __init__(self, win, attachment_id: str):
        super().__init__(title="PDF", tag=f"pdf-{attachment_id}")
        self.view = PdfView(win)
        self.view.connect("status", lambda _v, msg: win.toast(msg))
        self.ok = self.view.load(attachment_id)
        title = Adw.WindowTitle(title=self.view.title, subtitle="PDF")
        self.set_title(self.view.title)
        header = Adw.HeaderBar(title_widget=title)
        tv = Adw.ToolbarView(content=self.view)
        tv.add_top_bar(header)
        self.set_child(tv)
        self.connect("hiding", lambda *_a: self.view.close())

    def teardown(self):
        self.view.teardown()
