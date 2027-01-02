from collections import Counter
from contextlib import chdir, redirect_stderr, redirect_stdout
from html import unescape
from io import BytesIO, StringIO
import json
from os import environ, link, replace
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from openpyxl import load_workbook
import pymupdf

from app import create_app
from src.sr_invoice import import_invoices as importer
from src.sr_invoice.import_invoices import fingerprint, load_env_file
from src.sr_invoice.invoice_db import connect, insert_invoice, list_invoices
from src.sr_invoice.recommend import recommend_category


class LoadEnvFileTests(unittest.TestCase):
    def test_reads_values_without_overriding_environment(self):
        with TemporaryDirectory() as temporary:
            env = Path(temporary) / ".env"
            env.write_text('# comment\nADMIN_PASSWORD="a=b c"\nexport EXISTING=from-file\n', encoding="utf-8")
            with patch.dict("os.environ", {"EXISTING": "from-env"}, clear=True):
                load_env_file(env)
                load_env_file(Path(temporary) / "missing.env")
                self.assertEqual(environ["ADMIN_PASSWORD"], "a=b c")
                self.assertEqual(environ["EXISTING"], "from-env")


class InvoiceAppTests(unittest.TestCase):
    number = "00000000000000000001"

    def setUp(self):
        self.enterContext(patch.dict(environ, {"HOST_COMPANY": ""}))
        environ.pop("ALLOWED_IMPORTED_FILES", None)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.folder = root / "invoice"
        (self.folder / "expense").mkdir(parents=True)
        (self.folder / "sales").mkdir()
        self.database = root / "data" / "invoices.sqlite3"
        self.archive = self.database.parent / "invoices"
        self.logs = root / "logs"
        self.enterContext(patch.object(importer, "LOG_DIR", self.logs))
        self.enterContext(patch.object(importer, "ROOT", root))
        self.enterContext(patch.object(importer, "DATABASE", self.database))
        self.selection_cache = root / "cache" / "invoice_selection.json"
        self.app = create_app(self.database, self.folder, "test-password", selection_cache=self.selection_cache)
        self.client = self.app.test_client()

    def import_logs(self):
        return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(self.logs.glob("*.json"))]

    def login_page(self):
        page = self.client.get("/login").get_data(as_text=True)
        return re.search(r'name="csrf" value="([^"]+)"', page)[1]

    def login(self):
        response = self.client.post("/login", data={
            "username": "admin", "password": "test-password", "csrf": self.login_page(),
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, "/")
        with self.client.session_transaction() as session:
            return session["csrf"]

    def add_invoice(self, invoice_type="expense", number=None):
        number = number or self.number
        path = self.folder / invoice_type / f"餐费_{number}.pdf"
        path.write_bytes(number.encode())
        return path

    def uid(self, number=None):
        number = number or self.number
        return next(invoice["uid"] for invoice in list_invoices(self.database) if invoice["number"] == number)

    def parsed_rows(self, data, number, category):
        return [
            ["", "false", number, "2026-04-05", "10", rate, tax, gross,
             category, "测试项目", "测试销售方", "123", "数电票", "测试购买方", "913101147442153036"]
            for rate, tax, gross in [("6", "0.6", "10.6"), ("3", "0.3", "10.3")]
        ]

    def test_only_authenticated_csrf_protected_requests_change_data(self):
        self.assertEqual(self.client.get("/").location, "/login")
        self.assertEqual(self.client.get("/invoices").location, "/login")
        self.assertEqual(self.client.post("/import").location, "/login")
        self.assertEqual(self.client.post("/login", data={
            "username": "admin", "password": "incorrect", "csrf": self.login_page(),
        }).status_code, 401)
        csrf = self.login()
        self.assertEqual(self.client.post("/import").status_code, 400)
        self.assertEqual(self.client.post("/logout", data={"csrf": csrf}).location, "/login")
        self.assertEqual(self.client.get("/").location, "/login")

    def test_branded_login_opens_portal_with_invoice_management_first(self):
        response = self.client.get("/login")
        page = response.get_data(as_text=True)
        self.assertIn("<title>管理员登录 · 企业运营管理系统</title>", page)
        self.assertIn("<span>企业运营管理系统</span>", page)
        self.assertIn("企业运营管理系统 · 数据保留在本机", page)
        self.assertIn('lang="en">CORPORATE OPERATION MANAGEMENT SYSTEM', page)
        self.assertIn("img-src 'self'", response.headers["Content-Security-Policy"])
        for filename in ("brand-logo.svg", "brand-icon.svg"):
            self.assertIn(f"/static/{filename}", page)
            with self.client.get(f"/static/{filename}") as asset:
                self.assertEqual(asset.status_code, 200)
                self.assertEqual(asset.mimetype, "image/svg+xml")
                self.assertIn(b"<path ", asset.data)

        self.login()
        portal_response = self.client.get("/")
        self.assertNotIn("script-src", portal_response.headers["Content-Security-Policy"])
        portal = portal_response.get_data(as_text=True)
        self.assertIn("<title>管理中台 · 企业运营管理系统</title>", portal)
        self.assertIn("<h1>管理中台</h1>", portal)
        invoice_link = re.findall(r'class="module-link" href="([^"]+)"', portal)[0]
        self.assertEqual(invoice_link, "/invoices")
        self.assertNotIn("扫描并导入", portal)
        ledger_response = self.client.get(invoice_link)
        self.assertEqual(ledger_response.status_code, 200)
        self.assertIn("script-src 'self'", ledger_response.headers["Content-Security-Policy"])
        ledger = ledger_response.get_data(as_text=True)
        self.assertIn("<title>发票台账 · 企业运营管理系统</title>", ledger)
        self.assertIn("<h1>发票台账</h1>", ledger)
        self.assertIn('<a href="/">返回管理中台</a>', ledger)
        self.assertIn("/invoices/static/invoice.css", ledger)
        self.assertIn('aria-controls="upload-dialog">上传发票</button>', ledger)
        self.assertNotIn("扫描并导入", ledger)
        self.assertNotIn("上传归档：", ledger)
        dialog = re.search(r'<dialog\b[^>]*\bid="upload-dialog"[^>]*>(.*?)</dialog>', ledger, re.DOTALL)
        self.assertIsNotNone(dialog)
        self.assertIn('action="/invoices/upload"', dialog[1])
        self.assertIn('action="/invoices/upload?source=folder"', dialog[1])
        self.assertIn('name="files" webkitdirectory', dialog[1])
        with self.client.get("/invoices/static/invoice.css") as stylesheet:
            self.assertEqual(stylesheet.status_code, 200)
        with self.client.get("/invoices/static/dashboard.js") as script:
            self.assertEqual(script.status_code, 200)

    def test_import_status_and_filter_persist_without_duplicates(self):
        path = self.add_invoice()
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows) as parse:
            imported = self.client.post("/import", data={"csrf": csrf}, follow_redirects=True)
            self.assertIn("新增 1 张发票", imported.get_data(as_text=True))
            self.assertIn("导入失败 0 个文件", imported.get_data(as_text=True))
            self.assertIn("20.90", imported.get_data(as_text=True))
            changed = self.client.post(f"/invoices/{self.uid()}/status", data={"csrf": csrf, "status": "booked"})
            self.assertEqual(changed.status_code, 303)
            path.unlink()
            self.client.post("/import", data={"csrf": csrf})
            self.add_invoice()
            self.client.post("/import", data={"csrf": csrf})
            parse.assert_called_once()

        reopened = create_app(self.database, self.folder, "test-password", selection_cache=self.selection_cache)
        self.client = reopened.test_client()
        csrf = self.login()
        booked = self.client.get("/invoices?status=booked&q=测试销售方").get_data(as_text=True)
        self.assertIn(self.number, booked)
        self.assertIn("标记为待入账", booked)
        self.assertNotIn(self.number, self.client.get("/invoices?status=pending").get_data(as_text=True))
        invoice, = list_invoices(self.database)
        self.assertEqual(len(invoice["details"]), 2)
        self.assertEqual(invoice["booked"], 1)
        self.client.post(f"/invoices/{self.uid()}/status", data={"csrf": csrf, "status": "pending"})
        self.assertEqual(list_invoices(self.database)[0]["booked"], 0)

    def test_invalid_file_prevents_the_entire_batch_from_being_written(self):
        self.add_invoice()
        (self.folder / "sales" / "错误命名.pdf").touch()
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows) as parse:
            with self.assertLogs("app", level="WARNING"):
                result = self.client.post("/import", data={"csrf": csrf})
            parse.assert_called_once()
        self.assertEqual(result.status_code, 422)
        self.assertIn("导入失败 1 个文件", result.get_data(as_text=True))
        self.assertIn("sales/错误命名.pdf", result.get_data(as_text=True))
        self.assertEqual(list_invoices(self.database), [])

    def test_scans_and_filters_both_types_and_preserves_filter_on_status_change(self):
        sales_number = "00000000000000000002"
        self.add_invoice()
        self.add_invoice("sales", sales_number)
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows) as parse:
            response = self.client.post("/import", data={"csrf": csrf}, follow_redirects=True)
            self.assertIn("新增 2 张发票", response.get_data(as_text=True))
            self.client.post("/import", data={"csrf": csrf})
            self.assertEqual(parse.call_count, 2)

        for kind, visible, hidden, label in [
            ("expense", self.number, sales_number, "进项"),
            ("sales", sales_number, self.number, "销项"),
        ]:
            page = self.client.get(f"/invoices?invoice_type={kind}&status=pending").get_data(as_text=True)
            self.assertIn(visible, page)
            self.assertNotIn(hidden, page)
            self.assertIn(f'<span class="status">{label}</span>', page)
            self.assertNotIn(f"（{kind}）", page)
        changed = self.client.post(
            f"/invoices/{self.uid(sales_number)}/status?invoice_type=sales",
            data={"csrf": csrf, "status": "booked"}, follow_redirects=True,
        )
        self.assertIn("invoice_type=sales", changed.request.url)
        self.assertNotIn(self.number, changed.get_data(as_text=True))

    def test_tab_filters_use_current_invoice_type_and_export_matching_rows(self):
        csrf = self.login()
        cases = (
            ("expense", "进项", 100, "办公用品", "普通数电票", "seller", "进项供应商", 10),
            ("sales", "销项", 200, "技术服务", "专用数电票", "buyer", "销项客户", 13),
        )
        with connect(self.database) as db:
            for direction, _, start, category, kind, _, party, column in cases:
                for offset, overrides in enumerate((
                    {}, {8: "其他类别"}, {12: "其他种类"}, {column: party + "分公司"},
                    {3: "2025-04-30"}, {3: "2026-05-01" if direction == "expense" else "2026-06-01"}, {3: ""},
                )):
                    rows = self.parsed_rows(b"", str(start + offset), category)
                    for row in rows:
                        for index, value in {12: kind, column: party, **overrides}.items():
                            row[index] = value
                    insert_invoice(db, rows, direction)

        default = self.client.get("/invoices").get_data(as_text=True)
        self.assertIn('aria-current="page">进项发票</a>', default)
        self.assertNotIn(f'id="invoice-{self.uid("200")}"', default)
        for direction, label, start, category, kind, party_field, party, _ in cases:
            with self.subTest(tab=direction):
                tab_url = re.search(rf'href="([^"]+)"[^>]*>{label}发票</a>', default)[1]
                page = self.client.get(tab_url).get_data(as_text=True)
                self.assertIn(f'aria-current="page">{label}发票</a>', page)
                self.assertIn(f'<select name="{party_field}">', page)
                other = "buyer" if party_field == "seller" else "seller"
                self.assertNotIn(f'<select name="{other}">', page)
                other_category = "技术服务" if direction == "expense" else "办公用品"
                self.assertNotIn(f'<option value="{other_category}">', page)
                self.assertIn(f'<option value="{party}分公司">', page)
                self.assertIn('<input type="month" name="issued_month" value=""', page)
                self.assertIn('<option value="">全部发票科目</option>', page)
                search_group = re.search(r'<div class="filter-search">(.*?)</div>', page, re.S)
                self.assertIsNotNone(search_group)
                search_field = "销售方" if direction == "expense" else "购销方"
                self.assertRegex(search_group[1], re.compile(
                    rf'<input type="search" name="q"[^>]*placeholder="发票号码、{search_field}或发票科目"'
                    r'.*<button type="submit" class="secondary">筛选</button>', re.S,
                ))

                filters = {
                    "invoice_type": direction, "category": category, "kind": kind, party_field: party,
                    "status": "pending", "q": party, "issued_month": "2026-04",
                }
                number = str(start)
                uid = self.uid(number)
                matched = self.client.get("/invoices", query_string=filters).get_data(as_text=True)
                self.assertEqual(re.findall(r'<tr\b[^>]*\sid="invoice-([^"]+)"', matched), [uid])
                for value in (category, kind, party):
                    self.assertIn(f'<option value="{value}" selected>', matched)
                self.assertIn('<input type="month" name="issued_month" value="2026-04"', matched)

                export_url = unescape(re.search(r'href="([^"]+)">导出 Excel</a>', matched)[1])
                with self.client.get(export_url) as exported:
                    rows = list(load_workbook(BytesIO(exported.data)).active.values)
                self.assertEqual([row[1] for row in rows[1:]], [number])

                response = self.client.post(
                    f"/invoices/{uid}/status", query_string=filters,
                    data={"csrf": csrf, "status": "booked"}, follow_redirects=True,
                )
                self.assertEqual(parse_qs(urlsplit(response.request.url).query), {
                    key: [value] for key, value in filters.items()
                })
                self.assertIn(
                    f'href="/invoices?invoice_type={direction}#invoice-list">清除筛选</a>',
                    response.get_data(as_text=True),
                )

    def test_paginated_tabs_keep_filters_and_export_all_matching_invoices(self):
        csrf = self.login()
        with connect(self.database) as db:
            for direction, numbers in (("expense", range(1, 24)), ("sales", range(101, 123))):
                for number in numbers:
                    category = "办公用品" if number == 122 else "餐费"
                    insert_invoice(db, self.parsed_rows(b"", f"{number:020d}", category), direction)
            rows = self.parsed_rows(b"", f"{123:020d}", "餐费")
            for row in rows:
                row[3] = "2026-05-01"
            insert_invoice(db, rows, "sales")

        def invoice_numbers(page):
            return [int(number) for number in re.findall(r'title="查看发票原件">(\d+)</a>', page)]

        def link_to(page, label):
            return unescape(re.search(rf'href="([^"]+)"[^>]*>{label}</a>', page)[1])

        default = self.client.get("/invoices").get_data(as_text=True)
        self.assertIn('<option value="20" selected>20 条</option>', default)
        self.assertEqual(invoice_numbers(default), list(range(23, 3, -1)))
        last = self.client.get(link_to(default, "下一页")).get_data(as_text=True)
        self.assertEqual(invoice_numbers(last), [3, 2, 1])
        self.assertNotIn(">下一页</a>", last)

        smaller = self.client.get("/invoices?page_size=10").get_data(as_text=True)
        self.assertEqual(invoice_numbers(smaller), list(range(23, 13, -1)))
        sales_url = link_to(smaller, "销项发票")
        self.assertEqual(parse_qs(urlsplit(sales_url).query), {"invoice_type": ["sales"], "page_size": ["10"]})

        filters = {
            "invoice_type": "sales", "page_size": "10", "category": "餐费", "status": "pending",
            "issued_month": "2026-04",
        }
        first = self.client.get("/invoices", query_string=filters).get_data(as_text=True)
        self.assertEqual(invoice_numbers(first), list(range(121, 111, -1)))
        second_url = link_to(first, "下一页")
        second = self.client.get(second_url).get_data(as_text=True)
        self.assertEqual(invoice_numbers(second), list(range(111, 101, -1)))
        self.assertEqual(parse_qs(urlsplit(second_url).query), {**{k: [v] for k, v in filters.items()}, "page": ["2"]})

        with self.client.get(link_to(second, "导出 Excel")) as exported:
            rows = list(load_workbook(BytesIO(exported.data)).active.values)
        self.assertEqual([int(row[1]) for row in rows[1:]], list(range(121, 100, -1)))

        third = self.client.get(link_to(second, "下一页")).get_data(as_text=True)
        self.assertEqual(invoice_numbers(third), [101])
        uid = self.uid(f"{101:020d}")
        edit = self.client.get("/invoices", query_string={**filters, "page": "3", "edit": uid}).get_data(as_text=True)
        self.assertIn('id="invoice-edit-form"', edit)
        response = self.client.post(
            f"/invoices/{uid}/status", query_string={**filters, "page": "3"},
            data={"csrf": csrf, "status": "booked"}, follow_redirects=True,
        )
        self.assertEqual(invoice_numbers(response.get_data(as_text=True)), list(range(111, 101, -1)))

    def test_batch_booking_updates_only_selected_invoices_and_preserves_list_context(self):
        csrf = self.login()
        with connect(self.database) as db:
            for number in range(1, 15):
                insert_invoice(db, self.parsed_rows(b"", f"{number:020d}", "餐费"), "sales")
        uids = {int(invoice["number"]): invoice["uid"] for invoice in list_invoices(self.database)}

        page = self.client.get("/invoices?invoice_type=sales&status=pending&page=2&page_size=10")
        html = page.get_data(as_text=True)
        toolbar = re.search(r'<form id="invoice-booking-form"[^>]*action="([^"]+)"[^>]*>(.*?)</form>', html, re.S)
        url = unescape(toolbar[1])
        self.assertIn("全选", toolbar[2])
        self.assertRegex(toolbar[2], r'value="booked">标记为已入账</button>\s*<button[^>]+value="pending">标记为待入账</button>')
        self.assertIn("导出 Excel", toolbar[2])
        self.assertEqual(html.count("标记为已入账"), 1)
        self.assertNotIn('<th scope="col">选择</th>', html)
        self.assertEqual(
            re.findall(
                r'<th scope="row">\s*<div class="invoice-identity">\s*<label class="invoice-select">\s*'
                r'<input type="checkbox" name="invoice_uid" value="([^"]+)" form="invoice-booking-form"[^>]*>\s*</label>\s*'
                r'<a class="invoice-number" [^>]*>(\d+)</a>',
                html,
            ),
            [(uids[number], f"{number:020d}") for number in (4, 3, 2, 1)],
        )

        response = self.client.post(url, data={"csrf": csrf, "status": "booked", "invoice_uid": [uids[4], uids[2]]})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(urlsplit(response.location).fragment, "invoice-list")
        self.assertEqual(parse_qs(urlsplit(response.location).query), {
            "invoice_type": ["sales"], "status": ["pending"], "page": ["2"], "page_size": ["10"],
        })
        self.assertIn("已将 2 张发票标记为已入账", self.client.get(response.location).get_data(as_text=True))
        single = self.client.post(url, data={"csrf": csrf, "invoice_uid": uids[1]}, follow_redirects=True)
        self.assertIn("已将 1 张发票标记为已入账", single.get_data(as_text=True))
        self.assertEqual({int(i["number"]) for i in list_invoices(self.database) if i["booked"]}, {1, 2, 4})

    def test_batch_restore_pending_skips_pending_and_leaves_unselected_invoices_booked(self):
        csrf = self.login()
        with connect(self.database) as db:
            for number in range(1, 6):
                insert_invoice(db, self.parsed_rows(b"", f"{number:020d}", "餐费"), "sales")
            db.execute("UPDATE invoices SET booked = 1 WHERE number != ?", (f"{5:020d}",))
        uids = {int(invoice["number"]): invoice["uid"] for invoice in list_invoices(self.database)}
        url = "/invoices/book?invoice_type=sales"
        page = self.client.get("/invoices?invoice_type=sales").get_data(as_text=True)
        self.assertEqual(page.count("标记为待入账"), 1)

        for selected, message in (
            ([uids[1]], "已将 1 张发票标记为待入账"),
            ([uids[2], uids[3], uids[5]], "已将 2 张发票标记为待入账"),
            ([uids[5]], "选中的发票均为待入账，无需修改"),
        ):
            response = self.client.post(
                url, data={"csrf": csrf, "status": "pending", "invoice_uid": selected}, follow_redirects=True,
            )
            self.assertIn(message, response.get_data(as_text=True))
            self.assertEqual(response.history[0].location, "/invoices?invoice_type=sales#invoice-list")
        self.assertEqual({int(i["number"]) for i in list_invoices(self.database) if i["booked"]}, {4})

    def test_batch_booking_rejects_empty_or_out_of_page_selection_without_changes(self):
        csrf = self.login()
        with connect(self.database) as db:
            for direction, number in (("expense", self.number), ("sales", f"{2:020d}")):
                insert_invoice(db, self.parsed_rows(b"", number, "餐费"), direction)
            db.execute("UPDATE invoices SET booked = 1 WHERE invoice_type = 'sales'")
        url = "/invoices/book?invoice_type=expense"
        self.assertEqual(self.client.post(url, data={"invoice_uid": self.uid()}).status_code, 400)
        before = {invoice["uid"]: invoice["booked"] for invoice in list_invoices(self.database)}
        for status in ("booked", "pending"):
            for selected, message in (
                ([], "请至少选择一张发票"),
                (list(before), "选中的发票不在当前页"),
            ):
                response = self.client.post(
                    url, data={"csrf": csrf, "status": status, "invoice_uid": selected}, follow_redirects=True,
                )
                self.assertIn(message, response.get_data(as_text=True))
                self.assertEqual({i["uid"]: i["booked"] for i in list_invoices(self.database)}, before)

    def test_same_invoice_in_both_categories_is_rejected_even_with_matching_hash(self):
        self.add_invoice()
        self.add_invoice("sales")
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows) as parse:
            with self.assertLogs("app", level="WARNING"):
                result = self.client.post("/import", data={"csrf": csrf})
            parse.assert_called_once()
        self.assertEqual(result.status_code, 422)
        self.assertIn("不能重复归类", result.get_data(as_text=True))
        self.assertEqual(list_invoices(self.database), [])

    def test_legacy_invoice_migrates_as_expense_without_changing_booked_status(self):
        self.add_invoice()
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows):
            self.assertEqual(self.client.post("/import", data={"csrf": csrf}).status_code, 303)
        self.client.post(f"/invoices/{self.uid()}/status", data={"csrf": csrf, "status": "booked"})
        with connect(self.database) as db:
            db.execute("ALTER TABLE invoices DROP COLUMN invoice_type")
            db.execute("DROP INDEX invoices_uid")
            db.execute("ALTER TABLE invoices DROP COLUMN uid")
            db.execute("ALTER TABLE invoices DROP COLUMN buyer")
            db.execute("ALTER TABLE invoices DROP COLUMN buyer_id")
            rows = self.parsed_rows(b"", self.number, "餐费")
            db.execute("UPDATE scanned_files SET published = ?, projects = ?", (
                fingerprint(rows, include_buyer=False), fingerprint(rows, include_projects=True, include_buyer=False),
            ))

        self.client = create_app(
            self.database, self.folder, "test-password", selection_cache=self.selection_cache,
        ).test_client()
        csrf = self.login()
        self.assertEqual(list_invoices(self.database)[0]["buyer"], "")
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows) as parse:
            self.assertEqual(self.client.post("/import", data={"csrf": csrf}).status_code, 303)
            parse.assert_called_once()
            self.assertEqual(self.client.post("/import", data={"csrf": csrf}).status_code, 303)
            parse.assert_called_once()
        invoice, = list_invoices(self.database)
        self.assertEqual(invoice["invoice_type"], "expense")
        self.assertEqual(invoice["booked"], 1)
        self.assertRegex(invoice["uid"], r"^[0-9A-F]{16}$")
        self.assertEqual(len(invoice["details"]), 2)
        self.assertEqual((invoice["buyer"], invoice["buyer_id"]), ("测试购买方", "913101147442153036"))

    def test_original_file_and_filtered_excel_export(self):
        sales_number = "00000000000000000002"
        self.add_invoice()
        self.add_invoice("sales", sales_number)
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows):
            self.client.post("/import", data={"csrf": csrf})
        with connect(self.database) as db:
            db.execute("UPDATE invoices SET seller = '=1+1' WHERE number = ?", (sales_number,))
        expense_uid, sales_uid = self.uid(), self.uid(sales_number)
        self.assertNotEqual(expense_uid, sales_uid)

        page = self.client.get("/invoices?invoice_type=sales").get_data(as_text=True)
        self.assertNotIn("内部编码", page)
        self.assertIn(f'href="/invoices/{sales_uid}/view"', page)
        with self.client.get(f"/invoices/{sales_uid}/view") as viewer_response:
            viewer = viewer_response.get_data(as_text=True)
            self.assertIn("frame-src 'self'", viewer_response.headers["Content-Security-Policy"])
        self.assertIn(f"<title>{sales_number}</title>", viewer)
        self.assertIn(f'src="/invoices/{sales_uid}/file"', viewer)
        self.assertEqual(self.client.get("/invoices/UNKNOWN/view").status_code, 404)
        self.assertIn("<th scope=\"col\">发票种类</th>", page)
        self.assertIn("<td>数电票</td>", page)
        with self.client.get(f"/invoices/{sales_uid}/file") as original:
            self.assertEqual(original.status_code, 200)
            self.assertEqual(original.mimetype, "application/pdf")
            self.assertEqual(original.data, sales_number.encode())
            self.assertNotIn("attachment", original.headers["Content-Disposition"])
            self.assertIn("frame-ancestors 'self'", original.headers["Content-Security-Policy"])
        self.assertEqual(self.client.get("/invoices/UNKNOWN/file").status_code, 404)

        with self.client.get("/invoices/export?invoice_type=sales&q=00000") as exported:
            self.assertEqual(exported.status_code, 200)
            self.assertRegex(
                exported.headers["Content-Disposition"],
                r"attachment; filename=invoice_list-\d{8}-\d{6}\.xlsx",
            )
            sheet = load_workbook(BytesIO(exported.data)).active
        rows = list(sheet.iter_rows(values_only=True))
        self.assertEqual(rows[0][:4], ("内部编码", "发票号码", "发票类型", "发票种类"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][:4], (sales_uid, sales_number, "销项", "数电票"))
        self.assertEqual(rows[1][6], "=1+1")
        self.assertEqual(sheet["G2"].data_type, "s")
        self.assertEqual(rows[1][12], 20.9)
        self.assertEqual(rows[0][-2:], ("购买方名称", "购买方纳税人识别号"))
        self.assertEqual(rows[1][-2:], ("测试购买方", "913101147442153036"))

    def test_list_shows_tax_ids_and_edits_classification(self):
        source = self.add_invoice()
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows):
            self.assertEqual(self.client.post("/import", data={"csrf": csrf}).status_code, 303)
        archived = self.archive / "expense" / "2026" / source.name
        archived.parent.mkdir()
        archived.write_bytes(source.read_bytes())
        uid = self.uid()
        edit_url = f"/invoices/{uid}/edit"
        filters = "?q=测试销售方&status=booked&invoice_type=expense"
        with connect(self.database) as db:
            db.execute("INSERT INTO invoices (number, issued, category, seller, seller_id, kind) "
                       "VALUES ('2', '', '', '', '', '数电票(专用发票)')")
        self.client.post(f"/invoices/{uid}/status", data={"csrf": csrf, "status": "booked"})
        page = self.client.get("/invoices" + filters).get_data(as_text=True)
        self.assertIn('<th scope="col">发票科目</th>', page)
        self.assertIn('<th scope="col">购买方</th>', page)
        self.assertRegex(page, r'测试购买方<small [^>]*>913101147442153036</small>')
        self.assertRegex(page, r'测试销售方<small [^>]*>123</small>')
        summary = f'<summary aria-label="发票 {self.number} 明细">明细</summary>'
        preview = re.search(
            r'</tr>\s*<tr class="record-details-row">\s*<td colspan="10">\s*<details class="record-details">(.*?)</details>',
            page, re.S,
        )
        self.assertIsNotNone(preview)
        self.assertIn(summary, preview[1])
        lines = re.findall(r'<dl class="record-detail-line">(.*?)</dl>', preview[1], re.S)
        self.assertEqual(len(lines), 2)
        for rate, tax in (("3", "0.30"), ("6", "0.60")):
            [line] = [line for line in lines if f'<dt>税率</dt><dd class="numeric">{rate}%</dd>' in line]
            self.assertIn("<dt>项目</dt><dd>测试项目</dd>", line)
            self.assertIn('<dt>金额</dt><dd class="numeric">¥10.00</dd>', line)
            self.assertIn(f'<dt>税额</dt><dd class="numeric">¥{tax}</dd>', line)
        self.assertNotIn('form="invoice-edit-form"', page)
        edit_page = self.client.get(f"/invoices{filters}&edit={uid}").get_data(as_text=True)
        for field in ("category", "invoice_type", "kind"):
            self.assertRegex(edit_page, rf'<td>\s*<select name="{field}" [^>]*form="invoice-edit-form"')
        for selected in ("餐费", "expense", "数电票"):
            self.assertIn(f'<option value="{selected}" selected>', edit_page)
        self.assertIn('<option value="数电票(专用发票)">', edit_page)

        fields = {"csrf": csrf, "invoice_type": "sales", "kind": "数电票(专用发票)", "category": "餐费"}
        added = self.client.post(edit_url + filters, data={
            **fields, "action": "add_category", "new_category": " 服务费 ",
        })
        self.assertEqual(added.status_code, 200)
        added_page = added.get_data(as_text=True)
        for selected in ("服务费", "sales", "数电票(专用发票)"):
            self.assertIn(f'<option value="{selected}" selected>', added_page)
        self.assertEqual(list_invoices(self.database)[0]["category"], "餐费")
        self.assertTrue(archived.is_file())
        response = self.client.post(edit_url + filters, data={
            **fields, "action": "save", "category": "服务费", "buyer": "不应修改",
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, f"/invoices?invoice_type=sales#invoice-{uid}")
        self.assertIn(f'id="invoice-{uid}"', self.client.get(response.location).get_data(as_text=True))
        self.client = create_app(
            self.database, self.folder, "test-password", selection_cache=self.selection_cache,
        ).test_client()
        csrf = self.login()
        invoice, = list_invoices(self.database)
        self.assertEqual((invoice["invoice_type"], invoice["kind"], invoice["category"]),
                         ("sales", "数电票(专用发票)", "服务费"))
        self.assertEqual((invoice["uid"], invoice["booked"], invoice["buyer"]), (uid, 1, "测试购买方"))
        moved = self.folder / "sales" / source.name
        self.assertFalse(source.exists())
        self.assertEqual(moved.read_bytes(), self.number.encode())
        self.assertFalse(archived.exists())
        renamed = self.archive / "sales" / "2026" / f"服务费_{self.number}.pdf"
        self.assertEqual(renamed.read_bytes(), self.number.encode())
        with self.client.get(f"/invoices/{uid}/file") as original:
            self.assertEqual(original.data, moved.read_bytes())
        with patch("src.sr_invoice.import_invoices.parse_invoice") as parse:
            self.assertEqual(self.client.post("/import", data={"csrf": csrf}).status_code, 303)
            parse.assert_not_called()
        with self.client.get("/invoices/export?invoice_type=sales&q=服务费") as exported:
            rows = list(load_workbook(BytesIO(exported.data)).active.values)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][:5], (uid, self.number, "销项", "数电票(专用发票)", "服务费"))

    def test_category_only_edit_renames_archive_but_keeps_scanned_source(self):
        source = self.add_invoice()
        archived = self.archive / "expense" / source.name
        archived.write_bytes(source.read_bytes())
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows):
            self.assertEqual(self.client.post("/import", data={"csrf": csrf}).status_code, 303)
        uid = self.uid()
        url = f"/invoices/{uid}/edit"
        fields = {"csrf": csrf, "invoice_type": "expense", "kind": "数电票", "category": "服务费"}
        self.assertEqual(self.client.post(url, data={
            **fields, "action": "add_category", "new_category": "服务费",
        }).status_code, 200)

        renamed = archived.with_name(f"服务费_{self.number}.pdf")
        renamed.write_bytes(b"other")
        response = self.client.post(url, data=fields)
        self.assertEqual(response.status_code, 422)
        self.assertIn("目标目录已存在同名文件", response.get_data(as_text=True))
        self.assertEqual(list_invoices(self.database)[0]["category"], "餐费")
        self.assertEqual((archived.read_bytes(), renamed.read_bytes()), (source.read_bytes(), b"other"))

        renamed.unlink()
        self.assertEqual(self.client.post(url, data=fields).status_code, 303)
        self.assertEqual(list_invoices(self.database)[0]["category"], "服务费")
        self.assertFalse(archived.exists())
        self.assertEqual(source.read_bytes(), self.number.encode())
        self.assertEqual(renamed.read_bytes(), source.read_bytes())
        with self.client.get(f"/invoices/{uid}/file") as original:
            self.assertEqual(original.data, renamed.read_bytes())
        with patch("src.sr_invoice.import_invoices.parse_invoice") as parse:
            self.assertEqual(self.client.post("/import", data={"csrf": csrf}).status_code, 303)
            parse.assert_not_called()

    def test_invalid_invoice_edits_keep_the_form_open_and_do_not_save(self):
        self.add_invoice()
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows):
            self.client.post("/import", data={"csrf": csrf})
        url = f"/invoices/{self.uid()}/edit"
        fields = {"invoice_type": "sales", "kind": "数电票", "category": "餐费"}
        self.assertEqual(self.client.post(url, data=fields).status_code, 400)
        fields["csrf"] = csrf
        for invalid in (
            {"invoice_type": "invalid"}, {"kind": "未提供的种类"}, {"category": "未添加的类别"},
            {"action": "add_category", "new_category": "错误/类别"},
        ):
            with self.subTest(invalid=invalid):
                response = self.client.post(url, data={**fields, **invalid})
                self.assertEqual(response.status_code, 422)
                page = response.get_data(as_text=True)
                self.assertIn('id="invoice-edit-form"', page)
                self.assertIn('role="alert"', page)
        self.assertEqual(self.client.post("/invoices/UNKNOWN/edit", data=fields).status_code, 404)
        invoice, = list_invoices(self.database)
        self.assertEqual((invoice["invoice_type"], invoice["kind"], invoice["category"]),
                         ("expense", "数电票", "餐费"))

    def test_archive_category_can_change_only_in_letter_case(self):
        source = self.archive / "expense" / f"Taxi_{self.number}.pdf"
        source.write_bytes(b"pdf")
        with connect(self.database) as db:
            insert_invoice(db, self.parsed_rows(b"pdf", self.number, "Taxi"), "expense")
        csrf = self.login()
        url = f"/invoices/{self.uid()}/edit"
        fields = {"csrf": csrf, "invoice_type": "expense", "kind": "数电票", "category": "taxi"}
        self.assertEqual(self.client.post(url, data={
            **fields, "action": "add_category", "new_category": "taxi",
        }).status_code, 200)
        self.assertEqual(self.client.post(url, data=fields).status_code, 303)
        self.assertEqual([path.name for path in source.parent.iterdir()], [f"taxi_{self.number}.pdf"])

    def test_invoice_type_edit_keeps_file_and_data_when_target_file_exists(self):
        source = self.add_invoice()
        csrf = self.login()
        with patch("src.sr_invoice.import_invoices.parse_invoice", side_effect=self.parsed_rows):
            self.client.post("/import", data={"csrf": csrf})
        archived = self.archive / "expense" / source.name
        archived.write_bytes(source.read_bytes())
        blocker = self.folder / "sales" / source.name
        blocker.write_bytes(b"other")
        response = self.client.post(f"/invoices/{self.uid()}/edit", data={
            "csrf": csrf, "invoice_type": "sales", "kind": "数电票", "category": "餐费",
        })
        self.assertEqual(response.status_code, 422)
        self.assertIn("目标目录已存在同名文件", response.get_data(as_text=True))
        self.assertEqual((source.read_bytes(), blocker.read_bytes()), (self.number.encode(), b"other"))
        self.assertEqual(archived.read_bytes(), source.read_bytes())
        self.assertFalse((self.archive / "sales" / source.name).exists())
        invoice, = list_invoices(self.database)
        self.assertEqual(invoice["invoice_type"], "expense")

    def upload(self, csrf, files, *, folder=False):
        url = "/invoices/upload?source=folder" if folder else "/invoices/upload"
        return self.client.post(url, data={
            "csrf": csrf,
            "files": [(BytesIO(content), name) for name, content in files],
        })

    def confirm(self, csrf, url, *choices):
        fields = {"csrf": csrf, "action": "confirm"}
        for index, kind, category in choices:
            fields.update({f"type_{index}": kind, f"category_{index}": category})
        return self.client.post(url, data=fields)

    def test_review_seeds_category_cache_once_and_persists_new_options_without_importing(self):
        with connect(self.database) as db:
            db.executemany(
                "INSERT INTO invoices (number, issued, category, seller, seller_id, kind) VALUES (?, '', ?, '', '', '')",
                [("1", "餐费"), ("2", "餐费"), ("3", "办公用品"), ("4", " ")],
            )
        csrf = self.login()
        second_number = "00000000000000000002"
        with patch(
            "src.sr_invoice.upload.parse_invoice",
            side_effect=lambda pdf, _, category: self.parsed_rows(pdf, pdf.decode(), category),
        ):
            uploaded = self.upload(csrf, [("first.pdf", self.number.encode()), ("second.pdf", second_number.encode())])
        self.assertEqual(uploaded.status_code, 303)
        url = uploaded.location
        self.selection_cache.parent.mkdir()
        legacy_cache = self.selection_cache.with_name("invoice_type.json")
        legacy_cache.write_text(json.dumps(["旧自定义", "餐费", "餐费"], ensure_ascii=False), encoding="utf-8")
        self.assertFalse(self.selection_cache.exists())
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertIn('<select name="category_0" required>', page.get_data(as_text=True))
        self.assertEqual(json.loads(self.selection_cache.read_text(encoding="utf-8")), {
            "invoice_type": ["expense", "sales"], "kind": [], "category": ["办公用品", "旧自定义", "餐费"],
        })

        with connect(self.database) as db:
            db.execute("UPDATE invoices SET category = '后来入库' WHERE number = '3'")
        fields = {
            "csrf": csrf, "action": "add_category_1", "new_category_1": "  差旅费  ",
            "type_0": "expense", "category_0": "餐费", "type_1": "sales",
        }
        added = self.client.post(url, data=fields)
        self.assertEqual(added.status_code, 200)
        self.assertIn('<option value="差旅费" selected>差旅费</option>', added.get_data(as_text=True))
        self.assertIn('<option value="餐费" selected>餐费</option>', added.get_data(as_text=True))
        self.assertEqual(self.client.post(url, data=fields).status_code, 200)
        reloaded = self.client.get(url).get_data(as_text=True)
        self.assertIn('<option value="差旅费">差旅费</option>', reloaded)
        self.assertNotIn("后来入库", reloaded)
        self.assertEqual(json.loads(self.selection_cache.read_text(encoding="utf-8"))["category"],
                         ["办公用品", "差旅费", "旧自定义", "餐费"])
        with connect(self.database) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM invoices WHERE category = '差旅费'").fetchone())

        rejected = self.client.post(url, data={**fields, "new_category_1": "不/合法"})
        self.assertEqual(rejected.status_code, 422)
        self.assertNotIn("不/合法", self.selection_cache.read_text(encoding="utf-8"))
        confirmed = self.confirm(csrf, url, (0, "expense", "餐费"), (1, "sales", "差旅费"))
        self.assertEqual(confirmed.status_code, 303)
        self.assertTrue((self.archive / "sales" / "2026" / f"差旅费_{second_number}.pdf").is_file())

    def test_review_preselects_recommended_categories_for_manual_review(self):
        with connect(self.database) as db:
            db.execute("INSERT INTO invoices (number, issued, category, seller, seller_id, kind) "
                       "VALUES ('9', '', '餐费', '其他销售方', '', '')")
            db.execute("INSERT INTO invoice_details (number, rate, amount, tax, gross, projects) "
                       "VALUES ('9', '6', '1', '0', '1', '测试项目')")
        csrf = self.login()
        numbers = [self.number, "00000000000000000002", "00000000000000000003"]
        with patch(
            "src.sr_invoice.upload.parse_invoice",
            side_effect=lambda pdf, _, category: self.parsed_rows(pdf, pdf.decode(), category),
        ):
            uploaded = self.upload(csrf, [
                (f"办公用品_{numbers[0]}.pdf", numbers[0].encode()),
                ("scan.pdf", numbers[1].encode()),
                (f"办公用品_{numbers[0]}.pdf", numbers[2].encode()),
            ])
        page = self.client.get(uploaded.location).get_data(as_text=True)
        self.assertIn("推荐类别：办公用品（依据：已标准化文件名）", page)
        self.assertEqual(page.count("推荐类别：餐费（依据：历史相同发票科目）"), 2)
        self.assertEqual(page.count('<option value="餐费" selected>餐费</option>'), 2)
        self.assertEqual(list_invoices(self.database)[0]["number"], "9")
        confirmed = self.confirm(csrf, uploaded.location, (0, "expense", "办公用品"),
                                 (1, "expense", "差旅费"), (2, "expense", "餐费"))
        self.assertEqual(confirmed.status_code, 303)
        self.assertTrue((self.archive / "expense" / "2026" / f"差旅费_{numbers[1]}.pdf").is_file())

    def test_category_recommendation_uses_subject_classification_and_category_names(self):
        history = {"subject": {}, "classification": {"餐饮服务": Counter({"餐费": 2, "招待费": 1})},
                   "seller": {"甲公司": Counter({"餐费": 1, "办公用品": 1})}}

        def rows(projects, seller="甲公司"):
            return [["", "false", self.number, "", "", "", "", "", "", projects, seller]]

        self.assertEqual(recommend_category("a.pdf", rows("*餐饮服务*外卖"), history, [])["reason"], "历史相同税收分类")
        self.assertIsNone(recommend_category("a.pdf", rows("*其他*服务"), history, []))
        self.assertEqual(recommend_category("a.pdf", rows("*生产生活服务*停车费"), history, ["车费", "停车费"]),
                         {"category": "停车费", "reason": "发票科目包含类别名称"})
        self.assertIsNone(recommend_category(f"餐费_{'1' * 20}.pdf", rows("*其他*服务"), history, []))

    def test_cli_import_requires_review_and_archives_using_each_confirmed_classification(self):
        inbox = self.folder / "inbox"
        inbox.mkdir()
        sources = [inbox / "a-original.pdf", inbox / "b-original.PDF"]
        numbers = [self.number, "00000000000000000002"]
        for source, number in zip(sources, numbers):
            source.write_bytes(number.encode())
        (inbox / "ignore.txt").write_text("not an invoice")
        years = ("2024", "2025")

        def recognize(pdf, expected_number, category):
            self.assertIsNone(expected_number)
            number = pdf.decode()
            rows = self.parsed_rows(pdf, number, category)
            for row in rows:
                row[3] = f"{years[numbers.index(number)]}-04-05"
            return rows

        stdout = StringIO()
        with (
            chdir(self.folder),
            patch.object(importer, "ARCHIVE_ROOT", self.archive),
            patch("sys.argv", ["import_invoices.py", "--path", "inbox", "--type", "sales"]),
            patch("src.sr_invoice.upload.parse_invoice", side_effect=recognize),
            redirect_stdout(stdout),
        ):
            self.assertEqual(importer.main(), 0)
        self.assertEqual(list_invoices(self.database), [])
        self.assertEqual(list(self.archive.glob("[es]*/**/*.pdf")), [])
        self.assertEqual(self.import_logs(), [])

        self.assertEqual(self.client.get("/invoices").location, "/login")
        csrf = self.login()
        dashboard = self.client.get("/invoices").get_data(as_text=True)
        self.assertIn("待确认导入", dashboard)
        url = re.search(r'href="(/invoices/upload/([0-9a-f-]+))"', dashboard)
        assert url is not None
        self.assertIn(url[2], stdout.getvalue())
        self.assertEqual(self.app.test_client().get(url[1]).location, "/login")
        review = self.client.get(url[1]).get_data(as_text=True)
        self.assertEqual(review.count('value="sales" selected'), 2)
        with patch.dict(environ, {"HOST_COMPANY": "测试购买方"}):
            auto_review = self.client.get(url[1]).get_data(as_text=True)
        self.assertEqual(auto_review.count('value="expense" selected'), 2)
        self.assertIn("a-original.pdf", review)
        self.assertIn("发票类别_发票号码.pdf", review)
        self.assertEqual(self.confirm(csrf, url[1], (0, "expense", "办公用品")).status_code, 422)
        self.assertEqual(list_invoices(self.database), [])
        self.assertEqual(
            self.confirm(csrf, url[1], (0, "expense", "办公用品"), (1, "sales", "服务费")).status_code,
            303,
        )
        self.assertNotIn(url[1], self.client.get("/invoices").get_data(as_text=True))
        self.assertEqual(
            {invoice["number"]: (invoice["invoice_type"], invoice["category"]) for invoice in list_invoices(self.database)},
            {numbers[0]: ("expense", "办公用品"), numbers[1]: ("sales", "服务费")},
        )
        for source, kind, category, number, year in zip(
            sources, ("expense", "sales"), ("办公用品", "服务费"), numbers, years,
        ):
            self.assertEqual(source.read_bytes(), number.encode())
            archived = self.archive / kind / year / f"{category}_{number}.pdf"
            self.assertEqual(archived.read_bytes(), number.encode())
            archived.parent.parent.joinpath(archived.name).write_bytes(b"legacy copy")
            with self.client.get(f"/invoices/{self.uid(number)}/file") as original:
                self.assertEqual(original.status_code, 200)
                self.assertEqual(original.data, number.encode())
        failure, success = self.import_logs()
        self.assertEqual([failure["status"], success["status"]], ["failed", "success"])
        self.assertEqual((success["batch"], success["source"]), (url[2], "local"))
        self.assertEqual(
            [(entry["original_filename"], entry["archive_filename"], entry["invoice_type"], entry["status"])
             for entry in success["files"]],
            [("a-original.pdf", f"办公用品_{numbers[0]}.pdf", "expense", "imported"),
             ("b-original.PDF", f"服务费_{numbers[1]}.pdf", "sales", "imported")],
        )

    def test_cli_uses_extension_config_and_skips_existing_invoice_in_selected_database(self):
        source = self.folder / "renamed.PDF"
        source.write_bytes(self.number.encode())
        (self.folder / "ignored.PNG").write_bytes(b"not an invoice")
        (self.folder.parent / ".env").write_text("ALLOWED_IMPORTED_FILES=.PDF\n", encoding="utf-8")
        with connect(self.database) as db:
            insert_invoice(db, self.parsed_rows(b"", self.number, "餐费"), "expense")
        default_db = self.folder.parent / "unused.sqlite3"
        with (
            chdir(self.folder),
            patch.object(importer, "ARCHIVE_ROOT", self.archive),
            patch.object(importer, "DATABASE", default_db),
            patch("sys.argv", ["import_invoices.py", "--path", ".", "--type", "sales", "--db", str(self.database)]),
            patch("src.sr_invoice.upload.parse_invoice", return_value=self.parsed_rows(b"", self.number, "")) as parse,
            redirect_stdout(StringIO()) as stdout,
        ):
            self.assertEqual(importer.main(), 0)
        parse.assert_called_once_with(self.number.encode(), None, "")
        self.assertIn("跳过 1 个发票号码已入库的文件", stdout.getvalue())
        self.assertNotIn("已暂存", stdout.getvalue())
        self.assertFalse(default_db.exists())
        self.assertEqual(list((self.archive / ".pending").iterdir()), [])
        self.assertEqual(self.import_logs(), [])

    def test_cli_import_rejects_missing_flag_and_paths_outside_working_directory(self):
        outside = self.folder.parent / "outside.pdf"
        outside.write_bytes(b"invoice")
        (self.folder / "linked.pdf").symlink_to(outside)
        with chdir(self.folder), patch.object(importer, "ARCHIVE_ROOT", self.archive):
            for path in (outside, "../outside.pdf", "linked.pdf"):
                with self.subTest(path=path), redirect_stderr(StringIO()) as stderr, patch(
                    "sys.argv", ["import_invoices.py", "--path", str(path), "--type", "expense"],
                ):
                    self.assertEqual(importer.main(), 1)
                    self.assertIn("运行目录内的相对路径", stderr.getvalue())
            with redirect_stderr(StringIO()), patch("sys.argv", ["import_invoices.py", "--path", "."]):
                with self.assertRaises(SystemExit) as error:
                    importer.main()
                self.assertEqual(error.exception.code, 2)
        self.assertFalse((self.archive / ".pending").exists())

    def test_cli_single_file_batch_can_be_cancelled_without_archiving(self):
        source = self.folder / "original.pdf"
        source.write_bytes(self.number.encode())
        with (
            chdir(self.folder),
            patch.object(importer, "ARCHIVE_ROOT", self.archive),
            patch("sys.argv", ["import_invoices.py", "--path", source.name, "--type", "expense"]),
            patch("src.sr_invoice.upload.parse_invoice", return_value=self.parsed_rows(b"", self.number, "")),
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(importer.main(), 0)

        csrf = self.login()
        dashboard = self.client.get("/invoices").get_data(as_text=True)
        url = re.search(r'href="(/invoices/upload/[0-9a-f-]+)"', dashboard)
        assert url is not None
        self.assertEqual(self.client.post(url[1], data={"csrf": csrf, "action": "discard"}).status_code, 303)
        self.assertNotIn(url[1], self.client.get("/invoices").get_data(as_text=True))
        self.assertEqual(list_invoices(self.database), [])
        self.assertEqual(list(self.archive.rglob("*.pdf")), [])
        self.assertEqual(source.read_bytes(), self.number.encode())

    def test_upload_preselects_type_only_when_one_party_matches_host_company(self):
        csrf = self.login()
        parties = [
            ("供应商", "本公司"),
            ("本公司", "客户"),
            ("本公司分公司", "客户"),
            ("本公司", "本公司"),
        ]

        def recognize(pdf, expected_number, category):
            index = int(pdf)
            rows = self.parsed_rows(pdf, f"{index + 1:020}", category)
            for row in rows:
                row[10], row[13] = parties[index]
            return rows

        with (
            patch.dict(environ, {"HOST_COMPANY": " 本公司 "}),
            patch("src.sr_invoice.upload.parse_invoice", side_effect=recognize),
        ):
            review = self.upload(csrf, [(f"{index}.pdf", str(index).encode()) for index in range(4)]).location
            page = self.client.get(review).get_data(as_text=True)
            selects = re.findall(r'<select name="type_\d+" required>(.*?)</select>', page, re.S)
            self.assertEqual(
                [re.findall(r'<option value="([^"]*)"[^>]* selected>', select) for select in selects],
                [["expense"], ["sales"], [""], [""]],
            )
            response = self.confirm(
                csrf, review, (0, "expense", "办公用品"), (1, "expense", "服务费"),
                (2, "sales", "服务费"), (3, "expense", "办公用品"),
            )
        self.assertEqual(response.status_code, 303)
        self.assertTrue((self.archive / "expense" / "2026" / f"服务费_{2:020}.pdf").is_file())
        self.assertTrue((self.archive / "sales" / "2026" / f"服务费_{3:020}.pdf").is_file())

    def test_upload_converts_image_and_skips_duplicate_number_across_formats(self):
        csrf = self.login()
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 4, 4), False)
        pixmap.clear_with(255)
        png = pixmap.tobytes("png")

        def recognize(pdf, expected_number, category):
            self.assertIsNone(expected_number)
            with pymupdf.open(stream=pdf, filetype="pdf") as document:
                self.assertEqual(len(document), 1)
            return self.parsed_rows(pdf, self.number, category)

        with patch("src.sr_invoice.upload.parse_invoice", side_effect=recognize):
            response = self.upload(csrf, [
                ("本地目录/子目录/任意文件名.PNG", png),
                ("本地目录/复制件.png", png),
                ("本地目录/.DS_Store", b"ignored"),
            ])
            self.assertEqual(response.status_code, 303)
            page = self.client.get(response.location).get_data(as_text=True)
            self.assertIn("与本批另一文件重复", page)
            self.assertIn("不支持的文件类型", page)
            self.assertIn("分析失败 1 个文件", page)
            self.assertIn(self.number, page)
            self.assertIn("购买方名称：测试购买方", page)
            self.assertEqual(list_invoices(self.database), [])
            self.assertEqual(list((self.archive / "sales").iterdir()), [])
            duplicate_review = self.upload(csrf, [("改名.png", png)]).location
            conflict_review = self.upload(csrf, [("改名.png", png)]).location
            confirmed = self.confirm(csrf, response.location, (0, "sales", "办公用品"))
            self.assertEqual(confirmed.status_code, 303)
            self.assertIn("导入失败 1 个文件", self.client.get(confirmed.location).get_data(as_text=True))
            archive, = (self.archive / "sales" / "2026").glob("*.pdf")
            original = archive.read_bytes()
            self.assertEqual(archive.name, f"办公用品_{self.number}.pdf")
            duplicate = self.confirm(csrf, duplicate_review, (0, "sales", "办公用品"))
            self.assertEqual(duplicate.status_code, 303)
            summary = self.client.get(duplicate.location).get_data(as_text=True)
            self.assertIn("跳过 1 张已入库发票", summary)
            self.assertIn("导入失败 0 个文件", summary)
            with self.assertLogs("app", level="WARNING"):
                cross_type = self.confirm(csrf, conflict_review, (0, "expense", "办公用品"))
            self.assertEqual(cross_type.status_code, 422)
            self.assertIn("不能重复归类", cross_type.get_data(as_text=True))

        record, = list_invoices(self.database)
        self.assertEqual((record["number"], record["invoice_type"]), (self.number, "sales"))
        self.assertEqual(list((self.archive / "sales").rglob("*.pdf")), [archive])
        self.assertEqual(list((self.archive / "expense").rglob("*.pdf")), [])
        self.assertEqual(list((self.folder / "sales").glob("*.pdf")), [])
        self.assertEqual(archive.read_bytes(), original)
        with patch("src.sr_invoice.import_invoices.parse_invoice") as parse:
            self.assertEqual(self.client.post("/import", data={"csrf": csrf}).status_code, 303)
            parse.assert_not_called()
        upload, duplicate, conflict, scan = self.import_logs()
        self.assertEqual([(entry["original_filename"], entry["archive_filename"], entry["status"])
                          for entry in upload["files"]], [
            ("本地目录/子目录/任意文件名.PNG", archive.name, "imported"),
            ("本地目录/复制件.png", None, "skipped"),
            ("本地目录/.DS_Store", None, "rejected"),
        ])
        self.assertEqual(duplicate["files"][0]["status"], "skipped")
        self.assertEqual(conflict["files"][0]["status"], "rejected")
        self.assertEqual((scan["operation"], scan["files"][0]["archive_filename"], scan["files"][0]["status"]),
                         ("scan", archive.name, "skipped"))

    def test_folder_analysis_uses_configured_formats_and_omits_existing_invoices_from_review(self):
        with patch.dict(environ, {"ALLOWED_IMPORTED_FILES": " PDF, .PnG, pdf "}):
            app = create_app(self.database, self.folder, "test-password", selection_cache=self.selection_cache)
        self.client = app.test_client()
        csrf = self.login()
        dashboard = self.client.get("/invoices").get_data(as_text=True)
        self.assertIn('accept=".pdf,.png"', dashboard)
        self.assertIn('action="/invoices/upload?source=folder"', dashboard)
        with connect(self.database) as db:
            insert_invoice(db, self.parsed_rows(b"", self.number, "餐费"), "sales")
        other = "00000000000000000002"
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 4, 4), False)
        pixmap.clear_with(255)
        png = pixmap.tobytes("png")

        def recognize(pdf, _, category):
            number = self.number if pdf.startswith(b"%PDF") else pdf.decode()
            return self.parsed_rows(pdf, number, category)

        with patch("src.sr_invoice.upload.parse_invoice", side_effect=recognize) as parse:
            response = self.upload(csrf, [
                ("folder/renamed.PNG", png),
                ("folder/nested/new.PdF", other.encode()),
                ("folder/disabled.JPEG", b"not an invoice"),
                ("folder/.DS_Store", b"ignored"),
            ], folder=True)
            self.assertEqual(parse.call_count, 2)
        page = self.client.get(response.location).get_data(as_text=True)
        self.assertIn("已跳过 1 个发票号码已入库的文件", page)
        self.assertIn("folder/nested/new.PdF", page)
        for hidden in ("renamed.PNG", "disabled.JPEG", ".DS_Store", 'name="type_0"'):
            self.assertNotIn(hidden, page)
        self.assertEqual(self.confirm(csrf, response.location, (1, "expense", "餐费")).status_code, 303)
        log, = self.import_logs()
        self.assertEqual([(entry["invoice_number"], entry["status"], entry["reason"]) for entry in log["files"]],
                         [(self.number, "skipped", "duplicate_invoice"), (other, "imported", None)])

        with patch("src.sr_invoice.upload.parse_invoice", side_effect=recognize):
            duplicate = self.upload(csrf, [("renamed.PDF", self.number.encode())])
        self.assertEqual(duplicate.location, "/invoices")
        self.assertIn("没有需要确认的发票", self.client.get("/invoices").get_data(as_text=True))
        self.assertEqual(list((self.archive / ".pending").iterdir()), [])
        self.assertEqual(len(self.import_logs()), 1)

        with patch("src.sr_invoice.upload.parse_invoice") as parse:
            disabled = self.upload(csrf, [("disabled.JPEG", b"not an invoice")])
        parse.assert_not_called()
        self.assertIn("不支持的文件类型", self.client.get(disabled.location).get_data(as_text=True))

    def test_upload_does_not_overwrite_existing_archive_or_partially_import_batch(self):
        csrf = self.login()
        existing = self.archive / "expense" / "2026" / f"餐费_{self.number}.pdf"
        existing.parent.mkdir()
        existing.write_bytes(self.number.encode())
        other_number = "00000000000000000002"

        def recognize(pdf, expected_number, category):
            return self.parsed_rows(pdf, pdf.decode(), category)

        with patch("src.sr_invoice.upload.parse_invoice", side_effect=recognize), self.assertLogs("app"):
            response = self.upload(csrf, [
                ("新发票.pdf", other_number.encode()), ("已归档.pdf", self.number.encode()),
            ])
            response = self.confirm(csrf, response.location, (0, "sales", "办公用品"), (1, "sales", "办公用品"))
        self.assertEqual(response.status_code, 422)
        self.assertIn("已有归档但尚未入库", response.get_data(as_text=True))
        self.assertEqual(existing.read_bytes(), self.number.encode())
        self.assertEqual(list((self.archive / "sales").iterdir()), [])
        self.assertEqual(list_invoices(self.database), [])

    def test_review_requires_per_invoice_classification_and_allows_other_valid_files(self):
        csrf = self.login()
        other = "00000000000000000002"

        def recognize(pdf, expected_number, category):
            if pdf == b"bad":
                raise ValueError("不能识别票面")
            return self.parsed_rows(pdf, pdf.decode(), category)

        with patch("src.sr_invoice.upload.parse_invoice", side_effect=recognize):
            preview = self.upload(csrf, [
                ("a.pdf", self.number.encode()), ("bad.pdf", b"bad"), ("b.pdf", other.encode()),
            ]).location
        page = self.client.get(preview).get_data(as_text=True)
        self.assertIn("不能识别票面", page)
        self.assertNotIn('name="type_1"', page)
        with self.assertLogs("app", level="WARNING"):
            invalid = self.confirm(csrf, preview, (0, "expense", "餐费"), (2, "sales", "../无效"))
        self.assertEqual(invalid.status_code, 422)
        self.assertIn('value="餐费"', invalid.get_data(as_text=True))
        self.assertEqual(list_invoices(self.database), [])
        saved = self.confirm(csrf, preview, (0, "expense", "餐费"), (2, "sales", "服务费"))
        self.assertEqual(saved.location, "/invoices")
        self.assertEqual({(row["invoice_type"], row["category"]) for row in list_invoices(self.database)},
                         {("expense", "餐费"), ("sales", "服务费")})
        self.assertTrue((self.archive / "expense" / "2026" / f"餐费_{self.number}.pdf").is_file())
        self.assertTrue((self.archive / "sales" / "2026" / f"服务费_{other}.pdf").is_file())
        self.assertEqual(list((self.archive / ".pending").iterdir()), [])

    def test_draft_is_bound_to_creating_session_and_can_be_cancelled(self):
        csrf = self.login()
        rows = self.parsed_rows(None, self.number, "")
        with patch("src.sr_invoice.upload.parse_invoice", return_value=rows):
            preview = self.upload(csrf, [("single.pdf", b"data")]).location
        original_client = self.client
        self.client = self.app.test_client()
        self.login()
        with self.assertLogs("app", level="WARNING"):
            self.assertEqual(self.client.get(preview).status_code, 404)
        cancelled = original_client.post(preview, data={"csrf": csrf, "action": "discard"})
        self.assertEqual(cancelled.location, "/invoices")
        self.assertEqual(list((self.archive / ".pending").iterdir()), [])
        self.assertEqual(list_invoices(self.database), [])

    def test_upload_requires_login_and_csrf_and_rejects_oversized_requests(self):
        files = [("invoice.pdf", b"data")]
        self.assertEqual(self.upload("", files).location, "/login")
        csrf = self.login()
        self.assertEqual(self.upload("", files).status_code, 400)
        with patch("app.MAX_UPLOAD_SIZE", 512), self.assertLogs("app", level="WARNING"):
            response = self.upload(csrf, [("invoice.pdf", b"x" * 1024)])
        self.assertEqual(response.status_code, 413)
        self.assertIn("上传超出限制", response.get_data(as_text=True))
        self.assertEqual(list_invoices(self.database), [])

    def test_upload_rolls_back_database_and_archive_on_write_failure(self):
        csrf = self.login()
        other_number = "00000000000000000002"

        def recognize(pdf, expected_number, category):
            return self.parsed_rows(pdf, pdf.decode(), category)

        def publish(source, destination):
            if other_number in destination.name:
                raise OSError("simulated archive failure")
            link(source, destination)

        with (
            patch("src.sr_invoice.upload.parse_invoice", side_effect=recognize),
            patch("src.sr_invoice.upload.link", side_effect=publish),
            self.assertLogs("app", level="ERROR"),
        ):
            response = self.upload(csrf, [("a.pdf", self.number.encode()), ("b.pdf", other_number.encode())])
            response = self.confirm(csrf, response.location, (0, "sales", "办公用品"), (1, "sales", "办公用品"))
        self.assertEqual(response.status_code, 500)
        self.assertEqual(list((self.archive / "sales").rglob("*.pdf")), [])
        self.assertEqual(list_invoices(self.database), [])
        log, = self.import_logs()
        self.assertEqual(log["status"], "failed")
        self.assertIn("simulated archive failure", log["error"]["message"])
        self.assertEqual([(entry["status"], entry["archive_filename"]) for entry in log["files"]],
                         [("not_imported", None), ("rejected", None)])

    def test_log_io_failure_does_not_hide_whether_import_committed(self):
        csrf = self.login()
        with patch("src.sr_invoice.upload.parse_invoice", return_value=self.parsed_rows(b"", self.number, "")):
            preview = self.upload(csrf, [("original.pdf", b"pdf")]).location

        self.logs.touch()
        with self.assertLogs("app", level="ERROR"):
            blocked = self.confirm(csrf, preview, (0, "sales", "办公用品"))
        self.assertEqual(blocked.status_code, 500)
        self.assertEqual(list_invoices(self.database), [])
        self.assertEqual(list((self.archive / "sales").iterdir()), [])
        self.logs.unlink()

        def publish(source, destination):
            if destination.parent == self.logs:
                raise OSError("simulated log publication failure")
            return replace(source, destination)

        with patch.object(importer.os, "replace", side_effect=publish), self.assertLogs("app", level="ERROR"):
            committed = self.confirm(csrf, preview, (0, "sales", "办公用品"))
        self.assertEqual(committed.status_code, 303)
        page = self.client.get(committed.location).get_data(as_text=True)
        self.assertIn("导入已完成，但日志未能保存", page)
        self.assertEqual(len(list_invoices(self.database)), 1)
        self.assertEqual(list((self.archive / ".pending").iterdir()), [])
