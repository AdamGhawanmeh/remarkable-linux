"""Document export: a multi-page PDF, a folder of PNG or SVG pages, or a .rmdoc archive.

Exported pages have each page's faithful bounds (the page frame plus any ink or typed
text beyond it) on the tablet's 226 DPI grid, and are composed from three layers:

  base    PDF-backed pages: the original PDF page itself with its content untouched,
          so it stays vector, its text selectable, its links and annotations kept.
          Notebook pages: white paper and the page template.
  darken  highlighter and shader strokes, painted with the PDF /BM /Darken blend mode:
          the viewer's QPainter::CompositionMode_Darken, so text under a highlight
          stays fully dark.
  normal  ink and typed text.

QPdfWriter draws the layers as vector pages but cannot express blend modes, so pypdf
assembles each output page: the darken and normal layer pages become Form XObjects
painted over the base. Wrapping them (rather than merging content streams) needs no
content parsing or resource renaming, so the cost does not grow with the ink.

A source PDF that pypdf cannot read (damaged, or encrypted with a password) is
rasterised into the base layer instead (BACKGROUND_SCALE × 226 DPI), as is a page
whose size pypdf and QtPdf disagree on, which would misplace the ink.

PNG and SVG pages (export_png, export_svg) get one file per page in a new folder, with
the same page bounds. A PNG is the viewer's rendering at 226 DPI. An SVG (page_svg) is
vector: template paths, ink polylines and typed text, over the PDF page as an embedded
PNG when the page has one.
"""

from __future__ import annotations

import base64
import io
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Callable, Sequence

from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject,
                           IndirectObject, NameObject, RectangleObject)
from PySide6.QtCore import QBuffer, QIODevice, QMarginsF, QRectF, QSize, QSizeF
from PySide6.QtGui import QColor, QPageSize, QPainter, QPdfWriter

from viewer.renderer import glyph_highlights, paint, qt_measure, svg_scene
from viewer.templates import paint_template, template_svg

from .pages import PAPER, DocumentPages, PageContent, render_content

log = logging.getLogger("rm.ui.export")

PAGE_DPI = 226
PT_PER_PX = 72 / PAGE_DPI
BACKGROUND_SCALE = 1.5          # rasterised source PDF pages: 339 DPI
LAYERS = ("base", "darken", "normal")
SIZE_TOLERANCE_PT = 0.5

PDF_FILTER = "PDF Document (*.pdf)"
RMDOC_FILTER = "reMarkable Archive (*.rmdoc)"



@dataclass
class _Placed:
    """One exported page, after its layers were drawn."""
    bounds: tuple[float, float, float, float]     # page pixels
    frame: QRectF                                 # page pixels
    source: PageObject | None                     # original PDF page: the vector base
    drawn: dict[str, bool]                        # layer → has content
    highlights: list = field(default_factory=list)   # annotation mode: (ARGB, page-pixel rects) per glyph range


ANNOTATE_PDFS_KEY = "Experimental/AnnotatePdfs"


def annotate_pdfs_enabled(store) -> bool:
    """The app's `Experimental/AnnotatePdfs` setting (a QSettings value, absent → false:
    3.29's PdfExporter reads it without a default, ARCHITECTURE.md §5.3). `store` is the
    app's SettingsStore (anything with get(key, default))."""
    value = store.get(ANNOTATE_PDFS_KEY, False) if store is not None else False
    return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true")


def _open_source(path: Path) -> PdfReader | None:
    """The source PDF for vector export, or None to rasterise its pages. A
    password-protected one is opened with the password given for it (ui.pdflock)."""
    from .pdflock import password_for
    try:
        reader = PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(password_for(path) or ""):
            raise ValueError("it needs a password")
        len(reader.pages)
        return reader
    except Exception as err:      # pypdf raises all kinds of errors on damaged files
        log.warning("rasterising %s: pypdf cannot read it (%s: %s)", path.name, type(err).__name__, err)
        return None


def _display_box(page: PageObject) -> tuple[float, float, float, float, int]:
    """(left, bottom, width, height, quarter turns) of the visible page, as PDFium
    sees it: the CropBox clipped to the MediaBox, turned by /Rotate."""
    def corners(box) -> tuple[float, float, float, float]:
        x0, y0, x1, y1 = (float(v) for v in box)
        return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)
    mx0, my0, mx1, my1 = corners(page.mediabox)
    cx0, cy0, cx1, cy1 = corners(page.cropbox)
    x0, y0, x1, y1 = max(mx0, cx0), max(my0, cy0), min(mx1, cx1), min(my1, cy1)
    return x0, y0, x1 - x0, y1 - y0, int(page.rotation / 90) % 4


def _rotation(quarter: int, left: float, bottom: float, width: float,
              height: float) -> tuple[float, ...]:
    """Matrix from display space (origin at the displayed page's bottom-left) to the
    page's own space, for /Rotate `quarter` clockwise quarter turns of the box."""
    return {0: (1, 0, 0, 1, left, bottom),
            1: (0, 1, -1, 0, left + width, bottom),
            2: (-1, 0, 0, -1, left + width, bottom + height),
            3: (0, -1, 1, 0, left, bottom + height)}[quarter]


def _source_page(reader: PdfReader, content: PageContent) -> PageObject | None:
    """The original page to keep as the vector base, or None to rasterise it."""
    try:
        page = reader.pages[content.pdf_page]
        _, _, width, height, quarter = _display_box(page)
    except Exception as err:      # damaged page tree or boxes
        log.warning("rasterising PDF page %d: %s: %s", content.pdf_page, type(err).__name__, err)
        return None
    if quarter % 2:
        width, height = height, width
    frame = content.frame()
    if (abs(width - frame.width() * PT_PER_PX) > SIZE_TOLERANCE_PT
            or abs(height - frame.height() * PT_PER_PX) > SIZE_TOLERANCE_PT):
        log.warning("rasterising PDF page %d: pypdf sees %.1f × %.1f pt, QtPdf %.1f × %.1f pt",
                    content.pdf_page, width, height, frame.width() * PT_PER_PX, frame.height() * PT_PER_PX)
        return None
    return page


def _paint_layer(painter: QPainter, layer: str, content: PageContent,
                 bounds: tuple[float, float, float, float], vector_base: bool,
                 background_scale: float, annotate: bool = False) -> bool:
    if layer != "base":
        return content.scene is not None and paint(
            painter, content.scene, background=PAPER, layers=layer, blend_modes=False,
            text_highlights=not annotate) > 0
    if vector_base:
        return False                              # the original PDF page is the base
    painter.fillRect(QRectF(*bounds), QColor(PAPER))
    if content.has_pdf_page:
        frame = content.frame()
        pixels = QSize(max(1, round(frame.width() * background_scale)),
                       max(1, round(frame.height() * background_scale)))
        painter.drawImage(frame, content.pdf.render(content.pdf_page, pixels))
    elif content.template is not None:
        paint_template(painter, content.template, bounds, *content.paper)
    return True


def _draw_layers(pages: DocumentPages, reader: PdfReader | None, background_scale: float,
                 progress: Callable[[int, int], None] | None,
                 indexes: Sequence[int], annotate: bool = False) -> tuple[bytes, list[_Placed]]:
    """Draw the layers of the pages at `indexes` as consecutive pages of one PDF (fonts
    are shared)."""
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    writer = QPdfWriter(buffer)
    writer.setResolution(PAGE_DPI)
    painter = QPainter()
    placed: list[_Placed] = []
    count = len(indexes)
    try:
        for done, index in enumerate(indexes, 1):
            content = pages.content(index)
            bounds = content.bounds("page")
            x, y, w, h = bounds
            source = _source_page(reader, content) if reader is not None and content.has_pdf_page else None
            size = QPageSize(QSizeF(w * PT_PER_PX, h * PT_PER_PX), QPageSize.Unit.Point, "",
                             QPageSize.SizeMatchPolicy.ExactMatch)
            drawn = {}
            for layer in LAYERS:
                writer.setPageSize(size)
                writer.setPageMargins(QMarginsF(0, 0, 0, 0))
                if painter.isActive():
                    writer.newPage()
                elif not painter.begin(writer):
                    raise OSError("cannot draw the export layers")
                painter.save()
                painter.translate(-x, -y)
                drawn[layer] = _paint_layer(painter, layer, content, bounds, source is not None,
                                            background_scale, annotate)
                painter.restore()
            highlights = glyph_highlights(content.scene) if annotate and content.scene is not None else []
            placed.append(_Placed(bounds, content.frame(), source, drawn, highlights))
            if progress is not None:
                progress(done, count)
    finally:
        if painter.isActive():
            painter.end()
    buffer.close()
    return bytes(buffer.data()), placed


def _num(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _stream(writer: PdfWriter, data: bytes) -> IndirectObject:
    stream = DecodedStreamObject()
    stream.set_data(data)
    return writer._add_object(stream)


def _layer_box(item: _Placed, layer: PageObject) -> tuple[float, float, float, float]:
    """A layer page's true extent. QPdfWriter rounds page sizes to whole points but
    draws from the top-left corner, so the exact page reaches past its MediaBox."""
    _, _, w, h = item.bounds
    top = float(layer.mediabox.top)
    return 0.0, top - h * PT_PER_PX, w * PT_PER_PX, top


def _form(writer: PdfWriter, layer: PageObject, box: tuple[float, ...]) -> IndirectObject:
    """A layer page as a Form XObject. It has no /Group, so a blend mode set around it
    applies to each stroke inside, exactly as the viewer blends them."""
    form = DecodedStreamObject()
    form.set_data(layer.get_contents().get_data())
    form.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Form"),
        NameObject("/BBox"): ArrayObject(FloatObject(v) for v in box),
        NameObject("/Resources"): layer.raw_get("/Resources").clone(writer),
    })
    return writer._add_object(form.flate_encode())


def _copy(owner: DictionaryObject, key: str) -> DictionaryObject:
    """A shallow copy of the dictionary at owner[key] (resolved), or an empty one."""
    return DictionaryObject(owner[key]) if key in owner else DictionaryObject()


def _unique(names: DictionaryObject, base: str) -> NameObject:
    name, n = base, 0
    while name in names:
        n += 1
        name = f"{base}{n}"
    return NameObject(name)


def _place(item: _Placed, page: PageObject, top: float) -> tuple[tuple[float, ...], str]:
    """The matrix taking a layer page (its top edge at `top`) onto the original `page`,
    and the clip keeping the original's content inside its visible box. Grows the
    page's boxes when ink or text extends beyond the PDF page."""
    left, bottom, width, height, quarter = _display_box(page)
    a, b, c, d, e, f = _rotation(quarter, left, bottom, width, height)
    display_h = height if quarter % 2 == 0 else width
    x, y, w, h = item.bounds
    fx, fy = item.frame.x(), item.frame.y()
    tx, ty = (x - fx) * PT_PER_PX, display_h - top - (y - fy) * PT_PER_PX
    ctm = (a, b, c, d, a * tx + c * ty + e, b * tx + d * ty + f)
    frame = item.frame
    if max(abs(x - frame.x()), abs(y - frame.y()), abs(w - frame.width()), abs(h - frame.height())) > 0.01:
        dx0, dx1 = (x - fx) * PT_PER_PX, (x + w - fx) * PT_PER_PX
        dy0, dy1 = display_h - (y + h - fy) * PT_PER_PX, display_h - (y - fy) * PT_PER_PX
        xs = [a * dx + c * dy + e for dx in (dx0, dx1) for dy in (dy0, dy1)]
        ys = [b * dx + d * dy + f for dx in (dx0, dx1) for dy in (dy0, dy1)]
        page.mediabox = page.cropbox = RectangleObject((min(xs), min(ys), max(xs), max(ys)))
    clip = f"{_num(left)} {_num(bottom)} {_num(width)} {_num(height)} re W n\n"
    return ctm, clip


def _stamp(writer: PdfWriter, page: PageObject, layers: list[tuple[PageObject, bool]],
           box: tuple[float, ...], ctm: tuple[float, ...], clip: str) -> None:
    """Paint layer pages over `page`, isolating its own content in q … Q."""
    resources = _copy(page, "/Resources")      # this page's own: source PDFs often share one
    xobjects = _copy(resources, "/XObject")
    states = _copy(resources, "/ExtGState")
    matrix = " ".join(_num(v) for v in ctm)
    ops = []
    for layer, darken in layers:
        name = _unique(xobjects, "/RMLayer")
        xobjects[name] = _form(writer, layer, box)
        blend = ""
        if darken:
            state = _unique(states, "/RMDarken")
            states[state] = DictionaryObject({NameObject("/Type"): NameObject("/ExtGState"),
                                              NameObject("/BM"): NameObject("/Darken")})
            blend = f"{state} gs "
        ops.append(f"q {blend}{matrix} cm {name} Do Q\n")
    if not ops and not clip:
        return
    resources[NameObject("/XObject")] = xobjects
    resources[NameObject("/ExtGState")] = states
    page[NameObject("/Resources")] = resources
    contents = page.raw_get("/Contents") if "/Contents" in page else None
    own = contents.get_object() if contents is not None else []
    refs = list(own) if isinstance(own, ArrayObject) else [contents] if contents is not None else []
    page[NameObject("/Contents")] = ArrayObject([
        _stream(writer, f"q\n{clip}".encode()),
        *(r if isinstance(r, IndirectObject) else writer._add_object(r) for r in refs),
        _stream(writer, ("\nQ\n" + "".join(ops)).encode()),
    ])


def _highlight_annotations(writer: PdfWriter, page: PageObject, item: _Placed,
                           ctm: tuple[float, ...], top: float) -> None:
    """One /Highlight annotation per glyph range (PdfExporter with Experimental/
    AnnotatePdfs, ARCHITECTURE.md §5.3: FPDFPage_CreateAnnot 9, FPDFAnnot_SetColor,
    FPDFAnnot_AppendAttachmentPoints per rectangle). /C is r g b in 0..1 and /CA the alpha,
    as FPDFAnnot_SetColor writes them; /QuadPoints lists each rectangle's corners in the
    order top-left, top-right, bottom-left, bottom-right through the same page transform
    the layers are stamped with (page pixels → layer points → `ctm`); /Rect [I] is the box
    of all quad points. No appearance stream [I]: viewers draw a Highlight from its colour."""
    if not item.highlights:
        return
    x, y = item.bounds[0], item.bounds[1]
    a, b, c, d, e, f = ctm

    def pdf_point(px: float, py: float) -> tuple[float, float]:
        lx, ly = (px - x) * PT_PER_PX, top - (py - y) * PT_PER_PX
        return a * lx + c * ly + e, b * lx + d * ly + f

    annots = ArrayObject(page["/Annots"] if "/Annots" in page else [])
    for argb, rects in item.highlights:
        quad: list[float] = []
        for rx, ry, rw, rh in rects:
            for corner in ((rx, ry), (rx + rw, ry), (rx, ry + rh), (rx + rw, ry + rh)):
                quad.extend(pdf_point(*corner))
        xs, ys = quad[0::2], quad[1::2]
        annot = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Highlight"),
            NameObject("/Rect"): ArrayObject(FloatObject(v) for v in (min(xs), min(ys), max(xs), max(ys))),
            NameObject("/C"): ArrayObject(FloatObject(v / 255) for v in
                                          ((argb >> 16) & 255, (argb >> 8) & 255, argb & 255)),
            NameObject("/CA"): FloatObject(((argb >> 24) & 255) / 255),
            NameObject("/QuadPoints"): ArrayObject(FloatObject(v) for v in quad),
        })
        annots.append(writer._add_object(annot))
    page[NameObject("/Annots")] = annots


def source_security(reader: PdfReader | None) -> tuple[str, int] | None:
    """The source PDF's own security handler as (pypdf algorithm name, /P), or None when
    there is no readable encrypted source. 3.29's PdfExporter::endExport saves with
    FPDF_NO_INCREMENTAL when protection is kept (FPDF_REMOVE_SECURITY otherwise), so the
    source's encryption stays: /V1 or /R2 -> RC4-40, /V2 /R3 (or V4 with a /V2 crypt
    filter) -> RC4-128, V4 AESV2 -> AES-128, V5 /R5 -> AES-256-R5, V5 /R6 -> AES-256."""
    if reader is None or not reader.is_encrypted:
        return None
    try:
        def field(dictionary, key, default=None):      # dict.get does not resolve indirect objects
            value = dictionary[key] if key in dictionary else default
            return value.get_object() if hasattr(value, "get_object") else value

        entry = reader.trailer["/Encrypt"].get_object()
        version, revision = int(field(entry, "/V", 0)), int(field(entry, "/R", 0))
        permissions = int(field(entry, "/P"))
        if version == 1 or revision == 2:
            return "RC4-40", permissions
        if version == 2 or revision == 3:
            return "RC4-128", permissions
        if version == 4:
            filters = field(entry, "/CF", {})
            chosen = field(filters, str(field(entry, "/StmF", "/Identity")), {})
            method = field(chosen, "/CFM", "")
            return ("AES-128" if method == "/AESV2" else "RC4-128"), permissions
        if version == 5:
            return ("AES-256-R5" if revision == 5 else "AES-256"), permissions
    except Exception as err:           # a handler pypdf could decrypt but this cannot describe
        log.warning("cannot read the source PDF's security handler (%s: %s)", type(err).__name__, err)
    return None


def _assemble(layers: bytes, placed: list[_Placed], title: str, out: BinaryIO, password: str = "",
              security: tuple[str, int] | None = None) -> None:
    overlay = PdfReader(io.BytesIO(layers))
    writer = PdfWriter()
    for index, item in enumerate(placed):
        base, darken, normal = (overlay.pages[3 * index + i] for i in range(3))
        box = _layer_box(item, base)
        if item.source is not None:
            page = writer.add_page(item.source)
            ctm, clip = _place(item, page, box[3])
        else:
            page = writer.add_page(base)
            page.mediabox = page.trimbox = RectangleObject(box)
            ctm, clip = (1, 0, 0, 1, 0, 0), ""
        ink = [(layer, name == "darken") for name, layer in (("darken", darken), ("normal", normal))
               if item.drawn[name]]
        _stamp(writer, page, ink, box, ctm, clip)
        _highlight_annotations(writer, page, item, ctm, box[3])
    writer.add_metadata({"/Title": title, "/Creator": "reMarkable for Linux"})
    if password:                    # ExportDialog's "Keep password protection"
        if security is not None:
            # The source's own handler: algorithm and /P as it had them, the user password
            # as given. [I] Its owner password cannot be recovered from the file, so the
            # user password is used for both (pypdf's default).
            algorithm, permissions = security
            writer.encrypt(user_password=password, algorithm=algorithm, permissions_flag=permissions)
        else:
            # No source handler to keep (a notebook, an unencrypted or unreadable source
            # PDF): AES-256 [I].
            writer.encrypt(user_password=password, algorithm="AES-256")
    writer.write(out)


def export_pdf(pages: DocumentPages, path: str | Path, *,
               progress: Callable[[int, int], None] | None = None,
               background_scale: float = BACKGROUND_SCALE,
               indexes: Sequence[int] | None = None, password: str = "",
               annotate: bool = False) -> Path:
    """Write every page of `pages`, or those at `indexes` in that order, to a PDF at
    `path`; returns the path. `progress(done, total)` follows each page drawn; whatever
    it raises stops the export before anything is written. `password`: the PDF written
    is protected with it by the source PDF's own security handler (algorithm and
    permissions kept; AES-256 when there is none), as the app keeps a protected PDF's protection.
    `annotate`: the Experimental/AnnotatePdfs setting (annotate_pdfs_enabled): text
    highlights become /Highlight annotations instead of Darken rectangles."""
    path = Path(path)
    if not pages.pages:
        raise ValueError("document has no pages")
    if indexes is None:
        indexes = range(len(pages.pages))
    elif not indexes or not all(0 <= i < len(pages.pages) for i in indexes):
        raise ValueError(f"no such pages: {list(indexes)} (the document has {len(pages.pages)})")
    if not path.parent.is_dir():
        raise FileNotFoundError(f"no such folder: {path.parent}")
    reader = _open_source(pages.pdf_path) if pages.pdf is not None else None
    layers, placed = _draw_layers(pages, reader, background_scale, progress, indexes, annotate)
    partial = path.with_name(path.name + ".part")
    try:
        with open(partial, "wb") as out:
            _assemble(layers, placed, pages.doc.name, out, password,
                      source_security(reader) if password else None)
        os.replace(partial, path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return path


def _num(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def page_svg(content: PageContent, background_scale: float = 1.0) -> str:
    """One page as an SVG document, in the tablet's page pixels (226 DPI user units): a
    notebook page is its paper (1404 × 1872 unless its SceneInfo gives another size,
    such as 1620 × 2160 or 954 × 1696), a PDF page its PDF size at 226/72 px per pt, both
    grown by any ink or text beyond them (the PDF and PNG exports' bounds).

    Bottom to top: white paper; the page template (vector paths), or for a PDF-backed
    page the PDF page as an embedded PNG at `background_scale` × 226 DPI (no PDF-to-SVG
    converter is available, so it is the one raster part); the ink, layer by layer, as
    polylines whose widths follow the pen's recorded width; highlighters blend with
    mix-blend-mode: darken, as the viewer's Darken composition; typed text as <text>,
    laid out as the viewer lays it out."""
    x, y, w, h = content.bounds("page")
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           f'<svg xmlns="http://www.w3.org/2000/svg" version="1.1" viewBox="{_num(x)} {_num(y)} {_num(w)} {_num(h)}" '
           f'width="{_num(w)}" height="{_num(h)}">',
           f'<rect id="paper" x="{_num(x)}" y="{_num(y)}" width="{_num(w)}" height="{_num(h)}" fill="{PAPER}"/>']
    if content.has_pdf_page:
        frame = content.frame()
        pixels = QSize(max(1, round(frame.width() * background_scale)), max(1, round(frame.height() * background_scale)))
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not content.pdf.render(content.pdf_page, pixels).save(buffer, "PNG"):
            raise OSError(f"cannot encode PDF page {content.pdf_page + 1}")
        data = base64.b64encode(bytes(buffer.data())).decode("ascii")
        out.append(f'<image id="pdf-page" data-page="{content.pdf_page + 1}" x="{_num(frame.x())}" '
                   f'y="{_num(frame.y())}" width="{_num(frame.width())}" height="{_num(frame.height())}" '
                   f'preserveAspectRatio="none" href="data:image/png;base64,{data}"/>')
    elif content.template is not None:
        out += template_svg(content.template, (x, y, w, h), *content.paper)
    if content.scene is not None:
        # One decimal: 0.1 page pixel is 0.011 mm, and the file is a tenth smaller.
        out += svg_scene(content.scene, background=PAPER, measure=qt_measure, decimals=1)
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _export_pages(pages: DocumentPages, folder: Path, suffix: str, write: Callable[[PageContent, Path], None],
                  progress: Callable[[int, int], None] | None, indexes: Sequence[int] | None) -> Path:
    """One file per page into `folder` (created; it must not exist yet), named
    "<name> - <n><suffix>" with n counting the document's pages from 1. A failed or
    stopped export leaves no folder behind."""
    folder = Path(folder)
    if not pages.pages:
        raise ValueError("document has no pages")
    if indexes is None:
        indexes = range(len(pages.pages))
    elif not indexes or not all(0 <= i < len(pages.pages) for i in indexes):
        raise ValueError(f"no such pages: {list(indexes)} (the document has {len(pages.pages)})")
    if not folder.parent.is_dir():
        raise FileNotFoundError(f"no such folder: {folder.parent}")
    stem = Path(export_file_name(pages.doc.name, suffix)).stem
    width = len(str(len(pages.pages)))
    partial = folder.with_name(folder.name + ".part")
    partial.mkdir()
    try:
        for done, index in enumerate(indexes, 1):
            write(pages.content(index), partial / f"{stem} - {index + 1:0{width}d}{suffix}")
            if progress is not None:
                progress(done, len(indexes))
        os.replace(partial, folder)
    except BaseException:
        for leftover in partial.glob("*"):
            leftover.unlink(missing_ok=True)
        partial.rmdir()
        raise
    return folder


def export_png(pages: DocumentPages, folder: str | Path, *,
               progress: Callable[[int, int], None] | None = None,
               indexes: Sequence[int] | None = None, scale: float = 1.0) -> Path:
    """Write every page of `pages`, or those at `indexes`, as PNG images into `folder`
    (see _export_pages). Pages have the viewer's faithful bounds (the page frame plus any
    ink beyond it) at `scale` × the tablet's 226 DPI. `progress` as for export_pdf."""
    def write(content: PageContent, target: Path) -> None:
        if not render_content(content, scale, "page").save(str(target), "PNG"):
            raise OSError(f"cannot write {target.name}")
    return _export_pages(pages, Path(folder), ".png", write, progress, indexes)


def export_svg(pages: DocumentPages, folder: str | Path, *,
               progress: Callable[[int, int], None] | None = None,
               indexes: Sequence[int] | None = None, background_scale: float = 1.0) -> Path:
    """Write every page of `pages`, or those at `indexes`, as SVG documents (page_svg)
    into `folder` (see _export_pages). `progress` as for export_pdf."""
    def write(content: PageContent, target: Path) -> None:
        target.write_text(page_svg(content, background_scale), encoding="utf-8")
    return _export_pages(pages, Path(folder), ".svg", write, progress, indexes)


def export_file_name(name: str, suffix: str) -> str:
    """A safe default file name for a document title."""
    safe = "".join("_" if c in '/\\\0:*?"<>|' else c for c in name).strip(" .") or "document"
    return f"{safe}{suffix}"
