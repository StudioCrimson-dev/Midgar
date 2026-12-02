import hashlib
import zipfile

import pytest

from midgar import attachments
from midgar.store import Store
from midgar.transfer import export_zip, import_markdown, import_pdfs, import_zip

cairo = pytest.importorskip("cairo")


def make_pdf(path, pages=2, title="Field Atlas"):
    surf = cairo.PDFSurface(str(path), 595, 842)
    surf.set_metadata(cairo.PDF_METADATA_TITLE, title)
    ctx = cairo.Context(surf)
    for n in range(pages):
        ctx.set_font_size(20)
        ctx.move_to(72, 100)
        ctx.show_text(f"Page {n + 1} mentions the glacier")
        if n == 0:
            ctx.tag_begin(cairo.TAG_LINK, "page=2")
            ctx.move_to(72, 200)
            ctx.show_text("Go to page two")
            ctx.tag_end(cairo.TAG_LINK)
        ctx.show_page()
    surf.finish()
    return path.read_bytes()


def passthrough(data, name):
    return data, "image/png"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "library.db")
    yield s
    s.close()


@pytest.fixture
def pdf(tmp_path):
    return make_pdf(tmp_path / "atlas.pdf")


def digest(b):
    return hashlib.sha256(b).hexdigest()


def test_detection_and_embed(pdf):
    assert attachments.is_pdf(pdf)
    assert not attachments.is_pdf(b"\x89PNG....")
    assert attachments.pdf_chapter_id("  ![Atlas](img:abc123)\n") == "abc123"
    assert attachments.pdf_chapter_id("Intro\n\n![Atlas](img:abc123)") is None
    assert attachments.embed("A [draft]\nmap", "x1") == "![A (draft) map](img:x1)"
    assert attachments.title_from_filename("/tmp/field_notes-2024.pdf") == "field notes 2024"


def test_import_pdfs_keeps_bytes_and_makes_chapters(store, pdf):
    book = store.create_book("B")
    res = import_pdfs(store, book.id, [("b.pdf", pdf), ("a-atlas.pdf", pdf), ("note.txt", b"hi")],
                      lambda data, name: "From metadata" if name == "b.pdf" else None)
    assert [c.title for c in res.chapters] == ["a atlas", "From metadata"]
    assert len(res.errors) == 1
    pid = attachments.pdf_chapter_id(res.chapters[0].content)
    mime, data = store.get_image(pid)
    assert mime == attachments.PDF_MIME and digest(data) == digest(pdf)       # byte-for-byte
    assert store.image_info(pid) == (attachments.PDF_MIME, len(pdf))
    store.gc_images()
    assert store.get_image(pid) is not None                                    # referenced → kept


def test_pdf_survives_markdown_export_and_import(store, pdf, tmp_path):
    book = store.create_book("Atlas")
    import_pdfs(store, book.id, [("atlas.pdf", pdf)])
    out = tmp_path / "export.zip"
    export_zip(store, out)
    names = zipfile.ZipFile(out).namelist()
    pdf_names = [n for n in names if n.endswith(".pdf")]
    assert len(pdf_names) == 1
    assert digest(zipfile.ZipFile(out).read(pdf_names[0])) == digest(pdf)
    books, res = import_zip(store, out, passthrough)
    ch = store.list_chapters(books[0].id)[0]
    pid = attachments.pdf_chapter_id(ch.content)
    assert digest(store.get_image(pid)[1]) == digest(pdf)
    assert res.unmatched_images == 0


def test_pdf_from_other_apps_named_bin_is_matched_by_content(store, pdf):
    # The Windows/macOS apps export attachments of unknown type as "<id>.bin".
    book = store.create_book("B")
    res = import_markdown(store, book.id, [("01.md", b"# Notes\n![Atlas](images/abc.bin)"), ("abc.bin", pdf)],
                          passthrough)
    assert res.unmatched_images == 0
    pid = attachments.pdf_chapter_id(res.chapters[0].content.split("\n")[-1])
    assert store.get_image(pid)[0] == attachments.PDF_MIME


# ── Poppler (viewer side) ─────────────────────────────────────────

gi = pytest.importorskip("gi")


def poppler_available():
    try:
        gi.require_version("Poppler", "0.18")
        from gi.repository import Poppler  # noqa: F401
        return True
    except (ValueError, ImportError):
        return False


needs_poppler = pytest.mark.skipif(not poppler_available(), reason="Poppler GI bindings not installed")


@needs_poppler
def test_title_render_and_coordinates(pdf):
    gi.require_version("Gtk", "4.0")
    from midgar.pdf_view import document_title, open_document, render_png
    assert document_title(pdf) == "Field Atlas"
    doc = open_document(pdf)
    assert doc.get_n_pages() == 2
    png = render_png(doc.get_page(0), 200)
    assert png.startswith(b"\x89PNG")
    page = doc.get_page(0)
    h = page.get_size()[1]
    # find_text uses a bottom-left origin; the viewer converts to top-left — the text sits near y≈100.
    (r,) = page.find_text("glacier")
    top = h - r.y2
    assert 70 < top < 110
    # link areas use a bottom-left origin too; the internal link goes to page 2
    (link,) = page.get_link_mapping()
    assert 170 < h - link.area.y2 < 210
    assert link.action.goto_dest.dest.page_num == 2


@needs_poppler
def test_damaged_pdf_raises(pdf):
    from midgar.pdf_view import PdfError, open_document
    with pytest.raises(PdfError):
        open_document(b"%PDF-1.7\nthis is not really a pdf")
