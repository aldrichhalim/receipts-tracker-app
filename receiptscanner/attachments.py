"""A PDF of the receipts behind a report: an index page, then one page per entry.

Finance teams want the receipt itself next to the figures, and the CSV (report.py)
carries only the figures. Kept apart from the UI, like report.py, so the export
can be exercised without a window.

Where each entry's picture comes from, in order:

1. its stored scan (photos, and e-receipts rendered on import);
2. a mailbox, for e-receipts saved before the render path existed and so never
   given an image: the message is found by Message-ID and drawn with the same
   renderer a fresh import uses;
3. the original photo, when the scan has gone but the photo is still there;
4. nothing: a marked page carrying the stored text, so no entry silently drops out.

Everything here is read-only. Redrawing parses the mailbox into a temporary
directory, runs no OCR, saves no PNG and writes no database row, so exporting
twice leaves the user's folders exactly as they were.
"""

from __future__ import annotations

import math
import os
import tempfile
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import cv2
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from . import APP_TITLE, imaging, mail, render, report
from .config import Config
from .resources import find_render_font

# Receipt images are sized for A4 portrait at 200 dpi, which keeps a 1348 px scan
# close to its native size. The layout below is in those pixels (see PT).
PAGE_DPI = 200
PAGE_W, PAGE_H = 1654, 2339
MARGIN = 80

# Scans are already black on white, and renders are black text on white, so a
# fixed threshold loses nothing and the image compresses far better.
THRESHOLD = 170

# When fitting a whole receipt on one page would shrink it below this share of the
# size it would have at full page width, it is sliced across pages instead, so
# the text stays readable.
MIN_FIT_FRACTION = 0.6
SLICE_OVERLAP = 40

CAPTION_H = 190
CONTINUATION_CAPTION_H = 90
INDEX_ROWS_PER_PAGE = 38
INDEX_ROW_H = 48
PLACEHOLDER_MAX_LINES = 40

ORIGIN_LABELS = {
    "scan": "Scan",
    "redrawn": "Redrawn from mailbox",
    "original": "Original photo",
    "none": "No image on file",
}

_MAILBOX_SUFFIXES = (".mbox", ".mbx")


class AttachmentError(RuntimeError):
    """The export cannot proceed (nothing to attach)."""


class Cancelled(Exception):
    """The caller asked to stop. Nothing has been written."""


@dataclass(frozen=True)
class PageSource:
    """One entry's picture, and where it came from."""

    image: Image.Image | None
    origin: str  # "scan" | "redrawn" | "original" | "none"


@dataclass(frozen=True)
class IndexEntry:
    number: int
    date: str
    category: str
    detail: str
    amount: str
    page: int


@dataclass(frozen=True)
class IndexModel:
    title: str
    entries: list[IndexEntry]
    totals: str


@dataclass
class AttachmentResult:
    path: Path
    entries: int
    pages: int
    by_origin: Counter = field(default_factory=Counter)
    entry_ids: list[Any] = field(default_factory=list)
    entry_pages: list[int] = field(default_factory=list)


# -- row access ---------------------------------------------------------------
def _field(row: Mapping, key: str) -> Any:
    """Works for dicts and sqlite3.Row alike (the latter raises IndexError)."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def _is_mailbox(path: str | Path) -> bool:
    return Path(path).suffix.lower() in _MAILBOX_SUFFIXES


def default_filename(start: str, end: str) -> str:
    return f"receipts_{start}_to_{end}_attachments.pdf"


def index_pages_needed(entries: int) -> int:
    return max(1, math.ceil(entries / INDEX_ROWS_PER_PAGE))


# -- finding the picture ------------------------------------------------------
class MailboxCache:
    """Each mailbox is parsed once per export, however many entries came from it.

    Attachments `iter_mbox` extracts go to a temporary directory that disappears
    with the cache, so nothing is ever written beside the user's mailbox.
    """

    def __init__(self) -> None:
        self._scratch = tempfile.TemporaryDirectory(prefix="narmada-mailbox-")
        self._indexes: dict[Path, dict[str, mail.EmailReceipt]] = {}

    def __enter__(self) -> "MailboxCache":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self._scratch.cleanup()

    def find(
        self, mailbox_path: str | Path, message_id: str
    ) -> mail.EmailReceipt | None:
        key = Path(mailbox_path)
        if key not in self._indexes:
            self._indexes[key] = self._load(key)
        return self._indexes[key].get((message_id or "").strip())

    def _load(self, path: Path) -> dict[str, mail.EmailReceipt]:
        folder = Path(self._scratch.name) / str(len(self._indexes))
        index: dict[str, mail.EmailReceipt] = {}
        try:
            for receipt in mail.iter_mbox(path, folder):
                if receipt.message_id and receipt.message_id not in index:
                    index[receipt.message_id] = receipt
        except (mail.MailboxError, OSError):
            pass  # an unreadable mailbox just means its entries get a placeholder
        return index


def expected_origin(row: Mapping) -> str:
    """What `resolve_image` will probably do, without loading or parsing anything.

    The dialog uses this for its preview. It is an estimate: a scan that exists
    but cannot be decoded, or a Message-ID the mailbox does not hold, resolve
    differently.
    """
    scan = _field(row, "scanned_path")
    if scan and Path(scan).is_file():
        return "scan"
    source = _field(row, "source_path")
    if source and Path(source).is_file():
        if _is_mailbox(source):
            return "redrawn" if _field(row, "email_message_id") else "none"
        return "original"
    return "none"


def _open_scan(path: str | Path) -> Image.Image | None:
    try:
        with Image.open(path) as image:
            return image.convert("L")
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def _open_original(path: str | Path) -> Image.Image | None:
    try:
        bgr, _info = imaging.load_image(Path(path))
    except imaging.ImageLoadError:
        return None
    return Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))


def _redraw(
    row: Mapping, mailbox_path: str, config: Config, mailboxes: MailboxCache
) -> Image.Image | None:
    receipt = mailboxes.find(mailbox_path, _field(row, "email_message_id") or "")
    if receipt is None:
        return None
    try:
        return Image.fromarray(render.render_email(receipt, config.email_render))
    except render.RenderError:
        return None


def resolve_image(row: Mapping, config: Config, mailboxes: MailboxCache) -> PageSource:
    scan = _field(row, "scanned_path")
    if scan and Path(scan).is_file():
        image = _open_scan(scan)
        if image is not None:
            return PageSource(image, "scan")

    source = _field(row, "source_path")
    if source and Path(source).is_file():
        if _is_mailbox(source):
            image = _redraw(row, str(source), config, mailboxes)
            if image is not None:
                return PageSource(image, "redrawn")
        else:
            image = _open_original(source)
            if image is not None:
                return PageSource(image, "original")

    return PageSource(None, "none")


# -- text ---------------------------------------------------------------------
def _entry_fields(row: Mapping, default_currency: str) -> tuple[str, str, str, str]:
    """Date, category, detail and formatted amount, cleaned for drawing."""
    try:
        amount = report.format_money(
            float(_field(row, "amount")), report._currency_of(row, default_currency)
        )
    except (TypeError, ValueError):
        amount = ""
    return (
        render._sanitize(str(_field(row, "entry_date") or "")),
        render._sanitize(str(_field(row, "category") or "")),
        render._sanitize(str(_field(row, "name") or "")),
        amount,
    )


def index_model(
    rows: Sequence[Mapping],
    entry_pages: Sequence[int],
    start: str,
    end: str,
    default_currency: str,
) -> IndexModel:
    entries = []
    for number, (row, page) in enumerate(zip(rows, entry_pages), start=1):
        date, category, detail, amount = _entry_fields(row, default_currency)
        entries.append(IndexEntry(number, date, category, detail, amount, page))
    summary = report.summarize(rows, start, end, default_currency)
    return IndexModel(
        title=f"Receipts {start} – {end}",
        entries=entries,
        totals=report.format_totals(summary.totals),
    )



# -- receipt images -----------------------------------------------------------
def _resized(image: Image.Image, scale: float) -> Image.Image:
    if scale == 1.0:
        return image
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    return image.resize(size, Image.Resampling.LANCZOS)


def _slices(image: Image.Image, origin: str) -> list[Image.Image]:
    """The image cut to fit the pages it will sit on, never enlarged.

    Whole when fitting it to one page keeps it readable; otherwise cut at full
    page width, with a little overlap so a line on a cut is not lost.
    """
    avail_w = PAGE_W - 2 * MARGIN
    first_h = PAGE_H - 2 * MARGIN - CAPTION_H
    continued_h = PAGE_H - 2 * MARGIN - CONTINUATION_CAPTION_H

    width_scale = min(1.0, avail_w / image.width)
    fit_scale = min(width_scale, first_h / image.height)

    if fit_scale >= MIN_FIT_FRACTION * width_scale:
        pieces = [_resized(image, fit_scale)]
    else:
        scaled = _resized(image, width_scale)
        pieces, y = [], 0
        while True:
            limit = first_h if not pieces else continued_h
            pieces.append(
                scaled.crop((0, y, scaled.width, min(scaled.height, y + limit)))
            )
            if y + limit >= scaled.height:
                break
            y += limit - SLICE_OVERLAP

    if origin == "original":
        # A camera photo is not black on white: dither it rather than threshold it.
        pieces = [piece.convert("1").convert("L") for piece in pieces]
    return pieces



# -- drawing (ReportLab) ------------------------------------------------------
# Text is drawn as PDF text, so the index and captions can be searched, copied
# and zoomed; only the receipts themselves are images. Layout constants above
# are pixels at PAGE_DPI (the resolution receipt images are sized for); PT turns
# them into PDF points.
PT = 72 / PAGE_DPI
_FONT_NAME = "NarmadaText"


def _register_font(hint: str) -> str:
    """The render font, embedded as Unicode; Helvetica (Latin-1 only) if none loads."""
    if _FONT_NAME in pdfmetrics.getRegisteredFontNames():
        return _FONT_NAME
    found = find_render_font(hint)
    if found is not None:
        try:
            pdfmetrics.registerFont(TTFont(_FONT_NAME, str(found)))
            return _FONT_NAME
        except Exception:  # an .otf/.ttc ReportLab cannot embed: fall back
            pass
    return "Helvetica"


def _fit(text: str, font: str, size: float, limit: float) -> str:
    """Shorten with an ellipsis until `text` fits in `limit` points."""
    if pdfmetrics.stringWidth(text, font, size) <= limit:
        return text
    while text and pdfmetrics.stringWidth(text + "…", font, size) > limit:
        text = text[:-1]
    return text.rstrip() + "…"


def _draw_index(c: canvas.Canvas, model: IndexModel, font: str) -> None:
    left, right = MARGIN * PT, (PAGE_W - MARGIN) * PT
    top = (PAGE_H - MARGIN) * PT
    number_x, date_x, category_x = left, left + 90 * PT, left + 330 * PT
    detail_x, amount_right = left + 720 * PT, right - 130 * PT

    chunks = [
        model.entries[i : i + INDEX_ROWS_PER_PAGE]
        for i in range(0, max(len(model.entries), 1), INDEX_ROWS_PER_PAGE)
    ] or [[]]
    for position, chunk in enumerate(chunks):
        c.setFont(font, 20)
        c.drawString(left, top - 20, _fit(model.title, font, 20, right - left))
        c.setFont(font, 10)
        c.drawString(
            left,
            top - 40,
            f"{len(model.entries)} entr{'y' if len(model.entries) == 1 else 'ies'}"
            f" · page {position + 1} of {len(chunks)} of the index",
        )

        y = top - 70
        c.setFont(font, 9.5)
        c.drawString(number_x, y, "#")
        c.drawString(date_x, y, "Date")
        c.drawString(category_x, y, "Category")
        c.drawString(detail_x, y, "Expense Detail")
        c.drawRightString(amount_right, y, "Amount")
        c.drawRightString(right, y, "Page")
        c.setLineWidth(0.7)
        c.line(left, y - 6, right, y - 6)

        c.setFont(font, 10.5)
        y -= 22
        for entry in chunk:
            c.drawString(number_x, y, str(entry.number))
            c.drawString(date_x, y, entry.date)
            c.drawString(
                category_x,
                y,
                _fit(entry.category, font, 10.5, detail_x - category_x - 8),
            )
            c.drawString(
                detail_x,
                y,
                _fit(entry.detail, font, 10.5, amount_right - 90 - detail_x),
            )
            c.drawRightString(amount_right, y, _fit(entry.amount, font, 10.5, 90))
            c.drawRightString(right, y, str(entry.page))
            # The whole row jumps to the receipt's first page.
            c.linkAbsolute("", _anchor(entry.page), (left, y - 4, right, y + 11))
            y -= INDEX_ROW_H * PT

        if position == len(chunks) - 1 and model.totals:
            c.line(left, y + 6, right, y + 6)
            y -= 12
            c.setFont(font, 13)
            c.drawString(left, y, "Total")
            c.drawRightString(right, y, _fit(model.totals, font, 13, right - left - 60))
        c.showPage()


def _anchor(page: int) -> str:
    return f"page{page}"


def _placeholder_lines(row: Mapping, font: str, size: float, width: float) -> list[str]:
    """The text kept for an entry with no image, wrapped and capped."""
    lines: list[str] = []
    for paragraph in str(_field(row, "ocr_text") or "").splitlines():
        lines.extend(simpleSplit(render._sanitize(paragraph), font, size, width) or [""])
    if len(lines) > PLACEHOLDER_MAX_LINES:
        lines = lines[:PLACEHOLDER_MAX_LINES] + ["…"]
    return lines


def _draw_receipt(
    c: canvas.Canvas,
    row: Mapping,
    position: int,
    total: int,
    origin: str,
    pieces: list[Image.Image],
    first_page: int,
    default_currency: str,
    font: str,
) -> None:
    date, category, detail, amount = _entry_fields(row, default_currency)
    heading = " · ".join(
        part for part in (f"{position} / {total}", date, category) if part
    )
    subject = " · ".join(part for part in (detail, amount) if part)
    entry_id = _field(row, "id")
    meta = ORIGIN_LABELS[origin] + (f" · ID {entry_id}" if entry_id is not None else "")

    left, top = MARGIN * PT, (PAGE_H - MARGIN) * PT
    limit = (PAGE_W - 2 * MARGIN) * PT
    for number, piece in enumerate(pieces or [None], start=1):
        c.bookmarkPage(_anchor(first_page + number - 1))
        if number == 1:
            c.setFont(font, 14.4)
            c.drawString(left, top - 14, _fit(heading, font, 14.4, limit))
            c.setFont(font, 12.2)
            c.drawString(left, top - 35, _fit(subject, font, 12.2, limit))
            c.setFont(font, 9.4)
            c.drawString(left, top - 53, _fit(meta, font, 9.4, limit))
            body_top = top - CAPTION_H * PT
        else:
            line = f"{position} / {total} · {detail} (continued {number}/{len(pieces)})"
            c.setFont(font, 10.8)
            c.drawString(left, top - 11, _fit(line, font, 10.8, limit))
            body_top = top - CONTINUATION_CAPTION_H * PT

        if piece is None:
            c.setFont(font, 14.4)
            c.drawString(left, body_top - 14, "No image on file for this entry.")
            lines = _placeholder_lines(row, font, 10.8, limit)
            if lines:
                c.setFont(font, 10.8)
                c.drawString(left, body_top - 36, "Text recorded when it was saved:")
                text = c.beginText(left, body_top - 58)
                text.setFont(font, 10.8, leading=15.8)
                text.textLines(lines)
                c.drawText(text)
        else:
            width, height = piece.width * PT, piece.height * PT
            c.drawImage(
                ImageReader(piece),
                (PAGE_W * PT - width) / 2,
                body_top - height,
                width,
                height,
            )
        c.showPage()


def _pieces(source: PageSource) -> list[Image.Image]:
    """The images an entry's pages show; empty for the text placeholder."""
    if source.image is None:
        return []
    pieces = _slices(source.image, source.origin)
    if source.origin == "original":
        return pieces  # already dithered by _slices
    # Scans and renders are black on white: pure black and white compresses best
    # and keeps text crisp where a JPEG would blur it.
    return [_binarize(piece) for piece in pieces]


def _binarize(image: Image.Image) -> Image.Image:
    return image.convert("L").point(lambda value: 255 if value >= THRESHOLD else 0)


# -- the export ---------------------------------------------------------------
def _check(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def write_pdf(
    rows: Iterable[Mapping],
    path: Path,
    config: Config,
    *,
    start: str,
    end: str,
    progress: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
) -> AttachmentResult:
    """Write the index and every receipt to `path`; return what was written.

    `rows` keep the order they are given, so the PDF lines up with a CSV made from
    the same query. Safe to run on a worker thread: it touches no widgets. Every
    page's content is prepared before anything is written, and the file lands by
    rename, so a cancel or a failure never leaves a partial PDF or damages an
    earlier one.
    """
    rows = list(rows)
    if not rows:
        raise AttachmentError("There are no entries to attach.")

    path = Path(path)
    total = len(rows)
    currency = config.currency
    first_receipt_page = index_pages_needed(total) + 1

    prepared: list[tuple[str, list[Image.Image]]] = []
    entry_pages: list[int] = []
    origins: Counter = Counter()
    page = first_receipt_page

    with MailboxCache() as mailboxes:
        for position, row in enumerate(rows, start=1):
            _check(cancel)
            source = resolve_image(row, config, mailboxes)
            origins[source.origin] += 1
            pieces = _pieces(source)
            prepared.append((source.origin, pieces))
            entry_pages.append(page)
            page += max(1, len(pieces))
            if progress is not None:
                progress(position, total)
    _check(cancel)

    model = index_model(rows, entry_pages, start, end, currency)
    font = _register_font(str(config.email_render.get("font_path") or ""))

    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    try:
        # ReportLab writes nothing until save(), so the file appears in one go.
        c = canvas.Canvas(str(partial), pagesize=A4, pageCompression=1)
        c.setTitle(model.title)
        c.setCreator(APP_TITLE)
        c.setProducer(APP_TITLE)
        # ReportLab always writes these keys; empty, they carry no personal data.
        c.setAuthor("")
        c.setSubject("")
        _draw_index(c, model, font)
        for position, (row, (origin, pieces), first) in enumerate(
            zip(rows, prepared, entry_pages), start=1
        ):
            _draw_receipt(c, row, position, total, origin, pieces, first, currency, font)
        c.save()
        os.replace(partial, path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise

    return AttachmentResult(
        path=path,
        entries=total,
        pages=page - 1,
        by_origin=origins,
        entry_ids=[_field(row, "id") for row in rows],
        entry_pages=entry_pages,
    )
