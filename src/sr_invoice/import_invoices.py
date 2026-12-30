import argparse
import csv
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from traceback import format_exc
from unicodedata import normalize
from uuid import uuid4

import pymupdf


ROOT = Path(__file__).resolve().parents[2]
INVOICE_ROOT = ROOT / "invoice"
ARCHIVE_ROOT = ROOT / "data/invoices"
DATABASE = ROOT / "data/invoices.sqlite3"
TEMPLATE = ROOT / "template/26-12-27_20-17_翀讯科技未入账进项发票汇总表.csv"
OUTPUT = ROOT / "output/26-12-27_翀讯科技未入账进项发票汇总表.csv"
LOG_DIR = ROOT / "logs"
HEADERS = (
    "序号", "是否入账", "发票号码", "开票日期", "发票金额", "税率", "税额",
    "价税合计", "费用类别", "项目名称", "销售方名称", "销售方纳税人识别号", "发票种类",
    "购买方名称", "购买方纳税人识别号",
)
BUYER_COLUMNS = len(HEADERS) - 2
# 20 digits: 数电票 and legacy e-invoices (发票代码 + 发票号码); 18: 非税收入缴款书 (票据代码 + 票据号码);
# 13: airline e-ticket numbers.
NUMBER_PATTERN = r"[0-9]{20}|[0-9]{18}|[0-9]{13}"
FILENAME = re.compile(rf"(?P<category>[^_]+)_(?P<number>{NUMBER_PATTERN})(?: ?\([0-9]+\))?\.pdf", re.I)
NUMBER = re.compile(NUMBER_PATTERN)
LEGACY_TITLE = re.compile(r"增值税电子(普通|专用)发票$")
NONTAX_TITLE = re.compile(r"非税收入(.*缴款书)")
AGENCY_RECEIPT = re.compile(r"^RECEIPT\s*$[\s\S]*^Receipt No\.\s*$[\s\S]*This is NOT a tax invoice", re.M)
ITINERARY_TITLE = "电子发票(航空运输电子客票行程单)"
SPLIT_LABELS = ("金额", "税额", "单价", "数量", "价税合计(大写)")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
SCANNED_TITLE = re.compile(
    r"电子发(?:[票素慕米瓢]|嘉。|系味)[~:K*]?(?:\({1,2}|《)(?:[普晉營焙增晋][通頭頌]|音婚)发票\)"
)
MONEY = re.compile(r"-?[0-9]+\.[0-9]{2}")
RATE = re.compile(r"[0-9]+(?:\.[0-9]+)?")
ZERO_RATE_LABELS = {"免税", "不征税"}
PROJECT = re.compile(r"\*[^*]+\*.+")
ZERO = Decimal(0)
CACHE_VERSION = 2
OCR_RATES = {"1", "3", "5", "6", "9", "10", "11", "13", "16", "17"}
CREDIT_ALPHABET = "0123456789ABCDEFGHJKLMNPQRTUWXY"
CREDIT_WEIGHTS = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)
OCR_CONFUSABLE = {"E": "F", "F": "E", "B": "8", "8": "B", "D": "0", "0": "D"}


class InvoiceError(ValueError):
    pass


class ImportLogError(OSError):
    def __init__(self, path: Path, completed: bool):
        super().__init__(f"JSON 日志写入失败（{path}）")
        self.completed = completed


@dataclass
class FileImportResult:
    original_filename: str
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    archive_filename: str | None = None
    invoice_type: str | None = None
    invoice_number: str | None = None
    status: str = "pending"
    reason: str | None = None

    def mark(self, status: str, reason: str | None = None) -> None:
        self.status = status
        self.reason = reason


@dataclass
class ImportLog:
    debug: bool = False
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys((
        "invoices_added", "rows_added", "invoices_booked", "rows_booked",
        "files_skipped", "pdfs_parsed", "files_failed",
    ), 0))
    csv_written: bool = False
    cache_written: bool = False
    events: list[dict[str, object]] = field(default_factory=list)
    files: list[FileImportResult] = field(default_factory=list)

    def file(self, name: str, *, invoice_type: str | None = None) -> FileImportResult:
        result = FileImportResult(name, invoice_type=invoice_type)
        self.files.append(result)
        return result

    def detail(self, event: str, **fields: object) -> None:
        if self.debug:
            self.events.append({"timestamp": datetime.now(UTC).isoformat(), "event": event, **fields})


@dataclass(frozen=True)
class Cell:
    text: str
    x: float
    y: float
    right: float

    @property
    def compact(self):
        return re.sub(r"\s+", "", normalize("NFKC", self.text))


def exactly_one(values, field):
    values = list(values)
    if len(values) != 1:
        raise InvoiceError(f"{field}应恰好识别到一个值，实际 {len(values)} 个")
    return values[0]


def native_cells(page):
    width, height = page.rect.width, page.rect.height
    spans = [
        (span, "".join(char["c"] for char in span["chars"]).strip())
        for block in page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]
        for line in block.get("lines", [])
        for span in line["spans"]
    ]
    project_headers = [span for span, text in spans if text == "项目名称"]
    specification = next((
        (span["bbox"][0] / width, text.startswith("产权证书"))
        for span, text in spans if text == "规格型号" or text.startswith("产权证书")
    ), None)
    cells = []
    for span, text in spans:
        if not text:
            continue
        x, y, right, bottom = span["bbox"]
        if specification and len(project_headers) == 1 and x / width < 0.05 and y > project_headers[0]["bbox"][1]:
            column, is_property = specification
            # PDF extraction can merge the leftmost cell with its neighboring specification.
            cutoff = (column - (0.015 if is_property else 0.003)) * width
            if right > cutoff:
                text = "".join(c["c"] for c in span["chars"] if c["bbox"][0] < cutoff).strip()
                right = cutoff
        if text:
            cells.append(Cell(text, x / width, (y + bottom) / (2 * height), right / width))
    return cells


@contextmanager
def open_document(data):
    if not data.startswith(b"%PDF-"):
        raise InvoiceError("文件不是有效的 PDF")
    try:
        with pymupdf.open(stream=data, filetype="pdf") as document:
            yield document
    except pymupdf.FileDataError as error:
        raise InvoiceError(f"PDF 损坏：{error}") from error


@contextmanager
def open_page(data):
    with open_document(data) as document:
        if document.needs_pass or len(document) != 1:
            raise InvoiceError("只支持未加密的单页数电发票")
        yield document[0]


def text_document(data):
    """Classify text-layer documents without an invoice table: ("ticket", text) for airline e-ticket
    receipts (multi-page), ("receipt", text) for travel-agency receipts, or None for other documents."""
    with open_document(data) as document:
        if document.needs_pass or not len(document):
            return None
        first = document[0].get_text()
        if "electronic ticket receipt" in first.lower():
            return "ticket", "\n".join(page.get_text() for page in document)
        if len(document) == 1 and AGENCY_RECEIPT.search(first):
            return "receipt", first
    return None


def native_template(cells):
    return any(
        cell.compact in {"项目名称", ITINERARY_TITLE}
        or LEGACY_TITLE.search(cell.compact) or NONTAX_TITLE.search(cell.compact)
        for cell in cells
    )


def ocr_scale(page, limit=3.25):
    return min(limit, 4500 / max(page.rect.width, page.rect.height))


def read_cells(data):
    with open_page(data) as page:
        cells = native_cells(page)
        if native_template(cells):
            return cells, False
        if sys.platform != "darwin":
            raise InvoiceError("此 PDF 需要扫描件 OCR，当前仅支持 macOS")
        scale = ocr_scale(page)
        png = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale)).tobytes("png")
    return ocr_cells(recognize_text(png)), True


def ocr_cells(cells):
    """Repair OCR misreadings of fixed invoice labels so the layout parser can locate them."""
    repaired = []
    for cell in cells:
        text = re.sub(r"^\s*[名各]\s*称(?=\s*[:：])", "名称", cell.text)
        text = re.sub(r"[钠納]税人识别号", "纳税人识别号", text)
        compact = Cell(text, 0, 0, 0).compact
        rate = re.fullmatch(r"(金额)?税.?/征收.", compact)
        if rate and rate.group(1):
            # "金额 税率/征收率" can be recognized as one cell; split it at the space.
            split = cell.x + (cell.right - cell.x) * 3 / 9
            repaired += [Cell("金额", cell.x, cell.y, split - 0.005), Cell("税率/征收率", split, cell.y, cell.right)]
            continue
        if rate:
            text = "税率/征收率"
        repaired.append(Cell(text, cell.x, cell.y, cell.right))
    return repaired


def detail_screenshot_passes(data, first):
    """Yield independent OCR passes of a tax-portal "发票详情" screenshot."""
    yield first
    with open_page(data) as page:
        renders = []
        for limit in (1.5, 2, 3.25):
            scale = ocr_scale(page, limit)
            for colorspace in (pymupdf.csGRAY, pymupdf.csRGB):
                if (limit, colorspace) != (3.25, pymupdf.csRGB):  # identical to the first pass
                    renders.append(page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=colorspace,
                                                   alpha=False).tobytes("png"))
        table = pymupdf.Rect(0, page.rect.height * 0.3, page.rect.width, page.rect.height * 0.75)
        tables = []
        for limit in (2, 3):
            scale = ocr_scale(page, limit)
            tables.append(page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY,
                                          alpha=False, clip=table).tobytes("png"))
    passes = [ocr_cells(recognize_text(png)) for png in renders]
    yield from passes
    for png, header in zip(tables, (first, passes[2]), strict=True):
        # Vision reads the table more reliably on a crop; keep the header from a full-page pass.
        crop = [Cell(c.text, c.x, 0.3 + c.y * 0.45, c.right) for c in ocr_cells(recognize_text(png))]
        yield [c for c in header if c.y < 0.3 or c.y > 0.75] + crop


def is_detail_screenshot(cells):
    return any(c.compact == "发票详情" and c.x < 0.1 and c.y < 0.1 for c in cells)


def repair_rate(cell):
    """OCR may read "%" as a digit (13% -> 139, 6% -> 6%6); keep a known VAT rate prefix."""
    match = re.fullmatch(r"([0-9]{1,2})(?:%[0-9]|[0-9])", cell.compact)
    if match and match.group(1) in OCR_RATES and cell.compact not in OCR_RATES:
        return Cell(f"{match.group(1)}%", cell.x, cell.y, cell.right)
    return cell


def recognize_text(png):
    from Foundation import NSData
    import Quartz
    import Vision

    data = NSData.dataWithBytes_length_(png, len(png))
    source = Quartz.CGImageSourceCreateWithData(data, None)
    image = Quartz.CGImageSourceCreateImageAtIndex(source, 0, None)
    if image is None:
        raise InvoiceError("无法读取 OCR 图像")
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(["zh-Hans", "en-US"])
    request.setUsesLanguageCorrection_(False)
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(image, None)
    success, error = handler.performRequests_error_([request], None)
    if not success:
        raise InvoiceError(f"本地 OCR 失败：{error}")
    cells = []
    for observation in request.results():
        candidates = observation.topCandidates_(1)
        if candidates:
            box = observation.boundingBox()
            cells.append(Cell(candidates[0].string(), box.origin.x,
                              1 - box.origin.y - box.size.height / 2, box.origin.x + box.size.width))
    return cells


def merge_label_fragments(cells, tolerance):
    """Join party labels that some PDFs (e.g. JD Express) split per character: 名 / 称 / : and
    统一社会信用代码 / / / 纳税人识别号 / :, together with the value that follows on the same line."""
    merged = []
    used = set()
    for start in cells:
        if id(start) in used or start.compact not in {"名", "名称", "统一社会信用代码"}:
            continue
        run = [start]
        for cell in sorted((c for c in cells if abs(c.y - start.y) <= tolerance and c.x > start.x),
                           key=lambda c: c.x):
            if id(cell) in used or cell.x - run[-1].right > 0.015:
                break
            run.append(cell)
        text = "".join(c.text for c in run)
        if re.match(r"名\s*称\s*[:：]|统一社会信用代码/纳税人识别号[:：]", Cell(text, 0, 0, 0).compact):
            used.update(id(c) for c in run)
            merged.append(Cell(text, start.x, start.y, run[-1].right))
    return [c for c in cells if id(c) not in used] + merged


def normalize_headers(cells):
    """Normalize table labels that some issuers split per character (金 / 额, 价税合计 / ( / 大写 / )),
    merge with a neighbor (金 额税率/征收率), drop the slash (税率征收率) or misspell (税率/征税率)."""
    normalized = []
    for cell in cells:
        text = normalize("NFKC", cell.text)
        compact = cell.compact
        if compact in {"税率/征税率", "税率征收率", "金额税率/征收率", "金额税率/征税率"}:
            if compact.startswith("金额"):
                split = cell.x + (cell.right - cell.x) * text.index("税") / len(text)
                normalized.append(Cell("金额", cell.x, cell.y, split - 0.005))
                cell = Cell("税率/征收率", split, cell.y, cell.right)
            else:
                cell = Cell("税率/征收率", cell.x, cell.y, cell.right)
        normalized.append(cell)
    used = set()
    merged = []
    for start in sorted(normalized, key=lambda c: c.x):
        if id(start) in used or not any(label.startswith(start.compact) and label != start.compact
                                        for label in SPLIT_LABELS if start.compact):
            continue
        run = [start]
        text = start.compact
        for cell in sorted((c for c in normalized if abs(c.y - start.y) <= 0.004 and c.x > start.x
                            and id(c) not in used), key=lambda c: c.x):
            if cell.x - run[-1].right > 0.035 or not any(label.startswith(text + cell.compact)
                                                         for label in SPLIT_LABELS):
                break
            run.append(cell)
            text += cell.compact
            if text in SPLIT_LABELS:
                used.update(id(c) for c in run)
                merged.append(Cell(text, start.x, start.y, cell.right))
                break
    return [c for c in normalized if id(c) not in used] + merged


def line_value(cells, label, tolerance):
    """Text after `label:` on the label's line, up to the next label."""
    start = exactly_one((c for c in cells if c.compact.startswith(label)), f"{label}标签")
    parts = re.split(r"[:：]", start.text, maxsplit=1)[1:]
    for cell in sorted((c for c in cells if c.x > start.x and abs(c.y - start.y) <= tolerance
                        and c is not start), key=lambda c: c.x):
        if ":" in cell.compact:
            break
        parts.append(cell.text)
    return normalize("NFKC", " ".join(parts)).strip()


def buyer_fields(header_cells, tolerance, party="购买方"):
    left = [c for c in header_cells if c.x < 0.5 and c.right <= 0.5]

    def value(pattern, field):
        label = exactly_one((c for c in left if pattern.match(normalize("NFKC", c.text))), f"{field}标签")
        inline = re.split(r"[:：]", label.text, maxsplit=1)[1].strip()
        if inline:
            return inline
        return " ".join(c.text for c in sorted(left, key=lambda c: c.x)
                        if c.x > label.x + 0.018
                        and abs(c.y - label.y) <= tolerance).strip()

    name = value(re.compile(r"名\s*称\s*:"), f"{party}名称")
    if not name:
        raise InvoiceError(f"未能识别{party}名称")
    tax_id = re.sub(r"\s+", "", normalize("NFKC", value(
        re.compile(r"(?:统一社会信用代码\s*/\s*)?纳税人识别号\s*:"), f"{party}纳税人识别号",
    )))
    if tax_id and not re.fullmatch(r"[A-Z0-9]{15,20}", tax_id):
        raise InvoiceError(f"{party}纳税人识别号格式无效")
    return name, tax_id


def parse_invoice(data, expected_number: str | None, category):
    document = text_document(data)
    if document is not None:
        kind, text = document
        parser = parse_ticket if kind == "ticket" else parse_agency_receipt
        return parser(text, expected_number, category)
    cells, scanned = read_cells(data)
    if not (scanned and is_detail_screenshot(cells)):
        return parse_cells(cells, scanned, expected_number, category)
    # Screenshots of the tax portal's invoice details are low resolution; a single OCR pass may
    # misread digits or names, so combine several passes and keep only values they agree on.
    parsed = []
    errors = []
    passes = 0
    for passes, candidate in enumerate(detail_screenshot_passes(data, cells), 1):
        try:
            parsed.append(parse_cells(candidate, True, expected_number, category))
        except InvoiceError as error:
            errors.append(str(error))
    try:
        return consensus_rows(parsed)
    except InvoiceError as error:
        mismatch = next((e for e in errors if e.startswith("文件名发票号码")), None)
        if mismatch and expected_number is not None:
            raise InvoiceError(mismatch) from None
        detail = f"；常见错误：{Counter(errors).most_common(1)[0][0]}" if errors else ""
        raise InvoiceError(f"发票详情截图识别不可靠（{passes} 次识别中 {len(parsed)} 次通过校验，{error}）"
                           f"，请使用更清晰的截图或 PDF{detail}") from None


def consensus_rows(parsed):
    def winner(values, field):
        ranked = Counter(values).most_common(2)
        if not ranked or len(ranked) == 2 and ranked[0][1] == ranked[1][1]:
            raise InvoiceError(f"{field}不一致")
        return ranked[0][0]

    text_columns = (9, 10, 11, 13, 14)
    structure = Counter(
        json.dumps([[v for i, v in enumerate(row) if i not in text_columns] for row in rows]) for rows in parsed
    )
    ranked = structure.most_common(1)
    if not ranked or ranked[0][1] < 2 or ranked[0][1] * 2 <= len(parsed):
        raise InvoiceError("发票号码、日期或金额不一致")
    agreed = [rows for rows in parsed if json.dumps(
        [[v for i, v in enumerate(row) if i not in text_columns] for row in rows]) == ranked[0][0]]
    result = [list(row) for row in agreed[0]]
    for index, row in enumerate(result):
        for column in text_columns:
            row[column] = winner((rows[index][column] for rows in agreed), HEADERS[column])
    return result


def check_number(invoice_number, expected_number):
    if expected_number is not None and invoice_number != expected_number:
        raise InvoiceError(f"文件名发票号码 {expected_number} 与票面 {invoice_number} 不一致")


def valid_credit_code(code):
    weighted = sum(CREDIT_ALPHABET.index(c) * w for c, w in zip(code[:-1], CREDIT_WEIGHTS, strict=True))
    return code[-1] == CREDIT_ALPHABET[-weighted % 31]


def digital_fields(header_cells, scanned, expected_number, small):
    invoice_number = exactly_one((
        match.group() for c in header_cells if c.x > 0.68
        for match in re.finditer(r"(?<![0-9])[0-9]{20}(?![0-9])", c.compact)
    ), "票面发票号码")
    check_number(invoice_number, expected_number)
    issued = exactly_one((
        date(*(int(value) for value in match.groups())).isoformat()
        for c in header_cells if c.x > 0.68
        for match in re.finditer(r"([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日", c.compact)
    ), "开票日期")
    titles = [c.compact for c in header_cells if 0.20 < c.x < 0.65]
    kind = exactly_one((
        kind for kind in ("普通发票", "增值税专用发票", "专用发票")
        if any(f"电子发票({kind})" == title for title in titles)
        or (kind == "普通发票" and scanned and any(SCANNED_TITLE.fullmatch(t) for t in titles))
    ), "发票种类")
    if kind == "专用发票":
        kind = "增值税专用发票"
    buyer, buyer_id = buyer_fields(header_cells, small)
    seller_label = exactly_one((
        c for c in header_cells if 0.5 < c.x < 0.65 and c.compact.startswith("名称:")
    ), "销售方名称标签")
    seller = re.sub(r"^名称\s*[:：]\s*", "", seller_label.text)
    if not seller:
        seller = " ".join(c.text for c in sorted(header_cells, key=lambda c: c.x)
                          if seller_label.x + 0.018 < c.x < 0.92
                          and c is not seller_label and abs(c.y - seller_label.y) <= small)
    if not seller or not re.search(r"[\u4e00-\u9fff]", seller):
        raise InvoiceError("未能识别销售方名称")
    seller_id = exactly_one((
        match.group() for c in header_cells if c.x > 0.5 and c.y > seller_label.y + small
        for match in re.finditer(r"(?<![A-Z0-9])[A-Z0-9]{18}(?![A-Z0-9])", c.compact)
    ), "销售方纳税人识别号")
    if scanned and seller_id.startswith(("91", "92")):
        if not all(char in CREDIT_ALPHABET for char in seller_id):
            raise InvoiceError("扫描件的销售方统一社会信用代码含无效字符")
        if not valid_credit_code(seller_id):
            # OCR confuses some glyphs of the monospaced font (F read as E); accept a single swap
            # only when exactly one candidate passes the checksum.
            fixes = {
                seller_id[:i] + other + seller_id[i + 1:]
                for i, char in enumerate(seller_id) for other in OCR_CONFUSABLE.get(char, "")
            }
            seller_id = exactly_one(filter(valid_credit_code, fixes), "扫描件的销售方统一社会信用代码（校验失败）")
    return invoice_number, issued, f"数电票({kind})", buyer, buyer_id, seller, seller_id


def legacy_fields(header_cells, seller_cells, title, expected_number, small):
    """Header of a pre-数电 增值税电子发票: number = 发票代码 (12 digits) + 发票号码 (8 digits)."""
    code = exactly_one(re.findall(r"(?<![0-9])[0-9]{12}(?![0-9])", line_value(header_cells, "发票代码", small)),
                       "发票代码")
    serial = exactly_one(re.findall(r"(?<![0-9])[0-9]{8}(?![0-9])", line_value(header_cells, "发票号码", small)),
                         "发票号码")
    invoice_number = code + serial
    check_number(invoice_number, expected_number)
    match = re.search(r"([0-9]{4})\D+([0-9]{1,2})\D+([0-9]{1,2})", line_value(header_cells, "开票日期", small))
    if not match:
        raise InvoiceError("开票日期应恰好识别到一个值，实际 0 个")
    issued = date(*(int(value) for value in match.groups())).isoformat()
    buyer, buyer_id = buyer_fields(header_cells, small)
    seller, seller_id = buyer_fields(seller_cells, small, "销售方")
    if not seller_id:
        raise InvoiceError("未能识别销售方纳税人识别号")
    return invoice_number, issued, f"增值税电子{title.group(1)}发票", buyer, buyer_id, seller, seller_id


def parse_cells(cells, scanned, expected_number: str | None, category):
    small = 0.009
    if not scanned and any(c.compact == ITINERARY_TITLE for c in cells):
        return parse_itinerary(cells, expected_number, category, small)
    cells = normalize_headers(cells)
    if any(NONTAX_TITLE.search(c.compact) for c in cells):
        return parse_nontax(cells, expected_number, category, small)
    legacy = next((match for c in cells if c.y < 0.15 and (match := LEGACY_TITLE.search(c.compact))), None)
    amount_header = exactly_one((c for c in cells if c.compact == "金额"), "金额表头")
    rate_header = exactly_one((
        c for c in cells if c.compact == "税率/征收率" or legacy and c.compact == "税率"
    ), "税率表头")
    tax_header = exactly_one((c for c in cells if c.compact == "税额"), "税额表头")
    project_header = exactly_one((
        c for c in cells if c.compact == "项目名称" or legacy and c.compact.startswith("货物或应税劳务")
    ), "项目名称表头")
    gross_label = exactly_one((c for c in cells if c.compact == "价税合计(大写)"), "价税合计标签")
    total_label = exactly_one((
        c for c in cells
        if c.x < 0.25 and project_header.y < c.y < gross_label.y
        and c.compact in {"合", "合计"}
    ), "明细合计标签")

    header_cells = merge_label_fragments([c for c in cells if c.y < project_header.y - small], small)
    if legacy:
        seller_cells = [c for c in cells if c.y > gross_label.y + small]
        invoice_number, issued, kind, buyer, buyer_id, seller, seller_id = legacy_fields(
            header_cells, seller_cells, legacy, expected_number, small)
    else:
        invoice_number, issued, kind, buyer, buyer_id, seller, seller_id = digital_fields(
            header_cells, scanned, expected_number, small)

    def line(y):
        return [c for c in cells if abs(c.y - y) <= small]

    def money_cells(row, left, right):
        for cell in row:
            # Amounts are right-aligned, so long values may start left of the column window.
            if (left <= cell.x or left + 0.03 <= cell.right) and cell.x < right and cell.right <= right + 0.02:
                text = cell.compact.strip("¥").removeprefix("(小写)").strip("¥")
                if scanned:
                    text = text.removesuffix("/")
                if MONEY.fullmatch(text):
                    yield Decimal(text)

    def tax_cells(row):
        return list(money_cells(row, tax_header.x - 0.055, 1.01))

    def amount_cells(row):
        return list(money_cells(row, amount_header.x - 0.055, rate_header.x))

    detail = [c for c in cells if project_header.y + small < c.y < total_label.y - small]
    if scanned:
        detail = [repair_rate(c) if rate_header.x - 0.01 <= c.x < tax_header.x - 0.06 else c for c in detail]
    # Rate values are centered under the header and can start a little left of it (不征税 under 税率).
    rates = sorted((
        c for c in detail if rate_header.x - 0.02 <= c.x < tax_header.x - 0.06
        and (c.compact in ZERO_RATE_LABELS or RATE.fullmatch(c.compact.removesuffix("%"))
             and c.compact.endswith("%"))
    ), key=lambda c: c.y)
    if not rates:
        raise InvoiceError("未识别到任何明细税率")

    names = []
    for start in sorted((c for c in detail if c.x < 0.05), key=lambda c: (c.y, c.x)):
        if names and start.x <= names[-1].right and abs(start.y - names[-1].y) <= small:
            continue
        # Some legacy PDFs split the project name into touching cells: * / 经营租赁 / * / 通行费.
        run = [start]
        for cell in sorted((c for c in detail if abs(c.y - start.y) <= small and c.x > start.x), key=lambda c: c.x):
            if cell.x - run[-1].right > 0.002:
                break
            run.append(cell)
        names.append(Cell("".join(c.text for c in run), start.x, start.y, run[-1].right))
    name_lines = []
    for cell in names:
        project = normalize("NFKC", cell.text).replace("※", "*").replace("饗饮", "餐饮") if scanned else cell.text
        if scanned and not PROJECT.fullmatch(project):
            # OCR often reads the closing "*" of the tax category as "8" or "$".
            project = re.sub(r"^\*([\u4e00-\u9fff]+)[8$](?=[^*]+$)", r"*\1*", project)
        if PROJECT.fullmatch(project):
            name_lines.append((cell.y, project))
        elif name_lines:
            y, previous = name_lines[-1]
            name_lines[-1] = y, previous + project
    if len(name_lines) != len(rates):
        raise InvoiceError(f"项目名称与明细税率的行数不同：{len(name_lines)} / {len(rates)}")

    groups = defaultdict(lambda: [ZERO, ZERO, []])
    for (y, project), rate_cell in zip(name_lines, rates, strict=True):
        if abs(y - rate_cell.y) > small:
            raise InvoiceError(f"项目名称与税率未对齐：{project}")
        rate_text = rate_cell.compact
        rate = ZERO if rate_text in ZERO_RATE_LABELS else Decimal(rate_text.removesuffix("%"))
        row = line(rate_cell.y)
        amount = exactly_one(amount_cells(row), f"{project} 金额")
        taxes = tax_cells(row)
        tax = ZERO if not taxes and rate_text in ZERO_RATE_LABELS else exactly_one(taxes, f"{project} 税额")
        if abs(amount * rate / 100 - tax) > Decimal("0.05"):
            raise InvoiceError(f"{project} 的金额、税率与税额不符")
        if rate_text == "不征税" or (rate_text == "免税" and not project.endswith("-0%")):
            project += f"({rate_text})"
        group = groups[rate]
        group[0] += amount
        group[1] += tax
        if project not in group[2]:
            group[2].append(project)

    total_line = line(total_label.y)
    if not amount_cells(total_line) or not tax_cells(total_line):
        # Some issuers print the 合计 label slightly below its amounts.
        total_line = [c for c in cells if abs(c.y - total_label.y) <= 0.015]
    net = exactly_one(amount_cells(total_line), "合计金额")
    total_taxes = tax_cells(total_line)
    tax = ZERO if not total_taxes and all(c.compact in ZERO_RATE_LABELS for c in rates) else exactly_one(total_taxes, "合计税额")
    gross = exactly_one(money_cells(line(gross_label.y), 0.6, 1.01), "价税合计")
    if (sum(g[0] for g in groups.values()), sum(g[1] for g in groups.values()), net + tax) != (net, tax, gross):
        raise InvoiceError("明细金额或税额与票面合计不符")

    return [
        ["", "false", invoice_number, issued, decimal_text(amount), decimal_text(rate),
         decimal_text(tax_amount), decimal_text(amount + tax_amount), category, ";".join(projects),
         seller, seller_id, kind, buyer, buyer_id]
        for rate, (amount, tax_amount, projects) in sorted(groups.items())
    ]


def parse_nontax(cells, expected_number, category, small):
    """上海市非税收入一般缴款书（电子）: number = 票据代码 (8 digits) + 票据号码 (10 digits), no VAT."""
    def field(label, pattern):
        return exactly_one(re.findall(pattern, line_value(cells, label, small)), label)

    title = exactly_one((m for c in cells if (m := NONTAX_TITLE.search(c.compact))), "缴款书标题")
    number = field("票据代码", r"(?<![0-9])[0-9]{8}(?![0-9])") + field("票据号码", r"(?<![0-9])[0-9]{10}(?![0-9])")
    check_number(number, expected_number)
    try:
        issued = date.fromisoformat(field("填制日期", r"[0-9]{4}-[0-9]{2}-[0-9]{2}")).isoformat()
    except ValueError as error:
        raise InvoiceError("填制日期无效") from error
    seller = line_value(cells, "执收单位名称", 0.015)
    payer = exactly_one((c for c in cells if c.x < 0.5 and c.compact in {"全", "全称"}), "付款人全称标签")
    buyer = " ".join(c.text for c in sorted(cells, key=lambda c: c.x)
                     if payer.x + 0.06 < c.x and c.right <= 0.5 and abs(c.y - payer.y) <= 0.025).strip()
    if not re.search(r"[\u4e00-\u9fff]", seller) or not re.search(r"[\u4e00-\u9fff]", buyer):
        raise InvoiceError("未能识别执收单位或付款人名称")

    project_header = exactly_one((c for c in cells if c.compact == "收入项目名称"), "收入项目名称表头")
    unit_header = exactly_one((c for c in cells if c.compact == "单位" and abs(c.y - project_header.y) <= small),
                              "单位表头")
    amount_header = exactly_one((c for c in cells if c.compact == "金额" and abs(c.y - project_header.y) <= small),
                                "金额表头")
    end = min((c.y for c in cells if c.y > project_header.y and c.compact.startswith(("执收单位(盖章)", "备注"))),
              default=1)
    items = []
    for name in sorted((c for c in cells if project_header.y + small < c.y < end
                        and project_header.x - 0.12 <= c.x < unit_header.x
                        and re.search(r"[\u4e00-\u9fff]", c.text)), key=lambda c: c.y):
        amounts = [Decimal(c.compact) for c in cells if abs(c.y - name.y) <= small
                   and c.x >= amount_header.x - 0.03 and MONEY.fullmatch(c.compact)]
        if amounts:  # Stamp text (e.g. 徐汇开票) can overlap the item area without an amount.
            items.append((name.text.strip(), exactly_one(amounts, f"{name.text} 金额")))
    if not items:
        raise InvoiceError("未识别到任何收入项目")
    total_label = exactly_one((c for c in cells if c.compact == "(小写)" and c.y < project_header.y), "小写金额标签")
    gross = exactly_one((Decimal(c.compact.strip("¥")) for c in cells if abs(c.y - total_label.y) <= small
                         and c.x > total_label.x and MONEY.fullmatch(c.compact.strip("¥"))), "小写金额")
    if sum(amount for _, amount in items) != gross:
        raise InvoiceError("收入项目金额与缴款书合计不符")
    projects = ";".join(dict.fromkeys(f"*非税收入*{name}" for name, _ in items))
    return [["", "false", number, issued, decimal_text(gross), "0", "0", decimal_text(gross), category, projects,
             seller, "", f"非税收入{title.group(1)}", buyer, ""]]


def parse_itinerary(cells, expected_number, category, small):
    def field(label):
        return line_value(cells, label, small)

    if field("国内国际标识") != "国内" or field("开票状态") != "正常":
        raise InvoiceError("仅支持正常开票的国内航空行程单")
    number = field("发票号码")
    if not re.fullmatch(r"[0-9]{20}", number):
        raise InvoiceError("航空行程单发票号码应为 20 位")
    check_number(number, expected_number)
    issued = date.fromisoformat(field("填开日期")).isoformat()
    seller, buyer = field("填开单位"), field("购买方名称")
    buyer_id = field("统一社会信用代码/纳税人识别号")
    if not seller or not buyer or not re.fullmatch(r"[A-Z0-9]{15,20}", buyer_id):
        raise InvoiceError("航空行程单填开单位或购买方信息无效")

    header = exactly_one((c for c in cells if c.compact == "票价"), "票价表头")
    labels = ("票价", "燃油附加费", "增值税税率", "民航发展基金", "其他税费", "合计")
    # The rate and VAT headers share a span, but their values are separate.
    columns = [exactly_one((c.x for c in cells if abs(c.y - header.y) <= small
                            and c.compact.startswith(label)), label) for label in labels]
    end = exactly_one((c.y for c in cells if c.compact.startswith("电子客票号码")), "电子客票号码标签")
    values = sorted((c for c in cells if header.y + small < c.y < end - small and c.x >= header.x),
                    key=lambda c: c.x)
    groups = [[c.compact for c in values if left <= c.x < right]
              for left, right in zip(columns, columns[1:] + [1.0])]
    if [len(group) for group in groups] != [1, 1, 2, 1, 0, 1]:
        raise InvoiceError("航空行程单费用栏缺失或含不支持的其他税费")

    def money(text):
        if not re.fullmatch(r"CNY[0-9]+(?:\.[0-9]{1,2})?", text):
            raise InvoiceError("航空行程单人民币金额无效")
        return Decimal(text[3:])

    [fare], [fuel], [rate, vat], [fund], _, [total] = groups
    if not re.fullmatch(r"[1-9][0-9]?%", rate):
        raise InvoiceError("航空行程单增值税税率无效")
    net = money(fare) + money(fuel)
    tax, levy = money(vat), money(fund)
    if abs(net * Decimal(rate[:-1]) / 100 - tax) > Decimal("0.01") or net + tax + levy != money(total):
        raise InvoiceError("航空行程单金额、税率、税额或合计不符")

    def row(amount, percent, tax_amount, project):
        return ["", "false", number, issued, decimal_text(amount), percent, decimal_text(tax_amount),
                decimal_text(amount + tax_amount), category, project, seller, "",
                "数电票(航空运输电子客票行程单)", buyer, buyer_id]

    rows = [row(levy, "0", ZERO, "*非税收入*民航发展基金")] if levy else []
    rows.append(row(net, rate[:-1], tax, "*运输服务*航空客票"))
    return rows


def parse_ticket(text, expected_number, category):
    """Airline Electronic Ticket Receipt (e.g. Cathay Pacific): no VAT, the total fare is the gross amount.

    Two layouts are supported: the older one puts labels and values on separate lines
    ("Ticket number\\nPassenger\\nnumber", "Issuing Airline and date … : AIRLINE 14Dec24"); the newer
    one uses "Label: value" lines ("Ticket number: 160 …", "Date: 02Jul2026", "Issuing Airline: …")."""
    months = "|".join(MONTHS)
    ticket = (re.search(r"Ticket number\s*\n(?P<passenger>[^\n]+)\n(?P<number>[0-9]{3} ?[0-9]{10})\s*\n", text)
              or re.search(r"^Ticket number:[ \t]*(?P<number>[0-9]{3} ?[0-9]{10})[ \t]*$", text, re.M))
    if not ticket:
        raise InvoiceError("未能识别电子客票号码")
    passenger = (ticket.groupdict().get("passenger")
                 or next(iter(re.findall(r"^Passenger:[ \t]*(\S[^\n]*?)[ \t]*$", text, re.M)), ""))
    if not passenger:
        raise InvoiceError("未能识别乘客姓名")
    number = ticket["number"].replace(" ", "")
    check_number(number, expected_number)
    total = re.findall(r"Total Amount\s*:\s*([A-Z]{3})\s*([0-9]+(?:\.[0-9]{1,2})?)\s*\n", text)
    if len(total) != 1:
        raise InvoiceError(f"客票总金额应恰好识别到一个值，实际 {len(total)} 个")
    currency, gross = total[0]
    if currency != "CNY":
        raise InvoiceError(f"仅支持人民币客票，实际币种 {currency}")
    issue = re.search(rf"Issuing Airline and date[\s\S]*?:\s*(?P<airline>[A-Z][A-Z .&'-]*?)\s+"
                      rf"(?P<day>[0-9]{{1,2}})(?P<month>{months})(?P<year>[0-9]{{2}})\b", text)
    if issue:
        airline, year = issue["airline"], 2000 + int(issue["year"])
    else:
        airline = re.search(r"^Issuing Airline:[ \t]*([A-Z][A-Z .&'-]*?)[ \t]*$", text, re.M)
        issue = re.search(rf"^Date:[ \t]*(?P<day>[0-9]{{1,2}})(?P<month>{months})(?P<year>[0-9]{{4}})[ \t]*$",
                          text, re.M)
        if not airline or not issue:
            raise InvoiceError("未能识别出票航空公司和出票日期")
        airline, year = airline[1], int(issue["year"])
        # The newer layout itemises the fare, taxes and carrier fees; they must add up to the total.
        details = re.search(r"^Fare:[ \t]*\n([\s\S]*?)^Total Amount:", text, re.M)
        if not details:
            raise InvoiceError("未能识别客票票价明细")
        parts = re.findall(r"^([A-Z]{3})[ \t]+([0-9]+(?:\.[0-9]{1,2})?)\b", details[1], re.M)
        if not parts or any(c != currency for c, _ in parts) or sum(Decimal(v) for _, v in parts) != Decimal(gross):
            raise InvoiceError("客票票价、税费与总金额不符")
    try:
        issued = date(year, MONTHS.index(issue["month"]) + 1, int(issue["day"])).isoformat()
    except ValueError as error:
        raise InvoiceError("出票日期无效") from error
    gross = decimal_text(Decimal(gross))
    return [["", "false", number, issued, gross, "0", "0", gross, category,
             f"*运输服务*航空客票({passenger.strip()})", airline.strip(), "", "航空电子客票", "", ""]]


def parse_agency_receipt(text, expected_number, category):
    """Travel-agency hotel receipt (e.g. Fliggy overseas booking issued by Air Masters Travel Limited).

    It is not a tax invoice: the receipt number is the document number, the amount is the total paid
    in CNY, and VAT is zero."""
    def field(label, pattern=r"[^\n]+"):
        match = re.search(rf"^{label}[ \t]*:?[ \t]*\n?[ \t]*({pattern})[ \t]*$", text, re.M)
        return match[1].strip() if match else ""

    seller = text.lstrip().split("\n", 1)[0].strip()
    number = field(r"Receipt No\.", r"[0-9]+")
    if not seller or not NUMBER.fullmatch(number) or len(number) != 13:
        raise InvoiceError("境外收据的开具方或 13 位收据号码无效")
    check_number(number, expected_number)
    try:
        issued = date.fromisoformat(field("Receipt Date", r"[0-9]{4}-[0-9]{2}-[0-9]{2}")).isoformat()
    except ValueError as error:
        raise InvoiceError("境外收据日期无效") from error
    buyer = field("Bill To")
    hotel = field("Hotel Name")
    if not buyer or not hotel:
        raise InvoiceError("境外收据缺少付款方或酒店名称（目前仅支持酒店住宿收据）")
    if "Amount (CNY)" not in text:
        raise InvoiceError("境外收据仅支持人民币金额")
    money = r"¥[ \t]*([0-9]+(?:\.[0-9]{1,2})?)"
    total = re.findall(rf"^Total Paid[ \t]*\n[ \t]*{money}[ \t]*$", text, re.M)
    items = re.findall(rf"^{money}[ \t]*$", text.split("Total Paid", 1)[0], re.M)
    if len(total) != 1 or not items or sum(Decimal(v) for v in items) != Decimal(total[0]):
        raise InvoiceError("境外收据明细金额与实付合计不符")
    gross = decimal_text(Decimal(total[0]))
    return [["", "false", number, issued, gross, "0", "0", gross, category,
             f"*住宿服务*住宿费({hotel})", seller, "", "境外收据", buyer, ""]]


def decimal_text(value):
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def signature(rows, *, include_projects):
    return sorted(
        tuple(decimal_text(Decimal(field)) if 4 <= index <= 7 else field
              for index, field in enumerate(row) if index >= 2 and (include_projects or index != 9))
        for row in rows
    )


def fingerprint(rows, *, include_projects=False, include_buyer=True):
    if not include_buyer:
        rows = [row[:BUYER_COLUMNS] for row in rows]
    fields = signature(rows, include_projects=include_projects)
    return sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def read_csv(path, *, template=False):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        headers = tuple(next(reader, []))
        if headers not in (HEADERS, HEADERS[:BUYER_COLUMNS]):
            raise InvoiceError(f"{path} 的表头与模板格式不符")
        rows = list(reader)
    sequences = set()
    keys = set()
    for row in rows:
        if len(row) != len(headers) or not all(v for i, v in enumerate(row[:BUYER_COLUMNS]) if i != 11):
            raise InvoiceError(f"{path} 有空字段或列数错误")
        if len(headers) == BUYER_COLUMNS:
            row.extend(("", ""))
        sequence, booked, number, issued, amount, rate, tax, gross, *_ = row
        if (not re.fullmatch(r"[0-9]+", sequence) or int(sequence) in sequences
                or booked not in {"true", "false"} or not NUMBER.fullmatch(number)
                or date.fromisoformat(issued).isoformat() != issued
                or not RATE.fullmatch(rate)
                or not all(re.fullmatch(r"-?[0-9]+(?:\.[0-9]{1,2})?", v) for v in (amount, tax, gross))
                or Decimal(amount) + Decimal(tax) != Decimal(gross)
                or (number, Decimal(rate)) in keys):
            raise InvoiceError(f"{path} 序号 {sequence} 存在无效字段、重复记录或金额错误")
        sequences.add(int(sequence))
        keys.add((number, Decimal(rate)))
    if template and not rows:
        raise InvoiceError("模板没有示例序号，无法确定起始序号")
    return rows


def load_cache(path):
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION or not isinstance(data.get("files"), dict):
        raise InvoiceError(f"{path} 缓存格式不符；可删除缓存后重试，历史 CSV 不受影响")
    for digest, entry in data["files"].items():
        if (not isinstance(entry, list) or len(entry) != 4
                or not all(isinstance(value, str) and value for value in entry)
                or not NUMBER.fullmatch(entry[0])
                or not all(re.fullmatch(r"[a-f0-9]{64}", value) for value in (digest, *entry[2:]))):
            raise InvoiceError(f"{path} 缓存记录无效；可删除缓存后重试")
    return data["files"]


@contextmanager
def atomic_text_writer(path):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def write_import_log(operation: str, run_log: ImportLog, **metadata: object):
    started = datetime.now(UTC)
    log_path = LOG_DIR / f"import-{started:%Y%m%dT%H%M%S%fZ}-{uuid4().hex[:8]}.json"
    failure = None
    completed = False
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with atomic_text_writer(log_path) as stream:
            try:
                yield log_path
            except (OSError, ValueError, csv.Error, sqlite3.Error) as error:
                failure = error
                if run_log.debug:
                    run_log.detail("import_failed", traceback=format_exc())
            else:
                completed = True
            for entry in run_log.files:
                if entry.status == "pending":
                    entry.mark("not_imported")
            statuses = Counter(entry.status for entry in run_log.files)
            document = {
                "operation": operation,
                "started_at": started.isoformat(),
                "finished_at": datetime.now(UTC).isoformat(),
                "status": "success" if completed else "failed",
                "debug": run_log.debug,
                **metadata,
                "result": {
                    **run_log.counts, "files_skipped": statuses["skipped"], "files_failed": statuses["rejected"],
                    "csv_written": run_log.csv_written, "cache_written": run_log.cache_written,
                },
                "files": [asdict(entry) for entry in run_log.files],
                "error": {"type": type(failure).__name__, "message": str(failure)} if failure is not None else None,
            }
            if run_log.debug:
                document["events"] = run_log.events
            json.dump(document, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
    except OSError as error:
        raise ImportLogError(log_path, completed) from error
    if failure is not None:
        raise failure


def import_invoices(expense, template, output, cache_path, *, run_log: ImportLog | None = None):
    if run_log is None:
        run_log = ImportLog()
    lock_path = output.with_name(f".{output.name}.lock")
    if len({p.resolve() for p in (template, output, cache_path, lock_path)}) != 4:
        raise InvoiceError("模板、汇总表、锁文件和缓存路径必须不同")
    output.parent.mkdir(parents=True, exist_ok=True)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        run_log.detail("waiting_for_lock", file=str(lock_path))
        fcntl.flock(lock, fcntl.LOCK_EX)
        run_log.detail("lock_acquired")
        return import_locked(expense, template, output, cache_path, run_log=run_log)


def archive_year(issued: str) -> str:
    try:
        return f"{date.fromisoformat(issued).year:04d}"
    except ValueError as error:
        raise InvoiceError(f"开票日期无效，无法确定归档年份：{issued}") from error


def archive_year_directories(folder: Path) -> list[Path]:
    return sorted(
        path for path in folder.iterdir()
        if re.fullmatch(r"[0-9]{4}", path.name) and not path.is_symlink() and path.is_dir()
    )


def scan_invoices(
    expense, history, cache, *, run_log: ImportLog, invoice_type: str | None = None, archived=False,
    category_edits: dict[str, tuple[str, str]] | None = None,
):
    updated_cache = cache.copy()
    pending = {}
    enriched = {}
    fingerprints = {number: fingerprint(rows) for number, rows in history.items()}
    legacy = {number: fingerprint(rows, include_buyer=False) for number, rows in history.items()
              if not rows[0][BUYER_COLUMNS]}
    verified_projects = {
        number: projects for number, _, published, projects in cache.values()
        if legacy.get(number, fingerprints.get(number)) == published
    }
    counts = run_log.counts
    errors = []
    present_numbers = set()
    run_log.detail("scan_started", directory=str(expense))
    directories = [expense, *archive_year_directories(expense)] if archived else [expense]
    for path in (path for directory in directories for path in sorted(directory.iterdir())):
        if path.suffix.lower() != ".pdf":
            continue
        file_result = run_log.file(path.name, invoice_type=invoice_type)
        run_log.detail("pdf_found", file=path.name)
        try:
            match = FILENAME.fullmatch(normalize("NFC", path.name))
            if not match or not path.is_file() or path.is_symlink():
                raise InvoiceError("需要普通 PDF 文件，命名为「费用类别_发票号码.pdf」")
            if archived:
                file_result.archive_filename = path.name
            category, number = match.group("category", "number")
            file_result.invoice_number = number
            if not category.strip() or category.strip() != category:
                raise InvoiceError("费用类别为空或前后有空格")
            if category_edits and (edit := category_edits.get(number)) and category == edit[0]:
                category = edit[1]
            present_numbers.add(number)
            data = path.read_bytes()
            digest = sha256(data).hexdigest()
            entry = updated_cache.get(digest)
            if entry and entry[:3] == [number, category, fingerprints.get(number)]:
                counts["files_skipped"] += 1
                file_result.mark("skipped", "cache_hit")
                run_log.detail("pdf_skipped", file=path.name, invoice_number=number, reason="cache_hit")
                continue
            run_log.detail("pdf_parse_started", file=path.name, invoice_number=number)
            rows = parse_invoice(data, number, category)
            counts["pdfs_parsed"] += 1
            run_log.detail("pdf_parsed", file=path.name, invoice_number=number, rows=len(rows))
            current = fingerprint(rows)
            projects = fingerprint(rows, include_projects=True)
            if number in fingerprints:
                historical = number in legacy
                comparison = fingerprint(rows, include_buyer=False) if historical else current
                known_projects = (fingerprint(rows, include_projects=True, include_buyer=False)
                                  if historical else projects)
                if (comparison != (legacy[number] if historical else fingerprints[number])
                        or (number in verified_projects and known_projects != verified_projects[number])):
                    raise InvoiceError(f"发票 {number} 已存在，但票面信息、金额、税率或费用类别冲突")
                if historical:
                    enriched[number] = rows[0][BUYER_COLUMNS:]
                    fingerprints[number] = current
                    del legacy[number]
                counts["files_skipped"] += 1
                file_result.mark("skipped", "duplicate_invoice")
                run_log.detail("pdf_skipped", file=path.name, invoice_number=number, reason="duplicate_invoice")
            else:
                pending[number] = rows
                fingerprints[number] = current
                run_log.detail("invoice_staged", invoice_number=number, rows=len(rows))
            verified_projects[number] = projects
            updated_cache[digest] = [number, category, current, projects]
        except (OSError, ValueError) as error:
            errors.append(f"{path.name}：{error}")
            counts["files_failed"] += 1
            file_result.mark("rejected", str(error))
            run_log.detail("pdf_rejected", file=path.name, error=str(error))
    return pending, enriched, updated_cache, present_numbers, errors


def import_locked(expense, template, output, cache_path, *, run_log: ImportLog):
    template_rows = read_csv(template, template=True)
    run_log.detail("template_loaded", rows=len(template_rows))
    existing = read_csv(output) if output.exists() else []
    run_log.detail("history_loaded", rows=len(existing))
    history = defaultdict(list)
    for row in existing:
        history[row[2]].append(row)
    cache = load_cache(cache_path)
    run_log.detail("cache_loaded", entries=len(cache))
    pending, enriched, updated_cache, present_numbers, errors = scan_invoices(expense, history, cache, run_log=run_log)
    if errors:
        raise InvoiceError("校验未通过，汇总表和缓存未更新：\n" + "\n".join(errors))

    counts = run_log.counts
    for number, buyer in enriched.items():
        for row in history[number]:
            row[BUYER_COLUMNS:] = buyer
    newly_booked = [row for row in existing if row[1] == "false" and row[2] not in present_numbers]
    booked_numbers = sorted({row[2] for row in newly_booked})
    run_log.detail("booking_checked", invoices=booked_numbers, rows=len(newly_booked))
    for row in newly_booked:
        row[1] = "true"

    new_rows = [row for rows in pending.values() for row in rows]
    new_rows.sort(key=lambda row: (row[3], row[2], Decimal(row[5])))
    sequence = max(int(row[0]) for row in [*template_rows, *existing])
    for sequence, row in enumerate(new_rows, sequence + 1):
        row[0] = str(sequence)
    if newly_booked or new_rows or enriched or not output.exists():
        run_log.detail("csv_write_started", file=str(output))
        with atomic_text_writer(output) as stream:
            writer = csv.writer(stream, lineterminator="\r\n")
            writer.writerow(HEADERS)
            writer.writerows(existing)
            writer.writerows(new_rows)
        run_log.csv_written = True
        for entry in run_log.files:
            if entry.status == "pending":
                entry.mark("imported")
        counts["invoices_added"] = len(pending)
        counts["rows_added"] = len(new_rows)
        counts["invoices_booked"] = len(booked_numbers)
        counts["rows_booked"] = len(newly_booked)
        run_log.detail("csv_written", rows=len(existing) + len(new_rows))
    else:
        run_log.detail("csv_unchanged")
    if updated_cache != cache:
        run_log.detail("cache_write_started", file=str(cache_path))
        with atomic_text_writer(cache_path) as stream:
            json.dump({"version": CACHE_VERSION, "files": updated_cache}, stream, indent=2, ensure_ascii=False)
        run_log.cache_written = True
        run_log.detail("cache_written", entries=len(updated_cache))
    else:
        run_log.detail("cache_unchanged")
    return counts["invoices_added"], counts["rows_added"], counts["files_skipped"], counts["pdfs_parsed"]


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines into os.environ without overriding existing variables."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def main():
    parser = argparse.ArgumentParser(description="暂存数电发票供网页确认，或按原有流程更新 CSV")
    parser.add_argument("--path", type=Path, help="相对于运行目录的原始发票文件或目录")
    parser.add_argument("--type", choices=("expense", "sales"), help="默认发票类型：expense 进项，sales 销项")
    parser.add_argument("--db", type=Path, help="--path 模式使用的 SQLite 数据库")
    legacy = parser.add_argument_group("原有 CSV 导入选项")
    legacy.add_argument("--expense", type=Path)
    legacy.add_argument("--template", type=Path)
    legacy.add_argument("--output", type=Path)
    legacy.add_argument("--cache", type=Path)
    legacy.add_argument("--debug", action="store_true", help="在 JSON 日志中记录详细处理过程")
    args = parser.parse_args()
    if (args.path is None) != (args.type is None):
        parser.error("--path 和 --type 必须一起指定")
    if args.db is not None and args.path is None:
        parser.error("--db 只能与 --path 和 --type 一起使用")
    if args.path is not None:
        if any((args.expense, args.template, args.output, args.cache, args.debug)):
            parser.error("--path 和 --type 不能与 CSV 导入选项同时使用")
        from .upload import prepare_local_import

        try:
            load_env_file(ROOT / ".env")
            batch, skipped = prepare_local_import(args.db or DATABASE, ARCHIVE_ROOT, args.path, args.type)
        except (ValueError, OSError, sqlite3.Error) as error:
            print(f"暂存失败：{error}", file=sys.stderr)
            return 1
        if skipped:
            print(f"分析完成：跳过 {skipped} 个发票号码已入库的文件。")
        if batch is None:
            print("没有需要确认的发票。")
            return 0
        print(f"批次 {batch} 已暂存。请登录网页，在「发票台账 → 待确认导入」逐张审核类型和推荐的发票类别。")
        print("确认后，副本将按开票年份归档为「发票类别_发票号码.pdf」并加入发票列表；原文件不变。")
        return 0

    args.expense = args.expense or INVOICE_ROOT / "expense"
    args.template = args.template or TEMPLATE
    args.output = args.output or OUTPUT
    cache = args.cache or args.output.with_name(f".{args.output.name}.cache.json")
    run_log = ImportLog(debug=args.debug)
    log_path = None
    try:
        with write_import_log("csv", run_log, expense=str(args.expense), template=str(args.template),
                              output=str(args.output)) as log_path:
            import_invoices(args.expense, args.template, args.output, cache, run_log=run_log)
    except ImportLogError as error:
        print(f"{error}：{error.__cause__}", file=sys.stderr)
        if run_log.csv_written or run_log.cache_written:
            print("汇总表或缓存已更新；请在修复日志路径后重新运行。", file=sys.stderr)
        return 1
    except (OSError, ValueError, csv.Error) as error:
        print(f"导入失败：{error}", file=sys.stderr)
        if log_path is not None:
            print(f"日志：{log_path}", file=sys.stderr)
        return 1
    counts = run_log.counts
    invoices, rows = counts["invoices_added"], counts["rows_added"]
    skipped, parsed = counts["files_skipped"], counts["pdfs_parsed"]
    print(f"新增 {invoices} 张发票（{rows} 行），跳过 {skipped} 个已导入或重复文件，本次解析 {parsed} 个 PDF。")
    print(args.output)
    print(f"日志：{log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
