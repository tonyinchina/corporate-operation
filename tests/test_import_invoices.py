from contextlib import redirect_stderr, redirect_stdout
import csv
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.sr_invoice import import_invoices as importer_module
from src.sr_invoice.import_invoices import (
    FILENAME, Cell, HEADERS, InvoiceError, buyer_fields, consensus_rows, digital_fields, import_invoices, main,
    merge_label_fragments, normalize_headers, ocr_cells, parse_cells, parse_ticket, read_csv, repair_rate,
)


class ImportTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.expense = root / "expense"
        self.expense.mkdir()
        self.template = root / "template.csv"
        self.output = root / "output.csv"
        self.cache = root / "cache.json"
        self.logs = root / "logs"
        self.number = "26312000002076765271"
        self.row = [
            "241", "false", self.number, "2026-04-05", "10", "6", "0.6",
            "10.6", "餐费", "*餐饮服务*餐饮服务", "销售公司", "913101147442153036", "数电票(普通发票)",
            "购买公司", "913101147442153036",
        ]
        with self.template.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows([HEADERS, self.row])

    def add_pdf(self, data, suffix="", number=None):
        path = self.expense / f"餐费_{number or self.number}{suffix}.pdf"
        path.write_bytes(data)
        return path

    def run_import(self):
        return import_invoices(self.expense, self.template, self.output, self.cache)

    def test_buyer_fields_handle_native_and_ocr_layouts_without_reading_seller(self):
        seller = [
            Cell("名称：销售公司", 0.55, 0.18, 0.70),
            Cell("统一社会信用代码/纳税人识别号：913101147442153036", 0.55, 0.22, 0.96),
        ]
        native = [
            Cell("名 称:", 0.055, 0.18, 0.10),
            Cell("购买公司", 0.095, 0.18, 0.27),
            Cell("统一社会信用代码/纳税人识别号:", 0.055, 0.22, 0.263),
        ]
        self.assertEqual(buyer_fields(native + seller, 0.009), ("购买公司", ""))
        native.append(Cell("913101147442153036", 0.257, 0.22, 0.475))
        self.assertEqual(buyer_fields(native + seller, 0.009), ("购买公司", "913101147442153036"))
        ocr = [
            Cell("名称：购买公司", 0.058, 0.18, 0.28),
            Cell("统一社会信用代码/纳税人识别号：91310114 7442153036", 0.057, 0.22, 0.497),
        ]
        self.assertEqual(buyer_fields(ocr + seller, 0.009), ("购买公司", "913101147442153036"))
        fragmented = merge_label_fragments([
            Cell("名", 0.067, 0.251, 0.082), Cell("称", 0.091, 0.251, 0.105), Cell(":", 0.105, 0.253, 0.114),
            Cell("购买公司", 0.121, 0.254, 0.279),
            Cell("统一社会信用代码", 0.067, 0.324, 0.185), Cell("/", 0.185, 0.327, 0.194),
            Cell("纳税人识别号", 0.194, 0.324, 0.283), Cell(":", 0.283, 0.327, 0.292),
            Cell("913101147442153036", 0.294, 0.326, 0.436),
        ], 0.009)
        self.assertEqual(buyer_fields(fragmented + seller, 0.009), ("购买公司", "913101147442153036"))

    def test_ocr_cells_repair_detail_screenshot_labels_and_rates(self):
        cells = ocr_cells([
            Cell("各称：购买公司", 0.06, 0.24, 0.24),
            Cell("统一社会信用代码/钠税人识别号：91310116579107324T", 0.06, 0.28, 0.38),
            Cell("金额 税率/征收串", 0.702, 0.33, 0.813),
        ])
        self.assertEqual([c.text for c in cells], [
            "名称：购买公司", "统一社会信用代码/纳税人识别号：91310116579107324T", "金额", "税率/征收率",
        ])
        self.assertLess(cells[2].right, cells[3].x)
        self.assertEqual([repair_rate(Cell(t, 0.75, 0.36, 0.79)).text for t in ("139", "6%6", "13%", "13", "88")],
                         ["13%", "6%", "13%", "13", "88"])

    def test_detail_screenshot_consensus_votes_text_and_rejects_amount_disagreement(self):
        row = ["", "false", self.number, "2026-12-15", "644.23", "13", "83.75", "727.98", "汽油费",
               "*汽油*92号车用汽油(VIB)", "销售公司", "91310000834486035U", "数电票(增值税专用发票)",
               "购买公司", "91310116579107324T"]
        misread = row.copy()
        misread[9] = "*气油*92号车用汽油(VIB)"
        self.assertEqual(consensus_rows([[row], [misread], [row]]), [row])
        with self.assertRaisesRegex(InvoiceError, "不一致"):
            consensus_rows([[row], [misread]])
        wrong_amount = [*row[:4], "614.23", *row[5:]]
        with self.assertRaisesRegex(InvoiceError, "金额不一致"):
            consensus_rows([[row], [wrong_amount]])

    def test_discount_line_and_wide_right_aligned_total_are_parsed(self):
        cells = [
            Cell("发票号码:", 0.746, 0.076, 0.808), Cell(self.number, 0.817, 0.077, 0.949),
            Cell("电子发票(增值税专用发票)", 0.294, 0.094, 0.716),
            Cell("开票日期:", 0.746, 0.114, 0.808), Cell("2026年10月31日", 0.817, 0.115, 0.909),
            Cell("名称:购买公司", 0.067, 0.251, 0.279), Cell("名称:销售公司", 0.537, 0.252, 0.755),
            Cell("统一社会信用代码/纳税人识别号:91310116579107324T", 0.067, 0.324, 0.436),
            Cell("统一社会信用代码/纳税人识别号:91310114666025597Y", 0.537, 0.325, 0.903),
            Cell("项目名称", 0.096, 0.381, 0.155), Cell("金  额", 0.738, 0.383, 0.774),
            Cell("税率/征收率", 0.787, 0.381, 0.877), Cell("税  额", 0.932, 0.381, 0.969),
            Cell("*电子计算机*笔记本电脑", 0.042, 0.402, 0.254), Cell("12167.26", 0.602, 0.404, 0.654),
            Cell("12167.26", 0.723, 0.405, 0.775), Cell("13%", 0.807, 0.403, 0.824),
            Cell("1581.74", 0.925, 0.404, 0.971),
            Cell("*电子计算机*笔记本电脑", 0.042, 0.465, 0.254), Cell("-857.29", 0.729, 0.468, 0.775),
            Cell("13%", 0.807, 0.466, 0.824), Cell("-111.45", 0.925, 0.467, 0.971),
            Cell("合", 0.100, 0.665, 0.115), Cell("¥11309.97", 0.662, 0.662, 0.729),
            Cell("¥1470.29", 0.912, 0.662, 0.971),
            Cell("价税合计(大写)", 0.092, 0.712, 0.190), Cell("¥12780.26", 0.747, 0.719, 0.827),
        ]
        rows = parse_cells(cells, False, self.number, "设备费")
        self.assertEqual([row[4:8] + row[9:10] for row in rows],
                         [["11309.97", "13", "1470.29", "12780.26", "*电子计算机*笔记本电脑"]])

    def test_split_headers_and_low_total_label_are_parsed(self):
        cells = [
            Cell("发票号码：", 0.742, 0.091, 0.821), Cell(self.number, 0.818, 0.088, 0.969),
            Cell("电子发票（普通发票）", 0.344, 0.094, 0.661),
            Cell("开票日期：", 0.742, 0.141, 0.821), Cell("2025年04月05日", 0.818, 0.142, 0.924),
            Cell("名称", 0.059, 0.240, 0.091), Cell(":", 0.091, 0.240, 0.099), Cell("购买公司", 0.103, 0.238, 0.285),
            Cell("名称", 0.533, 0.240, 0.565), Cell(":", 0.565, 0.240, 0.573), Cell("销售公司", 0.576, 0.238, 0.727),
            Cell("统一社会信用代码/纳税人识别号:", 0.060, 0.310, 0.298),
            Cell("统一社会信用代码", 0.533, 0.310, 0.660), Cell("/", 0.660, 0.310, 0.668),
            Cell("纳", 0.668, 0.310, 0.684), Cell("税人识别号", 0.684, 0.310, 0.764), Cell(":", 0.764, 0.310, 0.772),
            Cell("91310118MA1JLWJK21", 0.776, 0.311, 0.948),
            Cell("项目名称", 0.089, 0.365, 0.153), Cell("金", 0.646, 0.365, 0.661), Cell("额", 0.676, 0.365, 0.691),
            Cell("税率/征税率", 0.729, 0.365, 0.812), Cell("税", 0.932, 0.365, 0.947), Cell("额", 0.962, 0.365, 0.977),
            Cell("*经营租赁*停车时租", 0.028, 0.393, 0.164), Cell("18.35", 0.656, 0.393, 0.694),
            Cell("9%", 0.745, 0.393, 0.760), Cell("1.65", 0.945, 0.393, 0.975),
            Cell("¥18.35", 0.638, 0.513, 0.691), Cell("¥1.65", 0.931, 0.513, 0.971), Cell("合", 0.101, 0.523, 0.116),
            Cell("价税合计", 0.084, 0.729, 0.144), Cell("(", 0.144, 0.728, 0.152), Cell("大写", 0.152, 0.729, 0.182),
            Cell(")", 0.182, 0.728, 0.190), Cell("¥", 0.677, 0.727, 0.688), Cell("20.00", 0.688, 0.726, 0.726),
        ]
        self.assertEqual(parse_cells(cells, False, self.number, "停车费"), [[
            "", "false", self.number, "2025-04-05", "18.35", "9", "1.65", "20", "停车费", "*经营租赁*停车时租",
            "销售公司", "91310118MA1JLWJK21", "数电票(普通发票)", "购买公司", "",
        ]])
        for text in ("金 额税率/征收率", "金  额   税率/征收率"):
            merged = normalize_headers([Cell(text, 0.724, 0.37, 0.855)])
            self.assertEqual([c.text for c in merged], ["金额", "税率/征收率"])
            self.assertLess(merged[0].right, merged[1].x)

    def test_legacy_vat_e_invoice_combines_code_and_number(self):
        cells = [
            Cell("发票代码:", 0.714, 0.044, 0.780), Cell("011002300911", 0.779, 0.042, 0.861),
            Cell("北京增值税电子普通发票", 0.308, 0.085, 0.685),
            Cell("发票号码:", 0.713, 0.089, 0.780), Cell("33393593", 0.779, 0.088, 0.834),
            Cell("开票日期:", 0.713, 0.132, 0.779), Cell("2023  08  26", 0.783, 0.133, 0.889),
            Cell("年", 0.821, 0.132, 0.836), Cell("月", 0.856, 0.132, 0.871), Cell("日", 0.890, 0.132, 0.905),
            Cell("名        称:", 0.079, 0.232, 0.175), Cell("购买公司", 0.177, 0.232, 0.354),
            Cell("纳税人识别号:", 0.080, 0.270, 0.176), Cell("91310116579107324T", 0.177, 0.271, 0.390),
            Cell("货物或应税劳务、服务名称      规格型号   单位", 0.072, 0.386, 0.402),
            Cell("单 价", 0.542, 0.387, 0.601), Cell("金  额", 0.695, 0.387, 0.739), Cell("税率", 0.779, 0.386, 0.897),
            Cell("税  额", 0.881, 0.387, 0.925),
            Cell("*计算机配套产品*微软 Surface 时", 0.044, 0.420, 0.253), Cell("184.96", 0.602, 0.420, 0.640),
            Cell("184.96", 0.747, 0.420, 0.784), Cell("13%", 0.798, 0.420, 0.824), Cell("24.04", 0.937, 0.420, 0.968),
            Cell("尚鼠标", 0.044, 0.451, 0.275),
            Cell("*计算机配套产品*微软 Surface 时", 0.044, 0.512, 0.253), Cell("-64.78", 0.748, 0.512, 0.784),
            Cell("13%", 0.798, 0.512, 0.824), Cell("-8.42", 0.939, 0.512, 0.968), Cell("尚鼠标", 0.044, 0.542, 0.275),
            Cell("合       计", 0.100, 0.665, 0.182), Cell("¥120.18", 0.709, 0.673, 0.784),
            Cell("¥15.62", 0.903, 0.673, 0.968),
            Cell("价税合计(大写)", 0.101, 0.713, 0.204), Cell("(小写)", 0.736, 0.712, 0.780),
            Cell("¥135.80", 0.778, 0.713, 0.854),
            Cell("名        称:", 0.079, 0.761, 0.175), Cell("销售公司", 0.174, 0.760, 0.440),
            Cell("纳税人识别号:", 0.079, 0.797, 0.175), Cell("91110113MA017A6YXD", 0.174, 0.799, 0.387),
        ]
        self.assertEqual(parse_cells(cells, False, None, "设备费"), [[
            "", "false", "01100230091133393593", "2023-08-26", "120.18", "13", "15.62", "135.8", "设备费",
            "*计算机配套产品*微软 Surface 时尚鼠标", "销售公司", "91110113MA017A6YXD", "增值税电子普通发票",
            "购买公司", "91310116579107324T",
        ]])

    def test_legacy_toll_invoice_with_split_project_name_and_untaxed_rate(self):
        cells = [
            Cell("发票代码:", 0.714, 0.044, 0.780), Cell("031001800112", 0.779, 0.042, 0.861),
            Cell("上海增值税电子普通发票", 0.308, 0.085, 0.685),
            Cell("发票号码:", 0.713, 0.089, 0.780), Cell("12259979", 0.779, 0.088, 0.834),
            Cell("开票日期:", 0.713, 0.132, 0.779), Cell("2025", 0.783, 0.133, 0.815), Cell("年", 0.821, 0.132, 0.836),
            Cell("03", 0.840, 0.133, 0.855), Cell("月", 0.856, 0.132, 0.871), Cell("26", 0.875, 0.133, 0.889),
            Cell("日", 0.890, 0.132, 0.905),
            Cell("名\u3000\u3000\u3000\u3000称:", 0.079, 0.232, 0.175), Cell("购买公司", 0.177, 0.232, 0.354),
            Cell("纳税人识别号:", 0.080, 0.270, 0.176), Cell("91310116579107324T", 0.177, 0.271, 0.390),
            Cell("项目名称", 0.111, 0.388, 0.170), Cell("车牌号", 0.296, 0.388, 0.341),
            Cell("金\u3000额", 0.683, 0.388, 0.728), Cell("税率", 0.787, 0.388, 0.816),
            Cell("税\u3000额", 0.870, 0.388, 0.914),
            Cell("*", 0.041, 0.419, 0.046), Cell("经营租赁", 0.046, 0.420, 0.105), Cell("*", 0.105, 0.419, 0.111),
            Cell("代收通行费", 0.111, 0.420, 0.185), Cell("沪", 0.246, 0.420, 0.260),
            Cell("13.98", 0.733, 0.419, 0.770), Cell("不征税", 0.770, 0.420, 0.824), Cell("＊＊＊", 0.921, 0.420, 0.965),
            Cell("合", 0.108, 0.667, 0.123), Cell("￥", 0.720, 0.667, 0.735), Cell("13.98", 0.735, 0.666, 0.772),
            Cell("＊＊＊", 0.923, 0.667, 0.967),
            Cell("价税合计（大写）", 0.089, 0.712, 0.207), Cell("（小写）", 0.751, 0.712, 0.810),
            Cell("￥", 0.820, 0.713, 0.835), Cell("13.98", 0.835, 0.712, 0.872),
            Cell("名\u3000\u3000\u3000\u3000称:", 0.079, 0.762, 0.175), Cell("销售公司", 0.177, 0.765, 0.368),
            Cell("纳税人识别号:", 0.079, 0.795, 0.175), Cell("91310000631494692T", 0.177, 0.798, 0.325),
        ]
        self.assertEqual(parse_cells(cells, False, "03100180011212259979", "通行费"), [[
            "", "false", "03100180011212259979", "2025-03-26", "13.98", "0", "0", "13.98", "通行费",
            "*经营租赁*代收通行费(不征税)", "销售公司", "91310000631494692T", "增值税电子普通发票",
            "购买公司", "91310116579107324T",
        ]])

    def test_slashless_rate_header_and_total_label_below_tax(self):
        cells = [
            Cell("电子发票（普通发票）", 0.324, 0.082, 0.661),
            Cell("发票号码：", 0.736, 0.092, 0.812), Cell(self.number, 0.810, 0.092, 0.961),
            Cell("开票日期：", 0.736, 0.134, 0.812), Cell("2025年01月09日", 0.810, 0.135, 0.916),
            Cell("名称：", 0.055, 0.253, 0.100), Cell("购买公司", 0.094, 0.254, 0.276),
            Cell("名称：", 0.533, 0.253, 0.579), Cell("销售公司", 0.573, 0.254, 0.754),
            Cell("统一社会信用代码/纳税人识别号：", 0.055, 0.328, 0.263), Cell("91310116579107324T", 0.259, 0.327, 0.425),
            Cell("统一社会信用代码/纳税人识别号：", 0.533, 0.328, 0.742), Cell("913101143986319442", 0.737, 0.327, 0.904),
            Cell("项目名称", 0.076, 0.392, 0.137), Cell("金", 0.683, 0.392, 0.698), Cell("额", 0.714, 0.392, 0.729),
            Cell("税率征收率", 0.750, 0.392, 0.833), Cell("/", 0.780, 0.392, 0.788),
            Cell("税", 0.926, 0.392, 0.941), Cell("额", 0.956, 0.392, 0.972),
            Cell("*经营租赁*通行费", 0.024, 0.420, 0.160), Cell("15.70", 0.691, 0.420, 0.729),
            Cell("3%", 0.781, 0.420, 0.796), Cell("0.47", 0.941, 0.420, 0.971),
            Cell("¥15.70", 0.684, 0.660, 0.729), Cell("¥0.47", 0.933, 0.659, 0.971), Cell("合", 0.098, 0.6695, 0.113),
            Cell("价税合计（大写）", 0.081, 0.717, 0.201), Cell("（小写）", 0.683, 0.717, 0.744),
            Cell("¥16.17", 0.744, 0.713, 0.800),
        ]
        self.assertEqual([row[4:8] for row in parse_cells(cells, False, self.number, "通行费")],
                         [["15.7", "3", "0.47", "16.17"]])

    def test_scanned_title_misreads_and_confusable_credit_code_digit(self):
        header = [
            Cell("发票号码：" + self.number, 0.727, 0.066, 0.955),
            Cell("电子发票*（增通发票）", 0.321, 0.069, 0.650),
            Cell("开票日期：2025年01月21日", 0.727, 0.104, 0.908),
            Cell("名称：购买公司", 0.052, 0.219, 0.272), Cell("名称：销售公司", 0.529, 0.219, 0.763),
            Cell("统一社会信用代码/纳税人识别号：91310116579107324T", 0.052, 0.251, 0.470),
            # The real code is 91310000MA1FRDFW2K; OCR reads the F as E.
            Cell("统一社会信用代码/纳税人识别号：91310000MA1FRDEW2K", 0.529, 0.250, 0.948),
        ]
        fields = digital_fields(header, True, self.number, 0.009)
        self.assertEqual(fields[2], "数电票(普通发票)")
        self.assertEqual(fields[6], "91310000MA1FRDFW2K")
        header[1] = Cell("电子发票（晋通发票）", 0.328, 0.110, 0.648)
        self.assertEqual(digital_fields(header, True, self.number, 0.009)[2], "数电票(普通发票)")
        header[-1] = Cell("统一社会信用代码/纳税人识别号：91310000MA1FRAEW2K", 0.529, 0.250, 0.948)
        with self.assertRaisesRegex(InvoiceError, "统一社会信用代码校验失败"):
            digital_fields(header, True, self.number, 0.009)

    def test_non_tax_payment_note_has_no_vat_or_seller_tax_id(self):
        cells = [
            Cell("上海市非税收入一般缴款书（电子）", 0.307, 0.095, 0.694),
            Cell("票据代码：", 0.426, 0.219, 0.501), Cell("31030126", 0.493, 0.215, 0.538),
            Cell("校验码：", 0.700, 0.219, 0.760), Cell("KFWu4S", 0.753, 0.215, 0.787),
            Cell("上海市徐汇区交通委员会01", 0.189, 0.245, 0.330), Cell("执收单位名称：", 0.090, 0.258, 0.194),
            Cell("票据号码：", 0.427, 0.250, 0.501), Cell("0276627430", 0.493, 0.250, 0.549),
            Cell("填制日期：", 0.702, 0.250, 0.777), Cell("2026-02-12", 0.768, 0.250, 0.824),
            Cell("购买公司", 0.222, 0.292, 0.371), Cell("上海市徐汇区财政局", 0.629, 0.292, 0.735),
            Cell("全", 0.140, 0.307, 0.156), Cell("称", 0.190, 0.307, 0.206), Cell("全", 0.548, 0.307, 0.565),
            Cell("(小写)", 0.635, 0.459, 0.683), Cell("4.00", 0.690, 0.457, 0.713),
            Cell("收入项目名称", 0.286, 0.515, 0.383), Cell("单位", 0.524, 0.515, 0.557),
            Cell("金 额", 0.823, 0.516, 0.873),
            Cell("391001", 0.089, 0.554, 0.123), Cell("机动车道路停车费收费", 0.175, 0.554, 0.293),
            Cell("4.0000", 0.705, 0.554, 0.739), Cell("4.00", 0.882, 0.554, 0.905),
            Cell("徐汇开票", 0.450, 0.720, 0.498), Cell("执收单位(盖章)", 0.101, 0.729, 0.213),
        ]
        self.assertEqual(parse_cells(cells, False, "310301260276627430", "停车费"), [[
            "", "false", "310301260276627430", "2026-02-12", "4", "0", "0", "4", "停车费",
            "*非税收入*机动车道路停车费收费", "上海市徐汇区交通委员会01", "", "非税收入一般缴款书", "购买公司", "",
        ]])

    def test_airline_e_ticket_receipt_uses_ticket_number_and_total(self):
        text = (
            "Electronic Ticket Receipt\nPassenger\nTicket number\nShen Xin Mr\n160 2397857158\n_\n"
            "Fare\n: CNY 600\n90 CN\nCNY\nTotal Amount\n: CNY 1230\n"
            "Issuing Airline and date\nIATA\n: CATHAY PACIFIC 14Dec24\n: 08397443\n"
        )
        self.assertEqual(parse_ticket(text, "1602397857158", "差旅费"), [[
            "", "false", "1602397857158", "2024-12-14", "1230", "0", "0", "1230", "差旅费",
            "*运输服务*航空客票(Shen Xin Mr)", "CATHAY PACIFIC", "", "航空电子客票", "", "",
        ]])
        self.assertEqual(FILENAME.fullmatch("差旅费_1602397857158.pdf")["number"], "1602397857158")
        with self.assertRaisesRegex(InvoiceError, "仅支持人民币"):
            parse_ticket(text.replace("CNY 1230", "HKD 1230"), None, "")

    def test_legacy_csv_gets_buyer_fields_without_renumbering(self):
        self.add_pdf(b"existing")
        for path in (self.template, self.output):
            with path.open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream).writerows([HEADERS[:-2], self.row[:-2]])
        with patch.object(importer_module, "parse_invoice", return_value=[self.row.copy()]):
            self.assertEqual(self.run_import(), (0, 0, 1, 1))
        self.assertEqual(read_csv(self.output), [self.row])

    def run_cli(self, *flags):
        argv = [
            "import_invoices.py", "--expense", str(self.expense),
            "--template", str(self.template), "--output", str(self.output),
            "--cache", str(self.cache), *flags,
        ]
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch("sys.argv", argv), patch.object(importer_module, "LOG_DIR", self.logs),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            code = main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_invoice_is_booked_only_after_last_copy_is_removed(self):
        first = self.add_pdf(b"first")
        identical = self.add_pdf(b"first", " (1)")
        repackaged = self.add_pdf(b"same invoice, different bytes", " (2)")

        def parsed_row(data, number, category):
            row = self.row.copy()
            row[2] = number
            return [row]

        with patch.object(importer_module, "parse_invoice", side_effect=parsed_row) as parse:
            self.assertEqual(self.run_import(), (1, 1, 2, 2))
            baseline = self.output.read_bytes()
            self.assertEqual(self.run_import(), (0, 0, 3, 0))
            first.unlink()
            identical.unlink()
            self.assertEqual(self.run_import(), (0, 0, 1, 0))
            self.assertEqual(self.output.read_bytes(), baseline)

            repackaged.unlink()
            expected = read_csv(self.output)[0]
            self.assertEqual(expected[1], "false")
            expected[1] = "true"
            self.assertEqual(self.run_import(), (0, 0, 0, 0))
            self.assertEqual(read_csv(self.output), [expected])
            booked_mtime = self.output.stat().st_mtime_ns
            self.assertEqual(self.run_import(), (0, 0, 0, 0))
            self.assertEqual(self.output.stat().st_mtime_ns, booked_mtime)

            self.add_pdf(b"first")
            self.assertEqual(self.run_import(), (0, 0, 1, 0))
            self.assertEqual(read_csv(self.output), [expected])
            self.assertEqual(parse.call_count, 2)
            new_number = "26312000002076765272"
            self.add_pdf(b"new", number=new_number)
            self.assertEqual(self.run_import(), (1, 1, 1, 1))
        self.assertEqual([(row[0], row[1], row[2]) for row in read_csv(self.output)],
                         [("242", "true", self.number), ("243", "false", new_number)])

    def test_multi_rate_rows_are_kept_and_later_conflict_does_not_write(self):
        first = self.add_pdf(b"first")
        other_rate = self.row.copy()
        other_rate[4:8] = ["10", "3", "0.3", "10.3"]
        with patch.object(importer_module, "parse_invoice", return_value=[self.row.copy(), other_rate.copy()]):
            self.assertEqual(self.run_import(), (1, 2, 0, 1))
        self.assertEqual([row[5] for row in read_csv(self.output)], ["3", "6"])
        baseline = self.output.read_bytes(), self.cache.read_bytes()
        conflicting = self.add_pdf(b"changed project", " (1)")
        changed = other_rate.copy()
        changed[9] = "*餐饮服务*不同项目"
        with patch.object(importer_module, "parse_invoice", return_value=[self.row.copy(), changed]):
            with self.assertRaisesRegex(InvoiceError, "冲突"):
                self.run_import()
        self.assertEqual((self.output.read_bytes(), self.cache.read_bytes()), baseline)

        first.unlink()
        conflicting.unlink()
        self.assertEqual(self.run_import(), (0, 0, 0, 0))
        self.assertEqual([(row[1], row[5]) for row in read_csv(self.output)], [("true", "3"), ("true", "6")])

    def test_validation_error_does_not_book_missing_invoice(self):
        first = self.add_pdf(b"mock valid")
        with patch.object(importer_module, "parse_invoice", return_value=[self.row.copy()]):
            self.run_import()
        baseline = self.output.read_bytes(), self.cache.read_bytes()
        first.unlink()
        self.add_pdf(b"not a PDF", number="26312000002076765272")

        with self.assertRaisesRegex(InvoiceError, "不是有效的 PDF"):
            self.run_import()
        self.assertEqual((self.output.read_bytes(), self.cache.read_bytes()), baseline)

    def test_invalid_pdf_prevents_publishing_other_invoices(self):
        valid = self.add_pdf(b"mock valid")
        self.add_pdf(b"not a PDF", number="26312000002076765272")
        from src.sr_invoice.import_invoices import parse_invoice

        def parse(data, number, category):
            if data == valid.read_bytes():
                return [self.row.copy()]
            return parse_invoice(data, number, category)

        with patch.object(importer_module, "parse_invoice", side_effect=parse):
            with self.assertRaisesRegex(InvoiceError, "不是有效的 PDF"):
                self.run_import()
        self.assertFalse(self.output.exists())
        self.assertFalse(self.cache.exists())

    def test_cli_writes_json_summary_and_optional_debug_events(self):
        first = self.add_pdf(b"first")
        with patch.object(importer_module, "parse_invoice", return_value=[self.row.copy()]) as parse:
            code, stdout, _ = self.run_cli()
            self.assertEqual(code, 0)
            (summary,) = self.logs.glob("*.json")
            self.assertIn(str(summary), stdout)
            result = json.loads(summary.read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "success")
            self.assertFalse(result["debug"])
            self.assertNotIn("events", result)
            self.assertEqual(result["result"]["invoices_added"], 1)
            entry, = result["files"]
            self.assertEqual((entry["original_filename"], entry["archive_filename"], entry["status"]),
                             (first.name, None, "imported"))
            start, seen, end = [datetime.fromisoformat(value) for value in
                                (result["started_at"], entry["timestamp"], result["finished_at"])]
            self.assertEqual(seen.utcoffset(), timedelta(0))
            self.assertLessEqual(start, seen)
            self.assertLessEqual(seen, end)

            duplicate = self.add_pdf(b"first", " (1)")
            self.assertEqual(self.run_cli("--debug")[0], 0)
            self.assertEqual(parse.call_count, 1)
            (debug_log,) = set(self.logs.glob("*.json")) - {summary}
            result = json.loads(debug_log.read_text(encoding="utf-8"))
            self.assertTrue(result["debug"])
            self.assertEqual(result["result"]["files_skipped"], 2)
            self.assertEqual(result["result"]["pdfs_parsed"], 0)
            self.assertFalse(result["result"]["csv_written"])
            skipped = [event for event in result["events"] if event["event"] == "pdf_skipped"]
            self.assertEqual(len(skipped), 2)
            self.assertTrue(all(event["reason"] == "cache_hit" for event in skipped))
            self.assertEqual({entry["original_filename"]: entry["status"] for entry in result["files"]},
                             {first.name: "skipped", duplicate.name: "skipped"})

            first.unlink()
            duplicate.unlink()
            self.assertEqual(self.run_cli()[0], 0)
            (booking_log,) = set(self.logs.glob("*.json")) - {summary, debug_log}
            result = json.loads(booking_log.read_text(encoding="utf-8"))
            self.assertTrue(result["result"]["csv_written"])
            self.assertEqual(result["result"]["invoices_booked"], 1)
            self.assertEqual(result["result"]["rows_booked"], 1)

    def test_cli_logs_validation_failure_with_debug_details(self):
        invalid = self.add_pdf(b"not a PDF")
        code, _, stderr = self.run_cli("--debug")
        self.assertEqual(code, 1)
        (log_path,) = self.logs.glob("*.json")
        self.assertIn(str(log_path), stderr)
        result = json.loads(log_path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "failed")
        self.assertIn("不是有效的 PDF", result["error"]["message"])
        self.assertEqual(result["result"]["files_failed"], 1)
        self.assertFalse(result["result"]["csv_written"])
        self.assertFalse(result["result"]["cache_written"])
        (rejected,) = (event for event in result["events"] if event["event"] == "pdf_rejected")
        self.assertEqual(rejected["file"], invalid.name)
        entry, = result["files"]
        self.assertEqual((entry["original_filename"], entry["status"]), (invalid.name, "rejected"))
        self.assertFalse(self.output.exists())
        self.assertFalse(self.cache.exists())

    def test_cli_does_not_import_when_log_directory_cannot_be_opened(self):
        self.logs.touch()
        with patch.object(importer_module, "import_invoices") as importer:
            code, _, stderr = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("JSON 日志写入失败", stderr)
        importer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
