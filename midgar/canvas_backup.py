"""Backing up and restoring canvases, on their own, separately from the library.

A canvas backup is a zip file (``*.midgar-canvases``) holding ``canvases.json``
— every card and connection — and an ``images/`` folder with the pictures on
the canvases, byte-for-byte.

Chapter cards point at chapters by id. The backup also notes each one's book
and chapter title, so restoring into a library where the chapters have other
ids (e.g. books brought back from a Markdown export) can find them again.
Restoring never touches canvases that aren't in the backup; ones that are, are
replaced by the backed-up version, after a safety copy of the current
canvases has been written. No GTK here, so it can be tested headlessly.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from . import VERSION
from .store import CARD_KINDS, Card, Link, Store
from .transfer import _ext_for

FORMAT = "midgar-canvases"
FORMAT_VERSION = 1
EXTENSION = ".midgar-canvases"
_INDEX = "canvases.json"


class CanvasBackupError(Exception):
    """A user-presentable problem with a canvas backup file."""


@dataclass
class CanvasBackup:
    path: Path
    created: str
    canvases: list[dict]
    images: dict[str, dict]          # image id → {"file", "mime"}

    @property
    def titles(self) -> list[str]:
        return [c["title"] for c in self.canvases]


@dataclass
class RestoreResult:
    added: int = 0
    replaced: int = 0
    relinked: int = 0               # chapter cards found again by book and chapter title
    unresolved: int = 0             # chapter cards whose chapter isn't in this library
    safety: Path | None = None
    titles: list[str] = field(default_factory=list)


# ── backing up ─────────────────────────────────────────────────
def export_canvases(store: Store, dest: Path | str, canvas_ids: Iterable[str] | None = None) -> int:
    """Write the canvases (all, or ``canvas_ids``) to ``dest``. Returns how many."""
    wanted = set(canvas_ids) if canvas_ids is not None else None
    canvases = [v for v in store.list_canvases() if wanted is None or v.id in wanted]
    data: dict = {"format": FORMAT, "version": FORMAT_VERSION, "app": VERSION,
                  "created": dt.datetime.now().isoformat(timespec="seconds"), "canvases": [], "images": {}}
    pictures: dict[str, tuple[str, bytes]] = {}
    for v in canvases:
        cards = []
        for k in store.list_cards(v.id):
            entry = {"id": k.id, "kind": k.kind, "x": k.x, "y": k.y, "w": k.w, "h": k.h, "z": k.z,
                     "color": k.color, "text": k.text, "ref": k.ref}
            if k.kind == "chapter" and k.ref:
                ch = store.get_chapter(k.ref)
                book = store.get_book(ch.book_id) if ch else None
                if ch and book:
                    entry["chapter"] = {"book": book.title, "title": ch.title}
            if k.kind == "image" and k.ref and k.ref not in pictures:
                img = store.get_image(k.ref)
                if img:
                    pictures[k.ref] = img
            cards.append(entry)
        links = [{"src": ln.src, "dst": ln.dst, "label": ln.label} for ln in store.list_links(v.id)]
        data["canvases"].append({"id": v.id, "title": v.title, "updated_at": v.updated_at,
                                 "cards": cards, "links": links})
    for iid, (mime, _blob) in pictures.items():
        data["images"][iid] = {"file": f"images/{iid}{_ext_for(mime)}", "mime": mime}

    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".part")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)     # private, like the library
    try:
        with os.fdopen(fd, "wb") as fh, zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(_INDEX, json.dumps(data, indent=1, ensure_ascii=False))
            for iid, (_mime, blob) in pictures.items():
                zf.writestr(zipfile.ZipInfo(data["images"][iid]["file"]), blob, zipfile.ZIP_STORED)
        os.replace(tmp, dest)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
    return len(canvases)


# ── reading and checking a backup ──────────────────────────────
def read_backup(path: Path | str) -> CanvasBackup:
    """Open and check a canvas backup. Raises CanvasBackupError if it can't be restored."""
    path = Path(path)
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if _INDEX not in names:
                raise CanvasBackupError("That file is not a Midgar canvas backup.")
            data = json.loads(zf.read(_INDEX).decode("utf-8"))
    except (zipfile.BadZipFile, OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
        raise CanvasBackupError("That file is not a Midgar canvas backup.") from err
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise CanvasBackupError("That file is not a Midgar canvas backup.")
    if not isinstance(data.get("version"), int) or data["version"] > FORMAT_VERSION:
        raise CanvasBackupError("That backup was made by a newer version of Midgar.")
    canvases = data.get("canvases")
    images = data.get("images") or {}
    if not isinstance(canvases, list) or not isinstance(images, dict):
        raise CanvasBackupError("That canvas backup is damaged and cannot be restored.")
    try:
        for v in canvases:
            if not (isinstance(v["id"], str) and v["id"] and isinstance(v["title"], str)):
                raise ValueError
            for k in v["cards"]:
                if k["kind"] not in CARD_KINDS or not isinstance(k["id"], str):
                    raise ValueError
                for key in ("x", "y", "w", "h"):
                    float(k[key])
            for ln in v["links"]:
                if not (isinstance(ln["src"], str) and isinstance(ln["dst"], str)):
                    raise ValueError
        for meta in images.values():
            if meta["file"] not in names or not isinstance(meta["mime"], str):
                raise ValueError
    except (KeyError, TypeError, ValueError) as err:
        raise CanvasBackupError("That canvas backup is damaged and cannot be restored.") from err
    return CanvasBackup(path, str(data.get("created", "")), canvases, images)


def existing(store: Store, backup: CanvasBackup) -> list[str]:
    """Titles of the canvases in ``backup`` that are already in the library (and would be replaced)."""
    here = {v.id for v in store.list_canvases()}
    return [v["title"] for v in backup.canvases if v["id"] in here]


# ── restoring ──────────────────────────────────────────────────
def restore_canvases(store: Store, path: Path | str, safety_dir: Path | str | None = None) -> RestoreResult:
    """Bring back the canvases in the backup at ``path``; see the module docstring."""
    backup = read_backup(path)              # checked whole before anything changes
    result = RestoreResult(titles=backup.titles)
    if safety_dir is not None and store.list_canvases():
        safety_dir = Path(safety_dir)
        safety_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        result.safety = safety_dir / f"canvases-before-restore-{stamp}{EXTENSION}"
        export_canvases(store, result.safety)

    # chapters by (book title, chapter title), for cards whose chapter id isn't in this library
    by_title: dict[tuple[str, str], list[str]] = {}
    for book in store.list_books():
        for ch in store.list_chapters(book.id):
            by_title.setdefault((book.title, ch.title), []).append(ch.id)

    with zipfile.ZipFile(backup.path) as zf:
        image_ids: dict[str, str] = {}

        def picture(ref: str) -> str:
            if ref not in image_ids:
                meta = backup.images.get(ref)
                if meta is None:
                    image_ids[ref] = ref            # wasn't in the backup: the card shows it as missing
                else:
                    blob = zf.read(meta["file"])
                    here = store.get_image(ref)
                    image_ids[ref] = ref if here and here[1] == blob else store.add_image(meta["mime"], blob)
            return image_ids[ref]

        for v in backup.canvases:
            cards = []
            for k in v["cards"]:
                ref = k.get("ref")
                if k["kind"] == "image" and ref:
                    ref = picture(ref)
                elif k["kind"] == "chapter" and ref and store.get_chapter(ref) is None:
                    hint = k.get("chapter") or {}
                    found = by_title.get((hint.get("book"), hint.get("title")), [])
                    if len(found) == 1:
                        ref = found[0]
                        result.relinked += 1
                    else:
                        result.unresolved += 1
                cards.append(Card(k["id"], v["id"], k["kind"], float(k["x"]), float(k["y"]), float(k["w"]),
                                  float(k["h"]), int(k.get("z") or 0), str(k.get("color") or ""),
                                  str(k.get("text") or ""), ref))
            links = [Link("", v["id"], ln["src"], ln["dst"], str(ln.get("label") or "")) for ln in v["links"]]
            if store.put_canvas(v["id"], v["title"], float(v.get("updated_at") or 0) or dt.datetime.now().timestamp(),
                                cards, links):
                result.replaced += 1
            else:
                result.added += 1
    return result
