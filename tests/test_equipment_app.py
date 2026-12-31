from contextlib import closing
from datetime import date
from io import BytesIO
import json
from os import environ
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from app import create_app
from src.sr_equipment.equipment_db import (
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

    def test_repair_order_lifecycle_workbook_and_signed_archive(self):
        self.login()
        self.post("/equipment/devices/new", serial_no="HP1", model="P80", device_type="工业平板", plate_no="民航沪1")
        [device] = list_devices(self.database)
        form = self.client.get(f"/equipment/repairs/new?device_id={device['id']}").get_data(as_text=True)
        self.assertIn(f'value="{device["id"]}" selected', form)
        order = {
            "device_id": device["id"], "customer": "PACTL 短驳组", "reporter": "王五", "reporter_phone": "00123",
            "reported_on": "2024.8.1", "warranty": "否", "fault": "摄像头打开黑屏，无法正常工作",
        }
        self.assertEqual(self.post("/equipment/repairs/new", **dict(order, fault="")).status_code, 400)
        created = self.post("/equipment/repairs/new", **order)
        self.assertEqual(created.status_code, 303)
        [repair] = list_repairs(self.database)
        self.assertEqual((repair["order_no"], repair["status"]), ("WX20240801-01", "待接修"))
        self.assertEqual(list_devices(self.database)[0]["status"], "维修中")

        path = f"/equipment/repairs/{repair['id']}"
        closed = dict(order, status="已修复", action="返厂更换摄像头", accepted_on="2024-08-01")
        self.assertIn("请填写修复日期", self.post(path, **closed).get_data(as_text=True))
        self.assertEqual(self.post(path, **closed, completed_on="2024-08-10", works_normally="是", has_issue="无").status_code, 303)
        self.assertEqual(list_repairs(self.database, status="已修复")[0]["action"], "返厂更换摄像头")
        self.assertEqual(list_devices(self.database)[0]["status"], "在用")

        workbook = self.client.get(f"{path}/form.xlsx")
        self.assertEqual(workbook.status_code, 200)
        with ZipFile(BytesIO(workbook.data)) as archive:
            sheet = archive.read("xl/worksheets/sheet1.xml").decode()
            checked = [archive.read(f"xl/ctrlProps/ctrlProp{index}.xml").count(b'checked="Checked"') for index in range(1, 7)]
        for text in ("PACTL 短驳组", "王五 / 00123", "摄像头打开黑屏", "返厂更换摄像头", "WX20240801-01"):
            self.assertIn(text, sheet)
        self.assertEqual(checked, [1, 0, 1, 0, 0, 1])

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
        self.assertIn("已从签字工单识别：设备是否正常使用、是否有遗留问题、遗留问题、签收时间", review)
        self.assertIn('value="偶发重启"', review)
        self.assertIn('value="2024-09-11"', review)
        self.assertIn("与本工单设备 HP1 不一致", review)
        self.assertEqual(list_repairs(self.database)[0]["works_normally"], "是")
        self.assertNotIn("偶发重启", self.client.get(path).get_data(as_text=True))

        with patch("src.sr_equipment.views.recognize_voucher", return_value=VoucherResult({}, "", "", ["未识别到签收记录，请人工填写。"])):
            self.client.post(f"{path}/archive", data={"csrf": self.csrf, "archive": (image_bytes("PNG"), "scan.png")})
            self.assertIn("未识别到签收记录", self.client.get(path).get_data(as_text=True))
            self.post(f"{path}/archive/recognize")
        today = date.today().strftime("%Y%m%d")
        self.assertEqual([file.name for file in archive_root.iterdir()], [f"repairs_voucher_{today}.jpg"])
        with self.client.get(f"{path}/archive") as scan:
            self.assertEqual(scan.mimetype, "image/jpeg")

        reviewed = dict(closed, completed_on="2024-08-10", works_normally="是", has_issue="无", signer="李四")
        saved = self.post(path, **reviewed, signed_on="2024-09-12")
        self.assertIn("已按签收时间改名为 repairs_voucher_20240912.jpg", self.client.get(saved.location).get_data(as_text=True))
        self.assertEqual([file.name for file in archive_root.iterdir()], ["repairs_voucher_20240912.jpg"])
        self.assertEqual(list_repairs(self.database)[0]["archive_file"], "repairs/repairs_voucher_20240912.jpg")
        self.post(path, **dict(reviewed, signer="王六"), signed_on="2024-09-12")
        self.assertEqual([file.name for file in archive_root.iterdir()], ["repairs_voucher_20240912.jpg"])

    def test_new_repair_filters_devices_by_department_and_type(self):
        self.login()
        self.post("/equipment/devices/new", serial_no="A-PAD", department="短驳组", device_type="工业平板")
        self.post("/equipment/devices/new", serial_no="A-CAM", department="短驳组", device_type="摄像头")
        self.post("/equipment/devices/new", serial_no="B-PAD", department="仓库", device_type="工业平板")
        page = self.client.get("/equipment/repairs/new").get_data(as_text=True)
        self.assertIn("创建维修工单", page)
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
        for url, label in (
            ("/equipment", "设备台账"), ("/equipment/repairs", "维修工单"),
            ("/equipment/inspections", "巡检计划"), ("/equipment/vehicles", "车辆管理"),
        ):
            with self.subTest(url=url):
                page = self.client.get(url).get_data(as_text=True)
                self.assertIn('<a href="/">返回管理中台</a>', page)
                self.assertEqual(re.findall(r'aria-current="page">([^<]+)', page), [label])
        self.assertIn("新建巡检计划", self.client.get("/equipment/inspections").get_data(as_text=True))
        self.assertIn('aria-current="location">巡检计划', self.client.get("/equipment/inspections/new").get_data(as_text=True))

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
        self.assertEqual((device["installed_on"], device["status"]), ("2023-08-01", "在用"))
        self.assertIn("补充说明", device["remark"])
        [repair] = list_repairs(self.database)
        self.assertEqual((repair["reported_on"], repair["status"]), ("2025-07-23", "已修复"))
        [inspection] = list_inspections(self.database)
        self.assertEqual((inspection["period"], inspection["result"], inspection["findings"]), ("2025-Q2", "未记录", "电源线老化"))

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
        self.post(f"/equipment/vehicles/{vehicle['id']}/edit", plate_no="A123", phone="00987")
        repeat = import_device_list(self.database, source, None, seed_vehicles=True)
        self.assertEqual((repeat["devices"], repeat["vehicles"]), (0, 0))
        self.assertEqual(list_vehicles(self.database)[0]["phone"], "00987")
