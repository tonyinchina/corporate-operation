from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
import re
import sqlite3


ROOT = Path(__file__).resolve().parents[2]
EQUIPMENT_DATABASE = ROOT / "data/equipment.sqlite3"

# 键为数据库列，值为设备清单 CSV 的列名；表单与导入共用
DEVICE_FIELDS = {
    "serial_no": "设备序列号", "model": "设备型号", "device_type": "设备类型",
    "plate_no": "车牌号", "vehicle_type": "车辆类型", "department": "设备使用部门",
    "status": "使用状态", "installed_on": "首次安装日期", "iot_card": "物联网卡号",
    "old_iot_card": "原物联网卡号", "old_plate_no": "原车牌号", "network": "内网/外网",
    "project": "归属项目", "contract_no": "PACTL合同编号", "cost_center_asset": "成本中心（固资）",
    "cost_center_traffic": "成本中心（流量费）", "traffic_department": "流量费用归属部门",
    "terminal_id": "终端ID", "vehicle_id": "车辆ID", "contact": "联系人", "phone": "联系电话",
    "remark": "备注",
}
DEVICE_STATUSES = ("在用", "维修中", "备用", "报废")
VEHICLE_FIELDS = {
    "plate_no": "车牌号", "vehicle_type": "车辆类型", "department": "归属部门",
    "contact": "联系人", "phone": "联系电话",
}
NETWORKS = ("内网", "外网")
REPAIR_STATUSES = ("处理中", "已完成")
INSPECTION_RESULTS = ("正常", "异常")
UNRECORDED_RESULT = "未记录"
SEARCH_FIELDS = ("serial_no", "model", "plate_no", "iot_card", "contact", "terminal_id")
PERIOD_PATTERN = re.compile(r"\d{4}-Q[1-4]")
DATE_PATTERN = re.compile(r"(\d{4})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})\s*日?")


class EquipmentError(ValueError):
    pass


def _device_columns() -> str:
    special = {
        "serial_no": "serial_no TEXT NOT NULL UNIQUE CHECK (serial_no <> '')",
        "status": "status TEXT NOT NULL DEFAULT '在用' CHECK (status IN ('在用', '维修中', '备用', '报废'))",
        "network": "network TEXT NOT NULL DEFAULT '' CHECK (network IN ('', '内网', '外网'))",
    }
    return ",\n  ".join(special.get(field, f"{field} TEXT NOT NULL DEFAULT ''") for field in DEVICE_FIELDS)


SCHEMA = f"""
CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY,
  {_device_columns()},
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vehicles (
  id INTEGER PRIMARY KEY,
  plate_no TEXT NOT NULL UNIQUE CHECK (plate_no <> ''),
  vehicle_type TEXT NOT NULL DEFAULT '',
  department TEXT NOT NULL DEFAULT '',
  contact TEXT NOT NULL DEFAULT '',
  phone TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS repairs (
  id INTEGER PRIMARY KEY,
  device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  reported_on TEXT NOT NULL,
  fault TEXT NOT NULL,
  action TEXT NOT NULL DEFAULT '',
  completed_on TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inspections (
  id INTEGER PRIMARY KEY,
  device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  period TEXT NOT NULL,
  inspected_on TEXT NOT NULL,
  result TEXT NOT NULL CHECK (result IN ('正常', '异常', '未记录')),
  findings TEXT NOT NULL DEFAULT '',
  inspector TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (device_id, period)
);
CREATE INDEX IF NOT EXISTS repairs_device ON repairs(device_id, reported_on);
CREATE INDEX IF NOT EXISTS inspections_period ON inspections(period);
"""
REPAIR_STATUS_SQL = "CASE WHEN r.completed_on = '' THEN '处理中' ELSE '已完成' END"


@contextmanager
def connect(database: Path):
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize(database: Path) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    with connect(database) as connection:
        connection.executescript(SCHEMA)


def timestamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


def normalize_date(value: str | None, label: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    match = DATE_PATTERN.fullmatch(text)
    try:
        if match is None:
            raise ValueError
        return date(*map(int, match.groups())).isoformat()
    except ValueError:
        raise EquipmentError(f"{label}格式无效：{text}") from None


def period_of(iso_date: str) -> str:
    parsed = date.fromisoformat(iso_date)
    return f"{parsed.year}-Q{(parsed.month - 1) // 3 + 1}"


def clean_device(form) -> dict[str, str]:
    values = {field: (form.get(field) or "").strip() for field in DEVICE_FIELDS}
    if not values["serial_no"]:
        raise EquipmentError("设备序列号不能为空。")
    values["status"] = values["status"] or DEVICE_STATUSES[0]
    if values["status"] not in DEVICE_STATUSES:
        raise EquipmentError(f"使用状态无效：{values['status']}")
    if values["network"] not in ("", *NETWORKS):
        raise EquipmentError(f"内网/外网取值无效：{values['network']}")
    values["installed_on"] = normalize_date(values["installed_on"], "首次安装日期")
    return values


def insert_device(connection: sqlite3.Connection, values: dict[str, str]) -> int:
    now = timestamp()
    columns = [*values, "created_at", "updated_at"]
    try:
        cursor = connection.execute(
            f"INSERT INTO devices ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
            [*values.values(), now, now],
        )
    except sqlite3.IntegrityError as error:
        raise EquipmentError(f"设备序列号 {values['serial_no']} 已存在。") from error
    return cursor.lastrowid


def save_device(database: Path, values: dict[str, str], device_id: int | None = None) -> int:
    with connect(database) as connection:
        if device_id is None:
            return insert_device(connection, values)
        assignments = ", ".join(f"{field} = ?" for field in values)
        try:
            cursor = connection.execute(
                f"UPDATE devices SET {assignments}, updated_at = ? WHERE id = ?",
                [*values.values(), timestamp(), device_id],
            )
        except sqlite3.IntegrityError as error:
            raise EquipmentError(f"设备序列号 {values['serial_no']} 已存在。") from error
        if cursor.rowcount == 0:
            raise EquipmentError("设备不存在。")
        return device_id


def find_device(database: Path, device_id: int) -> sqlite3.Row | None:
    with connect(database) as connection:
        return connection.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()


def list_devices(database: Path, q: str = "", department: str = "", status: str = "") -> list[sqlite3.Row]:
    clauses, params = [], []
    if q:
        clauses.append("(" + " OR ".join(f"d.{field} LIKE ?" for field in SEARCH_FIELDS) + ")")
        params += [f"%{q}%"] * len(SEARCH_FIELDS)
    if department:
        clauses.append("d.department = ?")
        params.append(department)
    if status:
        clauses.append("d.status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect(database) as connection:
        return connection.execute(
            f"""SELECT d.*,
                (SELECT COUNT(*) FROM repairs r WHERE r.device_id = d.id AND r.completed_on = '') AS open_repairs,
                (SELECT MAX(i.inspected_on) FROM inspections i WHERE i.device_id = d.id) AS last_inspected
            FROM devices d {where}
            ORDER BY d.department, d.plate_no, d.serial_no""",
            params,
        ).fetchall()


def list_departments(database: Path) -> list[str]:
    with connect(database) as connection:
        rows = connection.execute("SELECT DISTINCT department FROM devices WHERE department <> '' ORDER BY department")
        return [row[0] for row in rows]


def list_vehicles(database: Path) -> list[sqlite3.Row]:
    with connect(database) as connection:
        return connection.execute("SELECT * FROM vehicles ORDER BY department, plate_no").fetchall()


def find_vehicle(database: Path, vehicle_id: int) -> sqlite3.Row | None:
    with connect(database) as connection:
        return connection.execute("SELECT * FROM vehicles WHERE id = ?", (vehicle_id,)).fetchone()


def insert_vehicle(connection: sqlite3.Connection, values: dict[str, str]) -> bool:
    cursor = connection.execute(
        """INSERT INTO vehicles (plate_no, vehicle_type, department, contact, phone)
           VALUES (:plate_no, :vehicle_type, :department, :contact, :phone)
           ON CONFLICT(plate_no) DO NOTHING""",
        values,
    )
    return cursor.rowcount == 1


def save_vehicle(database: Path, form, vehicle_id: int | None = None) -> None:
    values = {field: (form.get(field) or "").strip() for field in VEHICLE_FIELDS}
    values["plate_no"] = values["plate_no"].upper()
    if not values["plate_no"]:
        raise EquipmentError("车牌号不能为空。")
    for field, label in VEHICLE_FIELDS.items():
        if len(values[field]) > 200:
            raise EquipmentError(f"{label}不能超过 200 个字符。")
    with connect(database) as connection:
        if vehicle_id is None:
            if insert_vehicle(connection, values):
                return
        else:
            try:
                cursor = connection.execute(
                    """UPDATE vehicles SET plate_no = :plate_no, vehicle_type = :vehicle_type,
                       department = :department, contact = :contact, phone = :phone WHERE id = :id""",
                    dict(values, id=vehicle_id),
                )
            except sqlite3.IntegrityError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise
            else:
                if cursor.rowcount == 0:
                    raise EquipmentError("车辆不存在。")
                return
        raise EquipmentError(f"车牌号 {values['plate_no']} 已存在。")


def delete_vehicle(database: Path, vehicle_id: int) -> bool:
    with connect(database) as connection:
        return connection.execute("DELETE FROM vehicles WHERE id = ?", (vehicle_id,)).rowcount == 1


def insert_repair(connection, device_id, reported_on, fault, action="", completed_on="") -> int:
    try:
        cursor = connection.execute(
            "INSERT INTO repairs (device_id, reported_on, fault, action, completed_on, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (device_id, reported_on, fault, action, completed_on, timestamp()),
        )
    except sqlite3.IntegrityError as error:
        raise EquipmentError("设备不存在。") from error
    return cursor.lastrowid


def add_repair(database: Path, device_id: int, form) -> int:
    reported_on = normalize_date(form.get("reported_on"), "报修日期")
    completed_on = normalize_date(form.get("completed_on"), "完成日期")
    fault = (form.get("fault") or "").strip()
    if not reported_on:
        raise EquipmentError("请填写报修日期。")
    if not fault:
        raise EquipmentError("请填写故障描述。")
    if completed_on and completed_on < reported_on:
        raise EquipmentError("完成日期不能早于报修日期。")
    with connect(database) as connection:
        return insert_repair(connection, device_id, reported_on, fault, (form.get("action") or "").strip(), completed_on)


def complete_repair(database: Path, repair_id: int, form) -> int:
    completed_on = normalize_date(form.get("completed_on"), "完成日期")
    if not completed_on:
        raise EquipmentError("请填写完成日期。")
    with connect(database) as connection:
        repair = connection.execute("SELECT * FROM repairs WHERE id = ?", (repair_id,)).fetchone()
        if repair is None:
            raise EquipmentError("维修记录不存在。")
        if completed_on < repair["reported_on"]:
            raise EquipmentError("完成日期不能早于报修日期。")
        action = (form.get("action") or "").strip() or repair["action"]
        connection.execute("UPDATE repairs SET completed_on = ?, action = ? WHERE id = ?", (completed_on, action, repair_id))
        return repair["device_id"]


def list_repairs(database: Path, *, device_id: int | None = None, status: str = "") -> list[sqlite3.Row]:
    clauses, params = [], []
    if device_id is not None:
        clauses.append("r.device_id = ?")
        params.append(device_id)
    if status:
        clauses.append("r.completed_on = ''" if status == "处理中" else "r.completed_on <> ''")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect(database) as connection:
        return connection.execute(
            f"""SELECT r.*, {REPAIR_STATUS_SQL} AS status, d.serial_no, d.model, d.plate_no, d.department
            FROM repairs r JOIN devices d ON d.id = r.device_id {where}
            ORDER BY r.reported_on DESC, r.id DESC""",
            params,
        ).fetchall()


def insert_inspection(connection, device_id, period, inspected_on, result, findings="", inspector="") -> int:
    try:
        cursor = connection.execute(
            "INSERT INTO inspections (device_id, period, inspected_on, result, findings, inspector, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (device_id, period, inspected_on, result, findings, inspector, timestamp()),
        )
    except sqlite3.IntegrityError as error:
        if "UNIQUE" in str(error):
            raise EquipmentError(f"该设备在 {period} 已有巡检记录。") from error
        raise EquipmentError("设备不存在。") from error
    return cursor.lastrowid


def add_inspection(database: Path, device_id: int, form) -> str:
    inspected_on = normalize_date(form.get("inspected_on"), "巡检日期")
    if not inspected_on:
        raise EquipmentError("请填写巡检日期。")
    period = (form.get("period") or "").strip() or period_of(inspected_on)
    if not PERIOD_PATTERN.fullmatch(period):
        raise EquipmentError("巡检季度格式应为 2025-Q1。")
    result = form.get("result") or INSPECTION_RESULTS[0]
    if result not in INSPECTION_RESULTS:
        raise EquipmentError("巡检结果无效。")
    findings = (form.get("findings") or "").strip()
    if result == "异常" and not findings:
        raise EquipmentError("巡检异常时请填写问题描述。")
    with connect(database) as connection:
        insert_inspection(
            connection, device_id, period, inspected_on, result, findings, (form.get("inspector") or "").strip(),
        )
    return period


def list_inspections(database: Path, *, device_id: int | None = None, period: str = "") -> list[sqlite3.Row]:
    clauses, params = [], []
    if device_id is not None:
        clauses.append("i.device_id = ?")
        params.append(device_id)
    if period:
        clauses.append("i.period = ?")
        params.append(period)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect(database) as connection:
        return connection.execute(
            f"""SELECT i.*, d.serial_no, d.model, d.plate_no, d.department
            FROM inspections i JOIN devices d ON d.id = i.device_id {where}
            ORDER BY i.period DESC, i.inspected_on DESC, i.id DESC""",
            params,
        ).fetchall()


def list_periods(database: Path) -> list[str]:
    with connect(database) as connection:
        return [row[0] for row in connection.execute("SELECT DISTINCT period FROM inspections ORDER BY period DESC")]


def list_uninspected(database: Path, period: str) -> list[sqlite3.Row]:
    with connect(database) as connection:
        return connection.execute(
            """SELECT d.* FROM devices d
            WHERE d.status <> '报废'
              AND NOT EXISTS (SELECT 1 FROM inspections i WHERE i.device_id = d.id AND i.period = ?)
            ORDER BY d.department, d.plate_no, d.serial_no""",
            (period,),
        ).fetchall()
