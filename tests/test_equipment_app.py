from os import environ
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import create_app
from src.sr_equipment.equipment_db import list_devices, list_inspections, list_repairs, list_vehicles
from src.sr_equipment.import_templates import import_device_list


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

    def test_registers_device_repair_and_quarterly_inspection(self):
        self.login()
        created = self.post("/equipment/devices/new", serial_no="SN-1", model="LD2208", status="在用", installed_on="2023.8.1")
        self.assertEqual(created.status_code, 303)
        duplicate = self.post("/equipment/devices/new", serial_no="SN-1", status="在用")
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("设备序列号 SN-1 已存在", duplicate.get_data(as_text=True))
        [device] = list_devices(self.database)
        self.assertEqual(device["installed_on"], "2023-08-01")

        base = f"/equipment/devices/{device['id']}"
        self.post(f"{base}/repairs", reported_on="2025.7.23", fault="接电故障导致设备离线")
        [repair] = list_repairs(self.database, device_id=device["id"])
        self.assertEqual((repair["reported_on"], repair["status"]), ("2025-07-23", "处理中"))
        self.post(f"/equipment/repairs/{repair['id']}/complete", completed_on="2025-07-24", action="现场修复")
        [done] = list_repairs(self.database, status="已完成")
        self.assertEqual((done["completed_on"], done["action"]), ("2025-07-24", "现场修复"))

        self.post(f"{base}/inspections", inspected_on="2025-02-10", result="正常")
        self.post(f"{base}/inspections", inspected_on="2025-03-10", result="正常")
        self.assertEqual(len(list_inspections(self.database, period="2025-Q1")), 1)
        self.assertIn("2025-Q1 已有巡检记录", self.client.get(base).get_data(as_text=True))
        abnormal = self.post(f"{base}/inspections", inspected_on="2025-05-10", result="异常")
        self.assertEqual(abnormal.status_code, 303)
        self.assertEqual(list_inspections(self.database, period="2025-Q2"), [])

    def test_equipment_navigation_highlights_the_requested_section(self):
        self.login()
        for url, label in (
            ("/equipment", "设备台账"), ("/equipment/repairs", "维修记录"),
            ("/equipment/inspections", "例行巡检"), ("/equipment/vehicles", "车辆管理"),
        ):
            with self.subTest(url=url):
                page = self.client.get(url).get_data(as_text=True)
                self.assertIn('<a href="/">返回管理中台</a>', page)
                self.assertEqual(re.findall(r'aria-current="page">([^<]+)', page), [label])
        self.assertIn("待巡检设备", page := self.client.get("/equipment/inspections").get_data(as_text=True))
        self.assertIn("切换季度", page)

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
        self.assertEqual((repair["reported_on"], repair["status"]), ("2025-07-23", "已完成"))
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
