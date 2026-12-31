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
REPAIR_STATUSES = ("待接修", "维修中", "已修复", "无法修复")
OPEN_REPAIR_STATUSES = REPAIR_STATUSES[:2]
YES_NO = ("是", "否")
ISSUE_OPTIONS = ("无", "有")
PENDING_RESULT = "待巡检"
INSPECTION_RESULTS = ("正常", "异常")
UNRECORDED_RESULT = "未记录"
ITEM_RESULTS = (PENDING_RESULT, *INSPECTION_RESULTS, UNRECORDED_RESULT)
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
CREATE TABLE IF NOT EXISTS repair_orders (
  id INTEGER PRIMARY KEY,
  order_no TEXT NOT NULL UNIQUE,
  device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  customer TEXT NOT NULL DEFAULT '',
  reporter TEXT NOT NULL DEFAULT '',
  reporter_phone TEXT NOT NULL DEFAULT '',
  reported_on TEXT NOT NULL,
  accepted_on TEXT NOT NULL DEFAULT '',
  warranty TEXT NOT NULL DEFAULT '' CHECK (warranty IN ('', '是', '否')),
  fault TEXT NOT NULL,
  action TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '待接修' CHECK (status IN ('待接修', '维修中', '已修复', '无法修复')),
  completed_on TEXT NOT NULL DEFAULT '',
  works_normally TEXT NOT NULL DEFAULT '' CHECK (works_normally IN ('', '是', '否')),
  has_issue TEXT NOT NULL DEFAULT '' CHECK (has_issue IN ('', '无', '有')),
  remaining_issue TEXT NOT NULL DEFAULT '',
  signer TEXT NOT NULL DEFAULT '',
  signed_on TEXT NOT NULL DEFAULT '',
  archive_file TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inspection_plans (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL CHECK (name <> ''),
  period TEXT NOT NULL,
  start_on TEXT NOT NULL,
  end_on TEXT NOT NULL DEFAULT '',
  inspector TEXT NOT NULL DEFAULT '',
  remark TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inspection_items (
  id INTEGER PRIMARY KEY,
  plan_id INTEGER NOT NULL REFERENCES inspection_plans(id) ON DELETE CASCADE,
  device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  result TEXT NOT NULL DEFAULT '待巡检' CHECK (result IN ('待巡检', '正常', '异常', '未记录')),
  findings TEXT NOT NULL DEFAULT '',
  inspected_on TEXT NOT NULL DEFAULT '',
  inspector TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  UNIQUE (plan_id, device_id)
);
CREATE TABLE IF NOT EXISTS inspection_photos (
  id INTEGER PRIMARY KEY,
  item_id INTEGER NOT NULL REFERENCES inspection_items(id) ON DELETE CASCADE,
  label TEXT NOT NULL,
  path TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS repair_orders_device ON repair_orders(device_id, reported_on);
CREATE INDEX IF NOT EXISTS inspection_items_device ON inspection_items(device_id);
CREATE INDEX IF NOT EXISTS inspection_photos_item ON inspection_photos(item_id);
"""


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
        migrate_legacy_tables(connection)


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


def list_devices(
    database: Path, q: str = "", department: str = "", status: str = "", device_type: str = "",
) -> list[sqlite3.Row]:
    clauses, params = [], []
    if device_type:
        clauses.append("d.device_type = ?")
        params.append(device_type)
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
                (SELECT COUNT(*) FROM repair_orders r WHERE r.device_id = d.id AND r.status IN ('待接修', '维修中'))
                    AS open_repairs,
                (SELECT MAX(i.inspected_on) FROM inspection_items i WHERE i.device_id = d.id) AS last_inspected
            FROM devices d {where}
            ORDER BY d.department, d.plate_no, d.serial_no""",
            params,
        ).fetchall()


def list_departments(database: Path) -> list[str]:
    with connect(database) as connection:
        rows = connection.execute("SELECT DISTINCT department FROM devices WHERE department <> '' ORDER BY department")
        return [row[0] for row in rows]


def list_device_types(database: Path) -> list[str]:
    with connect(database) as connection:
        rows = connection.execute("SELECT DISTINCT device_type FROM devices WHERE device_type <> '' ORDER BY device_type")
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


REPAIR_TEXT_FIELDS = {
    "customer": ("客户名称", 100), "reporter": ("报修人", 50), "reporter_phone": ("联系电话", 50),
    "fault": ("故障现象", 500), "action": ("维修记录", 500), "remaining_issue": ("遗留问题", 200),
    "signer": ("签收人", 50),
}
REPAIR_DATE_FIELDS = {
    "reported_on": "报修时间", "accepted_on": "接修时间", "completed_on": "修复日期", "signed_on": "签收时间",
}
REPAIR_COLUMNS = (
    "order_no", "device_id", *REPAIR_TEXT_FIELDS, *REPAIR_DATE_FIELDS, "warranty", "status",
    "works_normally", "has_issue", "created_at", "updated_at",
)
PLAN_TEXT_FIELDS = {"name": ("计划名称", 100), "inspector": ("巡检人", 50), "remark": ("备注", 500)}
IMPORTED_PLAN_NAME = "{period} 例行巡检"


def clean_text(form, field: str, label: str, limit: int) -> str:
    value = (form.get(field) or "").strip()
    if len(value) > limit:
        raise EquipmentError(f"{label}不能超过 {limit} 个字符。")
    return value


def clean_choice(form, field: str, options: tuple[str, ...], label: str) -> str:
    value = (form.get(field) or "").strip()
    if value not in ("", *options):
        raise EquipmentError(f"{label}取值无效：{value}")
    return value


def parse_ids(values) -> list[int]:
    try:
        return list(dict.fromkeys(int(value) for value in values))
    except (TypeError, ValueError):
        raise EquipmentError("设备选择无效。") from None


def table_names(connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def migrate_legacy_tables(connection: sqlite3.Connection) -> None:
    """将旧版 repairs / inspections 表迁移为维修工单和巡检计划。"""
    tables = table_names(connection)
    if "repairs" in tables:
        for row in connection.execute("SELECT * FROM repairs ORDER BY reported_on, id").fetchall():
            insert_repair(
                connection, row["device_id"], row["reported_on"], row["fault"], action=row["action"],
                completed_on=row["completed_on"], status=REPAIR_STATUSES[2] if row["completed_on"] else REPAIR_STATUSES[1],
            )
        connection.execute("DROP TABLE repairs")
    if "inspections" in tables:
        for row in connection.execute("SELECT * FROM inspections ORDER BY period, inspected_on, id").fetchall():
            insert_inspection(
                connection, row["device_id"], row["period"], row["inspected_on"], row["result"],
                row["findings"], row["inspector"],
            )
        connection.execute("DROP TABLE inspections")


# ---------- 维修工单 ----------

def next_order_no(connection: sqlite3.Connection, reported_on: str) -> str:
    prefix = f"WX{reported_on.replace('-', '')}-"
    rows = connection.execute("SELECT order_no FROM repair_orders WHERE order_no LIKE ?", (f"{prefix}%",))
    used = [int(number[len(prefix):]) for (number,) in rows if number[len(prefix):].isdigit()]
    return f"{prefix}{max(used, default=0) + 1:02d}"


def insert_repair(connection, device_id, reported_on, fault, *, status=REPAIR_STATUSES[0], **fields) -> int:
    now = timestamp()
    values = {
        field: "" for field in REPAIR_COLUMNS
    } | fields | {
        "order_no": next_order_no(connection, reported_on), "device_id": device_id, "reported_on": reported_on,
        "fault": fault, "status": status, "created_at": now, "updated_at": now,
    }
    try:
        cursor = connection.execute(
            f"INSERT INTO repair_orders ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)})",
            list(values.values()),
        )
    except sqlite3.IntegrityError as error:
        raise EquipmentError("设备不存在。") from error
    return cursor.lastrowid


def clean_repair(form) -> dict[str, str]:
    values = {field: clean_text(form, field, label, limit) for field, (label, limit) in REPAIR_TEXT_FIELDS.items()}
    for field, label in REPAIR_DATE_FIELDS.items():
        values[field] = normalize_date(form.get(field), label)
    values["warranty"] = clean_choice(form, "warranty", YES_NO, "是否保修期内")
    values["works_normally"] = clean_choice(form, "works_normally", YES_NO, "设备是否正常使用")
    values["has_issue"] = clean_choice(form, "has_issue", ISSUE_OPTIONS, "是否有遗留问题")
    values["status"] = (form.get("status") or "").strip() or REPAIR_STATUSES[0]
    if values["status"] not in REPAIR_STATUSES:
        raise EquipmentError(f"修复状态无效：{values['status']}")
    if not values["reported_on"]:
        raise EquipmentError("请填写报修时间。")
    if not values["fault"]:
        raise EquipmentError("请填写故障现象。")
    for field in ("accepted_on", "completed_on", "signed_on"):
        if values[field] and values[field] < values["reported_on"]:
            raise EquipmentError(f"{REPAIR_DATE_FIELDS[field]}不能早于报修时间。")
    if values["status"] in OPEN_REPAIR_STATUSES and values["completed_on"]:
        raise EquipmentError("已填写修复日期，请将修复状态改为“已修复”或“无法修复”。")
    if values["status"] not in OPEN_REPAIR_STATUSES and not values["completed_on"]:
        raise EquipmentError("请填写修复日期。")
    if values["has_issue"] == "有" and not values["remaining_issue"]:
        raise EquipmentError("请填写遗留问题。")
    return values


def sync_device_status(connection: sqlite3.Connection, device_id: int) -> None:
    """有未完成工单时设备记为维修中；全部关闭且最近一单已修复时恢复为在用。"""
    device = connection.execute("SELECT status FROM devices WHERE id = ?", (device_id,)).fetchone()
    orders = connection.execute(
        "SELECT status FROM repair_orders WHERE device_id = ? ORDER BY reported_on DESC, id DESC", (device_id,),
    ).fetchall()
    if any(order["status"] in OPEN_REPAIR_STATUSES for order in orders):
        target = "维修中" if device["status"] == "在用" else device["status"]
    elif orders and orders[0]["status"] == REPAIR_STATUSES[2] and device["status"] == "维修中":
        target = "在用"
    else:
        return
    if target != device["status"]:
        connection.execute("UPDATE devices SET status = ?, updated_at = ? WHERE id = ?", (target, timestamp(), device_id))


def save_repair(database: Path, form, order_id: int | None = None) -> int:
    values = clean_repair(form)
    with connect(database) as connection:
        if order_id is None:
            [device_id] = parse_ids([form.get("device_id")]) if form.get("device_id") else [0]
            if connection.execute("SELECT 1 FROM devices WHERE id = ?", (device_id,)).fetchone() is None:
                raise EquipmentError("请选择要报修的设备。")
            reported_on, fault, status = values.pop("reported_on"), values.pop("fault"), values.pop("status")
            order_id = insert_repair(connection, device_id, reported_on, fault, status=status, **values)
        else:
            order = connection.execute("SELECT device_id FROM repair_orders WHERE id = ?", (order_id,)).fetchone()
            if order is None:
                raise EquipmentError("维修工单不存在。")
            device_id = order["device_id"]
            assignments = ", ".join(f"{field} = ?" for field in values)
            connection.execute(
                f"UPDATE repair_orders SET {assignments}, updated_at = ? WHERE id = ?",
                [*values.values(), timestamp(), order_id],
            )
        sync_device_status(connection, device_id)
        return order_id


REPAIR_SELECT = """SELECT r.*, d.serial_no, d.model, d.device_type, d.plate_no, d.department, d.installed_on,
    d.contact, d.phone FROM repair_orders r JOIN devices d ON d.id = r.device_id"""


def find_repair(database: Path, order_id: int) -> sqlite3.Row | None:
    with connect(database) as connection:
        return connection.execute(f"{REPAIR_SELECT} WHERE r.id = ?", (order_id,)).fetchone()


def list_repairs(database: Path, *, device_id: int | None = None, status: str = "", q: str = "") -> list[sqlite3.Row]:
    clauses, params = [], []
    if device_id is not None:
        clauses.append("r.device_id = ?")
        params.append(device_id)
    if status:
        clauses.append("r.status = ?")
        params.append(status)
    if q:
        fields = ("r.order_no", "d.serial_no", "d.plate_no", "r.reporter", "r.fault")
        clauses.append("(" + " OR ".join(f"{field} LIKE ?" for field in fields) + ")")
        params += [f"%{q}%"] * len(fields)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect(database) as connection:
        return connection.execute(f"{REPAIR_SELECT} {where} ORDER BY r.reported_on DESC, r.id DESC", params).fetchall()


def set_repair_archive(database: Path, order_id: int, relative_path: str) -> str:
    """登记签字回传件，返回被替换的旧文件路径。"""
    with connect(database) as connection:
        order = connection.execute("SELECT archive_file FROM repair_orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise EquipmentError("维修工单不存在。")
        connection.execute(
            "UPDATE repair_orders SET archive_file = ?, updated_at = ? WHERE id = ?",
            (relative_path, timestamp(), order_id),
        )
        return order["archive_file"]


# ---------- 巡检计划 ----------

def clean_plan(form) -> dict[str, str]:
    values = {field: clean_text(form, field, label, limit) for field, (label, limit) in PLAN_TEXT_FIELDS.items()}
    values["start_on"] = normalize_date(form.get("start_on"), "计划开始日期")
    values["end_on"] = normalize_date(form.get("end_on"), "计划结束日期")
    if not values["name"]:
        raise EquipmentError("请填写计划名称。")
    if not values["start_on"]:
        raise EquipmentError("请填写计划开始日期。")
    if values["end_on"] and values["end_on"] < values["start_on"]:
        raise EquipmentError("计划结束日期不能早于开始日期。")
    values["period"] = (form.get("period") or "").strip().upper() or period_of(values["start_on"])
    if not PERIOD_PATTERN.fullmatch(values["period"]):
        raise EquipmentError("巡检季度格式应为 2025-Q1。")
    return values


def insert_plan(connection: sqlite3.Connection, values: dict[str, str]) -> int:
    now = timestamp()
    columns = [*values, "created_at", "updated_at"]
    cursor = connection.execute(
        f"INSERT INTO inspection_plans ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [*values.values(), now, now],
    )
    return cursor.lastrowid


def insert_plan_items(connection: sqlite3.Connection, plan_id: int, device_ids: list[int]) -> int:
    known = {row[0] for row in connection.execute(
        f"SELECT id FROM devices WHERE id IN ({', '.join('?' for _ in device_ids)})", device_ids,
    )} if device_ids else set()
    if missing := [device_id for device_id in device_ids if device_id not in known]:
        raise EquipmentError(f"设备不存在：{missing[0]}")
    now = timestamp()
    added = 0
    for device_id in device_ids:
        cursor = connection.execute(
            "INSERT INTO inspection_items (plan_id, device_id, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(plan_id, device_id) DO NOTHING",
            (plan_id, device_id, now),
        )
        added += cursor.rowcount
    return added


def create_plan(database: Path, form, device_ids) -> int:
    values = clean_plan(form)
    device_ids = parse_ids(device_ids)
    if not device_ids:
        raise EquipmentError("请至少选择一台巡检设备。")
    with connect(database) as connection:
        plan_id = insert_plan(connection, values)
        insert_plan_items(connection, plan_id, device_ids)
        return plan_id


def update_plan(database: Path, plan_id: int, form) -> None:
    values = clean_plan(form)
    with connect(database) as connection:
        assignments = ", ".join(f"{field} = ?" for field in values)
        cursor = connection.execute(
            f"UPDATE inspection_plans SET {assignments}, updated_at = ? WHERE id = ?",
            [*values.values(), timestamp(), plan_id],
        )
        if cursor.rowcount == 0:
            raise EquipmentError("巡检计划不存在。")


def add_plan_devices(database: Path, plan_id: int, device_ids) -> int:
    device_ids = parse_ids(device_ids)
    if not device_ids:
        raise EquipmentError("请选择要加入计划的设备。")
    with connect(database) as connection:
        return insert_plan_items(connection, plan_id, device_ids)


def remove_plan_item(database: Path, item_id: int) -> int:
    with connect(database) as connection:
        item = connection.execute(
            """SELECT i.plan_id, i.result, (SELECT COUNT(*) FROM inspection_photos p WHERE p.item_id = i.id) AS photos
            FROM inspection_items i WHERE i.id = ?""", (item_id,),
        ).fetchone()
        if item is None:
            raise EquipmentError("巡检设备不存在。")
        if item["result"] != PENDING_RESULT or item["photos"]:
            raise EquipmentError("已登记巡检结果或图片的设备不能移出计划。")
        connection.execute("DELETE FROM inspection_items WHERE id = ?", (item_id,))
        return item["plan_id"]


PLAN_SUMMARY = """SELECT p.*,
    COUNT(i.id) AS devices,
    COALESCE(SUM(i.result = '待巡检'), 0) AS pending,
    COALESCE(SUM(i.result = '异常'), 0) AS abnormal
    FROM inspection_plans p LEFT JOIN inspection_items i ON i.plan_id = p.id"""


def list_plans(database: Path, period: str = "") -> list[sqlite3.Row]:
    where, params = ("WHERE p.period = ?", [period]) if period else ("", [])
    with connect(database) as connection:
        return connection.execute(
            f"{PLAN_SUMMARY} {where} GROUP BY p.id ORDER BY p.period DESC, p.start_on DESC, p.id DESC", params,
        ).fetchall()


def find_plan(database: Path, plan_id: int) -> sqlite3.Row | None:
    with connect(database) as connection:
        return connection.execute(f"{PLAN_SUMMARY} WHERE p.id = ? GROUP BY p.id", (plan_id,)).fetchone()


def list_periods(database: Path) -> list[str]:
    with connect(database) as connection:
        return [row[0] for row in connection.execute("SELECT DISTINCT period FROM inspection_plans ORDER BY period DESC")]


ITEM_SELECT = """SELECT i.*, d.serial_no, d.model, d.device_type, d.plate_no, d.vehicle_type, d.department,
    d.status AS device_status, d.contact, d.phone, d.iot_card, d.terminal_id,
    p.name AS plan_name, p.period, (SELECT COUNT(*) FROM inspection_photos f WHERE f.item_id = i.id) AS photos
    FROM inspection_items i JOIN devices d ON d.id = i.device_id JOIN inspection_plans p ON p.id = i.plan_id"""


def list_plan_items(database: Path, plan_id: int) -> list[sqlite3.Row]:
    with connect(database) as connection:
        return connection.execute(
            f"{ITEM_SELECT} WHERE i.plan_id = ? ORDER BY d.department, d.plate_no, d.serial_no", (plan_id,),
        ).fetchall()


def find_item(database: Path, item_id: int) -> sqlite3.Row | None:
    with connect(database) as connection:
        return connection.execute(f"{ITEM_SELECT} WHERE i.id = ?", (item_id,)).fetchone()


def list_inspections(database: Path, *, device_id: int | None = None, period: str = "") -> list[sqlite3.Row]:
    """已登记结果的巡检记录（不含待巡检）。"""
    clauses, params = ["i.result <> ?"], [PENDING_RESULT]
    if device_id is not None:
        clauses.append("i.device_id = ?")
        params.append(device_id)
    if period:
        clauses.append("p.period = ?")
        params.append(period)
    with connect(database) as connection:
        return connection.execute(
            f"{ITEM_SELECT} WHERE {' AND '.join(clauses)} ORDER BY p.period DESC, i.inspected_on DESC, i.id DESC",
            params,
        ).fetchall()


def record_item(database: Path, item_id: int, form) -> None:
    result = (form.get("result") or "").strip() or PENDING_RESULT
    if result not in (PENDING_RESULT, *INSPECTION_RESULTS):
        raise EquipmentError(f"巡检状态无效：{result}")
    findings = clean_text(form, "findings", "故障原因", 500)
    inspector = clean_text(form, "inspector", "巡检人", 50)
    inspected_on = normalize_date(form.get("inspected_on"), "巡检日期")
    if result != PENDING_RESULT and not inspected_on:
        raise EquipmentError("请填写巡检日期。")
    if result == "异常" and not findings:
        raise EquipmentError("巡检异常时请填写故障原因。")
    with connect(database) as connection:
        cursor = connection.execute(
            "UPDATE inspection_items SET result = ?, findings = ?, inspected_on = ?, inspector = ?, updated_at = ?"
            " WHERE id = ?",
            (result, findings, inspected_on, inspector, timestamp(), item_id),
        )
        if cursor.rowcount == 0:
            raise EquipmentError("巡检设备不存在。")


def insert_inspection(connection, device_id, period, inspected_on, result, findings="", inspector="") -> int:
    """导入历史巡检：归入该季度的“例行巡检”计划。"""
    name = IMPORTED_PLAN_NAME.format(period=period)
    plan = connection.execute(
        "SELECT id, start_on FROM inspection_plans WHERE period = ? AND name = ?", (period, name),
    ).fetchone()
    if plan is None:
        plan_id = insert_plan(connection, {"name": name, "period": period, "start_on": inspected_on})
    else:
        plan_id = plan["id"]
        if inspected_on < plan["start_on"]:
            connection.execute("UPDATE inspection_plans SET start_on = ? WHERE id = ?", (inspected_on, plan_id))
    try:
        cursor = connection.execute(
            "INSERT INTO inspection_items (plan_id, device_id, result, findings, inspected_on, inspector, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (plan_id, device_id, result, findings, inspected_on, inspector, timestamp()),
        )
    except sqlite3.IntegrityError as error:
        if "UNIQUE" in str(error):
            raise EquipmentError(f"该设备在 {period} 已有巡检记录。") from error
        raise EquipmentError("设备不存在。") from error
    return cursor.lastrowid


def add_photo(connection: sqlite3.Connection, item_id: int, label: str, relative_path: str) -> int:
    cursor = connection.execute(
        "INSERT INTO inspection_photos (item_id, label, path, created_at) VALUES (?, ?, ?, ?)",
        (item_id, label, relative_path, timestamp()),
    )
    return cursor.lastrowid


def list_photos(database: Path, item_id: int) -> list[sqlite3.Row]:
    with connect(database) as connection:
        return connection.execute(
            "SELECT * FROM inspection_photos WHERE item_id = ? ORDER BY id", (item_id,),
        ).fetchall()


def find_photo(database: Path, photo_id: int) -> sqlite3.Row | None:
    with connect(database) as connection:
        return connection.execute("SELECT * FROM inspection_photos WHERE id = ?", (photo_id,)).fetchone()


def photo_paths(database: Path) -> set[str]:
    with connect(database) as connection:
        return {row[0] for row in connection.execute("SELECT path FROM inspection_photos")}


def delete_photo(database: Path, photo_id: int) -> sqlite3.Row | None:
    with connect(database) as connection:
        photo = connection.execute("SELECT * FROM inspection_photos WHERE id = ?", (photo_id,)).fetchone()
        if photo is not None:
            connection.execute("DELETE FROM inspection_photos WHERE id = ?", (photo_id,))
        return photo
