"""按《硬件维修服务单》模板生成维修工单 xlsx。

模板含 Excel 复选框控件，openpyxl 保存时会丢失，因此直接改写工作表 XML。
"""
from datetime import date
from io import BytesIO
from pathlib import Path
import re
import unicodedata
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile


TEMPLATE = Path(__file__).resolve().parent / "forms/repair_order.xlsx"
SHEET = "xl/worksheets/sheet1.xml"
VML = "xl/drawings/vmlDrawing1.vml"
STYLES = "xl/styles.xml"
DATE_STYLE = "16"
LINE_WIDTH = 64
# 复选框：控件属性文件序号 → VML 图形 ID
CHECKBOXES = {
    ("works_normally", "是"): (1, "_x0000_s1026"), ("works_normally", "否"): (2, "_x0000_s1027"),
    ("has_issue", "无"): (3, "_x0000_s1028"), ("has_issue", "有"): (4, "_x0000_s1029"),
    ("warranty", "是"): (5, "_x0000_s1030"), ("warranty", "否"): (6, "_x0000_s1031"),
}
MULTILINE_CELLS = {"fault": ("C", range(13, 16)), "action": ("C", range(19, 23))}


def display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def wrap(text: str, rows: int) -> list[str]:
    lines = []
    for paragraph in text.splitlines() or [""]:
        line = ""
        for char in paragraph:
            if display_width(line + char) > LINE_WIDTH:
                lines.append(line)
                line = ""
            line += char
        lines.append(line)
    if len(lines) > rows:
        lines[rows - 1:] = ["".join(lines[rows - 1:])]
    return lines + [""] * (rows - len(lines))


def excel_serial(iso_date: str) -> str:
    return str((date.fromisoformat(iso_date) - date(1899, 12, 30)).days)


def set_cell(sheet: str, ref: str, value: str, *, as_date: bool = False) -> str:
    pattern = re.compile(rf'<c r="{ref}"(?: s="(\d+)")?(?: t="\w+")?(?:/>|>.*?</c>)', re.S)
    match = pattern.search(sheet)
    if match is None:
        raise ValueError(f"维修工单模板缺少单元格 {ref}")
    style = DATE_STYLE if as_date and value else match[1]
    style_attr = f' s="{style}"' if style else ""
    if not value:
        cell = f'<c r="{ref}"{style_attr}/>'
    elif as_date:
        cell = f'<c r="{ref}"{style_attr}><v>{excel_serial(value)}</v></c>'
    else:
        cell = f'<c r="{ref}"{style_attr} t="inlineStr"><is><t xml:space="preserve">{escape(value)}</t></is></c>'
    return sheet[:match.start()] + cell + sheet[match.end():]


def set_checkbox(parts: dict[str, bytes], index: int, shape: str, checked: bool) -> None:
    name = f"xl/ctrlProps/ctrlProp{index}.xml"
    control = parts[name].decode().replace(' checked="Checked"', "")
    if checked:
        control = control.replace('objectType="CheckBox"', 'objectType="CheckBox" checked="Checked"')
    parts[name] = control.encode()
    vml = parts[VML].decode()
    match = re.search(rf'<v:shape id="{shape}".*?</v:shape>', vml, re.S)
    block = re.sub(r"\s*<x:Checked>1</x:Checked>", "", match[0])
    if checked:
        block = block.replace("<x:NoThreeD/>", "<x:Checked>1</x:Checked>\n   <x:NoThreeD/>")
    parts[VML] = (vml[:match.start()] + block + vml[match.end():]).encode()


def fill_repair_order(order, template: Path = TEMPLATE) -> bytes:
    """order 需提供维修工单字段及设备的 device_type、installed_on、model、serial_no。"""
    with ZipFile(template) as source:
        infos = source.infolist()
        parts = {info.filename: source.read(info) for info in infos}
    sheet = parts[SHEET].decode()
    contact = " / ".join(filter(None, (order["reporter"], order["reporter_phone"])))
    for ref, value in (
        ("C4", order["customer"]), ("H4", contact), ("C5", order["device_type"]),
        ("C6", order["model"]), ("H6", order["serial_no"]), ("H29", order["remaining_issue"]),
        ("C32", order["signer"]), ("H32", order["signed_on"]),
        ("F9", "车牌号："), ("H9", order["plate_no"]), ("A12", "故障描述："),
        ("F18", "是否返厂："), ("H18", order["factory_repair"] or "否"),
        ("A25", "签收记录："),
    ):
        sheet = set_cell(sheet, ref, value or "")
    for ref, field in (
        ("H5", "installed_on"), ("C7", "reported_on"), ("H7", "accepted_on"),
    ):
        sheet = set_cell(sheet, ref, order[field] or "", as_date=True)
    for field, (column, rows) in MULTILINE_CELLS.items():
        for row, line in zip(rows, wrap(order[field] or "", len(rows))):
            sheet = set_cell(sheet, f"{column}{row}", line)
    number = f'<row r="2" spans="1:10"><c r="I2" t="inlineStr"><is><t>工单号：{escape(order["order_no"])}</t></is></c></row>'
    sheet = re.sub(r'<row r="2".*?</row>|<row r="2"[^>]*/>', "", sheet, flags=re.S)
    # C 列默认宽度放不下完整日期，会显示为 #######
    sheet = sheet.replace(
        '<col min="3" max="5" width="9.06640625" style="1"/>',
        '<col min="3" max="3" width="11" style="1" customWidth="1"/>'
        '<col min="4" max="5" width="9.06640625" style="1"/>',
    )
    parts[SHEET] = sheet.replace('<row r="3"', number + '<row r="3"', 1).encode()
    # 模板日期格式只到月份，报修、接修时间需显示到日
    parts[STYLES] = parts[STYLES].replace(b'formatCode="yyyy/mm"', b'formatCode="yyyy/mm/dd"')
    for (field, option), (index, shape) in CHECKBOXES.items():
        set_checkbox(parts, index, shape, order[field] == option)
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as target:
        for info in infos:
            target.writestr(info, parts[info.filename], compress_type=ZIP_DEFLATED)
    return output.getvalue()
