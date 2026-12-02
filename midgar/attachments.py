"""Non-picture attachments (currently PDFs). No GTK here, so it can be tested headlessly.

PDFs are stored byte-for-byte in the library's existing ``images`` table (a generic
id → mime + bytes store), and referenced from chapter text exactly like pictures:
``![Title](img:<id>)``. That keeps the library format unchanged, so the Windows and
macOS apps open (and never garbage-collect) libraries that contain PDFs.

A chapter whose whole text is a single PDF embed is a *PDF chapter* and opens in the
PDF viewer; an embed inside ordinary text shows as a preview card in the reader.
"""

from __future__ import annotations

import os
import re

PDF_MIME = "application/pdf"

_EMBED = re.compile(r"^\s*!\[[^\]\n]*\]\(img:([A-Za-z0-9]+)\)\s*$")


def is_pdf(data: bytes) -> bool:
    """True if ``data`` looks like a PDF (the header may follow a little junk, as readers allow)."""
    return b"%PDF-" in data[:1024]


def pdf_chapter_id(content: str) -> str | None:
    """If ``content`` is exactly one embed (``![…](img:<id>)``), return that id.

    The caller still has to check the referenced attachment really is a PDF.
    """
    m = _EMBED.match(content or "")
    return m.group(1) if m else None


def embed(title: str, attachment_id: str) -> str:
    safe = title.replace("[", "(").replace("]", ")").replace("\n", " ").strip()
    return f"![{safe}](img:{attachment_id})"


def title_from_filename(name: str) -> str:
    stem = os.path.splitext(os.path.basename(name))[0]
    return re.sub(r"[-_]+", " ", stem).strip() or "Untitled PDF"
