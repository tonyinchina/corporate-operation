import argparse
import csv
from pathlib import Path
import re

from .equipment_db import (
    DEVICE_FIELDS, EQUIPMENT_DATABASE, UNRECORDED_RESULT, EquipmentError, clean_device, connect,
    initialize, insert_device, insert_inspection, insert_repair, normalize_date,
)


REPAIR_COLUMN = re.compile(r"维修记录（(\d{4})年）")
ENTRY_SEPARATOR = re.compile(r"[；;]")
DATED_ENTRY = re.compile(r"(\d{4}[-./]\d{1,2}[-./]\d{1,2})\s*(.*)", re.S)
COMPLETED_WORDS = ("修复", "正常")
QUARTERS = ("Q1", "Q2", "Q3", "Q4")


def split_repairs(row: dict, line: int, report: dict) -> tuple[list[tuple[str, str]], list[str]]:
    entries, notes = [], []
    for header, text in row.items():
        if not REPAIR_COLUMN.fullmatch(header or "") or not isinstance(text, str):
            continue
        for entry in filter(None, (part.strip() for part in ENTRY_SEPARATOR.split(text))):
            match = DATED_ENTRY.match(entry)
            try:
                reported_on = normalize_date(match[1], "维修日期") if match else ""
            except EquipmentError:
                reported_on = ""
            if reported_on and match[2].strip():
                entries.append((reported_on, match[2].strip()))
            else:
                notes.append(entry)
                report["warnings"].append(f"第 {line} 行：维修记录“{entry}”没有有效日期，已写入备注")
    return entries, notes


def import_device_list(database: Path, source: Path, year: int) -> dict:
    initialize(database)
    report = {"devices": 0, "repairs": 0, "inspections": 0, "skipped": [], "warnings": []}
    with source.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    with connect(database) as connection:
        known = {row["serial_no"] for row in connection.execute("SELECT serial_no FROM devices")}
        imported = set()
        for line, row in enumerate(rows, start=2):
            serial = (row.get("设备序列号") or "").strip()
            if not serial:
                report["skipped"].append(f"第 {line} 行：缺少设备序列号")
                continue
            if serial in imported:
                report["skipped"].append(f"第 {line} 行：设备序列号 {serial} 在文件中重复，已保留首次出现的行，请核对后手工补录")
                continue
            if serial in known:
                report["skipped"].append(f"第 {line} 行：设备序列号 {serial} 已在系统中")
                continue
            form = {field: row.get(label) for field, label in DEVICE_FIELDS.items()}
            try:
                form["installed_on"] = normalize_date(form["installed_on"], "首次安装日期")
            except EquipmentError as error:
                report["warnings"].append(f"第 {line} 行：{error}，已留空")
                form["installed_on"] = ""
            entries, notes = split_repairs(row, line, report)
            form["remark"] = "；".join(filter(None, [(form["remark"] or "").strip(), *notes]))
            try:
                device_id = insert_device(connection, clean_device(form))
            except EquipmentError as error:
                report["skipped"].append(f"第 {line} 行：{error}")
                continue
            imported.add(serial)
            report["devices"] += 1
            for reported_on, fault in entries:
                done = any(word in fault for word in COMPLETED_WORDS)
                insert_repair(connection, device_id, reported_on, fault, completed_on=reported_on if done else "")
                report["repairs"] += 1
            for quarter in QUARTERS:
                inspected = (row.get(f"巡检日期（{quarter}）") or "").strip()
                findings = (row.get(f"巡检结果（{quarter}）") or "").strip()
                if not inspected and not findings:
                    continue
                try:
                    inspected_on = normalize_date(inspected, "巡检日期")
                except EquipmentError:
                    inspected_on = ""
                if not inspected_on:
                    report["warnings"].append(f"第 {line} 行：{quarter} 巡检缺少有效日期，未导入“{findings or inspected}”")
                    continue
                insert_inspection(connection, device_id, f"{year}-{quarter}", inspected_on, UNRECORDED_RESULT, findings)
                report["inspections"] += 1
    return report


def main():
    parser = argparse.ArgumentParser(description="从设备清单 CSV 导入设备台账、维修记录和巡检记录")
    parser.add_argument("source", type=Path, help="设备清单 CSV")
    parser.add_argument("--db", type=Path, default=EQUIPMENT_DATABASE)
    parser.add_argument("--year", type=int, required=True, help="CSV 中 Q1–Q4 巡检列所属年份，例如 2025")
    args = parser.parse_args()
    try:
        report = import_device_list(args.db.resolve(), args.source, args.year)
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        parser.error(str(error))
    print(f"导入设备 {report['devices']} 台，维修记录 {report['repairs']} 条，巡检记录 {report['inspections']} 条。")
    for title, key in (("跳过", "skipped"), ("提醒", "warnings")):
        for message in report[key]:
            print(f"[{title}] {message}")


if __name__ == "__main__":
    main()
