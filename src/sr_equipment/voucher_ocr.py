"""识别客户签字回传的《硬件维修服务单》中的签收记录。

扫描件依赖 macOS Vision OCR；带文本层的 PDF 直接读取文本。勾选框按笔迹浓度判断：
同一行中选项所在半区的墨迹明显多于另一半区时视为勾选。识别失败不会抛出异常，
只返回空结果和提示，由人工补填。
"""
from dataclasses import dataclass, field
from datetime import date
from io import BytesIO
import re
import sys

from PIL import Image, ImageOps

from .equipment_db import ISSUE_OPTIONS, YES_NO

OCR_MAX_SIDE = 4500
OCR_SCALE_LIMIT = 3.25
DEFAULT_ROW_GAP = 0.03
DARK_LEVEL = 200
# 勾选框中心相对行标签左端的距离，单位为标签字宽；按《硬件维修服务单》版式标定。
BOX_OFFSETS = (12.4, 18.6)
BOX_TOLERANCE = 2.0
INNER_MARK = 0.12
RING_MARK = 0.03
DATE_TEXT = re.compile(r"(\d{2,4})\D{1,3}?(\d{1,2})\D{1,3}?(\d{1,2})")
ORDER_NO = re.compile(r"WX\d{8}-\d{2}")
PUNCTUATION = " :：/／\\|、,，.。;；_-—~`'\"“”‘’()（）[]【】"


@dataclass(frozen=True)
class Cell:
    text: str
    x: float
    y: float
    right: float

    @property
    def compact(self) -> str:
        return re.sub(r"\s+", "", self.text)


@dataclass
class VoucherResult:
    values: dict[str, str] = field(default_factory=dict)
    order_no: str = ""
    serial_no: str = ""
    notes: list[str] = field(default_factory=list)


def recognize_voucher(data: bytes, earliest: str = "", latest: str = "") -> VoucherResult:
    """earliest/latest 为签收时间的合理范围（ISO 日期），超出范围的识别结果会被舍弃。"""
    result = VoucherResult()
    try:
        cells, image, scanned = read_page(data)
        parse_cells(cells, image, result)
        parse_signed_on(cells, image if scanned else None, result, earliest, latest or date.today().isoformat())
    except Exception as error:  # noqa: BLE001 - 识别失败时由人工填写
        result.notes.append(f"未能自动识别签收记录（{error}），请人工填写。")
        return result
    if not result.values:
        result.notes.append("未识别到签收记录，请人工填写。")
    return result


def read_page(data: bytes) -> tuple[list[Cell], Image.Image, bool]:
    if data.startswith(b"%PDF-"):
        import pymupdf

        with pymupdf.open(stream=data, filetype="pdf") as document:
            if document.needs_pass or not len(document):
                raise ValueError("PDF 已加密或没有页面")
            page = document[0]
            scale = min(OCR_SCALE_LIMIT, OCR_MAX_SIDE / max(page.rect.width, page.rect.height))
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY, alpha=False)
            image = Image.frombytes("L", (pixmap.width, pixmap.height), pixmap.samples)
            cells = text_layer_cells(page)
        if any("签收时间" in cell.compact for cell in cells):
            return cells, image, False
    else:
        with Image.open(BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source).convert("L")
        if max(image.size) > OCR_MAX_SIDE:
            image.thumbnail((OCR_MAX_SIDE, OCR_MAX_SIDE))
    return ocr_cells(image), image, True


def text_layer_cells(page) -> list[Cell]:
    width, height = page.rect.width, page.rect.height
    cells = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                if span["text"].strip():
                    x, y, right, bottom = span["bbox"]
                    cells.append(Cell(span["text"].strip(), x / width, (y + bottom) / 2 / height, right / width))
    return cells


def ocr_cells(image: Image.Image) -> list[Cell]:
    if sys.platform != "darwin":
        raise RuntimeError("扫描件识别仅支持 macOS")
    from src.sr_invoice.import_invoices import recognize_text

    stream = BytesIO()
    image.save(stream, "PNG")
    return [Cell(cell.text, cell.x, cell.y, cell.right) for cell in recognize_text(stream.getvalue())]


def find(cells: list[Cell], text: str) -> Cell | None:
    """返回包含 text 的最靠下的单元格；签收记录位于工单底部，可避开故障描述中的同名文字。"""
    return max((cell for cell in cells if text in cell.compact), key=lambda cell: cell.y, default=None)


def char_width(label: Cell) -> float:
    return (label.right - label.x) / max(len(label.compact), 1)


def same_row(cells: list[Cell], anchor: Cell, tolerance: float) -> list[Cell]:
    return sorted((cell for cell in cells if abs(cell.y - anchor.y) <= tolerance and cell.x >= anchor.right - 0.005
                   and cell is not anchor), key=lambda cell: cell.x)


def after_label(cell: Cell, label: str) -> str:
    return cell.compact.split(label, 1)[1].lstrip(":：")


def clean_value(text: str, limit: int) -> str:
    return text.strip(PUNCTUATION)[:limit]


def parse_dates(text: str) -> list[tuple[str, int, int]]:
    """返回 (年份原文, 月, 日)；手写年份常被误识别，月日相对可靠。"""
    return [(year, int(month), int(day)) for year, month, day in DATE_TEXT.findall(text)
            if 1 <= int(month) <= 12 and 1 <= int(day) <= 31]


def as_date(year: int, month: int, day: int) -> str:
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def row_text(cells: list[Cell], label: str) -> str:
    anchor = find(cells, label)
    if anchor is None:
        return ""
    tolerance = DEFAULT_ROW_GAP * 0.35
    return after_label(anchor, label) + "".join(cell.compact for cell in same_row(cells, anchor, tolerance))


def parse_signed_on(cells: list[Cell], scan: Image.Image | None, result: VoucherResult, earliest: str,
                    latest: str) -> None:
    """手写日期识别不稳定：扫描件额外对签收行局部放大识别，取合理范围内出现次数最多的日期。"""
    anchor = find(cells, "签收时间")
    if anchor is None:
        return
    candidates = parse_dates(row_text(cells, "签收时间"))

    def exact():
        return [value for year, month, day in candidates if len(year) == 4
                and earliest <= (value := as_date(int(year), month, day)) <= latest and value]

    plausible = exact()
    if scan is not None and not plausible:
        width, height = scan.size
        unit = char_width(anchor) * width
        crop = scan.crop((max(round(anchor.x * width - unit), 0), max(round(anchor.y * height - 3 * unit), 0),
                          width, min(round(anchor.y * height + 2 * unit), height)))
        for factor in (1, 2, 3):
            enlarged = crop.resize((crop.width * factor, crop.height * factor), Image.LANCZOS)
            pass_cells = ocr_cells(enlarged)
            candidates += parse_dates(row_text(pass_cells, "签收时间") or "".join(c.compact for c in pass_cells))
        plausible = exact()
    if plausible:
        result.values["signed_on"] = max(plausible, key=plausible.count)
        return
    if earliest and candidates:
        month_days = [(month, day) for _, month, day in candidates]
        month, day = max(month_days, key=month_days.count)
        for year in range(int(earliest[:4]), int(latest[:4]) + 1):
            if earliest <= (value := as_date(year, month, day)) <= latest and value:
                result.values["signed_on"] = value
                result.notes.append(f"签收时间的年份未能清晰识别，已按报修时间推断为 {value}，请重点复核。")
                return
    if candidates:
        result.notes.append("签收时间识别结果不在合理范围内，请人工填写。")


def dark_components(image: Image.Image) -> list[tuple[int, int, int, int, int]]:
    """返回暗像素连通区域 (left, top, right, bottom, 像素数)，8 邻接。"""
    width, height = image.size
    pixels = image.load()
    seen = bytearray(width * height)
    found = []
    for start_y in range(height):
        for start_x in range(width):
            if seen[start_y * width + start_x] or pixels[start_x, start_y] >= DARK_LEVEL:
                continue
            seen[start_y * width + start_x] = 1
            stack, count = [(start_x, start_y)], 0
            left, top, right, bottom = start_x, start_y, start_x, start_y
            while stack:
                x, y = stack.pop()
                count += 1
                left, top, right, bottom = min(left, x), min(top, y), max(right, x), max(bottom, y)
                for nx in (x - 1, x, x + 1):
                    for ny in (y - 1, y, y + 1):
                        if 0 <= nx < width and 0 <= ny < height and not seen[ny * width + nx] \
                                and pixels[nx, ny] < DARK_LEVEL:
                            seen[ny * width + nx] = 1
                            stack.append((nx, ny))
            found.append((left, top, right + 1, bottom + 1, count))
    return found


def dark_ratio(image: Image.Image, box: tuple[int, int, int, int]) -> float:
    left, top, right, bottom = box
    if right <= left or bottom <= top:
        return 0.0
    return sum(image.crop(box).histogram()[:DARK_LEVEL]) / ((right - left) * (bottom - top))


def box_states(image: Image.Image, row: Cell, unit_width: float) -> list[str]:
    """按版式位置查找该行两个勾选框，返回每个框的状态：clean、marked 或 missing。"""
    width, height = image.size
    unit = unit_width * width
    band = (max(round(row.x * width + (BOX_OFFSETS[0] - 3) * unit), 0), max(round(row.y * height - 1.3 * unit), 0),
            min(round(row.x * width + (BOX_OFFSETS[1] + 3) * unit), width),
            min(round(row.y * height + 1.1 * unit), height))
    boxes = []
    for left, top, right, bottom, count in dark_components(image.crop(band)):
        size_x, size_y = right - left, bottom - top
        if 0.3 * unit <= min(size_x, size_y) and max(size_x, size_y) <= 0.75 * unit \
                and 0.7 <= size_x / size_y <= 1.4 and count < 0.7 * size_x * size_y:
            boxes.append((left + band[0], top + band[1], right + band[0], bottom + band[1], count))
    states = []
    for offset in BOX_OFFSETS:
        expected = row.x * width + offset * unit
        nearby = [box for box in boxes if abs((box[0] + box[2]) / 2 - expected) <= BOX_TOLERANCE * unit]
        if not nearby:
            states.append("missing")
            continue
        left, top, right, bottom, count = min(nearby, key=lambda box: abs((box[0] + box[2]) / 2 - expected))
        size = right - left
        inner = (left + size // 4, top + size // 4, right - size // 4, bottom - size // 4)
        around = (left - round(0.15 * size), top - round(0.8 * size), right + round(0.8 * size),
                  bottom + round(0.8 * size))
        area = (around[2] - around[0]) * (around[3] - around[1])
        ring = (dark_ratio(image, around) * area - count) / area
        states.append("marked" if dark_ratio(image, inner) > INNER_MARK or ring > RING_MARK else "clean")
    return states


def checked_option(image: Image.Image, row: Cell, options: tuple[str, str]) -> str:
    """恰好一个框保持空白时，另一个（被勾画或被笔迹遮挡）即为所选项。"""
    states = box_states(image, row, char_width(row))
    if states.count("clean") != 1:
        return ""
    return options[states.index("clean") ^ 1]


def parse_cells(cells: list[Cell], image: Image.Image, result: VoucherResult) -> None:
    tolerance = DEFAULT_ROW_GAP * 0.35
    if match := ORDER_NO.search(" ".join(cell.compact for cell in cells)):
        result.order_no = match[0]
    if (serial := find(cells, "序列号")) is not None:
        neighbours = same_row(cells, serial, tolerance)
        result.serial_no = clean_value(after_label(serial, "序列号") or (neighbours[0].compact if neighbours else ""), 100)
    for label, field_name, options in (("否正常使用", "works_normally", YES_NO), ("有遗留问题", "has_issue", ISSUE_OPTIONS)):
        row = find(cells, label)
        if row is not None and (value := checked_option(image, row, options)):
            result.values[field_name] = value
    if len(remaining := clean_value(row_text(cells, "如有"), 200)) >= 2:
        result.values["remaining_issue"] = remaining
    signer = find(cells, "签收人")
    if signer is not None:
        signed = find(cells, "签收时间")
        limit = signed.x if signed is not None and abs(signed.y - signer.y) <= tolerance else 1.0
        name = after_label(signer, "签收人").split("签收时间")[0] + "".join(
            cell.compact for cell in same_row(cells, signer, tolerance) if cell.x < limit - 0.005
        )
        if name := clean_value(name, 50):
            result.values["signer"] = name
