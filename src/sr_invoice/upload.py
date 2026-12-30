from contextlib import ExitStack
from hashlib import sha256
from hmac import compare_digest
import json
from os import fstat, getenv, link
from pathlib import Path
from shutil import rmtree
from stat import S_ISDIR, S_ISREG
from time import time
from unicodedata import normalize
from uuid import UUID, uuid4

import pymupdf
from werkzeug.datastructures import FileStorage

from .import_invoices import (
    BUYER_COLUMNS, FILENAME, HEADERS, ImportLog, InvoiceError, archive_year, archive_year_directories,
    atomic_text_writer, fingerprint, parse_invoice,
)
from .invoice_db import INVOICE_TYPES, connect, initialize, insert_invoice, load_history, validate_category


MAX_UPLOAD_SIZE = 100 * 1024 * 1024
MAX_FILE_SIZE = 20 * 1024 * 1024
MAX_FILES = 200
DRAFT_TTL = 24 * 60 * 60
IMAGE_HEADERS = {
    ".jpg": b"\xff\xd8\xff",
    ".jpeg": b"\xff\xd8\xff",
    ".png": b"\x89PNG\r\n\x1a\n",
}
FILE_EXTENSIONS = (".pdf", *IMAGE_HEADERS)


def allowed_import_extensions() -> tuple[str, ...]:
    configured = getenv("ALLOWED_IMPORTED_FILES")
    if configured is None:
        return FILE_EXTENSIONS
    extensions = tuple(dict.fromkeys(
        "." + value.strip().lower().removeprefix(".") for value in configured.split(",") if value.strip()
    ))
    if not extensions or any(extension not in FILE_EXTENSIONS for extension in extensions):
        raise InvoiceError("ALLOWED_IMPORTED_FILES 必须指定至少一种受支持的扩展名：pdf、jpg、jpeg、png")
    return extensions


def allowed_import_file(name: str, extensions: tuple[str, ...]) -> bool:
    return Path(name).suffix.lower() in extensions


def pdf_bytes(data, extension):
    if extension == ".pdf":
        return data
    if not data.startswith(IMAGE_HEADERS[extension]):
        raise InvoiceError("图片内容与扩展名不符")
    try:
        with pymupdf.open(stream=data, filetype=extension[1:]) as image:
            if image.page_count != 1:
                raise InvoiceError("仅支持单页图片")
            return image.convert_to_pdf()
    except (pymupdf.FileDataError, RuntimeError) as error:
        raise InvoiceError("无法读取或转换图片") from error


def archive_numbers(root: Path, *, yearly: bool = False):
    for invoice_type in INVOICE_TYPES:
        folder = root / invoice_type
        try:
            directories = [folder, *archive_year_directories(folder)] if yearly else [folder]
            paths = [path for directory in directories for path in directory.iterdir()]
        except FileNotFoundError:
            continue
        for path in paths:
            match = FILENAME.fullmatch(normalize("NFC", path.name))
            if match:
                yield match["number"]


def validate_classification(invoice_type, category):
    if invoice_type not in INVOICE_TYPES:
        raise InvoiceError("请选择有效的发票类型")
    return validate_category(category)


def discard_draft(draft):
    try:
        rmtree(draft)
    except FileNotFoundError:
        if draft.exists():
            raise


def prepare_local_import(database: Path, root: Path, path: Path, invoice_type: str) -> tuple[UUID | None, int]:
    extensions = allowed_import_extensions()
    cwd = Path.cwd()
    if path.is_absolute():
        raise InvoiceError("--path 必须是运行目录内的相对路径")
    source = path.resolve()
    if not source.is_relative_to(cwd):
        raise InvoiceError("--path 必须是运行目录内的相对路径")
    mode = source.stat().st_mode
    if S_ISDIR(mode):
        paths = sorted(
            item for item in source.iterdir()
            if allowed_import_file(item.name, extensions) and not item.is_symlink() and item.is_file()
        )
    elif S_ISREG(mode) and allowed_import_file(path.name, extensions):
        paths = [source]
    else:
        raise InvoiceError(f"--path 必须指向目录或允许导入的文件（{', '.join(extensions)}）")
    if not paths or len(paths) > MAX_FILES:
        raise InvoiceError(f"请选择包含 1–{MAX_FILES} 个发票文件的路径")

    with ExitStack() as stack:
        files = []
        total = 0
        for item in paths:
            stream = stack.enter_context(item.open("rb"))
            total += fstat(stream.fileno()).st_size
            if total > MAX_UPLOAD_SIZE:
                raise InvoiceError("每批发票文件合计不能超过 100 MiB")
            files.append(FileStorage(stream=stream, filename=item.name if source != item else path.name))
        initialize(database)
        return prepare_upload(database, root, None, files, extensions, suggested_type=invoice_type)


def prepare_upload(
    database: Path, root: Path, owner: str | None, files: list[FileStorage], extensions: tuple[str, ...],
    *, suggested_type: str | None = None,
) -> tuple[UUID | None, int]:
    if not files or len(files) > MAX_FILES:
        raise InvoiceError(f"请选择发票文件，每批最多 {MAX_FILES} 个文件")
    drafts = root / ".pending"
    drafts.mkdir(parents=True, exist_ok=True, mode=0o700)
    cutoff = time() - DRAFT_TTL
    for path in drafts.iterdir():
        try:
            batch = UUID(path.name)
            modified = path.stat().st_mtime
        except (ValueError, FileNotFoundError):
            continue
        if str(batch) == path.name and modified < cutoff:
            discard_draft(path)

    batch = uuid4()
    draft = drafts / str(batch)
    draft.mkdir(mode=0o700)
    prepared = False
    try:
        entries = []
        by_number = {}
        skipped = 0
        with connect(database) as db:
            for index, file in enumerate(files):
                name = file.filename or ""
                extension = Path(name).suffix.lower()
                entry = {"index": index, "name": name}
                entries.append(entry)
                try:
                    if extension not in extensions:
                        raise InvoiceError(f"不支持的文件类型，允许：{', '.join(extensions)}")
                    data = file.stream.read(MAX_FILE_SIZE + 1)
                    if len(data) > MAX_FILE_SIZE:
                        raise InvoiceError("单个文件不能超过 20 MiB")
                    pdf = pdf_bytes(data, extension)
                    rows = parse_invoice(pdf, None, "")
                    number = rows[0][2]
                    if db.execute("SELECT 1 FROM invoices WHERE number = ?", (number,)).fetchone():
                        entry.update(already_imported=number, error="duplicate_invoice", duplicate=True)
                        skipped += 1
                        continue
                    entry.update(rows=rows, digest=sha256(pdf).hexdigest())
                    copies = by_number.setdefault(number, [])
                    copies.append(entry)
                    if len(copies) == 1:
                        (draft / f"{index}.pdf").write_bytes(pdf)
                    elif any(fingerprint(rows) != fingerprint(copy["rows"]) for copy in copies[:-1]):
                        for copy in copies:
                            copy["error"] = f"批内发票 {number} 的票面信息冲突"
                            copy.pop("duplicate", None)
                    else:
                        entry["error"] = "与本批另一文件重复，不会重复入库"
                        entry["duplicate"] = True
                except ValueError as error:
                    entry["error"] = str(error)
        if skipped == len(entries):
            return None, skipped
        with atomic_text_writer(draft / "review.json") as stream:
            json.dump({
                "owner": sha256(owner.encode()).hexdigest() if owner is not None else None,
                "suggested_type": suggested_type,
                "entries": entries,
            }, stream, ensure_ascii=False)
        prepared = True
    finally:
        if not prepared:
            discard_draft(draft)
    return batch, skipped


def read_draft(draft):
    manifest = draft / "review.json"
    try:
        if time() - manifest.stat().st_mtime < DRAFT_TTL:
            return json.loads(manifest.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return None


def local_draft_type(review):
    if review["owner"] is None and review.get("suggested_type") in INVOICE_TYPES:
        return review["suggested_type"]
    return None


def list_local_drafts(root):
    drafts = root / ".pending"
    if not drafts.is_dir():
        return []
    batches = []
    for draft in sorted(drafts.iterdir()):
        try:
            batch = UUID(draft.name)
        except ValueError:
            continue
        if str(batch) != draft.name or draft.is_symlink() or not draft.is_dir():
            continue
        review = read_draft(draft)
        if review and (kind := local_draft_type(review)):
            batches.append((batch, kind, sum("already_imported" not in entry for entry in review["entries"])))
    return batches


def load_draft(root, batch: UUID, owner):
    draft = root / ".pending" / str(batch)
    review = read_draft(draft)
    if review:
        kind = local_draft_type(review)
        digest = review["owner"]
        if kind or (isinstance(digest, str) and compare_digest(digest, sha256(owner.encode()).hexdigest())):
            entries = review["entries"]
            if all(len(row) == len(HEADERS) for entry in entries for row in entry.get("rows", ())):
                return draft, entries, kind
    raise InvoiceError("待确认批次不存在或已失效，请重新选择文件")


def confirm_upload(database, root, scan_root, draft, entries, choices, *, run_log: ImportLog):
    pending = {}
    duplicates = 0
    files = [run_log.file(entry["name"]) for entry in entries]
    for entry, result in zip(entries, files):
        if "already_imported" in entry:
            result.invoice_number = entry["already_imported"]
            duplicates += 1
        elif "rows" in entry:
            result.invoice_number = entry["rows"][0][2]
        if "error" in entry:
            result.mark("skipped" if entry.get("duplicate") else "rejected", entry["error"])
    for entry, result in zip(entries, files):
        if "error" in entry:
            continue
        index = entry["index"]
        source_rows = entry["rows"]
        number = source_rows[0][2]
        kind, category = choices[index]
        result.invoice_type = kind if kind in INVOICE_TYPES else None
        try:
            category = validate_classification(kind, category)
        except InvoiceError as error:
            result.mark("rejected", str(error))
            raise InvoiceError(f"发票 {number}：{error}") from error
        rows = [row[:8] + [category] + row[9:] for row in source_rows]
        pending[number] = kind, rows, draft / f"{index}.pdf", entry["digest"], result
    if not pending:
        raise InvoiceError("本批没有可确认的发票")

    published = []
    with connect(database) as db:
        db.execute("BEGIN IMMEDIATE")
        committed = False
        try:
            history, types = load_history(db)
            archived = set(archive_numbers(root, yearly=True)) | set(archive_numbers(scan_root))
            for number, (kind, rows, _, _, result) in pending.items():
                if number in types:
                    if types[number] != kind:
                        reason = f"发票 {number} 已归类为{INVOICE_TYPES[types[number]]}，不能重复归类"
                        result.mark("rejected", reason)
                        raise InvoiceError(reason)
                    include_buyer = bool(history[number][0][BUYER_COLUMNS])
                    if fingerprint(rows, include_buyer=include_buyer) != fingerprint(
                        history[number], include_buyer=include_buyer,
                    ):
                        reason = f"发票 {number} 已存在，但票面信息或发票类别冲突"
                        result.mark("rejected", reason)
                        raise InvoiceError(reason)
                    duplicates += 1
                    result.mark("skipped", "duplicate_invoice")
                elif number in archived:
                    reason = f"发票 {number} 已有归档但尚未入库，请先扫描归档目录"
                    result.mark("rejected", reason)
                    raise InvoiceError(reason)
            for number, (kind, rows, staged, digest, result) in pending.items():
                if number in types:
                    continue
                try:
                    destination = root / kind / archive_year(rows[0][3]) / f"{rows[0][8]}_{number}.pdf"
                    if destination.parent.is_symlink():
                        raise InvoiceError(f"归档年份目录不能是符号链接：{destination.parent}")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    link(staged, destination)
                except (OSError, InvoiceError) as error:
                    result.mark("rejected", str(error))
                    raise
                published.append((destination, result))
                insert_invoice(db, rows, kind)
                db.execute("""
                    INSERT INTO scanned_files (digest, number, category, published, projects)
                    VALUES (?, ?, ?, ?, ?)
                """, (digest, number, rows[0][8], fingerprint(rows), fingerprint(rows, include_projects=True)))
            db.commit()
            committed = True
        finally:
            if not committed:
                for path, _ in published:
                    path.unlink(missing_ok=True)
    for path, result in published:
        result.archive_filename = path.name
        result.mark("imported")
    run_log.counts["invoices_added"] = len(published)
    return len(published), duplicates
