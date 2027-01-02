from datetime import date
from io import BytesIO
import json
from pathlib import Path

from flask import (
    Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, session, url_for,
)

from ..web.pagination import DEFAULT_PAGE_SIZE, PAGE_SIZES, last_page, pagination_args
from .equipment_db import (
    DEVICE_CATEGORIES, DEVICE_FIELDS, DEVICE_STATUSES, INSPECTION_RESULTS, ISSUE_OPTIONS, NETWORKS, PENDING_RESULT, PERIOD_PATTERN,
    REPAIR_STATUSES, SIGNOFF_FIELDS, VEHICLE_FIELDS, YES_NO, EquipmentError, add_photo, add_plan_devices, clean_device, connect,
    create_plan, delete_photo, delete_repair, delete_vehicle, find_device, find_item, find_photo, find_plan, find_repair,
    find_vehicle, initialize, list_departments, list_device_types, list_devices, list_inspections, list_periods, list_photos,
    list_plan_items, list_plans, list_repairs, list_vehicles, period_of, photo_paths, record_item, remove_plan_item,
    save_device, save_repair, save_vehicle, set_repair_archive, update_plan,
)
from .equipment_files import (
    MAX_IMAGE_SIZE, clean_label, load_customers, load_photo_labels, load_selection, read_upload, remove_file, resolve,
    save_inspection_photo, rename_repair_voucher, save_repair_voucher,
)
from .excel_pdf import xlsx_to_pdf
from .repair_form import fill_repair_order
from .voucher_ocr import recognize_voucher


PHOTO_ROWS = 6
DEVICE_FILTERS = ("q", "department", "status", "device_category", "device_type")
MAX_PHOTO_UPLOAD = 100 * 1024 * 1024
# 端点 → (请求体上限, 表单项上限)，由 app.py 在 CSRF 校验前应用
REQUEST_LIMITS = {
    "equipment.inspection_item": (MAX_PHOTO_UPLOAD, 200),
    "equipment.repair_archive_upload": (MAX_IMAGE_SIZE + 64 * 1024, 10),
    "equipment.new_plan": (1024 * 1024, 20000),
    "equipment.add_devices_to_plan": (1024 * 1024, 20000),
}
XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
VOUCHER_SESSION_KEY = "repair_voucher"
SIGNOFF_LABELS = {
    "works_normally": "设备是否正常使用", "has_issue": "是否有遗留问题", "remaining_issue": "遗留问题",
    "signer": "签收人", "signed_on": "签收日期",
}
PDF_MIMETYPE = "application/pdf"


def compact_code(text: str) -> str:
    return "".join(char for char in (text or "").upper() if char.isalnum())


def form_file_stem(order) -> str:
    return f"硬件维修服务单_{order['reported_on'].replace('-', '')}"


def create_blueprint(database: Path, files_root: Path | None = None, selection_cache: Path | None = None) -> Blueprint:
    blueprint = Blueprint(
        "equipment", __name__, template_folder="templates",
        static_folder="static", static_url_path="/equipment/static",
    )
    initialize(database)
    files_root = files_root or database.parent / "equipment"
    selection_cache = selection_cache or database.parent.parent / "cache/equipment_selection.json"

    def device_or_404(device_id):
        device = find_device(database, device_id)
        if device is None:
            abort(404, description="设备不存在。")
        return device

    def repair_or_404(order_id):
        order = find_repair(database, order_id)
        if order is None:
            abort(404, description="维修工单不存在。")
        return order

    def plan_or_404(plan_id):
        plan = find_plan(database, plan_id)
        if plan is None:
            abort(404, description="巡检计划不存在。")
        return plan

    def item_or_404(item_id):
        item = find_item(database, item_id)
        if item is None:
            abort(404, description="巡检设备不存在。")
        return item

    def photo_labels(new_label=None):
        try:
            return load_photo_labels(selection_cache, new_label)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, EquipmentError):
            current_app.logger.exception("Cannot read or write equipment selection cache")
            abort(500, description="无法读取或写入图片标签选项缓存，请检查 cache/equipment_selection.json。")

    def customer_options(new_customer=None):
        try:
            return load_customers(selection_cache, new_customer)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, EquipmentError):
            current_app.logger.exception("Cannot read or write equipment selection cache")
            abort(500, description="无法读取或写入客户名称选项缓存，请检查 cache/equipment_selection.json。")

    def send_archived(relative, **options):
        try:
            path = resolve(files_root, relative)
        except EquipmentError:
            abort(404)
        if not path.is_file():
            abort(404, description="归档文件不存在。")
        return send_file(path, **options)

    def device_form(device):
        values = dict(device) if device else {"status": DEVICE_STATUSES[0], "device_category": DEVICE_CATEGORIES[0]}
        device_types, vehicles = [], {}
        if device is not None:
            try:
                device_types = load_selection(selection_cache, "device_type", tuple(list_device_types(database)))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError, EquipmentError):
                current_app.logger.exception("Cannot read or write equipment selection cache")
                abort(500, description="无法读取或写入设备类型选项缓存，请检查 cache/equipment_selection.json。")
            vehicles = {vehicle["plate_no"].upper(): vehicle for vehicle in list_vehicles(database, in_service_only=True)}
            vehicle = vehicles.get(device["plate_no"].upper())
            if vehicle is not None:
                values["department"] = vehicle["department"]
        error = None
        if request.method == "POST":
            submitted = request.form.to_dict()
            try:
                if device is not None:
                    device_type = submitted.get("device_type", device["device_type"]).strip()
                    plate_no = submitted.get("plate_no", device["plate_no"]).strip()
                    vehicle = vehicles.get(plate_no.upper())
                    same_plate = plate_no.upper() == device["plate_no"].upper()
                    submitted["device_type"] = device_type
                    if vehicle is not None:
                        submitted.update(plate_no=vehicle["plate_no"], department=vehicle["department"])
                    elif same_plate:
                        submitted.update(plate_no=device["plate_no"], department=device["department"])
                    else:
                        submitted.update(plate_no="", department="")
                    if plate_no and vehicle is None and not same_plate:
                        raise EquipmentError("请选择在用车辆。")
                    if device_type and device_type != device["device_type"] and device_type not in device_types:
                        raise EquipmentError("请从配置选项中选择设备类型。")
                cleaned = clean_device(submitted)
                if device is not None:
                    cleaned.update(vehicle_type=device["vehicle_type"], contact=device["contact"], phone=device["phone"])
                device_id = save_device(database, cleaned, device["id"] if device else None)
            except EquipmentError as exc:
                values, error = submitted, str(exc)
            else:
                flash("设备台账已保存。")
                return redirect(url_for("equipment.device_detail", device_id=device_id), code=303)
        page = render_template(
            "equipment/device_form.html", device=device, values=values, error=error,
            fields=DEVICE_FIELDS, categories=DEVICE_CATEGORIES, statuses=DEVICE_STATUSES, networks=NETWORKS,
            device_types=device_types, vehicles=vehicles.values(),
        )
        return (page, 400) if error else page

    @blueprint.get("/equipment")
    def devices():
        filters = {key: request.args.get(key, "").strip() for key in DEVICE_FILTERS}
        if filters["status"] and filters["status"] not in DEVICE_STATUSES:
            abort(400, description="使用状态筛选无效。")
        if filters["device_category"] and filters["device_category"] not in DEVICE_CATEGORIES:
            abort(400, description="设备类别筛选无效。")
        page, page_size = pagination_args("设备")
        matched = list_devices(database, **filters)
        total = len(matched)
        page_count = last_page(total, page_size)
        page = min(page, page_count)
        offset = (page - 1) * page_size
        list_args: dict[str, str | int] = {key: value for key, value in filters.items() if value}
        if page_size != DEFAULT_PAGE_SIZE:
            list_args["page_size"] = page_size
        detail_args = {**list_args, "page": page} if page > 1 else list_args
        return render_template(
            "equipment/devices.html", devices=matched[offset:offset + page_size], filters=filters,
            departments=list_departments(database), statuses=DEVICE_STATUSES, categories=DEVICE_CATEGORIES,
            device_types=list_device_types(database), total=total, offset=offset, page=page, page_count=page_count,
            page_size=page_size, page_sizes=PAGE_SIZES, list_args=list_args, detail_args=detail_args,
        )

    @blueprint.route("/equipment/devices/new", methods=["GET", "POST"])
    def new_device():
        return device_form(None)

    @blueprint.route("/equipment/devices/<int:device_id>/edit", methods=["GET", "POST"])
    def edit_device(device_id):
        return device_form(device_or_404(device_id))

    @blueprint.get("/equipment/devices/<int:device_id>")
    def device_detail(device_id):
        device = device_or_404(device_id)
        list_args = {key: request.args[key] for key in (*DEVICE_FILTERS, "page", "page_size") if key in request.args}
        return render_template(
            "equipment/device_detail.html", device=device, fields=DEVICE_FIELDS, list_args=list_args,
            repairs=list_repairs(database, device_id=device_id),
            inspections=list_inspections(database, device_id=device_id),
        )

    # ---------- 维修工单 ----------

    @blueprint.get("/equipment/repairs")
    def repairs():
        status = request.args.get("status", "")
        q = request.args.get("q", "").strip()
        if status and status not in REPAIR_STATUSES:
            abort(400, description="修复状态筛选无效。")
        return render_template(
            "equipment/repairs.html", repairs=list_repairs(database, status=status, q=q),
            status=status, q=q, statuses=REPAIR_STATUSES,
        )

    @blueprint.post("/equipment/repairs/<int:order_id>/delete")
    def remove_repair(order_id):
        try:
            with connect(database) as connection:
                connection.execute("BEGIN IMMEDIATE")
                order = delete_repair(connection, order_id, request.form.get("created_at", ""))
                if order is None:
                    abort(404, description="该维修工单已不存在，请刷新工单列表。")
                if order["archive_file"]:
                    resolve(files_root, order["archive_file"]).unlink(missing_ok=True)
        except (OSError, EquipmentError):
            current_app.logger.exception("Cannot delete the archive for repair order %s", order_id)
            flash("无法删除归档文件，维修工单未删除。", "error")
        else:
            stash = session.get(VOUCHER_SESSION_KEY)
            if isinstance(stash, dict) and stash.get("order_id") == order_id:
                session.pop(VOUCHER_SESSION_KEY)
            flash(f"维修工单 {order['order_no']} 已删除。")
        return redirect(url_for("equipment.repairs"), code=303)

    def repair_page(order, values, error=None, filters=None, recognized=None, section=None):
        filters = filters or {}
        edit_report = not order or section == "report"
        customers = customer_options() if edit_report else []
        current = (values.get("customer") or "").strip()
        if edit_report and current and current not in customers:
            customers = [*customers, current]
        signoff_ready = order is not None and order["repair_saved"]
        devices = [] if order else list_devices(
            database, department=filters.get("department", ""), device_type=filters.get("device_type", ""),
        )
        page = render_template(
            "equipment/repair_form.html", order=order, values=values, error=error, devices=devices,
            filters=filters, departments=list_departments(database), device_types=list_device_types(database),
            statuses=REPAIR_STATUSES, yes_no=YES_NO, issue_options=ISSUE_OPTIONS, recognized=recognized,
            signoff_labels=SIGNOFF_LABELS, customers=customers, signoff_ready=signoff_ready,
            vehicles=list_vehicles(database, in_service_only=True) if edit_report else [], section=section,
        )
        return (page, 400) if error else page

    def repair_form_data():
        """「新建客户名称」优先于下拉选择。"""
        form = request.form.copy()
        new_customer = form.pop("new_customer", "").strip()
        if new_customer:
            form["customer"] = new_customer
        return form

    def remember_customer(form):
        customer = (form.get("customer") or "").strip()
        if customer:
            customer_options(customer)

    def device_filters(source):
        return {key: source.get(key, "").strip() for key in ("department", "device_type")}

    @blueprint.route("/equipment/repairs/new", methods=["GET", "POST"])
    def new_repair():
        filters = device_filters(request.values)
        if request.method == "POST":
            form = repair_form_data()
            try:
                order_id = save_repair(database, form)
            except EquipmentError as exc:
                return repair_page(None, form, str(exc), filters)
            remember_customer(form)
            flash(f"维修工单 {find_repair(database, order_id)['order_no']} 已创建。")
            return redirect(url_for("equipment.repairs"), code=303)
        values = {"reported_on": date.today().isoformat()}
        device_id = request.args.get("device_id", type=int)
        if device_id is not None:
            device = device_or_404(device_id)
            filters = {"department": device["department"], "device_type": device["device_type"]}
            values |= {
                "device_id": str(device_id), "customer": device["department"], "plate_no": device["plate_no"],
                "reporter": device["contact"], "reporter_phone": device["phone"],
            }
        return repair_page(None, values, filters=filters)

    @blueprint.route("/equipment/repairs/<int:order_id>", methods=["GET", "POST"])
    def repair_detail(order_id):
        order = repair_or_404(order_id)
        section = request.args.get("edit")
        if section not in (None, "report", "repair", "signoff"):
            abort(400, description="工单栏目无效。")
        if section == "signoff" and not order["repair_saved"]:
            abort(400, description="请先保存维修记录，再编辑签收记录。")
        if request.method == "POST":
            form = repair_form_data() if section == "report" else request.form
            try:
                save_repair(database, form, order_id, section=section)
            except EquipmentError as exc:
                return repair_page(repair_or_404(order_id), form, str(exc), section=section)
            if section == "report":
                remember_customer(form)
            flash("维修工单已更新。")
            saved_order = repair_or_404(order_id)
            if saved_order["signoff_saved"] and section in (None, "signoff"):
                sync_voucher_name(order_id)
            return redirect(url_for("equipment.repairs"), code=303)
        values, recognized = dict(order), None
        stash = session.pop(VOUCHER_SESSION_KEY, None)
        if (section == "signoff" or (section is None and not order["signoff_saved"])) and isinstance(stash, dict) and stash.get("order_id") == order_id:
            stashed = stash.get("values", {})
            found = {key: stashed[key] for key in SIGNOFF_FIELDS if stashed.get(key)}
            values |= found
            recognized = {"fields": list(found), "notes": stash.get("notes", [])}
        return repair_page(order, values, recognized=recognized, section=section)

    def sync_voucher_name(order_id):
        renamed = previous = None
        try:
            with connect(database) as connection:
                connection.execute("BEGIN IMMEDIATE")
                order = connection.execute(
                    "SELECT archive_file, signed_on FROM repair_orders WHERE id = ?", (order_id,),
                ).fetchone()
                if order is None or not order["archive_file"] or not order["signed_on"]:
                    return
                previous = order["archive_file"]
                try:
                    renamed = rename_repair_voucher(files_root, previous, order["signed_on"])
                except (OSError, EquipmentError):
                    flash(f"签收时间已保存，但归档件 {Path(previous).name} 未能按新日期改名。", "error")
                    return
                if renamed == previous:
                    return
                set_repair_archive(connection, order_id, renamed)
        except Exception:
            if renamed and renamed != previous:
                (files_root / renamed).replace(files_root / previous)
            raise
        flash(f"归档件已按签收时间改名为 {Path(renamed).name}。")

    def recognize_into_session(order, data):
        result = recognize_voucher(data, earliest=order["reported_on"])
        notes = list(result.notes)
        if order["serial_no"] and result.serial_no and compact_code(result.serial_no) != compact_code(order["serial_no"]):
            notes.append(f"识别到的序列号 {result.serial_no} 与本工单设备 {order['serial_no']} 不一致，请确认上传的是否为本工单。")
        if result.order_no and result.order_no != order["order_no"]:
            notes.append(f"识别到的工单号 {result.order_no} 与本工单 {order['order_no']} 不一致，请确认上传的是否为本工单。")
        session[VOUCHER_SESSION_KEY] = {"order_id": order["id"], "values": result.values, "notes": notes}
        return result

    def back_to_signoff(order_id, anchor="signoff"):
        edit = {"edit": "signoff"} if request.args.get("edit") == "signoff" else {}
        return redirect(url_for("equipment.repair_detail", order_id=order_id, _anchor=anchor, **edit), code=303)

    def require_open_signoff(order):
        if order["signoff_saved"] and request.args.get("edit") != "signoff":
            abort(400, description="签收记录已保存，工单仅供查看。")

    @blueprint.post("/equipment/repairs/<int:order_id>/archive")
    def repair_archive_upload(order_id):
        order = repair_or_404(order_id)
        require_open_signoff(order)
        if not order["repair_saved"]:
            abort(400, description="请先保存维修记录，再上传签字工单。")
        upload = request.files.get("archive")
        if upload is None or not upload.filename:
            flash("请选择签字回传的维修工单（PDF 或图片）。", "error")
            return back_to_signoff(order_id, "archive")
        try:
            data = read_upload(upload)
            result = recognize_into_session(order, data)
            day = result.values.get("signed_on") or date.today().isoformat()
            with connect(database) as connection:
                connection.execute("BEGIN IMMEDIATE")
                current = connection.execute(
                    "SELECT archive_file, signoff_saved FROM repair_orders WHERE id = ?", (order_id,)
                ).fetchone()
                if current is None:
                    raise EquipmentError("维修工单不存在。")
                if current["signoff_saved"] and request.args.get("edit") != "signoff":
                    raise EquipmentError("签收记录已保存，工单仅供查看。")
                previous = current["archive_file"]
                relative = save_repair_voucher(files_root, day, data, upload.filename, previous)
                set_repair_archive(connection, order_id, relative)
        except EquipmentError as exc:
            session.pop(VOUCHER_SESSION_KEY, None)
            flash(str(exc), "error")
            return back_to_signoff(order_id, "archive")
        if previous and previous != relative:
            remove_file(files_root, previous)
        flash(f"签字工单已归档为 {Path(relative).name}。")
        return back_to_signoff(order_id)

    @blueprint.post("/equipment/repairs/<int:order_id>/archive/recognize")
    def repair_archive_recognize(order_id):
        order = repair_or_404(order_id)
        require_open_signoff(order)
        if not order["archive_file"]:
            abort(404, description="该工单尚未归档签字件。")
        try:
            data = resolve(files_root, order["archive_file"]).read_bytes()
        except (OSError, EquipmentError):
            abort(404, description="归档文件不存在。")
        recognize_into_session(order, data)
        return back_to_signoff(order_id)

    @blueprint.get("/equipment/repairs/<int:order_id>/form.xlsx")
    def repair_workbook(order_id):
        order = repair_or_404(order_id)
        return send_file(
            BytesIO(fill_repair_order(order)), mimetype=XLSX_MIMETYPE, as_attachment=True,
            download_name=f"{form_file_stem(order)}.xlsx",
        )

    @blueprint.get("/equipment/repairs/<int:order_id>/form.pdf")
    def repair_pdf(order_id):
        order = repair_or_404(order_id)
        try:
            pdf = xlsx_to_pdf(fill_repair_order(order))
        except EquipmentError as exc:
            flash(str(exc), "error")
            return redirect(url_for("equipment.repair_detail", order_id=order_id), code=303)
        return send_file(BytesIO(pdf), mimetype=PDF_MIMETYPE, as_attachment=True, download_name=f"{form_file_stem(order)}.pdf")

    @blueprint.get("/equipment/repairs/<int:order_id>/archive")
    def repair_archive_file(order_id):
        order = repair_or_404(order_id)
        if not order["archive_file"]:
            abort(404, description="该工单尚未归档签字件。")
        name = Path(order["archive_file"]).name
        return send_archived(order["archive_file"], download_name=name)

    # ---------- 巡检计划 ----------

    @blueprint.get("/equipment/inspections")
    def inspections():
        period = request.args.get("period", "").strip().upper()
        if period and not PERIOD_PATTERN.fullmatch(period):
            abort(400, description="巡检季度格式应为 2025-Q1。")
        return render_template(
            "equipment/inspections.html", plans=list_plans(database, period), period=period,
            periods=list_periods(database),
        )

    def candidate_devices(department=""):
        return [device for device in list_devices(database, department=department) if device["status"] != "报废"]

    @blueprint.route("/equipment/inspections/new", methods=["GET", "POST"])
    def new_plan():
        department = request.values.get("department", "").strip()
        if request.method == "POST":
            selected = request.form.getlist("device_ids")
            try:
                plan_id = create_plan(database, request.form, selected)
            except EquipmentError as exc:
                values, error = request.form, str(exc)
            else:
                flash("巡检计划已创建。")
                return redirect(url_for("equipment.plan_detail", plan_id=plan_id), code=303)
        else:
            today = date.today().isoformat()
            period = period_of(today)
            values, error, selected = {"name": f"{period} 例行巡检", "period": period, "start_on": today}, None, None
        page = render_template(
            "equipment/plan_form.html", plan=None, values=values, error=error, department=department,
            departments=list_departments(database), devices=candidate_devices(department),
            selected=None if selected is None else {int(value) for value in selected if value.isdigit()},
        )
        return (page, 400) if error else page

    @blueprint.route("/equipment/inspections/<int:plan_id>", methods=["GET", "POST"])
    def plan_detail(plan_id):
        plan = plan_or_404(plan_id)
        values, error = dict(plan), None
        if request.method == "POST":
            try:
                update_plan(database, plan_id, request.form)
            except EquipmentError as exc:
                values, error = request.form, str(exc)
            else:
                flash("巡检计划已保存。")
                return redirect(url_for("equipment.plan_detail", plan_id=plan_id), code=303)
        items = list_plan_items(database, plan_id)
        in_plan = {item["device_id"] for item in items}
        page = render_template(
            "equipment/plan_detail.html", plan=plan, values=values, error=error, items=items,
            others=[device for device in candidate_devices() if device["id"] not in in_plan],
            today=date.today().isoformat(), pending=PENDING_RESULT,
        )
        return (page, 400) if error else page

    @blueprint.post("/equipment/inspections/<int:plan_id>/devices")
    def add_devices_to_plan(plan_id):
        plan_or_404(plan_id)
        try:
            added = add_plan_devices(database, plan_id, request.form.getlist("device_ids"))
        except EquipmentError as error:
            flash(str(error), "error")
        else:
            flash(f"已加入 {added} 台设备。")
        return redirect(url_for("equipment.plan_detail", plan_id=plan_id, _anchor="items"), code=303)

    @blueprint.post("/equipment/inspections/items/<int:item_id>/remove")
    def remove_item(item_id):
        item = item_or_404(item_id)
        try:
            remove_plan_item(database, item_id)
        except EquipmentError as error:
            flash(str(error), "error")
        else:
            flash(f"{item['serial_no']} 已移出计划。")
        return redirect(url_for("equipment.plan_detail", plan_id=item["plan_id"], _anchor="items"), code=303)

    def photo_groups():
        groups = []
        for index in range(PHOTO_ROWS):
            files = [file for file in request.files.getlist(f"photo_{index}") if file.filename]
            if not files:
                continue
            new_label = request.form.get(f"new_label_{index}", "").strip()
            groups.append((clean_label(new_label or request.form.get(f"label_{index}", "")), bool(new_label), files))
        return groups

    def store_photos(item, groups):
        root_taken = photo_paths(database)
        day = item["inspected_on"] or date.today().isoformat()
        saved = []
        try:
            for label, _, files in groups:
                for file in files:
                    relative = save_inspection_photo(
                        files_root, item["period"], item["plate_no"] or item["serial_no"], label, day, file, root_taken,
                    )
                    saved.append((label, relative))
            with connect(database) as connection:
                for label, relative in saved:
                    add_photo(connection, item["id"], label, relative)
        except Exception:
            for _, relative in saved:
                remove_file(files_root, relative)
            raise
        for label, is_new, _ in groups:
            if is_new:
                photo_labels(label)
        return len(saved)

    @blueprint.route("/equipment/inspections/items/<int:item_id>", methods=["GET", "POST"])
    def inspection_item(item_id):
        item = item_or_404(item_id)
        if request.method == "POST":
            back_to_plan = request.form.get("return_to") == "plan"
            target = (
                url_for("equipment.plan_detail", plan_id=item["plan_id"], _anchor="items") if back_to_plan
                else url_for("equipment.inspection_item", item_id=item_id)
            )
            try:
                groups = photo_groups()
                record_item(database, item_id, request.form)
            except EquipmentError as error:
                flash(f"{item['serial_no']}：{error}", "error")
                return redirect(target, code=303)
            try:
                count = store_photos(find_item(database, item_id), groups)
            except EquipmentError as error:
                flash(f"巡检结果已保存，但图片未上传：{error}", "error")
            else:
                flash(f"{item['serial_no']} 巡检结果已保存" + (f"，上传图片 {count} 张。" if count else "。"))
            return redirect(target, code=303)
        labels = photo_labels()
        return render_template(
            "equipment/inspection_item.html", item=item, photos=list_photos(database, item_id), labels=labels,
            rows=[labels[index] if index < len(labels) else "" for index in range(PHOTO_ROWS)],
            results=(PENDING_RESULT, *INSPECTION_RESULTS), today=date.today().isoformat(),
            fields={key: DEVICE_FIELDS[key] for key in (
                "serial_no", "model", "device_type", "plate_no", "vehicle_type", "department", "iot_card",
                "terminal_id", "contact", "phone",
            )},
        )

    @blueprint.get("/equipment/photos/<int:photo_id>")
    def photo(photo_id):
        record = find_photo(database, photo_id)
        if record is None:
            abort(404)
        return send_archived(record["path"], mimetype="image/jpeg", download_name=Path(record["path"]).name)

    @blueprint.post("/equipment/photos/<int:photo_id>/delete")
    def remove_photo(photo_id):
        record = delete_photo(database, photo_id)
        if record is None:
            abort(404)
        remove_file(files_root, record["path"])
        flash("图片已删除。")
        return redirect(url_for("equipment.inspection_item", item_id=record["item_id"], _anchor="photos"), code=303)

    # ---------- 车辆管理 ----------

    @blueprint.get("/equipment/vehicles")
    def vehicles():
        return render_template("equipment/vehicles.html", vehicles=list_vehicles(database), fields=VEHICLE_FIELDS)

    @blueprint.route("/equipment/vehicles/new", methods=["GET", "POST"])
    @blueprint.route("/equipment/vehicles/<int:vehicle_id>/edit", methods=["GET", "POST"])
    def vehicle_form(vehicle_id: int | None = None):
        vehicle = find_vehicle(database, vehicle_id) if vehicle_id is not None else None
        if vehicle_id is not None and vehicle is None:
            abort(404, description="车辆不存在。")
        values = dict(vehicle) if vehicle is not None else {}
        error = None
        if request.method == "POST":
            try:
                save_vehicle(database, request.form, vehicle_id)
            except EquipmentError as exc:
                values, error = request.form, str(exc)
            else:
                flash("车辆档案已保存。")
                return redirect(url_for("equipment.vehicles"), code=303)
        page = render_template(
            "equipment/vehicle_form.html", vehicle=vehicle, values=values, error=error, fields=VEHICLE_FIELDS,
            yes_no=YES_NO,
        )
        return (page, 400) if error else page

    @blueprint.post("/equipment/vehicles/<int:vehicle_id>/delete")
    def remove_vehicle(vehicle_id: int):
        if not delete_vehicle(database, vehicle_id):
            abort(404, description="车辆不存在。")
        flash("车辆档案已删除。")
        return redirect(url_for("equipment.vehicles"), code=303)

    return blueprint
