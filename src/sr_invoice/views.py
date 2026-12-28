from datetime import datetime
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from threading import Lock

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, session, url_for
from openpyxl import Workbook
from werkzeug.exceptions import RequestEntityTooLarge

from .import_invoices import InvoiceError, atomic_text_writer
from .invoice_db import (
    INVOICE_TYPES, find_invoice, import_folder, initialize, list_invoice_categories, list_invoice_kinds, list_invoices,
    save_invoice_edit, set_booked,
)
from .recommend import load_category_history, recommend_category
from .upload import (
    confirm_upload, discard_draft, list_local_drafts, load_draft, prepare_upload, validate_category,
)


EXPORT_HEADERS = [
    "内部编码", "发票号码", "发票类型", "发票种类", "发票类别", "开票日期", "销售方", "销售方税号",
    "项目名称", "税率", "金额", "税额", "价税合计", "状态", "购买方名称", "购买方纳税人识别号",
]


SELECTION_CACHE_LOCK = Lock()
SELECTION_FIELDS = ("invoice_type", "kind", "category")


def validate_options(values: object) -> list[str]:
    if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip() for value in values):
        raise InvoiceError("发票选项必须是非空字符串组成的 JSON 数组。")
    return list(dict.fromkeys(values))


def load_invoice_selections(database: Path, cache: Path, new_category: str | None = None) -> dict[str, list[str]]:
    with SELECTION_CACHE_LOCK:
        try:
            stored = json.loads(cache.read_text(encoding="utf-8"))
        except FileNotFoundError:
            legacy = cache.with_name("invoice_type.json")
            try:
                old_categories = validate_options(json.loads(legacy.read_text(encoding="utf-8")))
            except FileNotFoundError:
                old_categories = []
            stored = None
            options = {
                "invoice_type": list(INVOICE_TYPES),
                "kind": [],
                "category": sorted(set(list_invoice_categories(database)) | set(old_categories)),
            }
        else:
            if not isinstance(stored, dict) or not all(field in stored for field in SELECTION_FIELDS):
                raise InvoiceError("发票选项缓存缺少发票类型、种类或类别。")
            options = {key: validate_options(values) for key, values in stored.items()}
            if set(options["invoice_type"]) != set(INVOICE_TYPES):
                raise InvoiceError("发票类型选项必须包含进项和销项。")
        options["kind"] = sorted(set(options["kind"]) | set(list_invoice_kinds(database)))
        if new_category is not None and new_category not in options["category"]:
            options["category"] = sorted([*options["category"], new_category])
        if options != stored:
            cache.parent.mkdir(parents=True, exist_ok=True)
            with atomic_text_writer(cache) as stream:
                json.dump(options, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
        return options


def create_blueprint(database: Path, folder: Path, archive: Path, selection_cache: Path) -> Blueprint:
    invoices_blueprint = Blueprint(
        "invoices", __name__, template_folder="templates",
        static_folder="static", static_url_path="/invoices/static",
    )
    initialize(database)
    for kind in INVOICE_TYPES:
        (archive / kind).mkdir(parents=True, exist_ok=True)

    def selections(new_category=None):
        try:
            return load_invoice_selections(database, selection_cache, new_category)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, InvoiceError):
            current_app.logger.exception("Cannot read or write invoice selection cache")
            abort(500, description="无法读取或写入发票选项缓存，请检查文件格式、目录权限或终端日志。")

    def edit_options(invoice, new_category=None):
        options = selections(new_category)
        current = invoice["category"]
        if current and current not in options["category"]:
            options["category"] = sorted([*options["category"], current])
        return options

    def filtered_invoices():
        invoices = list_invoices(database)
        query = request.args.get("q", "").strip()
        status = request.args.get("status", "all")
        invoice_type = request.args.get("invoice_type", "all")
        if status not in {"all", "booked", "pending"}:
            abort(400, description="发票状态筛选无效。")
        if invoice_type != "all" and invoice_type not in INVOICE_TYPES:
            abort(400, description="发票类型筛选无效。")
        matched = [
            invoice for invoice in invoices
            if (status == "all" or invoice["booked"] == (status == "booked"))
            and (invoice_type == "all" or invoice["invoice_type"] == invoice_type)
            and any(query.casefold() in invoice[key].casefold() for key in ("number", "seller", "category"))
        ]
        return invoices, matched, {"q": query, "status": status, "invoice_type": invoice_type}

    def render_dashboard(error=None, *, edit_uid=None, edit_values=None, options=None, proposed_category=None):
        invoices, matched, filters = filtered_invoices()
        if edit_uid is not None:
            invoice = next((invoice for invoice in matched if invoice["uid"] == edit_uid), None)
            if invoice is None:
                abort(404, description="当前列表找不到该发票。")
            if options is None:
                options = edit_options(invoice)
            if edit_values is None:
                edit_values = {field: invoice[field] for field in SELECTION_FIELDS}
        booked = sum(invoice["booked"] for invoice in invoices)
        return render_template(
            "invoices/dashboard.html", invoices=matched, total=len(invoices), booked=booked,
            archive=f"{archive.parent.name}/{archive.name}", query=filters["q"], status=filters["status"],
            invoice_type=filters["invoice_type"], invoice_types=INVOICE_TYPES, error=error,
            local_batches=list_local_drafts(archive), edit_uid=edit_uid, edit_values=edit_values,
            options=options, proposed_category=proposed_category,
        )

    def back_to_dashboard(anchor=None):
        filters = {key: request.args[key] for key in ("q", "status", "invoice_type") if key in request.args}
        return redirect(url_for(".dashboard", _anchor=anchor, **filters), code=303)

    @invoices_blueprint.get("/invoices")
    def dashboard():
        return render_dashboard(edit_uid=request.args.get("edit"))

    @invoices_blueprint.post("/import")
    def scan():
        try:
            roots = (folder, archive) if folder != archive and folder.exists() else (archive,)
            added, skipped = import_folder(database, *roots)
        except InvoiceError as error:
            current_app.logger.warning("Invoice import rejected: %s", error)
            return render_dashboard(error=str(error)), 422
        except OSError as error:
            current_app.logger.exception("Cannot read invoice directory")
            return render_dashboard(error=f"无法读取 {error.filename or folder}，请检查目录和访问权限。"), 422
        if not added and not skipped:
            flash("扫描完成，目录内没有 PDF 发票。")
        else:
            flash(f"扫描完成：新增 {added} 张发票，跳过 {skipped} 个已导入或重复的文件。")
        return back_to_dashboard()

    @invoices_blueprint.post("/invoices/upload")
    def upload():
        try:
            batch = prepare_upload(archive, session["csrf"], request.files.getlist("files"))
        except InvoiceError as error:
            current_app.logger.warning("Invoice preparation rejected: %s", error)
            return render_dashboard(error=str(error)), 422
        except OSError:
            current_app.logger.exception("Cannot prepare invoice review")
            return render_dashboard(error="无法暂存上传的发票，请检查数据目录权限或查看终端日志。"), 500
        return redirect(url_for(".review", batch=batch), code=303)

    @invoices_blueprint.route("/invoices/upload/<uuid:batch>", methods=["GET", "POST"])
    def review(batch):
        try:
            draft, entries, suggested_type = load_draft(archive, batch, session["csrf"])
        except InvoiceError as error:
            current_app.logger.warning("Invoice draft unavailable: %s", error)
            return render_dashboard(error=str(error)), 404
        choices = {}
        error = None
        status = 200
        action = None
        add_index = None
        new_category = None
        proposed_category = ""
        if request.method == "POST":
            action = request.form.get("action")
            if action == "discard":
                discard_draft(draft)
                flash("已取消本批导入，未归档或入库。" if suggested_type else "已取消本批上传，未归档或入库。")
                return back_to_dashboard()
            choices = {
                item["index"]: (request.form.get(f"type_{item['index']}", ""),
                                request.form.get(f"category_{item['index']}", ""))
                for item in entries if "error" not in item
            }
            if action != "confirm":
                add_index = next((index for index in choices if action == f"add_category_{index}"), None)
                if add_index is None:
                    abort(400, description="请选择确认、取消或新建发票类别。")
                proposed_category = request.form.get(f"new_category_{add_index}", "")
                try:
                    new_category = validate_category(proposed_category)
                except InvoiceError as exc:
                    current_app.logger.warning("Invoice category rejected: %s", exc)
                    error, status = str(exc), 422

        options = selections(new_category)
        categories = options["category"]
        if add_index is not None and new_category is not None:
            choices[add_index] = (choices[add_index][0], new_category)
            add_index = None

        if action == "confirm":
            try:
                added, skipped = confirm_upload(database, archive, folder, draft, entries, choices)
            except InvoiceError as exc:
                current_app.logger.warning("Invoice confirmation rejected: %s", exc)
                error, status = str(exc), 422
            except OSError:
                current_app.logger.exception("Cannot archive uploaded invoices")
                error, status = "无法归档发票，请检查数据目录权限或查看终端日志。", 500
            else:
                try:
                    discard_draft(draft)
                except OSError:
                    current_app.logger.exception("Cannot remove confirmed invoice draft")
                    flash("发票已入库，但暂存文件未能立即清理。")
                flash(f"确认完成：新增并归档 {added} 张发票，跳过 {skipped} 张已入库发票。")
                return back_to_dashboard()
        history = load_category_history(database)
        recommendations = {
            item["index"]: suggestion for item in entries if "error" not in item
            and (suggestion := recommend_category(item["name"], item["rows"], history, categories))
        }
        return render_template(
            "invoices/review.html", entries=entries, choices=choices, error=error,
            invoice_types={key: INVOICE_TYPES[key] for key in options["invoice_type"]},
            suggested_type=suggested_type, categories=categories, add_index=add_index,
            proposed_category=proposed_category, recommendations=recommendations,
        ), status

    @invoices_blueprint.errorhandler(RequestEntityTooLarge)
    def upload_too_large(error):
        if request.endpoint != "invoices.upload":
            return error
        current_app.logger.warning("Invoice upload exceeds request limits")
        return render_dashboard(error="上传超出限制：每批最多 200 个文件，整个请求不能超过 100 MiB。"), 413

    @invoices_blueprint.post("/invoices/<uid>/status")
    def change_status(uid):
        status = request.form.get("status")
        if status not in {"booked", "pending"}:
            abort(400, description="发票状态无效。")
        if not set_booked(database, uid, status == "booked"):
            abort(404, description="找不到该发票。")
        flash("已标记为已入账。" if status == "booked" else "已改回待入账。")
        return back_to_dashboard()

    @invoices_blueprint.post("/invoices/<uid>/edit")
    def edit_invoice(uid):
        matches = list_invoices(database, uid=uid)
        if not matches:
            abort(404, description="找不到该发票。")
        invoice, = matches
        values = {key: request.form.get(key, "") for key in SELECTION_FIELDS}
        action = request.form.get("action", "save")
        if action not in {"save", "add_category"}:
            abort(400, description="请选择保存或添加发票类别。")
        proposed_category = request.form.get("new_category", "") if action == "add_category" else None
        options = None
        try:
            if proposed_category is not None:
                category = validate_category(proposed_category)
                options = edit_options(invoice, category)
                values["category"] = category
                return render_dashboard(edit_uid=uid, edit_values=values, options=options)
            options = edit_options(invoice)
            for field, label in zip(SELECTION_FIELDS, ("发票类型", "发票种类", "发票类别")):
                if values[field] not in options[field]:
                    raise InvoiceError(f"请选择有效的{label}。")
        except InvoiceError as error:
            current_app.logger.warning("Invoice edit rejected: %s", error)
            return render_dashboard(
                str(error), edit_uid=uid, edit_values=values, options=options, proposed_category=proposed_category,
            ), 422
        if not save_invoice_edit(database, uid, values["invoice_type"], values["kind"], values["category"]):
            abort(404, description="找不到该发票。")
        flash("已保存发票分类。")
        return back_to_dashboard(anchor=f"invoice-{uid}")

    @invoices_blueprint.get("/invoices/<uid>/file")
    def original(uid):
        invoice = find_invoice(database, uid)
        if invoice is None:
            abort(404, description="找不到该发票。")
        number, category, invoice_type = invoice
        for root in (archive, folder):
            directory = (root / invoice_type).resolve()
            candidates = [directory / f"{category}_{number}.pdf", *sorted(directory.glob(f"*_{number}.pdf"))]
            for path in candidates:
                path = path.resolve()
                if path.is_file() and path.parent == directory:
                    return send_file(path, mimetype="application/pdf", download_name=f"{number}.pdf")
        current_app.logger.warning("Original file missing for invoice %s", number)
        abort(404, description=f"找不到发票 {number} 的原件，请检查归档目录。")

    @invoices_blueprint.get("/invoices/export")
    def export():
        _, matched, _ = filtered_invoices()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "发票列表"
        sheet.append(EXPORT_HEADERS)
        for invoice in matched:
            details = invoice["details"]
            sheet.append([
                invoice["uid"], invoice["number"], INVOICE_TYPES[invoice["invoice_type"]], invoice["kind"],
                invoice["category"], invoice["issued"], invoice["seller"], invoice["seller_id"],
                "；".join(detail["projects"] for detail in details),
                "、".join(f"{detail['rate']}%" for detail in details),
                sum(detail["amount"] for detail in details), sum(detail["tax"] for detail in details),
                invoice["gross"], "已入账" if invoice["booked"] else "待入账",
                invoice["buyer"], invoice["buyer_id"],
            ])
        for row in sheet.iter_rows():
            for cell in row:
                # Keep OCR text literal: openpyxl would otherwise store strings starting with "=" as formulas.
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                elif cell.value is not None:
                    cell.number_format = "#,##0.00"
        for column, width in zip("ABCDEFGHIJKLMNOP", (20, 24, 10, 22, 16, 12, 30, 22, 36, 12, 14, 12, 14, 10, 30, 24)):
            sheet.column_dimensions[column].width = width
        sheet.freeze_panes = "A2"
        output = BytesIO()
        workbook.save(output)
        output.seek(0)
        return send_file(
            output, as_attachment=True,
            download_name=datetime.now().strftime("invoice_list-%Y%m%d-%H%M%S.xlsx"),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @invoices_blueprint.errorhandler(sqlite3.Error)
    def database_error(error):
        current_app.logger.error("SQLite operation failed", exc_info=error)
        return render_template("invoices/error.html", error="数据库操作失败，请查看终端日志后重试。"), 500

    return invoices_blueprint
