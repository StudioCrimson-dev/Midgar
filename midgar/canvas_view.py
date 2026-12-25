"""The canvas surface: cards on an endless board, joined by arrows.

Cards are real widgets inside a ``Gtk.Fixed``; panning and zooming are child
transforms, so text stays sharp at every zoom and clicks land where they look.
The board (dot grid), the arrows and the selection handles are drawn by
``CanvasView`` itself. Every change is saved to the library as soon as it is made.
"""

from __future__ import annotations

import math
import re
import sqlite3
from typing import Callable

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gsk, Gtk, Pango, PangoCairo  # noqa: E402

from .store import CARD_COLORS, CARD_MIN_H, CARD_MIN_W, Card, Link, plain_text, word_count  # noqa: E402
from .ui import add_controller, plural  # noqa: E402

GRID = 24                   # board units between grid dots; cards snap to half of it
SNAP = GRID // 2
ZOOM_MIN, ZOOM_MAX = 0.2, 3.0
HANDLE_R = 7                # link handle radius, screen pixels
GRIP = 14                   # resize grip size, screen pixels
COLOR_NAMES = {"": "Default", "red": "Red", "orange": "Orange", "yellow": "Yellow",
               "green": "Green", "blue": "Blue", "purple": "Purple"}
# the same hues as the card CSS classes in style.css, for arrows and the thumbnail
COLOR_RGB = {"red": (0.88, 0.11, 0.14), "orange": (1.0, 0.47, 0.0), "yellow": (0.96, 0.76, 0.07),
             "green": (0.18, 0.76, 0.49), "blue": (0.21, 0.52, 0.89), "purple": (0.57, 0.25, 0.66)}


def note_markup(text: str) -> str:
    """A note's text for a label: '# heading' lines bold and larger, **bold**, *italic*."""
    out = []
    for line in text.split("\n"):
        esc = GLib.markup_escape_text(line)
        m = re.match(r"^(#{1,3})\s+(.*)$", esc)
        if m:
            size = {1: "x-large", 2: "large", 3: "medium"}[len(m[1])]
            out.append(f'<span size="{size}" weight="bold">{m[2]}</span>')
            continue
        esc = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", esc)
        esc = re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])", r"<i>\1</i>", esc)
        out.append(esc)
    return "\n".join(out)


# ── cards ──────────────────────────────────────────────────────
class CardWidget(Gtk.Widget):
    """One card, always exactly ``card.w`` × ``card.h`` board units; what doesn't fit is clipped."""

    def __init__(self, view: "CanvasView", card: Card):
        super().__init__()
        self.view, self.card = view, card
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.add_css_class("canvas-card")
        self.stack = Gtk.Stack()
        self.stack.set_parent(self)
        self.editor: Gtk.TextView | None = None
        self._save_id = 0
        self.refresh()

    def do_measure(self, orientation, _for_size):
        size = int(self.card.w if orientation == Gtk.Orientation.HORIZONTAL else self.card.h)
        return size, size, -1, -1

    def do_size_allocate(self, width, height, baseline):
        # content taller than the card runs off the bottom (and is clipped), never squashed upwards
        need = self.stack.measure(Gtk.Orientation.VERTICAL, width)[0]
        self.stack.allocate(width, max(height, need), baseline, None)

    def do_dispose(self):
        if getattr(self, "_save_id", 0):
            GLib.source_remove(self._save_id)
            self._save_id = 0
        if getattr(self, "stack", None) is not None:
            self.stack.unparent()
            self.stack = None
        Gtk.Widget.do_dispose(self)

    def set_selected(self, on: bool):
        (self.add_css_class if on else self.remove_css_class)("selected")

    def refresh(self):
        """Rebuild the contents from ``self.card`` (and, for chapter cards, the library)."""
        for c in self.get_css_classes():
            if c.startswith("color-") or c.startswith("kind-") or c == "missing":
                self.remove_css_class(c)
        self.add_css_class(f"kind-{self.card.kind}")
        if self.card.color:
            self.add_css_class(f"color-{self.card.color}")
        old = self.stack.get_child_by_name("view")
        if old:
            self.stack.remove(old)
        body = {"note": self._note_body, "chapter": self._chapter_body,
                "image": self._image_body}[self.card.kind]()
        self.stack.add_named(body, "view")
        if not self.editor:
            self.stack.set_visible_child_name("view")
        self.queue_resize()

    def _note_body(self) -> Gtk.Widget:
        text = self.card.text.strip()
        lbl = Gtk.Label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, xalign=0, yalign=0,
                        valign=Gtk.Align.START, margin_top=10, margin_bottom=10, margin_start=12,
                        margin_end=12)
        if text:
            lbl.set_markup(note_markup(self.card.text))
        else:
            lbl.set_label("Empty note — double-click to write")
            lbl.add_css_class("dim-label")
        return lbl

    def _chapter_body(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, margin_top=10, margin_bottom=10,
                      margin_start=12, margin_end=12)
        info = self.view.chapter_info(self.card.ref)
        if info is None:
            self.add_css_class("missing")
            title = Gtk.Label(label="Chapter deleted", xalign=0, wrap=True)
            title.add_css_class("card-heading")
            note = Gtk.Label(label="The chapter this card showed is no longer in the library.",
                             xalign=0, wrap=True)
            note.add_css_class("dim-label")
            box.append(title)
            box.append(note)
            return box
        book_title, ch = info
        eyebrow = Gtk.Label(label=book_title.upper(), xalign=0, ellipsize=Pango.EllipsizeMode.END)
        eyebrow.add_css_class("card-eyebrow")
        title = Gtk.Label(label=ch.title, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        title.add_css_class("card-heading")
        meta = Gtk.Label(label=plural(word_count(ch.content), "word") + (" · info" if ch.is_info else ""),
                         xalign=0)
        meta.add_css_class("dim-label")
        meta.add_css_class("caption")
        excerpt = Gtk.Label(label=plain_text(ch.content)[:400], xalign=0, yalign=0, wrap=True,
                            wrap_mode=Pango.WrapMode.WORD_CHAR, margin_top=4)
        excerpt.add_css_class("card-excerpt")
        for w in (eyebrow, title, meta, excerpt):
            box.append(w)
        return box

    def _image_body(self) -> Gtk.Widget:
        tex = self.view.texture(self.card.ref)
        if tex is None:
            lbl = Gtk.Label(label="Picture missing")
            lbl.add_css_class("dim-label")
            return lbl
        return Gtk.Picture(paintable=tex, content_fit=Gtk.ContentFit.COVER, can_shrink=True)

    # ── editing a note in place ──
    def start_edit(self):
        if self.card.kind != "note" or self.editor:
            return
        self.editor = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=10, bottom_margin=10,
                                   left_margin=12, right_margin=12, accepts_tab=False)
        self.editor.add_css_class("card-editor")
        self.editor.get_buffer().set_text(self.card.text)
        self.editor.get_buffer().connect("changed", lambda *_a: self._schedule_save())
        sw = Gtk.ScrolledWindow(child=self.editor, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.stack.add_named(sw, "edit")
        self.stack.set_visible_child_name("edit")
        self.add_css_class("editing")
        self.editor.grab_focus()

    def _text(self) -> str:
        buf = self.editor.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)

    def _schedule_save(self):
        if self._save_id:
            GLib.source_remove(self._save_id)
        self._save_id = GLib.timeout_add(800, self._save_text)

    def _save_text(self) -> bool:
        self._save_id = 0
        if self.editor and self._text() != self.card.text:
            self.card.text = self._text()
            self.view.save([self.card])
        return False

    def end_edit(self):
        if not self.editor:
            return
        if self._save_id:
            GLib.source_remove(self._save_id)
        self._save_text()
        sw, editor = self.stack.get_child_by_name("edit"), self.editor
        self.editor = None
        self.stack.set_visible_child_name("view")
        self.stack.remove(sw)
        sw.run_dispose()                # a text view lives on until it is disposed
        editor.run_dispose()
        self.remove_css_class("editing")
        self.refresh()


# ── the board ──────────────────────────────────────────────────
class CanvasView(Gtk.Widget):
    """An endless board. ``store`` is the library, ``canvas_id`` the canvas shown.

    ``on_open_chapter(chapter_id)``, ``on_undo_toast(message, undo)`` and ``on_add(kind, x, y)``
    (``kind`` "chapter" or "image", at board position x, y) are supplied by the page.
    """

    def __init__(self, store, canvas_id: str, textures, on_open_chapter: Callable[[str], None],
                 on_undo_toast: Callable[[str, Callable[[], None]], None],
                 on_add: Callable[[str, float, float], None]):
        super().__init__(focusable=True, hexpand=True, vexpand=True)
        self.store, self.canvas_id, self.textures = store, canvas_id, textures
        self.on_open_chapter, self.on_undo_toast, self.on_add = on_open_chapter, on_undo_toast, on_add
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.add_css_class("canvas-view")
        self.fixed = Gtk.Fixed()
        self.fixed.set_parent(self)

        self.cards: dict[str, Card] = {}
        self.widgets: dict[str, CardWidget] = {}
        self.links: list[Link] = []
        self.pan = [0.0, 0.0]
        self.zoom = 1.0
        self.snap = store.get_setting("canvas.snap", "1") == "1"
        self.selected: set[str] = set()
        self.selected_link: str | None = None
        self.editing: str | None = None
        self.hover: str | None = None
        self.pointer = (0.0, 0.0)
        self._drag: dict | None = None        # what the current drag is doing
        self._last_press = (0, 0.0, 0.0)
        self._link_to: tuple[float, float] | None = None
        self._band: tuple[float, float, float, float] | None = None
        self._chapters: dict[str, tuple | None] = {}
        self._order: list[Card] | None = None     # cards back to front; None when it must be worked out
        self.on_view_changed: Callable[[], None] | None = None
        self._install_controllers()
        self._install_actions()
        self.reload()

    # ── layout ──
    def do_measure(self, orientation, _for_size):
        return 0, 0, -1, -1

    def do_size_allocate(self, width, height, baseline):
        self.fixed.allocate(width, height, baseline, None)

    def do_dispose(self):
        # may run more than once (and again at finalize, after the attributes were dropped)
        if getattr(self, "fixed", None) is not None:
            self.fixed.unparent()
            self.fixed = None
        if getattr(self, "_menu", None) is not None:
            self._menu.unparent()
            self._menu = None
        Gtk.Widget.do_dispose(self)

    # ── data ──
    def reload(self):
        """(Re)load cards and links from the library; chapter cards show the chapters as they are now."""
        self._chapters.clear()
        if self.editing:
            self.widgets[self.editing].end_edit()
            self.editing = None
        for w in self.widgets.values():
            self.fixed.remove(w)
        self.widgets.clear()
        self.cards = {k.id: k for k in self.store.list_cards(self.canvas_id)}
        self._order = None
        self.links = self.store.list_links(self.canvas_id)
        self.selected &= set(self.cards)
        if self.selected_link not in {ln.id for ln in self.links}:
            self.selected_link = None
        for k in self.cards.values():
            self._add_widget(k)
        self.queue_draw()

    def _add_widget(self, card: Card):
        w = CardWidget(self, card)
        self.widgets[card.id] = w
        self.fixed.put(w, 0, 0)
        w.set_selected(card.id in self.selected)
        self._place(card.id)

    def chapter_info(self, chapter_id: str | None):
        """(book title, chapter) for a chapter card, or None if the chapter is gone."""
        if chapter_id not in self._chapters:
            ch = self.store.get_chapter(chapter_id) if chapter_id else None
            book = self.store.get_book(ch.book_id) if ch else None
            self._chapters[chapter_id] = (book.title, ch) if ch and book else None
        return self._chapters[chapter_id]

    def texture(self, image_id: str | None):
        return self.textures.get(image_id)

    def save(self, cards: list[Card]):
        self.store.update_cards(cards)

    def ordered(self) -> list[Card]:
        """Back to front. (Cached: hit testing asks on every pointer motion.)"""
        if self._order is None:
            self._order = sorted(self.cards.values(), key=lambda k: k.z)
        return self._order

    # ── coordinates ──
    def to_screen(self, x: float, y: float) -> tuple[float, float]:
        return x * self.zoom + self.pan[0], y * self.zoom + self.pan[1]

    def to_board(self, sx: float, sy: float) -> tuple[float, float]:
        return (sx - self.pan[0]) / self.zoom, (sy - self.pan[1]) / self.zoom

    def _place(self, card_id: str):
        k, w = self.cards[card_id], self.widgets[card_id]
        sx, sy = self.to_screen(k.x, k.y)
        t = Gsk.Transform().translate(Graphene.Point().init(sx, sy)).scale(self.zoom, self.zoom)
        self.fixed.set_child_transform(w, t)

    def _place_all(self):
        for cid in self.widgets:
            self._place(cid)
        self.queue_draw()
        if self.on_view_changed:
            self.on_view_changed()

    def set_view(self, x: float, y: float, zoom: float):
        self.pan = [x, y]
        self.zoom = max(ZOOM_MIN, min(ZOOM_MAX, zoom))
        self._place_all()

    def zoom_at(self, factor: float, sx: float | None = None, sy: float | None = None):
        if sx is None:
            sx, sy = self.get_width() / 2, self.get_height() / 2
        bx, by = self.to_board(sx, sy)
        self.zoom = max(ZOOM_MIN, min(ZOOM_MAX, self.zoom * factor))
        self.pan = [sx - bx * self.zoom, sy - by * self.zoom]
        self._place_all()

    def fit(self):
        """Zoom and scroll so every card is in view."""
        w, h = max(self.get_width(), 200), max(self.get_height(), 200)
        if not self.cards:
            self.set_view(w / 2, h / 3, 1.0)
            return
        x0 = min(k.x for k in self.cards.values())
        y0 = min(k.y for k in self.cards.values())
        x1 = max(k.x + k.w for k in self.cards.values())
        y1 = max(k.y + k.h for k in self.cards.values())
        pad = 48
        z = max(ZOOM_MIN, min(1.25, (w - 2 * pad) / max(x1 - x0, 1), (h - 2 * pad) / max(y1 - y0, 1)))
        self.set_view(w / 2 - (x0 + x1) / 2 * z, h / 2 - (y0 + y1) / 2 * z, z)

    def free_spot(self, w: float, h: float) -> tuple[float, float]:
        """A board position near the middle of the view that no card covers yet."""
        cx, cy = self.to_board(self.get_width() / 2, self.get_height() / 2)
        x, y = cx - w / 2, cy - h / 2
        for _ in range(40):
            if not any(x < k.x + k.w and k.x < x + w and y < k.y + k.h and k.y < y + h
                       for k in self.cards.values()):
                break
            x, y = x + GRID * 1.5, y + GRID * 1.5
        return self._snap(x), self._snap(y)

    def _snap(self, v: float) -> float:
        return round(v / SNAP) * SNAP if self.snap else v

    # ── adding & removing ──
    def add_card(self, kind: str, x: float, y: float, w: float, h: float, text: str = "",
                 ref: str | None = None, select: bool = True) -> Card:
        card = self.store.add_card(self.canvas_id, kind, self._snap(x), self._snap(y), w, h, text, ref)
        self.cards[card.id] = card
        self._order = None
        self._add_widget(card)
        if select:
            self.select({card.id})
        self.queue_draw()
        return card

    def add_link(self, src: str, dst: str) -> Link | None:
        link = self.store.add_link(self.canvas_id, src, dst)
        if link:
            self.links.append(link)
            self.queue_draw()
        return link

    def delete_selection(self):
        if self.selected_link:
            link = next(ln for ln in self.links if ln.id == self.selected_link)
            self.store.delete_link(link.id)
            self.links.remove(link)
            self.selected_link = None
            self.queue_draw()
            self.on_undo_toast("Connection deleted", self._undo_with(self.store, [], [link]))
            return
        if not self.selected:
            return
        cards, links = self.store.delete_cards(self.selected)
        for k in cards:
            self.fixed.remove(self.widgets.pop(k.id))
            self.cards.pop(k.id, None)
        self._order = None
        gone = {k.id for k in cards}
        self.links = [ln for ln in self.links if ln.src not in gone and ln.dst not in gone]
        self.selected.clear()
        self.queue_draw()
        self.on_undo_toast(f"{plural(len(cards), 'card')} deleted", self._undo_with(self.store, cards, links))

    def _undo_with(self, store, cards: list[Card], links: list[Link]) -> Callable[[], None]:
        """Undo for a deletion. It may run after the canvas was closed (the toast stays a few
        seconds), when this view is gone: the library is put right all the same."""
        def undo():
            try:
                store.restore_cards(cards, links)
            except sqlite3.IntegrityError:          # the canvas itself was deleted meanwhile
                return
            if getattr(self, "fixed", None) is not None:      # still on screen
                self.reload()
                self.select({k.id for k in cards})
                if self.on_view_changed:
                    self.on_view_changed()
        return undo

    # ── selection ──
    def select(self, ids: set[str], link: str | None = None):
        self.selected = set(ids)
        self.selected_link = link
        for cid, w in self.widgets.items():
            w.set_selected(cid in self.selected)
        self.queue_draw()

    def raise_cards(self, ids, front: bool = True):
        current = self.ordered()
        others = [k for k in current if k.id not in ids]
        moved = [k for k in current if k.id in ids]
        order = others + moved if front else moved + others
        if [k.id for k in order] == [k.id for k in current]:
            return          # already there: pressing a card mustn't rewrite every card on the canvas
        changed = []
        for z, k in enumerate(order, 1):
            if k.z != z:
                k.z = z
                changed.append(k)
        self._order = order
        for k in order:
            self.widgets[k.id].insert_before(self.fixed, None)
        self.save(changed)

    # ── hit testing (screen coordinates) ──
    def card_at(self, sx: float, sy: float) -> str | None:
        bx, by = self.to_board(sx, sy)
        for k in reversed(self.ordered()):
            if k.x <= bx <= k.x + k.w and k.y <= by <= k.y + k.h:
                return k.id
        return None

    def _handle_pos(self, card_id: str) -> tuple[float, float]:
        k = self.cards[card_id]
        return self.to_screen(k.x + k.w, k.y + k.h / 2)

    def _handle_at(self, sx, sy) -> str | None:
        for cid in list(self.selected) + ([self.hover] if self.hover else []):
            if cid in self.cards:
                hx, hy = self._handle_pos(cid)
                if math.hypot(sx - hx, sy - hy) <= HANDLE_R + 4:
                    return cid
        return None

    def _in_grip(self, card_id: str, sx, sy) -> bool:
        k = self.cards[card_id]
        ex, ey = self.to_screen(k.x + k.w, k.y + k.h)
        return ex - GRIP <= sx <= ex and ey - GRIP <= sy <= ey

    def _anchor(self, a: Card, b: Card):
        """Where an arrow from ``a`` towards ``b`` leaves ``a``: the middle of the facing side, and its normal."""
        ax, ay = a.x + a.w / 2, a.y + a.h / 2
        bx, by = b.x + b.w / 2, b.y + b.h / 2
        dx, dy = bx - ax, by - ay
        if abs(dx) / max(a.w, 1) >= abs(dy) / max(a.h, 1):
            side = 1 if dx >= 0 else -1
            return (ax + side * a.w / 2, ay), (side, 0)
        side = 1 if dy >= 0 else -1
        return (ax, ay + side * a.h / 2), (0, side)

    def _curve(self, link: Link):
        """The arrow's Bézier points in screen coordinates, or None if a card is missing."""
        a, b = self.cards.get(link.src), self.cards.get(link.dst)
        if not a or not b:
            return None
        (p0, n0), (p3, n3) = self._anchor(a, b), self._anchor(b, a)
        reach = max(40, math.hypot(p3[0] - p0[0], p3[1] - p0[1]) * 0.4)
        p1 = (p0[0] + n0[0] * reach, p0[1] + n0[1] * reach)
        p2 = (p3[0] + n3[0] * reach, p3[1] + n3[1] * reach)
        return [self.to_screen(*p) for p in (p0, p1, p2, p3)]

    @staticmethod
    def _bezier(pts, t):
        (x0, y0), (x1, y1), (x2, y2), (x3, y3) = pts
        u = 1 - t
        return (u ** 3 * x0 + 3 * u * u * t * x1 + 3 * u * t * t * x2 + t ** 3 * x3,
                u ** 3 * y0 + 3 * u * u * t * y1 + 3 * u * t * t * y2 + t ** 3 * y3)

    def link_at(self, sx, sy) -> str | None:
        best, best_d = None, 7.0
        for link in self.links:
            pts = self._curve(link)
            if not pts:
                continue
            prev = pts[0]
            for i in range(1, 25):
                cur = self._bezier(pts, i / 24)
                d = _seg_dist(sx, sy, prev, cur)
                if d < best_d:
                    best, best_d = link.id, d
                prev = cur
        return best

    # ── drawing ──
    def do_snapshot(self, snapshot):
        w, h = self.get_width(), self.get_height()
        fg = self.get_color()
        accent = _accent()
        self._draw_grid(snapshot, w, h, fg)
        ctx = snapshot.append_cairo(Graphene.Rect().init(0, 0, w, h))
        for link in self.links:
            self._draw_link(ctx, link, fg, accent)
        if self._drag and self._drag["mode"] == "link" and self._link_to:
            sx, sy = self._handle_pos(self._drag["card"])
            ctx.set_source_rgba(accent.red, accent.green, accent.blue, 1)
            ctx.set_line_width(2)
            ctx.set_dash([6, 4])
            ctx.move_to(sx, sy)
            ctx.line_to(*self._link_to)
            ctx.stroke()
            ctx.set_dash([])
        self.snapshot_child(self.fixed, snapshot)
        ctx = snapshot.append_cairo(Graphene.Rect().init(0, 0, w, h))
        for cid in self.selected | ({self.hover} if self.hover in self.cards else set()):
            self._draw_handles(ctx, cid, accent, cid in self.selected)
        if self._band:
            x0, y0, x1, y1 = self._band
            ctx.rectangle(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
            ctx.set_source_rgba(accent.red, accent.green, accent.blue, 0.12)
            ctx.fill_preserve()
            ctx.set_source_rgba(accent.red, accent.green, accent.blue, 0.8)
            ctx.set_line_width(1)
            ctx.stroke()

    def _draw_grid(self, snapshot, w, h, fg):
        step = GRID * self.zoom
        while step < 14:
            step *= 2
        dot = Gdk.RGBA()
        dot.red, dot.green, dot.blue, dot.alpha = fg.red, fg.green, fg.blue, 0.16
        ox, oy = self.pan[0] % step, self.pan[1] % step
        snapshot.push_repeat(Graphene.Rect().init(0, 0, w, h), Graphene.Rect().init(ox, oy, step, step))
        snapshot.append_color(dot, Graphene.Rect().init(ox, oy, 1.6, 1.6))
        snapshot.pop()

    def _draw_link(self, ctx, link: Link, fg, accent):
        pts = self._curve(link)
        if not pts:
            return
        src_color = COLOR_RGB.get(self.cards[link.src].color)
        sel = link.id == self.selected_link
        if sel:
            rgb, alpha, width = (accent.red, accent.green, accent.blue), 1.0, 3.0
        elif src_color:
            rgb, alpha, width = src_color, 0.9, 2.0
        else:
            rgb, alpha, width = (fg.red, fg.green, fg.blue), 0.55, 2.0
        ctx.set_source_rgba(*rgb, alpha)
        ctx.set_line_width(width)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        ctx.move_to(*pts[0])
        ctx.curve_to(*pts[1], *pts[2], *pts[3])
        ctx.stroke()
        # arrowhead along the curve's last tangent
        (x2, y2), (x3, y3) = pts[2], pts[3]
        ang = math.atan2(y3 - y2, x3 - x2)
        size = 9 + width
        ctx.move_to(x3, y3)
        ctx.line_to(x3 - size * math.cos(ang - 0.42), y3 - size * math.sin(ang - 0.42))
        ctx.line_to(x3 - size * math.cos(ang + 0.42), y3 - size * math.sin(ang + 0.42))
        ctx.close_path()
        ctx.fill()
        if link.label:
            mx, my = self._bezier(pts, 0.5)
            layout = PangoCairo.create_layout(ctx)
            layout.set_text(link.label, -1)
            fd = Pango.FontDescription.from_string("Sans 9")
            fd.set_size(int(max(7, 9 * min(self.zoom, 1.4)) * Pango.SCALE))
            layout.set_font_description(fd)
            tw, th = (v / Pango.SCALE for v in layout.get_size())
            bg = _window_bg()
            _rounded(ctx, mx - tw / 2 - 6, my - th / 2 - 3, tw + 12, th + 6, 6)
            ctx.set_source_rgba(bg.red, bg.green, bg.blue, 0.95)
            ctx.fill_preserve()
            ctx.set_source_rgba(*rgb, alpha)
            ctx.set_line_width(1)
            ctx.stroke()
            ctx.move_to(mx - tw / 2, my - th / 2)
            ctx.set_source_rgba(fg.red, fg.green, fg.blue, 0.9)
            PangoCairo.show_layout(ctx, layout)

    def _draw_handles(self, ctx, cid, accent, selected: bool):
        k = self.cards[cid]
        hx, hy = self._handle_pos(cid)
        bg = _window_bg()
        ctx.arc(hx, hy, HANDLE_R, 0, 2 * math.pi)
        ctx.set_source_rgba(bg.red, bg.green, bg.blue, 1)
        ctx.fill_preserve()
        ctx.set_source_rgba(accent.red, accent.green, accent.blue, 1)
        ctx.set_line_width(2)
        ctx.stroke()
        ctx.move_to(hx - 3, hy)
        ctx.line_to(hx + 3, hy)
        ctx.move_to(hx, hy - 3)
        ctx.line_to(hx, hy + 3)
        ctx.stroke()
        if selected:
            ex, ey = self.to_screen(k.x + k.w, k.y + k.h)
            ctx.set_source_rgba(accent.red, accent.green, accent.blue, 0.9)
            ctx.set_line_width(1.5)
            for i in (4, 8, 12):
                ctx.move_to(ex - i, ey - 3)
                ctx.line_to(ex - 3, ey - i)
            ctx.stroke()

    # ── input ──
    def _install_controllers(self):
        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        add_controller(self, drag)
        pan = Gtk.GestureDrag(button=Gdk.BUTTON_MIDDLE)
        pan.connect("drag-begin", lambda *_a: setattr(self, "_mid", list(self.pan)))
        pan.connect("drag-update", lambda _g, dx, dy: self.set_view(self._mid[0] + dx, self._mid[1] + dy, self.zoom))
        add_controller(self, pan)
        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._on_pressed)
        add_controller(self, click)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
        scroll.connect("scroll", self._on_scroll)
        add_controller(self, scroll)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", lambda *_a: self._set_hover(None))
        add_controller(self, motion)
        pinch = Gtk.GestureZoom()
        pinch.connect("begin", lambda *_a: setattr(self, "_pinch", self.zoom))
        pinch.connect("scale-changed", self._on_pinch)
        add_controller(self, pinch)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        add_controller(self, keys)

    def _editing_hit(self, sx, sy) -> bool:
        return bool(self.editing) and self.card_at(sx, sy) == self.editing

    def finish_editing(self):
        if self.editing and self.editing in self.widgets:
            self.widgets[self.editing].end_edit()
        self.editing = None

    def edit(self, card_id: str):
        if self.cards[card_id].kind != "note":
            return
        self.finish_editing()
        self.select({card_id})
        self.editing = card_id
        self.widgets[card_id].start_edit()

    def _on_drag_begin(self, gesture, sx, sy):
        if self._editing_hit(sx, sy):
            gesture.set_state(Gtk.EventSequenceState.DENIED)    # let the text editor have it
            return
        self.finish_editing()
        self.grab_focus()
        # double-clicks are spotted here: the drag claims every press, which resets a click gesture's count
        now = GLib.get_monotonic_time()
        last_t, lx, ly = self._last_press
        self._last_press = (now, sx, sy)
        if now - last_t < 400_000 and abs(sx - lx) < 6 and abs(sy - ly) < 6:
            self._last_press = (0, 0.0, 0.0)
            self._drag = {"mode": "none", "moved": False}
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._double_click(sx, sy)
            return
        shift = bool(gesture.get_current_event_state() & Gdk.ModifierType.SHIFT_MASK)
        handle = self._handle_at(sx, sy)
        card = self.card_at(sx, sy)
        if handle:
            self._drag = {"mode": "link", "card": handle}
            self._link_to = (sx, sy)
        elif card and card in self.selected and self._in_grip(card, sx, sy):
            k = self.cards[card]
            self._drag = {"mode": "resize", "card": card, "w": k.w, "h": k.h}
        elif card:
            if shift:
                self.select(self.selected ^ {card})
            elif card not in self.selected:
                self.select({card})
            self.raise_cards(self.selected)
            self._drag = {"mode": "move", "start": {cid: (self.cards[cid].x, self.cards[cid].y)
                                                     for cid in self.selected}}
        else:
            link = self.link_at(sx, sy)
            if link:
                self.select(set(), link)
                self._drag = {"mode": "none"}
            elif shift:
                self._drag = {"mode": "band", "x": sx, "y": sy}
            else:
                self._drag = {"mode": "pan", "pan": list(self.pan), "x": sx, "y": sy}
        self._drag["moved"] = False
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def _on_drag_update(self, gesture, dx, dy):
        d = self._drag
        if not d:
            return
        if abs(dx) + abs(dy) > 3:
            d["moved"] = True
        ok, sx, sy = gesture.get_start_point()
        if d["mode"] == "move":
            for cid, (x0, y0) in d["start"].items():
                k = self.cards[cid]
                k.x, k.y = self._snap(x0 + dx / self.zoom), self._snap(y0 + dy / self.zoom)
                self._place(cid)
            self.queue_draw()
        elif d["mode"] == "resize":
            k = self.cards[d["card"]]
            k.w = max(CARD_MIN_W, self._snap(d["w"] + dx / self.zoom))
            k.h = max(CARD_MIN_H, self._snap(d["h"] + dy / self.zoom))
            self.widgets[k.id].queue_resize()
            self.queue_draw()
        elif d["mode"] == "pan":
            self.set_view(d["pan"][0] + dx, d["pan"][1] + dy, self.zoom)
        elif d["mode"] == "link":
            self._link_to = (sx + dx, sy + dy)
            self._set_hover(self.card_at(sx + dx, sy + dy))
            self.queue_draw()
        elif d["mode"] == "band":
            self._band = (d["x"], d["y"], sx + dx, sy + dy)
            self.queue_draw()

    def _on_drag_end(self, gesture, dx, dy):
        d, self._drag = self._drag, None
        if not d:
            return
        ok, sx, sy = gesture.get_start_point()
        if d["mode"] == "move" and d["moved"]:
            self.save([self.cards[cid] for cid in d["start"]])
        elif d["mode"] == "resize":
            self.save([self.cards[d["card"]]])
        elif d["mode"] == "pan" and not d["moved"]:
            self.select(set())
        elif d["mode"] == "link":
            target = self.card_at(sx + dx, sy + dy)
            self._link_to = None
            if target and target != d["card"]:
                self.add_link(d["card"], target)
            elif not target and d["moved"]:
                # dropped on empty board: a new note there, already connected
                bx, by = self.to_board(sx + dx, sy + dy)
                note = self.add_card("note", bx - 110, by - 50, 220, 120)
                self.add_link(d["card"], note.id)
                self.edit(note.id)
            self.queue_draw()
        elif d["mode"] == "band":
            x0, y0, x1, y1 = self._band
            bx0, by0 = self.to_board(min(x0, x1), min(y0, y1))
            bx1, by1 = self.to_board(max(x0, x1), max(y0, y1))
            inside = {k.id for k in self.cards.values()
                      if k.x >= bx0 and k.y >= by0 and k.x + k.w <= bx1 and k.y + k.h <= by1}
            self._band = None
            self.select(self.selected | inside)
        if self.on_view_changed:
            self.on_view_changed()

    def _on_pressed(self, gesture, _n_press, sx, sy):
        if self._editing_hit(sx, sy):
            return                      # the text editor's own menu
        card, link = self.card_at(sx, sy), None
        if not card:
            link = self.link_at(sx, sy)
        self.finish_editing()
        if card and card not in self.selected:
            self.select({card})
        elif link:
            self.select(set(), link)
        self._context_menu(sx, sy, card, link)
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def _double_click(self, sx, sy):
        card, link = self.card_at(sx, sy), None
        if not card:
            link = self.link_at(sx, sy)
        if card:
            self.activate_card(card)
        elif link:
            self.edit_link_label(link, sx, sy)
        else:
            bx, by = self.to_board(sx, sy)
            self.edit(self.add_card("note", bx - 110, by - 60, 220, 120).id)

    def activate_card(self, card_id: str):
        k = self.cards[card_id]
        if k.kind == "note":
            self.edit(card_id)
        elif k.kind == "chapter" and self.chapter_info(k.ref):
            self.on_open_chapter(k.ref)

    def _on_scroll(self, controller, dx, dy):
        state = controller.get_current_event_state()
        if state & Gdk.ModifierType.CONTROL_MASK:
            self.zoom_at(1.1 ** (-dy if abs(dy) >= abs(dx) else -dx), *self.pointer)
            return True
        step = 1 if controller.get_unit() == Gdk.ScrollUnit.SURFACE else 40
        if state & Gdk.ModifierType.SHIFT_MASK and not dx:
            dx, dy = dy, 0
        self.set_view(self.pan[0] - dx * step, self.pan[1] - dy * step, self.zoom)
        return True

    def _on_pinch(self, _g, scale):
        target = self._pinch * scale
        self.zoom_at(target / self.zoom)

    def _set_hover(self, cid):
        if cid != self.hover:
            self.hover = cid
            self.queue_draw()

    def _on_motion(self, _c, sx, sy):
        self.pointer = (sx, sy)
        if self._drag:
            return
        card = self.card_at(sx, sy)
        handle = self._handle_at(sx, sy)
        self._set_hover(card or handle)
        if handle:
            self.set_cursor_from_name("crosshair")
        elif card and card in self.selected and self._in_grip(card, sx, sy):
            self.set_cursor_from_name("se-resize")
        elif card and card != self.editing:
            self.set_cursor_from_name("grab")
        else:
            self.set_cursor_from_name(None)

    def _on_key(self, _c, keyval, _code, state):
        if self.editing:
            if keyval == Gdk.KEY_Escape:
                cid = self.editing
                self.finish_editing()
                self.select({cid})
                self.grab_focus()
                return True
            return False
        ctrl = state & Gdk.ModifierType.CONTROL_MASK
        if keyval in (Gdk.KEY_Delete, Gdk.KEY_BackSpace, Gdk.KEY_KP_Delete):
            self.delete_selection()
            return True
        if keyval == Gdk.KEY_Escape and (self.selected or self.selected_link):
            self.select(set())
            return True
        if ctrl and keyval in (Gdk.KEY_a, Gdk.KEY_A):
            self.select(set(self.cards))
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and len(self.selected) == 1:
            self.activate_card(next(iter(self.selected)))
            return True
        if self.selected and keyval in (Gdk.KEY_Left, Gdk.KEY_Right, Gdk.KEY_Up, Gdk.KEY_Down):
            step = 1 if state & Gdk.ModifierType.SHIFT_MASK else SNAP
            dx = {Gdk.KEY_Left: -step, Gdk.KEY_Right: step}.get(keyval, 0)
            dy = {Gdk.KEY_Up: -step, Gdk.KEY_Down: step}.get(keyval, 0)
            for cid in self.selected:
                self.cards[cid].x += dx
                self.cards[cid].y += dy
                self._place(cid)
            self.save([self.cards[c] for c in self.selected])
            self.queue_draw()
            return True
        return False

    # ── menus ──
    def _install_actions(self):
        group = Gio.SimpleActionGroup()
        self._ctx_point = (0.0, 0.0)

        def add(name, cb, param=None):
            a = Gio.SimpleAction(name=name, parameter_type=param)
            a.connect("activate", lambda _a, p: cb(p))
            group.add_action(a)

        add("edit", lambda _p: self.selected and self.edit(next(iter(self.selected))))
        add("open", lambda _p: self.selected and self.activate_card(next(iter(self.selected))))
        add("delete", lambda _p: self.delete_selection())
        add("front", lambda _p: self.raise_cards(self.selected, True))
        add("back", lambda _p: self.raise_cards(self.selected, False))
        add("color", self._set_color, GLib.VariantType.new("s"))
        add("label", lambda _p: self.selected_link and self.edit_link_label(self.selected_link, *self._ctx_point))
        add("reverse", lambda _p: self._reverse_link())
        add("note-here", lambda _p: self.edit(self.add_card(
            "note", *self._at_ctx(220, 120), 220, 120).id))
        add("chapter-here", lambda _p: self.on_add("chapter", *self._at_ctx(260, 180)))
        add("image-here", lambda _p: self.on_add("image", *self._at_ctx(280, 200)))
        add("fit", lambda _p: self.fit())
        add("select-all", lambda _p: self.select(set(self.cards)))
        self.insert_action_group("cv", group)
        self._menu = Gtk.PopoverMenu(has_arrow=False)
        self._menu.set_parent(self)

    def _at_ctx(self, w, h):
        bx, by = self.to_board(*self._ctx_point)
        return bx - w / 2, by - h / 2

    def _context_menu(self, sx, sy, card, link):
        self._ctx_point = (sx, sy)
        menu = Gio.Menu()
        if card:
            k = self.cards[card]
            s = Gio.Menu()
            if len(self.selected) == 1 and k.kind == "note":
                s.append("Edit Text", "cv.edit")
            if len(self.selected) == 1 and k.kind == "chapter" and self.chapter_info(k.ref):
                s.append("Open Chapter", "cv.open")
            menu.append_section(None, s)
            colors = Gio.Menu()
            for key in CARD_COLORS:
                colors.append(COLOR_NAMES[key], f"cv.color::{key}")
            menu.append_submenu("Colour", colors)
            s = Gio.Menu()
            s.append("Bring to Front", "cv.front")
            s.append("Send to Back", "cv.back")
            menu.append_section(None, s)
            s = Gio.Menu()
            s.append(f"Delete {plural(len(self.selected), 'Card')}" if len(self.selected) > 1 else "Delete Card",
                     "cv.delete")
            menu.append_section(None, s)
        elif link:
            menu.append("Edit Label…", "cv.label")
            menu.append("Reverse Direction", "cv.reverse")
            s = Gio.Menu()
            s.append("Delete Connection", "cv.delete")
            menu.append_section(None, s)
        else:
            s = Gio.Menu()
            s.append("New Note Here", "cv.note-here")
            s.append("Add Chapter Here…", "cv.chapter-here")
            s.append("Add Picture Here…", "cv.image-here")
            menu.append_section(None, s)
            s = Gio.Menu()
            s.append("Select All", "cv.select-all")
            s.append("Fit to View", "cv.fit")
            menu.append_section(None, s)
        self._menu.set_menu_model(menu)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(sx), int(sy), 1, 1
        self._menu.set_pointing_to(rect)
        self._menu.popup()

    def _set_color(self, param):
        color = param.get_string()
        changed = [self.cards[c] for c in self.selected]
        for k in changed:
            k.color = color
            self.widgets[k.id].refresh()
        self.save(changed)
        self.queue_draw()

    def _reverse_link(self):
        link = next((ln for ln in self.links if ln.id == self.selected_link), None)
        if not link:
            return
        # (deleting and re-adding it lost the connection when the reverse one already existed)
        if self.store.reverse_link(link.id):
            link.src, link.dst = link.dst, link.src
            self.queue_draw()
        else:
            self.on_undo_toast("These cards are already connected the other way too", None)

    def edit_link_label(self, link_id: str, sx: float, sy: float):
        link = next((ln for ln in self.links if ln.id == link_id), None)
        if not link:
            return
        self.select(set(), link_id)
        pts = self._curve(link)
        if pts:
            sx, sy = self._bezier(pts, 0.5)
        entry = Gtk.Entry(text=link.label, placeholder_text="Label (e.g. “leads to”)", width_chars=22)
        pop = Gtk.Popover(child=entry)
        pop.set_parent(self)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(sx), int(sy), 1, 1
        pop.set_pointing_to(rect)

        def done(*_a):
            label = entry.get_text().strip()
            if link in self.links and label != link.label:      # Enter, then closing: save once
                link.label = label
                self.store.set_link_label(link.id, link.label)
                self.queue_draw()
            pop.popdown()

        entry.connect("activate", done)
        pop.connect("closed", lambda p: (done(), GLib.idle_add(p.unparent)))
        pop.popup()
        entry.grab_focus()


# ── helpers ────────────────────────────────────────────────────
def _seg_dist(px, py, a, b) -> float:
    (ax, ay), (bx, by) = a, b
    dx, dy = bx - ax, by - ay
    if dx == dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _rounded(ctx, x, y, w, h, r):
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    ctx.close_path()


def _accent() -> Gdk.RGBA:
    try:
        return Adw.StyleManager.get_default().get_accent_color_rgba()
    except (AttributeError, TypeError):
        c = Gdk.RGBA()
        c.parse("#3584e4")
        return c


def _window_bg() -> Gdk.RGBA:
    c = Gdk.RGBA()
    c.parse("#242428" if Adw.StyleManager.get_default().get_dark() else "#fafafb")
    return c


def draw_thumbnail(ctx, width: float, height: float, cards: list[Card], links: list[Link],
                   fg: Gdk.RGBA, accent: Gdk.RGBA) -> None:
    """A miniature of a canvas — cards as coloured blocks, links as lines — for the canvases grid."""
    if not cards:
        return
    x0 = min(k.x for k in cards)
    y0 = min(k.y for k in cards)
    x1 = max(k.x + k.w for k in cards)
    y1 = max(k.y + k.h for k in cards)
    pad = 14
    s = min((width - 2 * pad) / max(x1 - x0, 1), (height - 2 * pad) / max(y1 - y0, 1), 0.5)
    ox = (width - (x1 - x0) * s) / 2 - x0 * s
    oy = (height - (y1 - y0) * s) / 2 - y0 * s
    by_id = {k.id: k for k in cards}
    ctx.set_line_width(1.2)
    ctx.set_source_rgba(fg.red, fg.green, fg.blue, 0.35)
    for ln in links:
        a, b = by_id.get(ln.src), by_id.get(ln.dst)
        if a and b:
            ctx.move_to(ox + (a.x + a.w / 2) * s, oy + (a.y + a.h / 2) * s)
            ctx.line_to(ox + (b.x + b.w / 2) * s, oy + (b.y + b.h / 2) * s)
    ctx.stroke()
    for k in sorted(cards, key=lambda c: c.z):
        rgb = COLOR_RGB.get(k.color)
        _rounded(ctx, ox + k.x * s, oy + k.y * s, max(k.w * s, 3), max(k.h * s, 3), min(4, k.w * s / 4))
        if rgb:
            ctx.set_source_rgba(*rgb, 0.55)
        elif k.kind == "chapter":
            ctx.set_source_rgba(accent.red, accent.green, accent.blue, 0.45)
        else:
            ctx.set_source_rgba(fg.red, fg.green, fg.blue, 0.22)
        ctx.fill()
