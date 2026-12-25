"""The reading surface: rendered Markdown in a locked-down WebKit view.

Privacy hardening:
  * an *ephemeral* network session — no cookies, cache or storage on disk;
  * page scripts, plugins, WebGL/WebAudio, media and developer tools disabled.
    The page itself can never run JavaScript (``enable-javascript-markup`` is
    off and the CSP allows no scripts); only Midgar runs two one-line scripts
    of its own, in an isolated world, to read and restore the scroll position;
  * a strict Content-Security-Policy that allows no network fetches at all
    (images are inlined as data: URIs from the local database);
  * every navigation is intercepted: links open in your browser only when you
    click them, and nothing else ever loads.
"""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")
from gi.repository import Adw, Gdk, GLib, Gtk, WebKit  # noqa: E402

from . import markdown  # noqa: E402
from .attachments import PDF_MIME  # noqa: E402
from .images import data_uri  # noqa: E402
from .ui import follow_style  # noqa: E402

# Reading position is kept as a fraction of the page height, so it survives text-size changes.
_GET_POS = "(() => { const h = document.documentElement.scrollHeight; return h > 0 ? scrollY / h : 0; })()"
_SET_POS = "scrollTo(0, %f * document.documentElement.scrollHeight); 0"
_WORLD = "midgar"

CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src 'none'"

_LIGHT = dict(fg="#1f1f24", dim="#5e5c64", rule="#deddda", accent="#1c71d8", code="#f1f0ee",
              quote="#3d3846", sel="#c0d8f5", plus="#1a7f37", minus="#cf222e")
_DARK = dict(fg="#e8e6e3", dim="#9a9996", rule="#3a3a40", accent="#78aeed", code="#2a2a30",
             quote="#c0bfbc", sel="#264b78", plus="#3fb950", minus="#f85149")

_CSS = """
:root { color-scheme: %(scheme)s; }
html { font-size: %(size)spx; }
body {
  margin: 0; padding: 48px 32px 96px; background: transparent; color: %(fg)s;
  font-family: %(family)s; line-height: 1.72; font-kerning: normal;
  text-rendering: optimizeLegibility; hyphens: auto; -webkit-hyphens: auto;
}
::selection { background: %(sel)s; }
main { max-width: %(measure)sem; margin: 0 auto; }
.eyebrow { font-family: system-ui, sans-serif; font-size: .72rem; font-weight: 700;
  letter-spacing: .14em; text-transform: uppercase; color: %(accent)s; margin: 0 0 .6rem; }
h1.chapter-title { font-size: 2.3rem; line-height: 1.15; margin: 0 0 2.4rem; font-weight: 700;
  letter-spacing: -.01em; padding-bottom: 1.4rem; border-bottom: 1px solid %(rule)s; }
h1, h2, h3, h4, h5, h6 { line-height: 1.25; margin: 2.2em 0 .7em; font-weight: 700; }
h1 { font-size: 1.9rem; } h2 { font-size: 1.5rem; } h3 { font-size: 1.25rem; }
h4, h5, h6 { font-size: 1.05rem; }
p { margin: 0 0 1.1em; }
a { color: %(accent)s; text-decoration-thickness: 1px; text-underline-offset: 3px; }
strong { font-weight: 700; }
blockquote { margin: 1.6em 0; padding: .1em 0 .1em 1.3em; border-left: 3px solid %(accent)s;
  color: %(quote)s; font-style: italic; }
hr { border: 0; text-align: center; margin: 2.6em 0; }
hr::before { content: "\\2042"; color: %(dim)s; font-size: 1.2rem; letter-spacing: .5em; }
code { font-family: "JetBrains Mono", "Cascadia Code", "Fira Code", "DejaVu Sans Mono", monospace;
  font-size: .86em; background: %(code)s; padding: .12em .38em; border-radius: 5px; }
pre { background: %(code)s; padding: 1em 1.2em; border-radius: 10px; overflow-x: auto; line-height: 1.5; }
pre code { background: none; padding: 0; font-size: .84em; }
ul, ol { padding-left: 1.6em; margin: 0 0 1.1em; } li { margin: .25em 0; }
img { display: block; max-width: 100%%; height: auto; margin: 1.8em auto; border-radius: 8px; }
.table-wrap { overflow-x: auto; margin: 1.6em 0; }
table { border-collapse: collapse; width: 100%%; font-size: .92em; font-family: system-ui, sans-serif; }
th, td { border-bottom: 1px solid %(rule)s; padding: .55em .8em; text-align: left; }
th { font-weight: 700; }
.img-note { display: inline-block; font-family: system-ui, sans-serif; font-size: .8rem; color: %(dim)s;
  border: 1px dashed %(rule)s; border-radius: 6px; padding: .3em .7em; }
.empty { color: %(dim)s; font-style: italic; }
a.embed { display: block; width: fit-content; max-width: 100%%; margin: 1.8em auto; padding: 14px 14px 10px;
  border: 1px solid %(rule)s; border-radius: 12px; background: %(code)s; text-decoration: none; color: inherit; }
a.embed img { margin: 0 auto 10px; max-height: 380px; border-radius: 3px; box-shadow: 0 1px 4px rgba(0,0,0,.28); }
.embed-caption { display: block; text-align: center; font-family: system-ui, sans-serif; font-size: .82rem;
  color: %(accent)s; }
nav.pager { display: flex; justify-content: space-between; gap: 16px; margin-top: 4rem; padding-top: 1.4rem;
  border-top: 1px solid %(rule)s; font-family: system-ui, sans-serif; font-size: .9rem; }
nav.pager a { text-decoration: none; display: flex; flex-direction: column; max-width: 48%%; }
nav.pager a.next { margin-left: auto; text-align: right; }
/* diffs (version history) */
body.diffdoc { padding: 20px 20px 64px; }
main.wide { max-width: 62em; }
.diff-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 8px 16px;
  font-family: system-ui, sans-serif; font-size: .82rem; margin: 0 0 12px; }
.diff-labels { color: %(dim)s; } .arrow { color: %(dim)s; padding: 0 .2em; }
.diff-stats span { font-weight: 700; margin-left: .9em; font-variant-numeric: tabular-nums; }
.diff-stats .plus { color: %(plus)s; } .diff-stats .minus { color: %(minus)s; } .diff-stats .same { color: %(dim)s; }
.diff-title { font-family: system-ui, sans-serif; font-size: .85rem; margin: 0 0 12px; }
.diff-title del { color: %(minus)s; } .diff-title ins { color: %(plus)s; text-decoration: none; }
table.diff { width: 100%%; table-layout: fixed; font-family: system-ui, sans-serif;
  font-size: .8rem; line-height: 1.55; border: 1px solid %(rule)s; border-radius: 8px; overflow: hidden;
  border-spacing: 0; border-collapse: separate; }
table.diff td { padding: 1px 8px; vertical-align: top; border: 0; }
table.diff col.ln { width: 3.4em; } table.diff col.sign { width: 1.4em; }
table.diff td.ln { width: 3.2em; text-align: right; color: %(dim)s; font-variant-numeric: tabular-nums;
  font-size: .72rem; padding-top: 3px; user-select: none; -webkit-user-select: none; }
table.diff td.sign { width: 1em; padding: 1px 2px; text-align: center; user-select: none; -webkit-user-select: none; }
table.diff td.code { white-space: pre-wrap; overflow-wrap: anywhere; }
tr.add td { background: rgba(46, 160, 67, .15); } tr.add td.ln { background: rgba(46, 160, 67, .25); }
tr.del td { background: rgba(248, 81, 73, .13); } tr.del td.ln { background: rgba(248, 81, 73, .22); }
tr.add td.sign { color: %(plus)s; } tr.del td.sign { color: %(minus)s; }
tr.add ins { background: rgba(46, 160, 67, .42); text-decoration: none; border-radius: 3px; }
tr.del del { background: rgba(248, 81, 73, .42); text-decoration: none; border-radius: 3px; }
tr.gap td { background: %(code)s; color: %(dim)s; font-size: .74rem; text-align: center; padding: 4px; }
nav.pager small { color: %(dim)s; font-size: .72rem; text-transform: uppercase; letter-spacing: .1em; }
"""

FONT_FAMILIES = {
    "serif": '"Source Serif 4", "Noto Serif", "Literata", "Charter", "DejaVu Serif", Georgia, serif',
    "sans": '"Inter", "Adwaita Sans", "Cantarell", "Noto Sans", system-ui, sans-serif',
}


def _harden(settings: WebKit.Settings) -> None:
    for prop, value in (
        # "enable-javascript" only lets the app evaluate its own scripts (see module docstring);
        # with markup scripts off, <script>, on* handlers and javascript: URLs never run.
        ("enable-javascript", True), ("enable-javascript-markup", False),
        ("enable-developer-extras", False), ("enable-webgl", False), ("enable-webaudio", False),
        ("enable-media", False), ("enable-media-stream", False), ("enable-mediasource", False),
        ("enable-html5-local-storage", False), ("enable-html5-database", False),
        ("enable-page-cache", False), ("enable-dns-prefetching", False),
        ("allow-file-access-from-file-urls", False), ("allow-universal-access-from-file-urls", False), ("enable-back-forward-navigation-gestures", False),
        ("javascript-can-open-windows-automatically", False), ("enable-encrypted-media", False),
        ("enable-webrtc", False), ("enable-smooth-scrolling", True),
    ):
        if settings.find_property(prop) is not None:
            settings.set_property(prop, value)


class ReaderView(Gtk.Box):
    """Renders Markdown. ``on_pager('prev'|'next')`` is called for in-page navigation links."""

    def __init__(self, store, on_pager: Callable[[str], None] | None = None,
                 on_open_pdf: Callable[[str], None] | None = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, vexpand=True, hexpand=True)
        self.store = store
        self.on_pager = on_pager
        self.on_open_pdf = on_open_pdf
        self._pdf_cards: dict[str, dict] = {}
        session = WebKit.NetworkSession.new_ephemeral()
        self.web = WebKit.WebView(network_session=session, vexpand=True, hexpand=True)
        _harden(self.web.get_settings())
        self.web.set_background_color(Gdk.RGBA(0, 0, 0, 0))
        self.web.connect("decide-policy", self._on_policy)
        self.web.connect("context-menu", lambda *_a: True)   # no "Inspect element"/"Open link" menu
        self.web.connect("load-changed", self._on_load_changed)
        self.append(self.web)
        self._last: tuple | None = None
        # reading position: tracked only for pages shown with a ``position_key``
        self._key: str | None = None
        self._gen = 0                 # bumped on every load, to drop answers about an older page
        self._tracking = False        # True once the saved position has been restored
        self._positions: dict[str, float] = {}
        self._tick_id = 0
        self.connect("map", lambda *_a: self._start_ticking())
        self.connect("unmap", lambda *_a: self._stop_ticking())
        self.zoom = float(store.get_setting("reader.zoom", "1.0") or 1.0)
        self.family = store.get_setting("reader.font", "serif") or "serif"
        self.measure = store.get_setting("reader.measure", "38") or "38"
        self._style: tuple | None = None   # (dark, accent) the shown page was rendered with
        follow_style(self, self._on_style, "accent-color")

    # ── rendering ────────────────────────────────────────────
    def _resolve(self, image_id: str):
        img = self.store.get_image(image_id)
        if not img:
            return None
        if img[0] == PDF_MIME:
            return self._pdf_card(image_id, img[1])
        return data_uri(*img)

    def _pdf_card(self, image_id: str, data: bytes) -> dict:
        """A preview card for a PDF embedded in a chapter: first page, title, page count."""
        if image_id not in self._pdf_cards:
            from .pdf_view import PdfError, open_document, render_png
            card = {"href": f"midgar-pdf:{image_id}", "src": None, "caption": "PDF — open"}
            try:
                doc = open_document(data)
                n = doc.get_n_pages()
                card["src"] = data_uri("image/png", render_png(doc.get_page(0), 480))
                card["caption"] = f"{doc.get_title() or 'PDF'} · {n} page{'s' if n != 1 else ''} — open"
            except PdfError:
                card["caption"] = "PDF (password-protected or damaged) — open"
            self._pdf_cards[image_id] = card
        return self._pdf_cards[image_id]

    def show(self, eyebrow: str, title: str, body_md: str, prev_title: str | None = None,
             next_title: str | None = None, position_key: str | None = None) -> None:
        """Render a chapter. With ``position_key``, the scroll position is remembered under that key
        and restored the next time the same key is shown."""
        self._last = (self.show, (eyebrow, title, body_md, prev_title, next_title, position_key))
        self._key, self._tracking = position_key, False
        self._gen += 1
        body = markdown.render(body_md, self._resolve) if body_md.strip() else \
            '<p class="empty">This chapter is empty.</p>'
        pager = ""
        if prev_title or next_title:
            pager = '<nav class="pager">'
            if prev_title:
                pager += f'<a class="prev" href="midgar-nav:prev"><small>Previous</small>{markdown.esc(prev_title)}</a>'
            if next_title:
                pager += f'<a class="next" href="midgar-nav:next"><small>Next</small>{markdown.esc(next_title)}</a>'
            pager += "</nav>"
        self._load(f'<main><p class="eyebrow">{markdown.esc(eyebrow)}</p>'
                   f'<h1 class="chapter-title">{markdown.esc(title)}</h1>{body}{pager}</main>')

    def show_html(self, fragment: str) -> None:
        """Show trusted, already-escaped HTML (e.g. a diff) in a wide layout."""
        self._last = (self.show_html, (fragment,))
        self._key, self._tracking = None, False
        self._gen += 1
        self._load(f'<main class="wide">{fragment}</main>', body_class="diffdoc")

    @staticmethod
    def _current_style() -> tuple[bool, str | None]:
        sm = Adw.StyleManager.get_default()
        try:   # follow the system accent colour where libadwaita exposes it (1.6+)
            rgba = sm.get_accent_color_rgba()
            accent = "#%02x%02x%02x" % tuple(int(c * 255) for c in (rgba.red, rgba.green, rgba.blue))
        except (AttributeError, TypeError):
            accent = None
        return sm.get_dark(), accent

    def _on_style(self) -> None:
        if self._style is not None and self._style != self._current_style():
            self.refresh()

    def _load(self, main_html: str, body_class: str = "") -> None:
        self._style = self._current_style()
        dark, accent = self._style
        palette = dict(_DARK if dark else _LIGHT)
        if accent:
            palette["accent"] = accent
        css = _CSS % dict(palette, scheme="dark" if dark else "light", size=round(17 * self.zoom, 1),
                          family=FONT_FAMILIES.get(self.family, FONT_FAMILIES["serif"]), measure=self.measure)
        html = (f'<!doctype html><html><head><meta charset="utf-8">'
                f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
                f'<style>{css}</style></head><body class="{body_class}">{main_html}</body></html>')
        if self.web is not None:
            self.web.load_html(html, "about:blank")

    def teardown(self) -> None:
        """Free the WebKit view for good (the page or dialog showing this reader has closed)."""
        self._stop_ticking()
        self._last = None
        if self.web is not None:
            web, self.web = self.web, None
            self.remove(web)
            web.run_dispose()

    def refresh(self) -> None:
        if self._last:
            fn, args = self._last
            fn(*args)

    # ── reading position ─────────────────────────────────────
    def _eval(self, script: str, on_value: Callable[[float], None] | None = None) -> None:
        if self.web is None:
            return
        gen = self._gen

        def done(web, res):
            try:
                value = web.evaluate_javascript_finish(res)
            except GLib.Error:
                return
            if gen == self._gen and on_value is not None:   # still the same page
                on_value(value.to_double())

        self.web.evaluate_javascript(script, -1, _WORLD, None, None, done)

    def _saved_position(self, key: str) -> float:
        if key not in self._positions:
            try:
                self._positions[key] = float(self.store.get_setting("read." + key, "0") or 0)
            except ValueError:
                self._positions[key] = 0.0
        return self._positions[key]

    def _on_load_changed(self, _web, event):
        if event != WebKit.LoadEvent.FINISHED or not self._key:
            return
        frac = self._saved_position(self._key)
        if frac > 0:
            self._eval(_SET_POS % frac, lambda _v: setattr(self, "_tracking", True))
        else:
            self._tracking = True

    def _start_ticking(self):
        if not self._tick_id:
            self._tick_id = GLib.timeout_add(1000, self._tick)

    def _stop_ticking(self):
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = 0

    def _tick(self) -> bool:
        if self._key and self._tracking:
            key = self._key

            def got(frac: float):
                frac = round(max(0.0, min(1.0, frac)), 4)
                if self._positions.get(key) != frac:
                    self._positions[key] = frac
                    self.store.set_setting("read." + key, str(frac))

            self._eval(_GET_POS, got)
        return True

    # ── preferences ──────────────────────────────────────────
    def set_zoom(self, zoom: float) -> None:
        self.zoom = max(0.6, min(2.2, round(zoom, 2)))
        self.store.set_setting("reader.zoom", str(self.zoom))
        self.refresh()

    def set_family(self, family: str) -> None:
        self.family = family
        self.store.set_setting("reader.font", family)
        self.refresh()

    # ── navigation policy ────────────────────────────────────
    def _on_policy(self, _web, decision, kind):
        if kind == WebKit.PolicyDecisionType.RESPONSE:
            decision.use()
            return True
        action = decision.get_navigation_action()
        uri = action.get_request().get_uri() or ""
        if kind == WebKit.PolicyDecisionType.NAVIGATION_ACTION and uri.startswith("about:blank") \
                and action.get_navigation_type() != WebKit.NavigationType.LINK_CLICKED:
            decision.use()          # our own load_html()
            return True
        decision.ignore()
        if action.get_navigation_type() == WebKit.NavigationType.LINK_CLICKED:
            if uri.startswith("midgar-nav:") and self.on_pager:
                self.on_pager(uri.split(":", 1)[1])
            elif uri.startswith("midgar-pdf:") and self.on_open_pdf:
                self.on_open_pdf(uri.split(":", 1)[1])
            elif uri.split(":", 1)[0].lower() in ("http", "https", "mailto", "tel"):
                Gtk.UriLauncher(uri=uri).launch(self.get_root(), None, None, None)
        return True
