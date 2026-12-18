from __future__ import annotations

import asyncio
import atexit
import math
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial

import pymupdf
from PIL import Image

from app.core.config import Settings
from app.db.models import ExtractionMethod
from app.documents.ocr import OcrEngine

_PYMUPDF_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pymupdf")
atexit.register(_PYMUPDF_EXECUTOR.shutdown, wait=False)

async def run_in_pymupdf_thread[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_PYMUPDF_EXECUTOR, partial(fn, *args, **kwargs))


OCR_PAGE_LIMIT_RECOVERY_MESSAGE = (
    "This PDF has more scanned pages than this free demo can process. "
    "Upload chapters separately or provide a searchable PDF."
)


class InvalidPdfError(Exception):
    """Raised when uploaded bytes are not a valid, readable, unencrypted PDF."""


class PdfPageLimitExceededError(Exception):
    """Raised when a PDF exceeds MAX_PDF_PAGES."""

    def __init__(self, page_count: int, max_pages: int) -> None:
        super().__init__(f"PDF has {page_count} pages, exceeding limit of {max_pages}.")
        self.page_count = page_count
        self.max_pages = max_pages


class OcrPageLimitExceededError(Exception):
    """Raised when a PDF requires OCR on more than MAX_OCR_PAGES pages."""

    def __init__(self, ocr_pages: int, max_ocr_pages: int) -> None:
        super().__init__(
            f"PDF requires OCR on {ocr_pages} pages, exceeding limit of {max_ocr_pages}."
        )
        self.ocr_pages = ocr_pages
        self.max_ocr_pages = max_ocr_pages


@dataclass(frozen=True)
class ExtractedPage:
    page_number: int
    text: str
    extraction_method: ExtractionMethod


@dataclass(frozen=True)
class ExtractedDocument:
    total_pages: int
    embedded_pages: int
    ocr_pages: int
    pages: list[ExtractedPage]


def preflight_pdf_bytes(data: bytes, *, max_pages: int) -> int:
    """Validate PDF signature, readability, encryption status, and page ceiling."""
    if not data or not data.startswith(b"%PDF-"):
        raise InvalidPdfError("Uploaded file is not a valid PDF document.")

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise InvalidPdfError("Uploaded PDF is corrupted or unreadable.") from exc

    try:
        if doc.needs_pass or doc.is_encrypted:
            raise InvalidPdfError("Password-protected or encrypted PDFs are not supported.")
        page_count = int(doc.page_count)
        if page_count < 1:
            raise InvalidPdfError("PDF document contains no pages.")
        if page_count > max_pages:
            raise PdfPageLimitExceededError(page_count=page_count, max_pages=max_pages)
        return page_count
    finally:
        doc.close()


def _has_scanned_body(page: pymupdf.Page, text_page: pymupdf.TextPage) -> bool:
    # Text and image coordinates are unrotated, even on a rotated PDF page.
    bounds = page.rect * page.derotation_matrix
    margin = bounds.height * 0.15
    body = pymupdf.Rect(bounds.x0, bounds.y0 + margin, bounds.x1, bounds.y1 - margin)
    # A single short label such as "Fig. 1" can overlay an otherwise scanned body.
    label_line = None
    label_chars = 0
    for word in text_page.extractWORDS():
        if not body.y0 <= (word[1] + word[3]) / 2 <= body.y1:
            continue
        line = word[5:7]  # PyMuPDF block and line numbers
        label_chars += len(word[4])
        if label_chars > 16 or (label_line is not None and line != label_line):
            return False
        label_line = line
    # Tile scans can span many image objects. Estimate their union on a fixed
    # grid so overlapping objects count once without decoding the images.
    images = page.get_image_info()
    if not images or body.is_empty:
        return False
    size = 256
    grid = body.torect(pymupdf.Rect(0, 0, size, size))
    with Image.new("1", (size, size)) as mask:
        for image in images:
            rect = pymupdf.Rect(image["bbox"]) & body
            if rect.is_empty:
                continue
            if rect.get_area() >= body.get_area() * 0.25:
                return True
            mask.paste(255, tuple(round(v) for v in rect * grid))
        return mask.histogram()[0] <= size * size * 0.75


def _extract_embedded_pass(
    data: bytes,
    *,
    max_pages: int,
    ocr_min_text_chars: int,
) -> tuple[int, list[str], list[bool], int]:
    """Thread-confined PyMuPDF pass extracting embedded text and counting OCR pages."""
    if not data or not data.startswith(b"%PDF-"):
        raise InvalidPdfError("Uploaded file is not a valid PDF document.")

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise InvalidPdfError("Uploaded PDF is corrupted or unreadable.") from exc

    try:
        if doc.needs_pass or doc.is_encrypted:
            raise InvalidPdfError("Password-protected or encrypted PDFs are not supported.")
        total_pages = int(doc.page_count)
        if total_pages < 1:
            raise InvalidPdfError("PDF document contains no pages.")
        if total_pages > max_pages:
            raise PdfPageLimitExceededError(page_count=total_pages, max_pages=max_pages)

        embedded_texts: list[str] = []
        needs_ocr: list[bool] = []
        ocr_required_count = 0
        for idx in range(total_pages):
            page = doc[idx]
            text_page = page.get_textpage(flags=pymupdf.TEXTFLAGS_TEXT)
            raw_text = text_page.extractText()
            embedded_texts.append(raw_text)
            page_needs_ocr = (
                len(raw_text.strip()) < ocr_min_text_chars or _has_scanned_body(page, text_page)
            )
            needs_ocr.append(page_needs_ocr)
            if page_needs_ocr:
                ocr_required_count += 1

        return total_pages, embedded_texts, needs_ocr, ocr_required_count
    finally:
        doc.close()


def _render_single_page_png(
    data: bytes,
    *,
    page_index: int,
    render_dpi: int,
    max_pixels: int,
) -> bytes:
    """Thread-confined PyMuPDF render of a single page to PNG bytes."""
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        page = doc[page_index]
        zoom = render_dpi / 72.0
        rect = page.rect
        width = max(1.0, float(rect.width))
        height = max(1.0, float(rect.height))
        projected_pixels = (width * zoom) * (height * zoom)
        if projected_pixels > max_pixels:
            zoom = math.sqrt(max_pixels / (width * height))
        matrix = pymupdf.Matrix(zoom, zoom)
        pixmap = page.get_pixmap(matrix=matrix, alpha=False)
        return pixmap.tobytes("png")
    finally:
        doc.close()


async def extract_pdf_pages(
    data: bytes,
    *,
    settings: Settings,
    ocr_engine: OcrEngine,
    ocr_semaphore: asyncio.Semaphore,
    on_page_done: Callable[[int, int, int, int], Awaitable[None]] | None = None,
) -> ExtractedDocument:
    """Extract per-page text with PyMuPDF and bounded sequential Tesseract OCR."""
    total_pages, embedded_texts, needs_ocr, ocr_required_count = await run_in_pymupdf_thread(
        _extract_embedded_pass,
        data,
        max_pages=settings.max_pdf_pages,
        ocr_min_text_chars=settings.ocr_min_text_chars,
    )

    if ocr_required_count > settings.max_ocr_pages:
        raise OcrPageLimitExceededError(
            ocr_pages=ocr_required_count, max_ocr_pages=settings.max_ocr_pages
        )

    pages: list[ExtractedPage] = []
    embedded_done = 0
    ocr_done = 0

    for idx in range(total_pages):
        page_number = idx + 1
        if not needs_ocr[idx]:
            text = embedded_texts[idx].strip()
            method = ExtractionMethod.EMBEDDED
            embedded_done += 1
        else:
            async with ocr_semaphore:
                png_bytes = await run_in_pymupdf_thread(
                    _render_single_page_png,
                    data,
                    page_index=idx,
                    render_dpi=settings.ocr_render_dpi,
                    max_pixels=settings.ocr_max_page_pixels,
                )
                recognized = await ocr_engine.recognize(
                    png_bytes,
                    timeout_seconds=settings.ocr_page_timeout_seconds,
                )
            text = recognized.strip() or embedded_texts[idx].strip()
            method = ExtractionMethod.OCR
            ocr_done += 1

        pages.append(
            ExtractedPage(
                page_number=page_number,
                text=text,
                extraction_method=method,
            )
        )
        if on_page_done is not None:
            await on_page_done(page_number, total_pages, embedded_done, ocr_done)

    return ExtractedDocument(
        total_pages=total_pages,
        embedded_pages=embedded_done,
        ocr_pages=ocr_done,
        pages=pages,
    )
