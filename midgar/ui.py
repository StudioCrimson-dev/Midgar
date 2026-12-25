"""Small shared UI helpers: dialogs, file pickers, labels."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def counts_label(regular: int, info: int) -> str:
    text = plural(regular, "chapter")
    if info:
        text += f" · {info} info"
    return text


def confirm(parent: Gtk.Widget, heading: str, body: str, action_label: str,
            on_confirm: Callable[[], None], destructive: bool = True) -> None:
    dlg = Adw.AlertDialog(heading=heading, body=body)
    dlg.add_response("cancel", "Cancel")
    dlg.add_response("ok", action_label)
    dlg.set_response_appearance(
        "ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("cancel")
    dlg.set_close_response("cancel")
    dlg.connect("response", lambda _d, r: on_confirm() if r == "ok" else None)
    dlg.present(parent)


def _filter(name: str, patterns: list[str] = (), mimes: list[str] = ()) -> Gtk.FileFilter:
    f = Gtk.FileFilter(name=name)
    for p in patterns:
        f.add_pattern(p)
    for m in mimes:
        f.add_mime_type(m)
    return f


def _filters(*filters: Gtk.FileFilter) -> Gio.ListStore:
    store = Gio.ListStore.new(Gtk.FileFilter)
    for f in filters:
        store.append(f)
    return store


IMAGE_FILTER = ("Images", [], ["image/png", "image/jpeg", "image/webp", "image/gif", "image/svg+xml"])
PDF_FILTER = ("PDF documents", ["*.pdf", "*.PDF"], ["application/pdf"])
ATTACH_FILTER = ("Pictures and PDFs", ["*.pdf", "*.PDF"],
                 ["image/png", "image/jpeg", "image/webp", "image/gif", "image/svg+xml", "application/pdf"])
MARKDOWN_FILTER = ("Markdown, pictures and PDFs",
                   ["*.md", "*.markdown", "*.mdown", "*.txt", "*.MD", "*.pdf", "*.PDF"],
                   ["text/markdown", "image/png", "image/jpeg", "image/webp", "image/gif", "image/svg+xml",
                    "application/pdf"])
BACKUP_FILTER = ("Midgar backups", ["*.midgar", "*.db"], [])
ZIP_FILTER = ("Zip archives", ["*.zip"], ["application/zip"])
CANVAS_BACKUP_FILTER = ("Midgar canvas backups", ["*.midgar-canvases"], [])


def _cancelled(err: GLib.Error) -> bool:
    return err.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED) or \
        err.matches(Gtk.dialog_error_quark(), Gtk.DialogError.CANCELLED)


def pick_files(window: Gtk.Window, title: str, flt: tuple, callback: Callable[[list[Gio.File]], None],
               multiple: bool = True) -> None:
    dlg = Gtk.FileDialog(title=title, modal=True, filters=_filters(_filter(*flt)))

    def done(d, res):
        try:
            if multiple:
                model = d.open_multiple_finish(res)
                files = [model.get_item(i) for i in range(model.get_n_items())]
            else:
                files = [d.open_finish(res)]
        except GLib.Error as err:
            if not _cancelled(err):
                raise
            return
        if files:
            callback(files)

    (dlg.open_multiple if multiple else dlg.open)(window, None, done)


def pick_save(window: Gtk.Window, title: str, initial_name: str, flt: tuple,
              callback: Callable[[Gio.File], None]) -> None:
    dlg = Gtk.FileDialog(title=title, modal=True, initial_name=initial_name, filters=_filters(_filter(*flt)))

    def done(d, res):
        try:
            f = d.save_finish(res)
        except GLib.Error as err:
            if not _cancelled(err):
                raise
            return
        if f:
            callback(f)

    dlg.save(window, None, done)


def read_file(f: Gio.File) -> tuple[str, bytes]:
    ok, data, _etag = f.load_contents(None)
    return f.get_basename() or "file", bytes(data)


# ── freeing widgets ─────────────────────────────────────────────
# A signal handler on a widget's event controller (or on one of its children) that refers back to
# the widget makes a reference cycle that runs through C, where Python's garbage collector can't
# follow it: a row, card or page that has left the window would stay in memory for good, together
# with its WebKit view or rendered PDF pages. Disposing a widget drops its controllers and
# handlers, which breaks the cycle. Only widgets Midgar itself detached are disposed — never
# GTK's own internal children, which their parents may still be using.

_MINE = "midgar"        # the name given to every event controller Midgar adds


def add_controller(widget: Gtk.Widget, controller: Gtk.EventController) -> Gtk.EventController:
    """``widget.add_controller(controller)``, marked as Midgar's so it can be removed on teardown."""
    controller.set_name(_MINE)
    widget.add_controller(controller)
    return controller


def _drop_controllers(root: Gtk.Widget) -> tuple[list[Gtk.Widget], list[Gtk.Widget]]:
    """Remove Midgar's event controllers from ``root`` and everything inside it. Returns Midgar's
    own widgets found inside (outermost first) and the text widgets.

    Disposing a widget leaves its controllers in place, and a controller whose handler refers to
    its widget keeps that widget alive; removing the controller frees both. GTK's own controllers
    are left alone (widgets may still use them while they are taken down)."""
    ours, texts, todo = [], [], [root]
    while todo:
        w = todo.pop(0)
        if w is not root and type(w).__module__.startswith("midgar."):
            ours.append(w)
        if isinstance(w, (Gtk.Text, Gtk.TextView)):
            texts.append(w)
        mine = [c for c in w.observe_controllers() if c.get_name() == _MINE]
        for c in mine:
            w.remove_controller(c)
        child = w.get_first_child()
        while child is not None:
            todo.append(child)
            child = child.get_next_sibling()
    return ours, texts


def dispose_detached(widget: Gtk.Widget, forget: bool = False) -> None:
    """Free a widget that is out of its parent: its ``teardown()`` (if it has one) runs, Midgar's
    controllers inside it are removed and the widget is disposed.

    ``forget`` (for closed pages and dialogs) also drops the Python attributes, the last
    references into its widget tree, so GTK can free the whole tree. Nothing may use the object
    afterwards."""
    if widget.get_parent() is not None:
        return
    teardown = getattr(widget, "teardown", None)
    if teardown is not None:
        teardown()
    inner, texts = _drop_controllers(widget)
    widget.run_dispose()                # unparents its child; GTK frees what nothing else holds
    if not forget:
        return
    widget.__dict__.clear()
    # Midgar's own widgets inside (a reader, a PDF view…) are held by handlers on their own
    # children; once GTK has taken them out of the dying tree, dispose them too (outermost first).
    for w in inner:
        if w.get_parent() is None:
            w.run_dispose()
        w.__dict__.clear()
    # GTK's text widgets keep themselves alive until they are disposed (and with them any handler
    # that refers back to a page).
    for w in texts:
        if w.get_parent() is None:
            w.run_dispose()


def release_when_gone(widget: Gtk.Widget, tries: int = 80) -> None:
    """Free ``widget`` once it has left the window (a popped page or a closed dialog, after their
    closing animation)."""
    def check():
        nonlocal tries
        if widget.get_parent() is None:
            dispose_detached(widget, forget=True)
            return False
        tries -= 1
        return tries > 0

    GLib.timeout_add(250, check)


def clear_children(container: Gtk.Widget) -> None:
    """Remove every child of a Gtk.ListBox / Gtk.FlowBox / Gtk.Box and free them. Disposal waits
    for an idle moment: this is often called from a signal handler of one of those children."""
    old = []
    child = container.get_first_child()
    while child is not None:
        old.append(child)
        child = child.get_next_sibling()
    if hasattr(container, "remove_all"):
        container.remove_all()
    else:
        for c in old:
            container.remove(c)
    if old:
        GLib.idle_add(lambda: [dispose_detached(c) for c in old] and False)


def follow_style(widget: Gtk.Widget, callback: Callable[[], None], *props: str) -> None:
    """Call ``callback`` when the light/dark style (or another StyleManager property in ``props``)
    changes, but only while ``widget`` is in a window.

    The StyleManager lives for the whole run: a handler connected to it for good would keep every
    closed page (and its WebKit view) alive. So the handlers are connected on realize and dropped on
    unrealize; on realize ``callback`` also runs, in case the style changed while it was away.
    """
    sm = Adw.StyleManager.get_default()
    names = [p for p in ("dark", *props) if sm.find_property(p) is not None]
    ids: list[int] = []

    def on_realize(_w):
        if not ids:
            ids.extend(sm.connect(f"notify::{p}", lambda *_a: callback()) for p in names)
            callback()

    def on_unrealize(_w):
        while ids:
            sm.disconnect(ids.pop())

    widget.connect("realize", on_realize)
    widget.connect("unrealize", on_unrealize)


def shortcut(widget: Gtk.Widget, accel: str, handler: Callable[[], bool | None],
             scope: Gtk.ShortcutScope = Gtk.ShortcutScope.LOCAL) -> None:
    """Attach a keyboard shortcut handled while focus is inside ``widget``."""
    ctrl = getattr(widget, "_midgar_shortcuts", None)
    if ctrl is None:
        ctrl = add_controller(widget, Gtk.ShortcutController(scope=scope))
        widget._midgar_shortcuts = ctrl

    def cb(*_a):
        res = handler()
        return True if res is None else bool(res)

    ctrl.add_shortcut(Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string(accel),
                                   action=Gtk.CallbackAction.new(cb)))
