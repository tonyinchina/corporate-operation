from datetime import date
from pathlib import Path

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .equipment_db import (
    DEVICE_FIELDS, DEVICE_STATUSES, INSPECTION_RESULTS, NETWORKS, PERIOD_PATTERN, REPAIR_STATUSES, VEHICLE_FIELDS,
    EquipmentError, add_inspection, add_repair, clean_device, complete_repair, delete_vehicle, find_device,
    find_vehicle, initialize, list_departments, list_devices, list_inspections, list_periods, list_repairs,
    list_uninspected, list_vehicles, period_of, save_device, save_vehicle,
)


def create_blueprint(database: Path) -> Blueprint:
    blueprint = Blueprint(
        "equipment", __name__, template_folder="templates",
        static_folder="static", static_url_path="/equipment/static",
    )
    initialize(database)

    def device_or_404(device_id):
        device = find_device(database, device_id)
        if device is None:
            abort(404, description="设备不存在。")
        return device

    def device_form(device):
        values = dict(device) if device else {"status": DEVICE_STATUSES[0]}
        error = None
        if request.method == "POST":
            try:
                device_id = save_device(database, clean_device(request.form), device["id"] if device else None)
            except EquipmentError as exc:
                values, error = request.form, str(exc)
            else:
                flash("设备台账已保存。")
                return redirect(url_for("equipment.device_detail", device_id=device_id), code=303)
        page = render_template(
            "equipment/device_form.html", device=device, values=values, error=error,
            fields=DEVICE_FIELDS, statuses=DEVICE_STATUSES, networks=NETWORKS,
        )
        return (page, 400) if error else page

    @blueprint.get("/equipment")
    def devices():
        filters = {key: request.args.get(key, "").strip() for key in ("q", "department", "status")}
        if filters["status"] and filters["status"] not in DEVICE_STATUSES:
            abort(400, description="使用状态筛选无效。")
        return render_template(
            "equipment/devices.html", devices=list_devices(database, **filters), filters=filters,
            departments=list_departments(database), statuses=DEVICE_STATUSES,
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
        today = date.today().isoformat()
        return render_template(
            "equipment/device_detail.html", device=device, fields=DEVICE_FIELDS,
            repairs=list_repairs(database, device_id=device_id),
            inspections=list_inspections(database, device_id=device_id),
            results=INSPECTION_RESULTS, today=today, period=period_of(today),
        )

    @blueprint.post("/equipment/devices/<int:device_id>/repairs")
    def add_repair_record(device_id):
        device_or_404(device_id)
        try:
            add_repair(database, device_id, request.form)
        except EquipmentError as error:
            flash(str(error), "error")
        else:
            flash("维修记录已登记。")
        return redirect(url_for("equipment.device_detail", device_id=device_id, _anchor="repairs"), code=303)

    @blueprint.post("/equipment/repairs/<int:repair_id>/complete")
    def complete_repair_record(repair_id):
        try:
            device_id = complete_repair(database, repair_id, request.form)
        except EquipmentError as error:
            abort(400, description=str(error))
        flash("维修已标记完成。")
        return redirect(url_for("equipment.device_detail", device_id=device_id, _anchor="repairs"), code=303)

    @blueprint.post("/equipment/devices/<int:device_id>/inspections")
    def add_inspection_record(device_id):
        device = device_or_404(device_id)
        period = request.form.get("period", "")
        try:
            period = add_inspection(database, device_id, request.form)
        except EquipmentError as error:
            flash(f"{device['serial_no']}：{error}", "error")
        else:
            flash(f"{device['serial_no']} 的 {period} 巡检已登记。")
        if request.form.get("return_to") == "inspections" and PERIOD_PATTERN.fullmatch(period):
            return redirect(url_for("equipment.inspections", period=period), code=303)
        return redirect(url_for("equipment.device_detail", device_id=device_id, _anchor="inspections"), code=303)

    @blueprint.get("/equipment/repairs")
    def repairs():
        status = request.args.get("status", "")
        if status and status not in REPAIR_STATUSES:
            abort(400, description="维修状态筛选无效。")
        return render_template(
            "equipment/repairs.html", repairs=list_repairs(database, status=status),
            status=status, statuses=REPAIR_STATUSES,
        )

    @blueprint.get("/equipment/inspections")
    def inspections():
        today = date.today().isoformat()
        period = request.args.get("period", "").strip() or period_of(today)
        if not PERIOD_PATTERN.fullmatch(period):
            abort(400, description="巡检季度格式应为 2025-Q1。")
        return render_template(
            "equipment/inspections.html", period=period, today=today,
            periods=sorted({period, *list_periods(database)}, reverse=True),
            inspections=list_inspections(database, period=period),
            pending=list_uninspected(database, period),
        )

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
        )
        return (page, 400) if error else page

    @blueprint.post("/equipment/vehicles/<int:vehicle_id>/delete")
    def remove_vehicle(vehicle_id: int):
        if not delete_vehicle(database, vehicle_id):
            abort(404, description="车辆不存在。")
        flash("车辆档案已删除。")
        return redirect(url_for("equipment.vehicles"), code=303)

    return blueprint
