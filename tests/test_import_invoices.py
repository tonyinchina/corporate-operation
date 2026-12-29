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
    Cell, HEADERS, InvoiceError, buyer_fields, consensus_rows, import_invoices, main, merge_label_fragments,
    ocr_cells, parse_cells, read_csv, repair_rate,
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
