from contextlib import closing
from datetime import date
from html import unescape
from io import BytesIO
import json
from os import environ
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit
from zipfile import ZipFile

from PIL import Image

from app import create_app
from src.sr_equipment.equipment_db import (
    REPAIR_ORDER_SCHEMA,
    EquipmentError,
    find_plan, initialize, list_devices, list_inspections, list_plan_items, list_plans, list_repairs, list_vehicles,
)
from src.sr_equipment.import_templates import import_device_list
from src.sr_equipment.voucher_ocr import VoucherResult


def image_bytes(fmt, mode="RGB"):
    stream = BytesIO()
    Image.new(mode, (40, 30), (200, 10, 10, 128) if mode == "RGBA" else (200, 10, 10)).save(stream, fmt)
    stream.seek(0)
    return stream


class EquipmentAppTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(environ, {"HOST_COMPANY": ""}))
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for kind in ("expense", "sales"):
            (self.root / "invoice" / kind).mkdir(parents=True)
        self.database = self.root / "data" / "equipment.sqlite3"
        app = create_app(
            self.root / "data" / "invoices.sqlite3", self.root / "invoice", "test-password",
            selection_cache=self.root / "cache" / "invoice_selection.json", equipment_database=self.database,
        )
        self.client = app.test_client()

    def login(self):
        page = self.client.get("/login").get_data(as_text=True)
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        self.client.post("/login", data={"username": "admin", "password": "test-password", "csrf": csrf})
        with self.client.session_transaction() as session:
            self.csrf = session["csrf"]

    def post(self, path, **data):
        return self.client.post(path, data={"csrf": self.csrf, **data})

    def test_requires_login_and_portal_links_module(self):
        response = self.client.get("/equipment")
        self.assertEqual((response.status_code, response.location), (303, "/login"))
        self.login()
        portal = self.client.get("/").get_data(as_text=True)
        self.assertIn('href="/equipment"', portal)
        self.assertIn("设备管理", portal)

    def test_registers_device_and_rejects_duplicates(self):
        self.login()
        created = self.post("/equipment/devices/new", serial_no="SN-1", model="LD2208", status="在用", installed_on="2023.8.1")
        self.assertEqual(created.status_code, 303)
        duplicate = self.post("/equipment/devices/new", serial_no="SN-1", status="在用")
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("设备序列号 SN-1 已存在", duplicate.get_data(as_text=True))
        [device] = list_devices(self.database)
        self.assertEqual(device["installed_on"], "2023-08-01")

    def test_device_category_and_detail_fields(self):
        self.login()
        new_path = "/equipment/devices/new"
        form = self.client.get(new_path).get_data(as_text=True)
        self.assertIn('<select name="device_category"><option selected>车载设备</option><option>非车载设备</option>', form)
        data = {
            "serial_no": "SN-2", "vehicle_type": "牵引车", "department": "作业部", "contact": "联系人甲", "phone": "01234",
        }
        invalid = self.post(new_path, **data, device_category="未知类别")
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("设备类别无效", invalid.get_data(as_text=True))
        self.assertEqual(list_devices(self.database), [])
        created = self.post(new_path, **data)
        self.assertEqual(created.status_code, 303)
        detail_path = created.location
        detail = self.client.get(detail_path).get_data(as_text=True)
        self.assertIn("<h2>设备信息</h2>", detail)
        self.assertNotIn("<h2>设备台账</h2>", detail)
        self.assertIn("<dt>设备类别</dt><dd>车载设备</dd>", detail)
        labels = re.findall(r"<dt>([^<]+)</dt>", detail)
        self.assertEqual(labels[3:6], ["使用状态", "车牌号", "首次安装日期"])
        self.assertIn("网络模式", labels)
        self.assertNotIn("内网/外网", labels)
        for label in ("联系人", "联系电话", "车辆类型", "设备使用部门"):
            self.assertNotIn(f"<dt>{label}</dt>", detail)
        self.assertIn('<td colspan="6" class="muted">暂无维修工单。', detail)

        edit_path = f"{detail_path}/edit"
        self.assertEqual(self.post(edit_path, **data, device_category="非车载设备").status_code, 303)
        edit = self.client.get(edit_path).get_data(as_text=True)
        self.assertIn('<option selected>非车载设备</option>', edit)
        detail = self.client.get(detail_path).get_data(as_text=True)
        self.assertIn("<dt>设备类别</dt><dd>非车载设备</dd>", detail)
        listing = self.client.get("/equipment").get_data(as_text=True)
        self.assertIn('<th scope="col">设备类别</th>', listing)
        self.assertIn("<td>非车载设备</td>", listing)

    def test_device_list_filters_before_pagination_and_returns_to_original_page(self):
        self.login()
        new_path = "/equipment/devices/new"
        filters = {
            "q": "MATCH", "device_category": "非车载设备", "device_type": "手持终端", "department": "作业部", "status": "在用",
        }
        attributes = {key: value for key, value in filters.items() if key != "q"}
        for index in range(1, 22):
            self.assertEqual(self.post(new_path, serial_no=f"MATCH-{index:02d}", **attributes).status_code, 303)
        for serial, override in (
            ("MATCH-CATEGORY", {"device_category": "车载设备"}),
            ("MATCH-TYPE", {"device_type": "平板"}),
            ("MATCH-DEPARTMENT", {"department": "其他部门"}),
            ("MATCH-STATUS", {"status": "备用"}),
            ("OTHER", {}),
        ):
            self.assertEqual(self.post(new_path, serial_no=serial, **(attributes | override)).status_code, 303)

        default_page = self.client.get("/equipment", query_string=filters).get_data(as_text=True)
        self.assertIn("显示第 1–20 台，共 21 台设备", default_page)
        self.assertNotIn(">MATCH-21</a>", default_page)

        params = {**filters, "page_size": "10"}
        first_page = self.client.get("/equipment", query_string=params).get_data(as_text=True)
        self.assertIn("<option selected>非车载设备</option>", first_page)
        self.assertIn("<option selected>手持终端</option>", first_page)
        self.assertIn('<option value="10" selected>', first_page)
        self.assertNotIn('rel="prev"', first_page)
        next_url = unescape(re.search(r'rel="next" href="([^"]+)"', first_page)[1])
        self.assertEqual(
            parse_qs(urlsplit(next_url).query), {key: [value] for key, value in (params | {"page": "2"}).items()},
        )
        second_page = self.client.get(next_url).get_data(as_text=True)
        self.assertIn("显示第 11–20 台，共 21 台设备", second_page)
        self.assertIn("第 2 页，共 3 页", second_page)
        self.assertEqual(re.findall(r">(MATCH-\d+)</a>", second_page), [f"MATCH-{i:02d}" for i in range(11, 21)])
        prev_url = unescape(re.search(r'rel="prev" href="([^"]+)"', second_page)[1])
        self.assertEqual(self.client.get(prev_url).get_data(as_text=True), first_page)

        detail_url = unescape(re.search(r'<a href="([^"]+)">MATCH-11</a>', second_page)[1])
        detail = self.client.get(detail_url).get_data(as_text=True)
        return_url = unescape(re.search(r'<a class="secondary" href="([^"]+)">返回设备列表</a>', detail)[1])
        self.assertEqual(urlsplit(return_url).path, "/equipment")
        self.assertEqual(parse_qs(urlsplit(return_url).query), parse_qs(urlsplit(next_url).query))
        self.assertEqual(self.client.get(return_url).get_data(as_text=True), second_page)
        direct_detail = self.client.get(urlsplit(detail_url).path).get_data(as_text=True)
        self.assertIn('href="/equipment">返回设备列表</a>', direct_detail)

        last = self.client.get("/equipment", query_string={**params, "page": "999"}).get_data(as_text=True)
        self.assertIn("显示第 21–21 台，共 21 台设备", last)
        self.assertIn(">MATCH-21</a>", last)
        self.assertNotIn('rel="next"', last)

    def test_device_list_handles_empty_results_and_invalid_pagination(self):
        self.login()
        empty = self.client.get("/equipment", query_string={"device_type": "不存在", "page": "2"})
        self.assertEqual(empty.status_code, 200)
        self.assertIn("共 0 台设备", empty.get_data(as_text=True))
        self.assertNotIn('aria-label="设备列表分页"', empty.get_data(as_text=True))
        for query, message in (
            ("page=0", "设备列表页码无效"),
            ("page=abc", "设备列表页码无效"),
            ("page_size=11", "设备列表每页条数无效"),
            ("device_category=unknown", "设备类别筛选无效"),
        ):
            with self.subTest(query=query):
                response = self.client.get(f"/equipment?{query}")
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.get_data(as_text=True))

    def test_device_receipt_date_is_displayed_and_editable(self):
        self.login()
        new_path = "/equipment/devices/new"
        created = self.post(new_path, serial_no="D1", installed_on="2024-09-01", received_on="2024.8.13")
        self.assertEqual(created.status_code, 303)
        path = created.location
        detail = self.client.get(path).get_data(as_text=True)
        self.assertIn("<dt>签收日期</dt><dd>2024-08-13</dd>", detail)
        self.assertIn("<dt>首次安装日期</dt><dd>2024-09-01</dd>", detail)
        listing = self.client.get("/equipment").get_data(as_text=True)
        self.assertIn('<th scope="col">签收日期</th>', listing)
        self.assertIn("<td>2024-08-13</td>", listing)
        edit_path = f"{path}/edit"
        form = self.client.get(edit_path).get_data(as_text=True)
        self.assertIn('签收日期<input type="date" name="received_on" value="2024-08-13">', form)

        invalid = self.post(edit_path, serial_no="D1", received_on="2025-02-29")
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("签收日期格式无效", invalid.get_data(as_text=True))
        self.assertEqual(list_devices(self.database)[0]["received_on"], "2024-08-13")
        self.assertEqual(self.post(edit_path, serial_no="D1", received_on="").status_code, 303)
        self.assertIn("<dt>签收日期</dt><dd>—</dd>", self.client.get(path).get_data(as_text=True))

    def test_device_edit_uses_configured_types_and_active_vehicles(self):
        self.login()
        created = self.post(
            "/equipment/devices/new", serial_no="D1", device_type="原设备类型", plate_no="OLD",
            vehicle_type="牵引车", department="原部门", contact="原联系人", phone="0123",
        )
        path = f"{created.location}/edit"
        self.post("/equipment/vehicles/new", plate_no="ACTIVE", department="作业部")
        self.post("/equipment/vehicles/new", plate_no="OLD", department="停用部门", in_service="否")
        self.post("/equipment/vehicles/new", plate_no="INACTIVE", department="停用部门", in_service="否")

        cache = self.root / "cache" / "equipment_selection.json"
        self.client.get(path)
        selection = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(selection["device_type"], ["原设备类型"])
        selection["device_type"] = ["配置设备类型"]
        cache.write_text(json.dumps(selection, ensure_ascii=False), encoding="utf-8")
        response = self.client.get(path)
        self.assertIn("script-src 'self';", response.headers["Content-Security-Policy"])
        form = response.get_data(as_text=True)
        self.assertRegex(
            form,
            r'<button type="submit" class="primary">保存</button>\s*'
            r'<button type="reset" class="secondary">重置</button>\s*'
            rf'<a class="secondary" href="{created.location}">取消</a>',
        )
        self.assertIn('<select name="device_type">', form)
        self.assertIn("<option>配置设备类型</option>", form)
        self.assertIn('<option value="原设备类型" selected>', form)
        self.assertIn('data-plate="ACTIVE" data-department="作业部"><span>ACTIVE</span><span class="muted">作业部</span>', form)
        for option in ("OLD", "INACTIVE"):
            self.assertNotIn(f'data-plate="{option}"', form)
        self.assertIn('value="OLD" placeholder="请选择车辆" readonly', form)
        self.assertIn('id="device-department" value="原部门" readonly', form)
        self.assertIn("网络模式", form)
        for field in ("vehicle_type", "contact", "phone", "department"):
            self.assertNotIn(f'name="{field}"', form)

        preserved = self.post(path, serial_no="D1", device_type="原设备类型", plate_no="OLD", department="伪造部门")
        self.assertEqual(preserved.status_code, 303)
        device = list_devices(self.database)[0]
        self.assertEqual((device["plate_no"], device["department"]), ("OLD", "原部门"))
        self.assertEqual(device["vehicle_type"], "牵引车")
        invalid = self.post(path, serial_no="D1", device_type="配置设备类型", plate_no="INACTIVE")
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("请选择在用车辆", invalid.get_data(as_text=True))
        self.assertEqual(self.post(path, serial_no="D1", device_type="任意类型", plate_no="ACTIVE").status_code, 400)
        saved = self.post(
            path, serial_no="D1", device_type="配置设备类型", plate_no="active",
            vehicle_type="伪造车辆类型", department="伪造部门", contact="伪造联系人", phone="9999",
        )
        self.assertEqual(saved.status_code, 303)
        device = list_devices(self.database)[0]
        self.assertEqual((device["device_type"], device["plate_no"], device["department"]), ("配置设备类型", "ACTIVE", "作业部"))
        self.assertEqual((device["contact"], device["phone"]), ("原联系人", "0123"))
        self.assertEqual(device["vehicle_type"], "牵引车")
        self.assertEqual(self.post(path, serial_no="D1", device_type="配置设备类型", plate_no="").status_code, 303)
        device = list_devices(self.database)[0]
        self.assertEqual((device["plate_no"], device["department"]), ("", ""))

    def test_device_remark_is_last_and_legacy_traffic_cost_center_is_not_used(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("ALTER TABLE devices ADD COLUMN cost_center_traffic TEXT NOT NULL DEFAULT ''")
            connection.execute(
                "INSERT INTO devices (serial_no, cost_center_traffic, created_at, updated_at) "
                "VALUES ('LEGACY', '原流量成本', '2024-01-01', '2024-01-01')"
            )
        self.login()
        [device] = list_devices(self.database)
        path = f"/equipment/devices/{device['id']}"
        remark = "第一行\n\n第二行 <待确认>"
        saved = self.post(f"{path}/edit", serial_no="LEGACY", remark=remark, cost_center_traffic="不应写入")
        self.assertEqual(saved.status_code, 303)
        detail = self.client.get(path).get_data(as_text=True)
        self.assertNotIn("成本中心（流量费）", detail)
        self.assertNotIn("原流量成本", detail)
        self.assertRegex(
            detail,
            r'<div class="device-remark"><dt>备注</dt><dd>第一行\n\n第二行 &lt;待确认&gt;</dd></div>\s*</dl>',
        )
        for form_path in ("/equipment/devices/new", f"{path}/edit"):
            form = self.client.get(form_path).get_data(as_text=True)
            self.assertNotIn('name="cost_center_traffic"', form)
        [updated] = list_devices(self.database)
        self.assertEqual(updated["cost_center_traffic"], "原流量成本")

    def test_migrates_existing_devices_to_vehicle_mounted_category(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("ALTER TABLE devices DROP COLUMN device_category")
            connection.execute(
                "INSERT INTO devices (serial_no, created_at, updated_at) VALUES ('LEGACY', '2024-01-01', '2024-01-01')"
            )
        initialize(self.database)
        [device] = list_devices(self.database)
        self.assertEqual((device["serial_no"], device["device_category"]), ("LEGACY", "车载设备"))
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE devices SET device_category = '非车载设备'")
        initialize(self.database)
        self.assertEqual(list_devices(self.database)[0]["device_category"], "非车载设备")

    def test_migrates_existing_devices_without_inferring_receipt_date(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("ALTER TABLE devices DROP COLUMN received_on")
            connection.execute(
                "INSERT INTO devices (serial_no, installed_on, created_at, updated_at) "
                "VALUES ('LEGACY', '2024-02-01', '2024-01-01', '2024-01-01')"
            )
        initialize(self.database)
        [device] = list_devices(self.database)
        self.assertEqual((device["installed_on"], device["received_on"]), ("2024-02-01", ""))

    def test_repair_order_lifecycle_workbook_and_signed_archive(self):
        self.login()
        self.post("/equipment/devices/new", serial_no="HP1", model="P80", device_type="工业平板", plate_no="民航沪1")
        self.post("/equipment/vehicles/new", plate_no="民航沪2", department="短驳组")
        [device] = list_devices(self.database)
        form = self.client.get(f"/equipment/repairs/new?device_id={device['id']}").get_data(as_text=True)
        self.assertIn(f'value="{device["id"]}" selected', form)
        self.assertIn('故障描述<textarea name="fault"', form)
        self.assertIn('报修日期<input type="date" name="reported_on"', form)
        self.assertIn('接修日期<input type="date" name="accepted_on"', form)
        self.assertIn('id="repair-plate" name="plate_no"', form)
        self.assertIn('data-plate="民航沪2"><span>民航沪2</span><span class="muted">短驳组</span>', form)
        self.assertNotIn("创建后自动导出", form)
        edit_actions = r'<button type="submit" class="primary">保存</button>\s*<button type="reset" class="secondary">重置</button>\s*<a class="secondary" href="/equipment/repairs">取消</a>'
        self.assertRegex(form, edit_actions)
        self.assertNotIn("创建工单时设备状态会改为", form)
        order = {
            "device_id": device["id"], "customer": "", "new_customer": "PACTL 短驳组", "reporter": "王五", "reporter_phone": "00123",
            "reported_on": "2024.8.1", "accepted_on": "2024-08-01", "warranty": "否",
            "plate_no": "手填沪A3", "fault": "摄像头打开黑屏，无法正常工作",
        }
        invalid = self.post("/equipment/repairs/new", **dict(order, fault=""))
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("请填写故障描述", invalid.get_data(as_text=True))
        for field in ("status", "completed_on", "action"):
            self.assertNotIn(f'name="{field}"', form)
            self.assertNotIn(f'name="{field}"', invalid.get_data(as_text=True))
        created = self.post("/equipment/repairs/new", **order)
        self.assertEqual(created.status_code, 303)
        [repair] = list_repairs(self.database)
        self.assertEqual((repair["order_no"], repair["status"]), ("WX20240801-01", "待接修"))
        self.assertEqual(list_devices(self.database)[0]["status"], "维修中")
        self.assertEqual(repair["customer"], "PACTL 短驳组")
        self.assertEqual(repair["plate_no"], "手填沪A3")
        selection = json.loads((self.root / "cache" / "equipment_selection.json").read_text(encoding="utf-8"))
        self.assertEqual(selection["customer"], ["PACTL 短驳组"])

        path = f"/equipment/repairs/{repair['id']}"
        self.assertEqual(created.location, "/equipment/repairs")
        listing = self.client.get(created.location).get_data(as_text=True)
        self.assertIn('href="/equipment/repairs/new">新建维修工单</a>', listing)
        device_page = self.client.get(f"/equipment/devices/{device['id']}").get_data(as_text=True)
        self.assertIn(f'href="/equipment/repairs/new?device_id={device["id"]}">新建维修工单</a>', device_page)
        repair_table = device_page.split('id="repairs"', 1)[1].split("</section>", 1)[0]
        self.assertEqual(
            re.findall(r'<th scope="col">([^<]+)</th>', repair_table),
            ["工单号", "报修日期", "故障描述", "维修记录", "修复状态", "签收日期"],
        )
        self.assertIn("<td>待接修</td><td>—</td>", repair_table)
        self.assertNotIn("http-equiv", listing)
        self.assertIn(f'<a href="{path}">{repair["order_no"]}</a>', listing)
        self.assertEqual(
            re.findall(r'<th scope="col">([^<]+)</th>', listing),
            ["工单号", "报修日期", "客户名称", "修复状态", "签收日期", "签字件", "操作"],
        )
        preview = re.search(
            r'<tr class="record-details-row">\s*<td colspan="7">\s*<details class="record-details">(.*?)</details>',
            listing, re.S,
        )
        self.assertIsNotNone(preview)
        for label, value in (
            ("设备序列号", "HP1"), ("车牌号", "手填沪A3"), ("报修人", "王五"),
            ("联系电话", order["reporter_phone"]), ("故障描述", order["fault"]),
        ):
            self.assertRegex(preview[1], rf'<dt>{label}</dt><dd>(?:<a [^>]+>)?{re.escape(value)}')
        detail = self.client.get(path).get_data(as_text=True)
        self.assertIn("<dt>报修日期</dt><dd>2024-08-01</dd>", detail)
        self.assertIn("<dt>接修日期</dt><dd>2024-08-01</dd>", detail)
        self.assertRegex(detail, edit_actions)
        for extension, label in (("xlsx", "Excel"), ("pdf", "PDF")):
            self.assertRegex(detail, rf'<section id="repair">(?:(?!</section>)[\s\S])*href="{path}/form\.{extension}">导出 {label}')
        self.assertNotIn("按已保存的工单信息生成", detail)
        self.assertIn("script-src 'self';", self.client.get(path).headers["Content-Security-Policy"])
        self.assertIn('<h2>维修记录</h2>', detail)
        for field in ("status", "completed_on", "action"):
            self.assertIn(f'name="{field}"', detail)
        self.assertIn("<dd>PACTL 短驳组</dd>", detail)
        for field in ("device_id", "plate_no", "customer", "reporter", "reporter_phone", "reported_on", "accepted_on", "warranty", "fault"):
            self.assertNotIn(f'name="{field}"', detail)
        self.assertIn('<option selected>否</option>', detail)
        for field in ("sent_on", "completed_on"):
            self.assertRegex(detail, rf'<label data-factory-date hidden>[^<]+<input type="date" name="{field}" value="" disabled>')
        self.assertNotIn('id="signoff"', detail)
        self.assertNotIn("导入签字工单", detail)
        self.assertEqual(self.post(f"{path}/archive").status_code, 400)
        self.post(path, status="待接修", factory_repair="否")
        self.assertNotIn('id="signoff"', self.client.get(path).get_data(as_text=True))
        closed = dict(status="已修复", action="返厂更换摄像头", factory_repair="是", sent_on="2024-08-03")
        self.assertIn("请填写返回日期", self.post(path, **closed).get_data(as_text=True))
        self.assertIn("返回日期不能早于送修日期", self.post(path, **closed, completed_on="2024-08-02").get_data(as_text=True))
        self.assertEqual(self.post(path, **closed, completed_on="2024-08-10", signer="提前签收").status_code, 400)
        first_save = self.post(path, **closed, completed_on="2024-08-10", plate_no="修改车牌", fault="修改故障", reported_on="2030-01-01")
        self.assertEqual((first_save.status_code, first_save.location), (303, "/equipment/repairs"))
        [updated] = list_repairs(self.database, status="已修复", q="手填沪A3")
        self.assertEqual((updated["plate_no"], updated["fault"], updated["reported_on"]), ("手填沪A3", order["fault"], "2024-08-01"))
        self.assertEqual(list_repairs(self.database, status="已修复")[0]["action"], "返厂更换摄像头")
        self.assertEqual(list_devices(self.database)[0]["status"], "在用")
        self.assertIn(f'href="{path}"', self.client.get(first_save.location).get_data(as_text=True))
        updated_page = self.client.get(path).get_data(as_text=True)
        self.assertRegex(updated_page, edit_actions)
        self.assertIn('id="signoff">签收记录', updated_page)
        for field in ("status", "factory_repair", "sent_on", "completed_on", "action"):
            self.assertNotIn(f'name="{field}"', updated_page)
        for label, value in (("修复状态", "已修复"), ("是否返厂", "是"), ("送修日期", "2024-08-03"),
                             ("返回日期", "2024-08-10"), ("维修说明", "返厂更换摄像头")):
            self.assertIn(f"<dt>{label}</dt><dd>{value}</dd>", updated_page)
        self.assertIn("导入签字工单并识别", updated_page)
        rejected = self.post(path, status="维修中", action="修改记录", signer="不应保存")
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("维修记录已保存，不能修改", rejected.get_data(as_text=True))
        [unchanged] = list_repairs(self.database)
        self.assertEqual((unchanged["status"], unchanged["action"], unchanged["signer"]), ("已修复", "返厂更换摄像头", ""))
        self.assertEqual(self.post(path).status_code, 303)
        self.assertIn("导入签字工单并识别", self.client.get(path).get_data(as_text=True))

        workbook = self.client.get(f"{path}/form.xlsx")
        self.assertEqual(workbook.status_code, 200)
        self.assertIn(quote("硬件维修服务单_20240801.xlsx"), workbook.headers["Content-Disposition"])
        with ZipFile(BytesIO(workbook.data)) as archive:
            self.assertIn(b'formatCode="yyyy/mm/dd"', archive.read("xl/styles.xml"))
            self.assertIn(b'<col min="3" max="3" width="11"', archive.read("xl/worksheets/sheet1.xml"))
            sheet = archive.read("xl/worksheets/sheet1.xml").decode()
            checked = [archive.read(f"xl/ctrlProps/ctrlProp{index}.xml").count(b'checked="Checked"') for index in range(1, 7)]
        for text in ("PACTL 短驳组", "王五 / 00123", "摄像头打开黑屏", "返厂更换摄像头", "WX20240801-01", "手填沪A3", "是否返厂："):
            self.assertIn(text, sheet)
        self.assertNotIn("送修日期", sheet)
        self.assertNotIn("返回日期", sheet)
        self.assertNotRegex(sheet, r'<c r="(?:C23|H23)"[^>]*><v>')
        self.assertEqual(checked, [0, 0, 0, 0, 0, 1])
        with patch("src.sr_equipment.views.xlsx_to_pdf", return_value=b"%PDF-1.4 form") as convert:
            exported = self.client.get(f"{path}/form.pdf")
        self.assertEqual((exported.mimetype, exported.data), ("application/pdf", b"%PDF-1.4 form"))
        self.assertIn(quote("硬件维修服务单_20240801.pdf"), exported.headers["Content-Disposition"])
        self.assertTrue(convert.call_args.args[0].startswith(b"PK"))
        with patch("src.sr_equipment.views.xlsx_to_pdf", side_effect=EquipmentError("Excel 转换 PDF 失败")):
            self.assertIn("Excel 转换 PDF 失败", self.client.get(f"{path}/form.pdf", follow_redirects=True).get_data(as_text=True))

        archive_root = self.root / "data" / "equipment" / "repairs"
        recognized = VoucherResult(
            values={"works_normally": "否", "has_issue": "有", "remaining_issue": "偶发重启", "signed_on": "2024-09-11"},
            order_no="WX20240801-01", serial_no="HP9", notes=[],
        )
        with patch("src.sr_equipment.views.recognize_voucher", return_value=recognized) as recognize:
            uploaded = self.client.post(f"{path}/archive", data={"csrf": self.csrf, "archive": (BytesIO(b"%PDF-1.4 signed"), "scan.pdf")})
        self.assertEqual(recognize.call_args.kwargs["earliest"], "2024-08-01")
        self.assertEqual(uploaded.location, f"{path}#signoff")
        self.assertEqual([file.name for file in archive_root.iterdir()], ["repairs_voucher_20240911.pdf"])
        review = self.client.get(path).get_data(as_text=True)
        archive_link = f'href="{path}/archive" target="_blank" rel="noopener"'
        self.assertIn(archive_link, review)
        with self.client.get(f"{path}/archive") as scan:
            self.assertEqual((scan.status_code, scan.mimetype), (200, "application/pdf"))
            self.assertEqual(scan.headers["Content-Disposition"], "inline; filename=repairs_voucher_20240911.pdf")
            self.assertEqual(scan.data, b"%PDF-1.4 signed")
        self.assertIn("已从签字工单识别：设备是否正常使用、是否有遗留问题、遗留问题、签收日期", review)
        self.assertIn('value="偶发重启"', review)
        self.assertIn('value="2024-09-11"', review)
        self.assertIn("与本工单设备 HP1 不一致", review)
        self.assertEqual(list_repairs(self.database)[0]["works_normally"], "")
        self.assertNotIn("偶发重启", self.client.get(path).get_data(as_text=True))

        with patch("src.sr_equipment.views.recognize_voucher", return_value=VoucherResult({}, "", "", ["未识别到签收记录，请人工填写。"])):
            self.client.post(f"{path}/archive", data={"csrf": self.csrf, "archive": (image_bytes("PNG"), "scan.png")})
            self.assertIn("未识别到签收记录", self.client.get(path).get_data(as_text=True))
            self.post(f"{path}/archive/recognize")
        today = date.today().strftime("%Y%m%d")
        self.assertEqual([file.name for file in archive_root.iterdir()], [f"repairs_voucher_{today}.jpg"])
        with self.client.get(f"{path}/archive") as scan:
            self.assertEqual(scan.mimetype, "image/jpeg")
            self.assertEqual(scan.headers["Content-Disposition"], f"inline; filename=repairs_voucher_{today}.jpg")

        reviewed = dict(works_normally="是", has_issue="无", signer="李四")
        saved = self.post(path, **reviewed, signed_on="2024-09-12")
        self.assertEqual((saved.status_code, saved.location), (303, "/equipment/repairs"))
        signed_listing = self.client.get(saved.location).get_data(as_text=True)
        self.assertIn("已按签收时间改名为 repairs_voucher_20240912.jpg", signed_listing)
        self.assertIn("<td>已修复</td><td>2024-09-12</td>", signed_listing)
        self.assertNotIn("<td>2024-08-10</td>", signed_listing)
        signed_device_page = self.client.get(f"/equipment/devices/{device['id']}").get_data(as_text=True)
        self.assertIn("<td>已修复</td><td>2024-09-12</td>", signed_device_page)
        self.assertNotIn("<td>2024-08-10</td>", signed_device_page)
        locked = self.client.get(path).get_data(as_text=True)
        self.assertIn("<dt>签收人</dt><dd>李四</dd>", locked)
        self.assertIn(archive_link, locked)
        self.assertIn('<a href="/equipment/repairs">返回工单列表</a>', locked)
        for control in ('name="signer"', 'name="signed_on"', 'id="voucher-upload"', 'id="voucher-recognize"', ">保存<", ">重置<", ">取消<"):
            self.assertNotIn(control, locked)
        self.assertEqual(self.post(path, signer="王六").status_code, 400)
        self.assertEqual(self.post(f"{path}/archive").status_code, 400)
        self.assertEqual(self.post(f"{path}/archive/recognize").status_code, 400)
        with self.client.get(f"{path}/archive") as scan:
            self.assertEqual(scan.status_code, 200)
        [signed] = list_repairs(self.database)
        self.assertEqual((signed["signer"], signed["archive_file"]), ("李四", "repairs/repairs_voucher_20240912.jpg"))
        self.assertEqual([file.name for file in archive_root.iterdir()], ["repairs_voucher_20240912.jpg"])

        changed = self.post(f"{path}?edit=repair", status="已修复", factory_repair="否", sent_on="2024-08-03", completed_on="2024-08-10")
        self.assertEqual(changed.status_code, 303)
        detail = self.client.get(path).get_data(as_text=True)
        self.assertIn("<dt>是否返厂</dt><dd>否</dd>", detail)
        self.assertNotIn("<dt>送修日期</dt>", detail)
        self.assertNotIn("<dt>返回日期</dt>", detail)
        [updated] = list_repairs(self.database)
        self.assertEqual((updated["factory_repair"], updated["sent_on"], updated["completed_on"]), ("否", "", ""))

    def test_delete_repair_and_its_archive(self):
        self.login()
        self.post("/equipment/repairs/new", reported_on="2024-08-01", fault="黑屏")
        [order] = list_repairs(self.database)
        path = f"/equipment/repairs/{order['id']}"
        self.post(path, status="已修复")
        recognized = VoucherResult(values={"signed_on": "2024-08-02"}, order_no="", serial_no="", notes=[])
        with patch("src.sr_equipment.views.recognize_voucher", return_value=recognized):
            self.post(f"{path}/archive", archive=(BytesIO(b"%PDF-1.4 signed"), "scan.pdf"))
        [archived] = list_repairs(self.database)
        archive = self.root / "data" / "equipment" / archived["archive_file"]
        self.assertTrue(archive.is_file())
        other_file = archive.with_name("repairs_voucher_20240802_2.pdf")
        other_file.write_bytes(b"%PDF-1.4 other")

        delete_url = f"{path}/delete"
        listing = self.client.get("/equipment/repairs")
        self.assertIn(f'action="{delete_url}"', listing.get_data(as_text=True))
        self.assertIn("script-src 'self';", listing.headers["Content-Security-Policy"])
        self.assertEqual(self.client.get(delete_url).status_code, 405)
        self.assertEqual(self.client.post(delete_url, data={"created_at": order["created_at"]}).status_code, 400)

        with patch.object(Path, "unlink", side_effect=PermissionError), self.assertLogs("app", level="ERROR"):
            failed = self.post(delete_url, created_at=order["created_at"])
        self.assertIn("无法删除归档文件，维修工单未删除", self.client.get(failed.location).get_data(as_text=True))
        self.assertEqual(len(list_repairs(self.database)), 1)
        self.assertTrue(archive.is_file())

        deleted = self.post(delete_url, created_at=order["created_at"])
        self.assertEqual((deleted.status_code, deleted.location), (303, "/equipment/repairs"))
        self.assertFalse(list_repairs(self.database))
        self.assertFalse(archive.exists())
        self.assertTrue(other_file.is_file())

    def test_stale_repair_delete_does_not_remove_replacement(self):
        self.login()
        self.post("/equipment/repairs/new", reported_on="2024-08-01", fault="黑屏")
        [original] = list_repairs(self.database)
        delete_url = f"/equipment/repairs/{original['id']}/delete"
        self.assertEqual(self.post(delete_url, created_at=original["created_at"]).status_code, 303)
        self.post("/equipment/repairs/new", reported_on="2024-08-01", fault="无法启动")
        [replacement] = list_repairs(self.database)
        self.assertEqual(replacement["id"], original["id"])
        self.assertEqual(self.post(delete_url, created_at=original["created_at"]).status_code, 404)
        self.assertEqual([order["fault"] for order in list_repairs(self.database)], ["无法启动"])

    def test_explicit_repair_edit_only_changes_the_selected_section(self):
        self.login()
        self.post("/equipment/devices/new", serial_no="HP2")
        [device] = list_devices(self.database)
        self.post("/equipment/repairs/new", device_id=device["id"], reported_on="2024-08-01", fault="黑屏")
        [order] = list_repairs(self.database)
        path = f"/equipment/repairs/{order['id']}"
        self.post(path, status="维修中", action="检查线路")
        self.post(path, signer="李四", signed_on="2024-08-03")
        viewer = self.client.get(path).get_data(as_text=True)
        report = {"reported_on": "2024-08-01", "fault": "偶发黑屏"}
        cases = (
            ("report", "报修信息", "fault", report, "偶发黑屏"),
            ("repair", "维修记录", "action", {"status": "维修中", "action": "更换线路"}, "更换线路"),
            ("signoff", "签收记录", "signer", {"signer": "王五", "signed_on": "2024-08-04"}, "王五"),
        )
        for section, label, field, values, expected in cases:
            with self.subTest(section=section):
                self.assertIn(f'href="{path}?edit={section}#{section}" aria-label="编辑{label}"', viewer)
                edit_path = f"{path}?edit={section}"
                page = self.client.get(edit_path).get_data(as_text=True)
                self.assertIn('href="/equipment/repairs">取消</a>', page)
                self.assertIn(f'name="{field}"', page)
                other_fields = {"fault", "action", "signer"} - {field}
                for other in other_fields:
                    self.assertNotIn(f'name="{other}"', page)
                    self.assertEqual(self.post(edit_path, **values, **{other: "不可修改"}).status_code, 400)
                saved = self.post(edit_path, **values)
                self.assertEqual((saved.status_code, saved.location), (303, "/equipment/repairs"))
                viewer = self.client.get(path).get_data(as_text=True)
                self.assertNotIn(f'name="{field}"', viewer)
                self.assertIn(expected, viewer)
        self.assertEqual(self.post(path, signer="不可修改").status_code, 400)
        [edited] = list_repairs(self.database)
        self.assertEqual((edited["fault"], edited["action"], edited["signer"]), ("偶发黑屏", "更换线路", "王五"))

    def test_new_repair_filters_devices_by_department_and_type(self):
        self.login()
        self.post("/equipment/devices/new", serial_no="A-PAD", department="短驳组", device_type="工业平板")
        self.post("/equipment/devices/new", serial_no="A-CAM", department="短驳组", device_type="摄像头")
        self.post("/equipment/devices/new", serial_no="B-PAD", department="仓库", device_type="工业平板")
        page = self.client.get("/equipment/repairs/new").get_data(as_text=True)
        self.assertIn("<h1>工单详情</h1>", page)
        self.assertNotIn("未填写", page)
        self.assertNotIn("发起", page)
        self.assertTrue(all(serial in page for serial in ("A-PAD", "A-CAM", "B-PAD")))
        page = self.client.get("/equipment/repairs/new?department=短驳组&device_type=工业平板").get_data(as_text=True)
        self.assertIn("A-PAD", page)
        self.assertNotIn("A-CAM", page)
        self.assertNotIn("B-PAD", page)
        failed = self.post("/equipment/repairs/new", department="仓库", device_type="工业平板", reported_on="2024-08-01")
        self.assertEqual(failed.status_code, 400)
        self.assertIn("B-PAD", failed.get_data(as_text=True))
        self.assertNotIn("A-PAD", failed.get_data(as_text=True))

    def test_saves_and_exports_repair_without_a_device_after_database_upgrade(self):
        self.login()
        self.post("/equipment/devices/new", serial_no="HP1")
        [device] = list_devices(self.database)
        new_path = "/equipment/repairs/new"
        self.post(new_path, device_id=device["id"], reported_on="2024-08-01", fault="已关联工单")
        [existing] = list_repairs(self.database)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("ALTER TABLE repair_orders RENAME TO current_repairs")
            connection.execute(REPAIR_ORDER_SCHEMA.format(table="repair_orders").replace(
                "device_id INTEGER REFERENCES", "device_id INTEGER NOT NULL REFERENCES",
            ))
            connection.execute("INSERT INTO repair_orders SELECT * FROM current_repairs")
            connection.execute("DROP TABLE current_repairs")
        initialize(self.database)
        initialize(self.database)
        form = self.client.get(new_path).get_data(as_text=True)
        self.assertIn('<select name="device_id">', form)
        report = {"reported_on": "2024-08-02", "fault": "未关联工单", "plate_no": "沪A12345"}
        self.assertEqual(self.post(new_path, device_id="9999", **report).status_code, 400)
        created = self.post(new_path, device_id="", **report)
        self.assertEqual((created.status_code, created.location), (303, "/equipment/repairs"))
        standalone, preserved = list_repairs(self.database)
        self.assertEqual((preserved["id"], preserved["device_id"]), (existing["id"], device["id"]))
        self.assertEqual((standalone["device_id"], standalone["plate_no"]), (None, "沪A12345"))
        path = f"/equipment/repairs/{standalone['id']}"
        self.assertIn(f'href="{path}"', self.client.get(created.location).get_data(as_text=True))
        self.assertIn("<dt>设备序列号</dt><dd>—</dd>", self.client.get(path).get_data(as_text=True))
        self.assertEqual(self.post(path, status="已修复").status_code, 303)
        [closed] = list_repairs(self.database, status="已修复")
        self.assertEqual((closed["factory_repair"], closed["completed_on"]), ("否", ""))
        self.assertEqual(list_devices(self.database)[0]["status"], "维修中")
        with self.client.get(f"{path}/form.xlsx") as workbook:
            self.assertEqual(workbook.status_code, 200)

    def test_inspection_plan_records_results_and_labelled_photos(self):
        self.login()
        self.post("/equipment/devices/new", serial_no="D1", plate_no="民航沪1")
        self.post("/equipment/devices/new", serial_no="D2", status="报废")
        self.post("/equipment/devices/new", serial_no="D3")
        devices = {device["serial_no"]: device["id"] for device in list_devices(self.database)}
        page = self.client.get("/equipment/inspections/new").get_data(as_text=True)
        self.assertNotIn(">D2<", page)
        self.assertIn("请至少选择一台巡检设备", self.post(
            "/equipment/inspections/new", name="Q1 巡检", start_on="2025-02-01").get_data(as_text=True))
        created = self.client.post("/equipment/inspections/new", data={
            "csrf": self.csrf, "name": "2025 Q1 巡检", "start_on": "2025-02-01", "end_on": "2025-03-31",
            "device_ids": [devices["D1"], devices["D3"]],
        })
        self.assertEqual(created.status_code, 303)
        [plan] = list_plans(self.database)
        self.assertEqual((plan["period"], plan["devices"], plan["pending"]), ("2025-Q1", 2, 2))
        items = {item["serial_no"]: item for item in list_plan_items(self.database, plan["id"])}

        item_path = f"/equipment/inspections/items/{items['D1']['id']}"
        self.assertIn("<option selected>外部</option>", self.client.get(item_path).get_data(as_text=True))
        self.post(item_path, result="异常", inspected_on="2025-03-10")
        self.assertIn("巡检异常时请填写故障原因", self.client.get(item_path).get_data(as_text=True))
        self.client.post(item_path, data={
            "csrf": self.csrf, "result": "异常", "inspected_on": "2025-03-10", "findings": "电压偏低",
            "photo_0": [(image_bytes("PNG", "RGBA"), "a.png"), (image_bytes("WEBP"), "b.webp")], "label_0": "外部",
            "photo_1": (image_bytes("JPEG"), "c.jpg"), "label_1": "外部", "new_label_1": "定位3",
        })
        folder = self.root / "data" / "equipment" / "2025-Q1"
        self.assertEqual(sorted(file.name for file in folder.iterdir()), [
            "民航沪1_外部_20250310.jpg", "民航沪1_外部_20250310_2.jpg", "民航沪1_定位3_20250310.jpg",
        ])
        with Image.open(folder / "民航沪1_外部_20250310.jpg") as saved:
            self.assertEqual((saved.format, saved.mode), ("JPEG", "RGB"))
        labels = json.loads((self.root / "cache" / "equipment_selection.json").read_text(encoding="utf-8"))
        self.assertEqual(labels["photo_label"], ["外部", "内部", "电压", "定位1", "定位2", "全摄", "定位3"])
        [inspection] = list_inspections(self.database)
        self.assertEqual((inspection["result"], inspection["findings"], inspection["photos"]), ("异常", "电压偏低", 3))

        self.client.post(item_path, data={
            "csrf": self.csrf, "result": "异常", "inspected_on": "2025-03-10", "findings": "电压偏低",
            "photo_0": (BytesIO(b"not an image"), "bad.jpg"), "label_0": "内部",
        })
        self.assertEqual(len(list(folder.iterdir())), 3)
        self.assertIn("不是可识别的图片", self.client.get(item_path).get_data(as_text=True))
        self.assertIn("不能包含", self.client.post(item_path, data={
            "csrf": self.csrf, "result": "正常", "inspected_on": "2025-03-10",
            "photo_0": (image_bytes("PNG"), "a.png"), "new_label_0": "../x",
        }, follow_redirects=True).get_data(as_text=True))

        photo = re.search(r'/equipment/photos/(\d+)"', self.client.get(item_path).get_data(as_text=True))[1]
        with self.client.get(f"/equipment/photos/{photo}") as image:
            self.assertEqual(image.mimetype, "image/jpeg")
        self.post(f"/equipment/photos/{photo}/delete")
        self.assertEqual(len(list(folder.iterdir())), 2)

        quick = self.post(f"/equipment/inspections/items/{items['D3']['id']}", result="正常", inspected_on="2025-03-11", return_to="plan")
        self.assertEqual(quick.location, f"/equipment/inspections/{plan['id']}#items")
        self.assertEqual(find_plan(self.database, plan["id"])["pending"], 0)
        self.assertIn("已登记巡检结果", self.client.post(
            f"/equipment/inspections/items/{items['D3']['id']}/remove", data={"csrf": self.csrf}, follow_redirects=True,
        ).get_data(as_text=True))

    def test_migrates_legacy_repair_and_inspection_tables(self):
        self.database.unlink()
        initialize(self.database)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.executescript("""
                DROP TABLE inspection_photos; DROP TABLE inspection_items; DROP TABLE inspection_plans;
                DROP TABLE repair_orders;
                INSERT INTO devices (id, serial_no, status, created_at, updated_at) VALUES (1, 'SN-1', '在用', '', '');
                CREATE TABLE repairs (id INTEGER PRIMARY KEY, device_id INTEGER, reported_on TEXT, fault TEXT,
                  action TEXT, completed_on TEXT, created_at TEXT);
                INSERT INTO repairs VALUES (1, 1, '2025-07-23', '离线', '现场修复', '2025-07-24', '');
                CREATE TABLE inspections (id INTEGER PRIMARY KEY, device_id INTEGER, period TEXT, inspected_on TEXT,
                  result TEXT, findings TEXT, inspector TEXT, created_at TEXT);
                INSERT INTO inspections VALUES (1, 1, '2025-Q2', '2025-05-10', '正常', '', '张三', '');
            """)
        initialize(self.database)
        [repair] = list_repairs(self.database)
        self.assertEqual((repair["order_no"], repair["status"], repair["action"]), ("WX20250723-01", "已修复", "现场修复"))
        [inspection] = list_inspections(self.database)
        self.assertEqual((inspection["plan_name"], inspection["inspector"]), ("2025-Q2 例行巡检", "张三"))

    def test_equipment_navigation_highlights_the_requested_section(self):
        self.login()
        for url, label, title in (
            ("/equipment", "设备管理", "设备台账"), ("/equipment/repairs", "维修工单", "工单列表"),
            ("/equipment/inspections", "巡检计划", "巡检计划"), ("/equipment/vehicles", "车辆管理", "车辆列表"),
        ):
            with self.subTest(url=url):
                page = self.client.get(url).get_data(as_text=True)
                self.assertIn('<a href="/">返回管理中台</a>', page)
                self.assertEqual(re.findall(r'aria-current="page">([^<]+)', page), [label])
                self.assertIn(f"<h1>{title}</h1>", page)
        self.assertIn("新建巡检计划", self.client.get("/equipment/inspections").get_data(as_text=True))
        self.assertIn('aria-current="location">巡检计划', self.client.get("/equipment/inspections/new").get_data(as_text=True))

    def test_upgrades_existing_repair_orders_without_losing_signoff_access(self):
        self.login()
        self.post("/equipment/devices/new", serial_no="LEGACY", plate_no="沪A123")
        [device] = list_devices(self.database)
        self.post("/equipment/repairs/new", device_id=device["id"], reported_on="2024-08-01", fault="黑屏")
        self.post("/equipment/repairs/new", device_id=device["id"], reported_on="2024-08-02", fault="无法启动")
        self.post("/equipment/repairs/new", device_id=device["id"], reported_on="2024-08-03", fault="无法连接")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE repair_orders SET action = ? WHERE reported_on = ?", ("更换摄像头", "2024-08-01"))
            connection.execute("UPDATE repair_orders SET signer = ? WHERE reported_on = ?", ("原签收人", "2024-08-03"))
            for column in ("plate_no", "factory_repair", "sent_on", "repair_saved", "signoff_saved"):
                connection.execute(f"ALTER TABLE repair_orders DROP COLUMN {column}")
        initialize(self.database)
        initialize(self.database)
        previously_signed, pending, previously_updated = list_repairs(self.database)
        self.assertEqual((pending["plate_no"], pending["repair_saved"]), ("沪A123", 0))
        self.assertEqual((previously_updated["plate_no"], previously_updated["repair_saved"]), ("沪A123", 1))
        detail = self.client.get(f"/equipment/repairs/{previously_updated['id']}")
        self.assertIn('id="signoff">签收记录', detail.get_data(as_text=True))
        self.assertIn('name="signer"', detail.get_data(as_text=True))
        self.assertEqual(previously_signed["signoff_saved"], 1)
        locked = self.client.get(f"/equipment/repairs/{previously_signed['id']}").get_data(as_text=True)
        self.assertIn("<dt>签收人</dt><dd>原签收人</dd>", locked)
        self.assertNotIn('name="signer"', locked)

    def test_maintains_vehicles_without_changing_equipment(self):
        self.assertEqual(self.client.get("/equipment/vehicles").location, "/login")
        self.login()
        path = "/equipment/vehicles/new"
        self.assertEqual(self.client.post(path, data={"plate_no": "A123"}).status_code, 400)
        self.assertIn("车牌号不能为空", self.post(path, plate_no=" ").get_data(as_text=True))
        self.post("/equipment/devices/new", serial_no="D1", plate_no="A123")
        created = self.post(path, plate_no=" a123 ", vehicle_type="牵引车", department="作业部", contact="测试员", phone="00123")
        self.assertEqual((created.status_code, created.location), (303, "/equipment/vehicles"))
        [vehicle] = list_vehicles(self.database)
        self.assertEqual((vehicle["plate_no"], vehicle["vehicle_type"]), ("A123", "牵引车"))
        self.assertEqual(self.post(path, plate_no="a123").status_code, 400)
        self.post(path, plate_no="A456")
        base = f"/equipment/vehicles/{vehicle['id']}"
        self.assertEqual(self.post(f"{base}/edit", plate_no="A456").status_code, 400)
        self.assertEqual(self.post(
            f"{base}/edit", plate_no="A123", department="运行部", contact="新联系人", phone="00124",
        ).status_code, 303)
        page = self.client.get("/equipment/vehicles").get_data(as_text=True)
        for text in ("运行部", "新联系人", "00124"):
            self.assertIn(text, page)
        self.assertEqual(self.post(f"{base}/delete").status_code, 303)
        self.assertEqual(self.client.get(f"{base}/edit").status_code, 404)
        self.assertEqual([vehicle["plate_no"] for vehicle in list_vehicles(self.database)], ["A456"])
        self.assertEqual([device["plate_no"] for device in list_devices(self.database)], ["A123"])

    def test_out_of_service_vehicles_are_hidden_from_picker_but_kept_on_saved_orders(self):
        self.login()
        vehicle_path = "/equipment/vehicles/new"
        new_vehicle = self.client.get(vehicle_path).get_data(as_text=True)
        self.assertIn('<option value="是" selected>是</option>', new_vehicle)
        self.assertEqual(self.post(vehicle_path, plate_no="A123").status_code, 303)
        self.assertEqual(self.post(vehicle_path, plate_no="A456", in_service="是").status_code, 303)
        first, _ = list_vehicles(self.database)
        edit_vehicle = f"/equipment/vehicles/{first['id']}/edit"
        repair_path = "/equipment/repairs/new"
        report = {"plate_no": "A123", "reported_on": "2024-08-02", "fault": "无法启动"}
        self.assertEqual(self.post(repair_path, **report).status_code, 303)
        [repair] = list_repairs(self.database)
        detail = f"/equipment/repairs/{repair['id']}"

        invalid = self.post(edit_vehicle, plate_no="A123", in_service="停用")
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("是否在用只能选择", invalid.get_data(as_text=True))
        self.assertEqual(self.post(edit_vehicle, plate_no="A123", in_service="否").status_code, 303)
        listing = self.client.get("/equipment/vehicles").get_data(as_text=True)
        self.assertIn('<th scope="col">是否在用</th>', listing)
        self.assertRegex(listing, r'<th scope="row">A123</th>\s*(?:<td>—</td>){4}<td>否</td>')
        self.assertIn('<option value="否" selected>否</option>', self.client.get(edit_vehicle).get_data(as_text=True))
        for path in (repair_path, f"{detail}?edit=report"):
            with self.subTest(path=path):
                page = self.client.get(path).get_data(as_text=True)
                self.assertNotIn('data-plate="A123"', page)
                self.assertIn('data-plate="A456"', page)

        self.assertIn("<dt>车牌号</dt><dd>A123</dd>", self.client.get(detail).get_data(as_text=True))
        edit_repair = f"{detail}?edit=report"
        self.assertIn('name="plate_no" maxlength="200" value="A123"', self.client.get(edit_repair).get_data(as_text=True))
        self.assertEqual(self.post(edit_repair, **dict(report, fault="无法启动，待检")).status_code, 303)
        self.assertEqual(list_repairs(self.database)[0]["plate_no"], "A123")
        self.assertEqual(self.post(edit_vehicle, plate_no="A123", in_service="是").status_code, 303)
        self.assertIn('data-plate="A123"', self.client.get(repair_path).get_data(as_text=True))

    def test_migrates_existing_vehicles_to_in_service(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("ALTER TABLE vehicles DROP COLUMN in_service")
            connection.execute("INSERT INTO vehicles (plate_no, contact) VALUES ('A123', '原联系人')")
        initialize(self.database)
        [vehicle] = list_vehicles(self.database, in_service_only=True)
        self.assertEqual((vehicle["plate_no"], vehicle["contact"], vehicle["in_service"]), ("A123", "原联系人", "是"))
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE vehicles SET in_service = '否'")
        initialize(self.database)
        self.assertEqual(list_vehicles(self.database)[0]["in_service"], "否")

    def test_imports_device_list_template(self):
        source = self.root / "devices.csv"
        source.write_text(
            "设备型号,设备序列号,首次安装日期,使用状态,维修记录（2025年）,巡检日期（Q2）,巡检结果（Q2）\n"
            "LD2208,SN-1,2023.8.1,在用,2025.7.23 接电故障导致设备离线，已修复；补充说明,2025-07-10,电源线老化\n"
            "LD2208,SN-1,2022-03-01,备用,,,\n",
            encoding="utf-8",
        )
        report = import_device_list(self.database, source, 2025)
        self.assertEqual((report["devices"], report["repairs"], report["inspections"]), (1, 1, 1))
        self.assertIn("SN-1 在文件中重复", report["skipped"][0])
        [device] = list_devices(self.database)
        self.assertEqual((device["installed_on"], device["status"], device["device_category"]), ("2023-08-01", "在用", "车载设备"))
        self.assertIn("补充说明", device["remark"])
        [repair] = list_repairs(self.database)
        self.assertEqual((repair["reported_on"], repair["status"]), ("2025-07-23", "已修复"))
        [inspection] = list_inspections(self.database)
        self.assertEqual((inspection["period"], inspection["result"], inspection["findings"]), ("2025-Q2", "未记录", "电源线老化"))

    def test_imports_device_receipt_date_and_uses_purchase_order_as_contract_fallback(self):
        source = self.root / "devices.csv"
        source.write_text(
            "设备序列号,签收日期,采购订单号,PACTL合同编号\n"
            "D1,2024.8.13,PO-1,\n"
            "D2,2025-02-29,PO-2,合同-2\n",
            encoding="utf-8",
        )
        report = import_device_list(self.database, source, None)
        self.assertEqual(report["devices"], 2)
        self.assertEqual(report["warnings"], ["第 3 行：签收日期格式无效：2025-02-29，已留空"])
        devices = {device["serial_no"]: device for device in list_devices(self.database)}
        self.assertEqual((devices["D1"]["received_on"], devices["D1"]["contract_no"]), ("2024-08-13", "PO-1"))
        self.assertEqual((devices["D2"]["received_on"], devices["D2"]["contract_no"]), ("", "合同-2"))

    def test_imports_devices_only_and_seeds_vehicles_without_overwriting_edits(self):
        source = self.root / "fleet.csv"
        source.write_text(
            "设备序列号,车牌号,车辆类型,设备使用部门,联系人,联系电话,维修记录（2025年）,巡检日期（Q2）\n"
            "D1,a123,,作业部,旧联系人,,2025-07-23 修复,2025-04-04\n"
            "D2,A123,牵引车,其他部门,新联系人,00123,,\n"
            "D1,A123,牵引车,,另一联系人,00999,,\n"
            "D3,,,,,,,\n",
            encoding="utf-8-sig",
        )
        report = import_device_list(self.database, source, None, seed_vehicles=True)
        self.assertEqual((report["devices"], report["vehicles"], len(report["skipped"])), (3, 1, 1))
        self.assertTrue(any("归属部门、联系人、联系电话不一致" in warning for warning in report["warnings"]))
        self.assertEqual(list_repairs(self.database), [])
        self.assertEqual(list_inspections(self.database), [])
        [vehicle] = list_vehicles(self.database)
        self.assertEqual(
            (vehicle["plate_no"], vehicle["vehicle_type"], vehicle["department"], vehicle["contact"], vehicle["phone"]),
            ("A123", "牵引车", "作业部", "新联系人", "00123"),
        )
        self.login()
        self.assertEqual(vehicle["in_service"], "是")
        self.post(f"/equipment/vehicles/{vehicle['id']}/edit", plate_no="A123", phone="00987", in_service="否")
        repeat = import_device_list(self.database, source, None, seed_vehicles=True)
        self.assertEqual((repeat["devices"], repeat["vehicles"]), (0, 0))
        [vehicle] = list_vehicles(self.database)
        self.assertEqual((vehicle["phone"], vehicle["in_service"]), ("00987", "否"))
