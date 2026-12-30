from contextlib import contextmanager
from datetime import datetime
from io import BytesIO
import json
from os import getenv
from pathlib import Path
import sqlite3
from threading import Lock

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, session, url_for
from openpyxl import Workbook
from werkzeug.exceptions import RequestEntityTooLarge

from .import_invoices import (
    BUYER_COLUMNS, ImportLog, ImportLogError, InvoiceError, archive_year, atomic_text_writer, write_import_log,
)
from .invoice_db import (
    INVOICE_TYPES, find_invoice, import_folder, initialize, invoice_files,
    list_invoice_categories, list_invoice_kinds, list_invoices, save_invoice_edit, set_booked, set_selected_booked,
    validate_category,
)
from .recommend import load_category_history, recommend_category
from .upload import (
    allowed_import_extensions, allowed_import_file, confirm_upload, discard_draft,
    list_local_drafts, load_draft, prepare_upload,
)


EXPORT_HEADERS = [
    "内部编码", "发票号码", "发票类型", "发票种类", "发票类别", "开票日期", "销售方", "销售方税号",
    "项目名称", "税率", "金额", "税额", "价税合计", "状态", "购买方名称", "购买方纳税人识别号",
]


SELECTION_CACHE_LOCK = Lock()
SELECTION_FIELDS = ("invoice_type", "kind", "category")
FILTER_FIELDS = ("q", "status", "invoice_type", "issued_month", "category", "kind", "seller", "buyer")
COUNTERPARTIES = {"expense": ("seller", "销售方"), "sales": ("buyer", "购买方")}
DEFAULT_PAGE_SIZE = 20
PAGE_SIZES = (10, DEFAULT_PAGE_SIZE, 50, 100)


def pagination_args() -> tuple[int, int]:
    page = request.args.get("page", default=None, type=int) if "page" in request.args else 1
    page_size = (
        request.args.get("page_size", default=None, type=int)
        if "page_size" in request.args else DEFAULT_PAGE_SIZE
    )
    if page is None or page < 1:
        abort(400, description="发票列表页码无效。")
    if page_size is None or page_size not in PAGE_SIZES:
        abort(400, description="发票列表每页条数无效。")
    return page, page_size


def last_page(total: int, page_size: int) -> int:
    return max(1, (total + page_size - 1) // page_size)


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
    import_extensions = allowed_import_extensions()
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

    def filter_args():
        status = request.args.get("status", "all")
        invoice_type = request.args.get("invoice_type", "expense")
        if invoice_type == "all":
            invoice_type = "expense"
        if status not in {"all", "booked", "pending"}:
            abort(400, description="发票状态筛选无效。")
        if invoice_type not in INVOICE_TYPES:
            abort(400, description="发票类型筛选无效。")
        party, _ = COUNTERPARTIES[invoice_type]
        return {
            "q": request.args.get("q", "").strip(), "status": status, "invoice_type": invoice_type,
            **{field: request.args.get(field, "") for field in ("issued_month", "category", "kind", party)},
        }

    def filtered_invoices(invoices, filters):
        invoice_type = filters["invoice_type"]
        status = filters["status"]
        issued_month = filters["issued_month"]
        query = filters["q"].casefold()
        party, _ = COUNTERPARTIES[invoice_type]
        exact = {field: filters[field] for field in ("invoice_type", "category", "kind", party) if filters[field]}
        search_fields = ("number", "seller", "category") + (("buyer",) if party == "buyer" else ())
        return [
            invoice for invoice in invoices
            if (status == "all" or invoice["booked"] == (status == "booked"))
            and all(invoice[field] == value for field, value in exact.items())
            and (not issued_month or invoice["issued"][:7] == issued_month)
            and any(query in invoice[field].casefold() for field in search_fields)
        ]

    def render_dashboard(error=None, *, edit_uid=None, edit_values=None, options=None, proposed_category=None):
        filters = filter_args()
        page, page_size = pagination_args()
        invoice_type = filters["invoice_type"]
        party, party_label = COUNTERPARTIES[invoice_type]
        invoices = list_invoices(database)
        tab_invoices = [invoice for invoice in invoices if invoice["invoice_type"] == invoice_type]
        matched = filtered_invoices(invoices, filters)
        match_total = len(matched)
        page_count = last_page(match_total, page_size)
        page = min(page, page_count)
        filter_options = {
            field: sorted({invoice[field] for invoice in tab_invoices if invoice[field]})
            for field in ("category", "kind", party)
        }
        if edit_uid is not None:
            edit_index = next((index for index, invoice in enumerate(matched) if invoice["uid"] == edit_uid), None)
            if edit_index is None:
                abort(404, description="当前列表找不到该发票。")
            page = edit_index // page_size + 1
            invoice = matched[edit_index]
            if options is None:
                options = edit_options(invoice)
            if edit_values is None:
                edit_values = {field: invoice[field] for field in SELECTION_FIELDS}
        booked = sum(invoice["booked"] for invoice in invoices)
        offset = (page - 1) * page_size
        filter_url_args = {key: value for key, value in filters.items() if value}
        size_url_args = {"page_size": page_size} if page_size != DEFAULT_PAGE_SIZE else {}
        list_url_args = {**filter_url_args, **size_url_args}
        row_url_args = {**list_url_args, "page": page} if page > 1 else list_url_args
        return render_template(
            "invoices/dashboard.html", invoices=matched[offset:offset + page_size], total=len(invoices), booked=booked,
            tab_total=len(tab_invoices), archive=f"{archive.parent.name}/{archive.name}",
            filters=filters, filter_url_args=filter_url_args, size_url_args=size_url_args,
            list_url_args=list_url_args, row_url_args=row_url_args, match_total=match_total,
            page=page, page_count=page_count, page_size=page_size, page_sizes=PAGE_SIZES, offset=offset,
            filter_options=filter_options, party=party, party_label=party_label,
            invoice_type=invoice_type, invoice_types=INVOICE_TYPES, error=error,
            local_batches=list_local_drafts(archive), edit_uid=edit_uid, edit_values=edit_values,
            options=options, proposed_category=proposed_category, import_extensions=import_extensions,
        )

    def back_to_dashboard(anchor=None):
        filters = {key: request.args[key] for key in (*FILTER_FIELDS, "page", "page_size") if key in request.args}
        return redirect(url_for(".dashboard", _anchor=anchor, **filters), code=303)

    @invoices_blueprint.get("/invoices")
    def dashboard():
        return render_dashboard(edit_uid=request.args.get("edit"))

    @contextmanager
    def audit_import(operation, **metadata):
        run_log = ImportLog()
        try:
            with write_import_log(operation, run_log, **metadata):
                yield run_log
        except ImportLogError as error:
            current_app.logger.exception("Cannot write invoice import log")
            if not error.completed:
                raise
            flash("导入已完成，但日志未能保存，请检查日志目录权限或查看终端日志。")

    def import_failure_message(run_log: ImportLog) -> str:
        failed = sum(entry.status == "rejected" for entry in run_log.files)
        return f"导入失败 {failed} 个文件。"

    @invoices_blueprint.post("/import")
    def scan():
        try:
            with audit_import("scan") as run_log:
                roots = (folder, archive) if folder != archive and folder.exists() else (archive,)
                added, skipped = import_folder(database, *roots, run_log=run_log, archive=archive)
        except ImportLogError:
            return render_dashboard(error="无法写入导入日志，请检查日志目录权限或查看终端日志。"), 500
        except InvoiceError as error:
            current_app.logger.warning("Invoice import rejected: %s", error)
            return render_dashboard(error=f"{import_failure_message(run_log)}\n{error}"), 422
        except OSError as error:
            current_app.logger.exception("Cannot read invoice directory")
            return render_dashboard(error=f"无法读取 {error.filename or folder}，请检查目录和访问权限。"), 422
        if not added and not skipped:
            flash("扫描完成，目录内没有 PDF 发票。")
        else:
            flash(f"扫描完成：新增 {added} 张发票，跳过 {skipped} 个已导入或重复的文件，"
                  f"{import_failure_message(run_log)}")
        return back_to_dashboard()

    @invoices_blueprint.post("/invoices/upload")
    def upload():
        try:
            files = request.files.getlist("files")
            if request.args.get("source") == "folder":
                files = [file for file in files if allowed_import_file(file.filename or "", import_extensions)]
                if not files:
                    raise InvoiceError(f"文件夹中没有可导入的文件（{', '.join(import_extensions)}）。")
            batch, skipped = prepare_upload(database, archive, session["csrf"], files, import_extensions)
        except InvoiceError as error:
            current_app.logger.warning("Invoice preparation rejected: %s", error)
            return render_dashboard(error=str(error)), 422
        except OSError:
            current_app.logger.exception("Cannot prepare invoice review")
            return render_dashboard(error="无法暂存上传的发票，请检查数据目录权限或查看终端日志。"), 500
        if batch is None:
            flash(f"分析完成：跳过 {skipped} 个发票号码已入库的文件，没有需要确认的发票。")
            return back_to_dashboard()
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
                with audit_import("archive", batch=str(batch), source="local" if suggested_type else "upload") as run_log:
                    added, skipped = confirm_upload(database, archive, folder, draft, entries, choices, run_log=run_log)
            except ImportLogError:
                error, status = "无法写入导入日志，请检查日志目录权限或查看终端日志。", 500
            except InvoiceError as exc:
                current_app.logger.warning("Invoice confirmation rejected: %s", exc)
                error, status = f"{import_failure_message(run_log)}\n{exc}", 422
            except OSError:
                current_app.logger.exception("Cannot archive uploaded invoices")
                error, status = f"{import_failure_message(run_log)}无法归档发票，请检查数据目录权限或查看终端日志。", 500
            else:
                try:
                    discard_draft(draft)
                except OSError:
                    current_app.logger.exception("Cannot remove confirmed invoice draft")
                    flash("发票已入库，但暂存文件未能立即清理。")
                flash(f"确认完成：新增并归档 {added} 张发票，跳过 {skipped} 张已入库发票，"
                      f"{import_failure_message(run_log)}")
                return back_to_dashboard()
        history = load_category_history(database)
        recommendations = {
            item["index"]: suggestion for item in entries if "error" not in item
            and (suggestion := recommend_category(item["name"], item["rows"], history, categories))
        }
        host_company = getenv("HOST_COMPANY", "").strip()
        detected_types = {}
        if host_company:
            for item in entries:
                if "error" in item:
                    continue
                row = item["rows"][0]
                buyer_matches = row[BUYER_COLUMNS].strip() == host_company
                seller_matches = row[10].strip() == host_company
                if buyer_matches != seller_matches:
                    detected_types[item["index"]] = "expense" if buyer_matches else "sales"
        return render_template(
            "invoices/review.html", entries=entries, choices=choices, error=error,
            invoice_types={key: INVOICE_TYPES[key] for key in options["invoice_type"]},
            suggested_type=suggested_type, categories=categories, add_index=add_index,
            proposed_category=proposed_category, recommendations=recommendations,
            auto_detect_type=bool(host_company), detected_types=detected_types,
        ), status

    @invoices_blueprint.errorhandler(RequestEntityTooLarge)
    def upload_too_large(error):
        if request.endpoint != "invoices.upload":
            return error
        current_app.logger.warning("Invoice upload exceeds request limits")
        return render_dashboard(error="上传超出限制：每批最多 200 个文件，整个请求不能超过 100 MiB。"), 413

    @invoices_blueprint.post("/invoices/book")
    def book_invoices():
        status = request.form.get("status", "booked")
        if status not in {"booked", "pending"}:
            abort(400, description="发票状态无效。")
        filters = filter_args()
        page, page_size = pagination_args()
        uids = set(request.form.getlist("invoice_uid"))
        if not uids:
            flash("请至少选择一张发票。", "booking")
            return back_to_dashboard("invoice-list")
        matched = filtered_invoices(list_invoices(database), filters)
        offset = (min(page, last_page(len(matched), page_size)) - 1) * page_size
        page_uids = {invoice["uid"] for invoice in matched[offset:offset + page_size]}
        if not uids <= page_uids:
            flash("选中的发票不在当前页，列表可能已更新，请重新选择。", "booking")
            return back_to_dashboard("invoice-list")
        booked = status == "booked"
        count = set_selected_booked(database, uids, booked)
        if booked:
            message = f"已将 {count} 张发票标记为已入账。" if count else "选中的发票均已入账，无需修改。"
        else:
            message = f"已将 {count} 张发票标记为待入账。" if count else "选中的发票均为待入账，无需修改。"
        flash(message, "booking")
        return back_to_dashboard("invoice-list")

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
        _, page_size = pagination_args()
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
        try:
            saved = save_invoice_edit(
                database, uid, values["invoice_type"], values["kind"], values["category"],
                archive=archive, folder=folder,
            )
        except InvoiceError as error:
            current_app.logger.warning("Invoice archive edit rejected: %s", error)
            return render_dashboard(str(error), edit_uid=uid, edit_values=values, options=options), 422
        except OSError:
            current_app.logger.exception("Cannot update archived invoice file for %s", uid)
            return render_dashboard(
                "无法移动或重命名归档发票文件，请检查目录权限或终端日志。",
                edit_uid=uid, edit_values=values, options=options,
            ), 422
        if not saved:
            abort(404, description="找不到该发票。")
        flash("已保存发票分类。" if values["invoice_type"] == invoice["invoice_type"]
              else f"已保存发票分类，并将归档文件移至{INVOICE_TYPES[values['invoice_type']]}目录。")
        if values["invoice_type"] != invoice["invoice_type"]:
            invoice_type = values["invoice_type"]
            target_invoices = (item for item in list_invoices(database) if item["invoice_type"] == invoice_type)
            target_index = next((index for index, item in enumerate(target_invoices) if item["uid"] == uid), None)
            target_page = target_index // page_size + 1 if target_index is not None else 1
            return redirect(url_for(
                ".dashboard", invoice_type=invoice_type,
                page_size=page_size if page_size != DEFAULT_PAGE_SIZE else None,
                page=target_page if target_page > 1 else None,
                _anchor=f"invoice-{uid}" if target_index is not None else "invoice-list",
            ), code=303)
        return back_to_dashboard(anchor=f"invoice-{uid}")

    @invoices_blueprint.get("/invoices/<uid>/view")
    def original_view(uid):
        invoice = find_invoice(database, uid)
        if invoice is None:
            abort(404, description="找不到该发票。")
        return render_template("invoices/original.html", number=invoice[0], uid=uid)

    @invoices_blueprint.get("/invoices/<uid>/file")
    def original(uid):
        invoice = find_invoice(database, uid)
        if invoice is None:
            abort(404, description="找不到该发票。")
        number, category, invoice_type, issued = invoice
        archive_type = (archive / invoice_type).resolve()
        directories = [archive_type, (folder / invoice_type).resolve()]
        try:
            yearly = archive_type / archive_year(issued)
        except InvoiceError as error:
            current_app.logger.warning("Invoice %s: %s", number, error)
        else:
            if not yearly.is_symlink():
                directories.insert(0, yearly)
        for directory in dict.fromkeys(directories):
            candidates = [directory / f"{category}_{number}.pdf", *invoice_files(directory, number)]
            for path in candidates:
                path = path.resolve()
                if path.is_file() and path.parent == directory:
                    return send_file(path, mimetype="application/pdf", download_name=f"{number}.pdf")
        current_app.logger.warning("Original file missing for invoice %s", number)
        abort(404, description=f"找不到发票 {number} 的原件，请检查归档目录。")

    @invoices_blueprint.get("/invoices/export")
    def export():
        matched = filtered_invoices(list_invoices(database), filter_args())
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
