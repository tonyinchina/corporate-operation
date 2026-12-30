from collections import defaultdict
from contextlib import contextmanager
from decimal import Decimal
import os
from pathlib import Path
import secrets
import sqlite3
from unicodedata import category as unicode_category, normalize

from .import_invoices import BUYER_COLUMNS, FILENAME, ImportLog, InvoiceError, archive_year, scan_invoices


INVOICE_TYPES = {"expense": "进项", "sales": "销项"}


def validate_category(category: str) -> str:
    category = normalize("NFC", category.strip())
    if (not category or len(category) > 40 or category.startswith(".")
            or any(c in '_/\\:*?"<>|' or unicode_category(c).startswith("C") for c in category)):
        raise InvoiceError("发票类别须为 1–40 个字符，不能以点开头或包含下划线、路径符号及控制字符")
    return category


@contextmanager
def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        with db:
            yield db
    finally:
        db.close()


def initialize(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as db:
        db.executescript("""
            BEGIN;
            CREATE TABLE IF NOT EXISTS invoices (
                number TEXT PRIMARY KEY NOT NULL,
                issued TEXT NOT NULL,
                category TEXT NOT NULL,
                seller TEXT NOT NULL,
                seller_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                uid TEXT,
                booked INTEGER NOT NULL DEFAULT 0 CHECK (booked IN (0, 1)),
                invoice_type TEXT NOT NULL DEFAULT 'expense' CHECK (invoice_type IN ('expense', 'sales')),
                buyer TEXT NOT NULL DEFAULT '',
                buyer_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS invoice_details (
                number TEXT NOT NULL REFERENCES invoices(number),
                rate TEXT NOT NULL,
                amount TEXT NOT NULL,
                tax TEXT NOT NULL,
                gross TEXT NOT NULL,
                projects TEXT NOT NULL,
                PRIMARY KEY (number, rate)
            );
            CREATE TABLE IF NOT EXISTS scanned_files (
                digest TEXT PRIMARY KEY NOT NULL,
                number TEXT NOT NULL REFERENCES invoices(number),
                category TEXT NOT NULL,
                published TEXT NOT NULL,
                projects TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS invoice_edits (
                number TEXT PRIMARY KEY NOT NULL REFERENCES invoices(number),
                invoice_type TEXT NOT NULL CHECK (invoice_type IN ('expense', 'sales')),
                kind TEXT NOT NULL,
                category TEXT NOT NULL
            );
        """)
        if not any(row["name"] == "invoice_type" for row in db.execute("PRAGMA table_info(invoices)")):
            db.execute("""
                ALTER TABLE invoices ADD COLUMN invoice_type TEXT NOT NULL DEFAULT 'expense'
                CHECK (invoice_type IN ('expense', 'sales'))
            """)
        if not any(row["name"] == "uid" for row in db.execute("PRAGMA table_info(invoices)")):
            db.execute("ALTER TABLE invoices ADD COLUMN uid TEXT")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(invoices)")}
        if "buyer" not in columns:
            db.execute("ALTER TABLE invoices ADD COLUMN buyer TEXT NOT NULL DEFAULT ''")
        if "buyer_id" not in columns:
            db.execute("ALTER TABLE invoices ADD COLUMN buyer_id TEXT NOT NULL DEFAULT ''")
        missing = [row[0] for row in db.execute("SELECT number FROM invoices WHERE uid IS NULL")]
        db.executemany("UPDATE invoices SET uid = ? WHERE number = ?", ((new_uid(), number) for number in missing))
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS invoices_uid ON invoices(uid)")


def new_uid():
    return secrets.token_hex(8).upper()


def list_invoice_categories(path: Path) -> list[str]:
    with connect(path) as db:
        rows = db.execute("SELECT category FROM invoices UNION SELECT category FROM invoice_edits ORDER BY category")
        return [row[0] for row in rows if row[0].strip()]


def list_invoice_kinds(path: Path) -> list[str]:
    with connect(path) as db:
        rows = db.execute("SELECT kind FROM invoices UNION SELECT kind FROM invoice_edits ORDER BY kind")
        return [row[0] for row in rows if row[0].strip()]


def load_history(db):
    history = defaultdict(list)
    types = {}
    for row in db.execute("""
        SELECT '', '', i.number, i.issued, d.amount, d.rate, d.tax, d.gross,
               i.category, d.projects, i.seller, i.seller_id, i.kind, i.buyer, i.buyer_id, i.invoice_type
        FROM invoices i JOIN invoice_details d USING (number)
    """):
        history[row[2]].append(tuple(row)[:-1])
        types[row["number"]] = row["invoice_type"]
    return history, types


def insert_invoice(db, rows, invoice_type):
    first = rows[0]
    db.execute("""
        INSERT INTO invoices (number, issued, category, seller, seller_id, kind, buyer, buyer_id, invoice_type, uid)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (first[2], first[3], first[8], *first[10:], invoice_type, new_uid()))
    db.executemany("""
        INSERT INTO invoice_details (number, rate, amount, tax, gross, projects)
        VALUES (?, ?, ?, ?, ?, ?)
    """, ((r[2], r[5], r[4], r[6], r[7], r[9]) for r in rows))


def import_folder(database, *roots, run_log: ImportLog, archive: Path):
    with connect(database) as db:
        db.execute("BEGIN IMMEDIATE")
        history, types = load_history(db)
        cache = {row[0]: list(row)[1:] for row in db.execute(
            "SELECT digest, number, category, published, projects FROM scanned_files"
        )}
        pending = {}
        buyers = {}
        updated_cache = cache
        errors = []
        for root in roots:
            category_edits = {
                row["number"]: (row["edited_category"], row["original_category"])
                for row in db.execute("""
                    SELECT i.number, e.category AS edited_category, i.category AS original_category
                    FROM invoices i JOIN invoice_edits e USING (number) WHERE e.category != i.category
                """)
            } if root == archive else None
            for invoice_type in INVOICE_TYPES:
                folder = root / invoice_type
                first_file = len(run_log.files)
                found, enriched, updated_cache, present, rejected = scan_invoices(
                    folder, history, updated_cache, run_log=run_log, invoice_type=invoice_type,
                    archived=root == archive, category_edits=category_edits,
                )
                errors.extend(f"{invoice_type}/{error}" for error in rejected)
                conflicts = {
                    number: f"发票 {number} 已归类为 {types[number]}，不能重复归类"
                    for number in sorted(present & types.keys()) if types[number] != invoice_type
                }
                errors.extend(f"{invoice_type}/：{reason}" for reason in conflicts.values())
                for entry in run_log.files[first_file:]:
                    if entry.status != "rejected" and (reason := conflicts.get(entry.invoice_number or "")):
                        entry.mark("rejected", reason)
                for number, rows in found.items():
                    history[number] = pending[number] = rows
                    types[number] = invoice_type
                for number, buyer in enriched.items():
                    history[number] = [(*row[:BUYER_COLUMNS], *buyer) for row in history[number]]
                    buyers[number] = buyer
        if errors:
            raise InvoiceError("校验未通过，数据库未更新：\n" + "\n".join(errors))

        for number, rows in pending.items():
            insert_invoice(db, rows, types[number])
        db.executemany("UPDATE invoices SET buyer = ?, buyer_id = ? WHERE number = ?",
                       ((*buyer, number) for number, buyer in buyers.items()))
        db.executemany("""
            INSERT INTO scanned_files (digest, number, category, published, projects)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(digest) DO UPDATE SET number = excluded.number, category = excluded.category,
                published = excluded.published, projects = excluded.projects
        """, ((digest, *entry) for digest, entry in updated_cache.items() if cache.get(digest) != entry))
    for entry in run_log.files:
        if entry.status == "pending":
            entry.mark("imported")
    run_log.counts["invoices_added"] = len(pending)
    return len(pending), run_log.counts["files_skipped"]


def list_invoices(database, *, uid=None):
    with connect(database) as db:
        query = """
            SELECT i.uid, i.number, i.issued, i.seller, i.seller_id, i.booked, i.buyer, i.buyer_id,
                   COALESCE(e.invoice_type, i.invoice_type) AS invoice_type,
                   COALESCE(e.kind, i.kind) AS kind, COALESCE(e.category, i.category) AS category,
                   d.rate, d.amount, d.tax, d.gross, d.projects
            FROM invoices i JOIN invoice_details d USING (number)
            LEFT JOIN invoice_edits e USING (number)
        """
        if uid is not None:
            query += " WHERE i.uid = ?"
        query += " ORDER BY i.issued DESC, i.number DESC, CAST(d.rate AS REAL)"
        rows = db.execute(query, () if uid is None else (uid,))
        invoices = {}
        for row in rows:
            number = row["number"]
            if number not in invoices:
                invoices[number] = {
                    **{key: row[key] for key in ("uid", "number", "issued", "category", "seller",
                                                 "seller_id", "kind", "booked", "invoice_type", "buyer", "buyer_id")},
                    "gross": Decimal(0), "details": [],
                }
            invoice = invoices[number]
            invoice["gross"] += Decimal(row["gross"])
            invoice["details"].append({
                "rate": row["rate"], "projects": row["projects"],
                "amount": Decimal(row["amount"]), "tax": Decimal(row["tax"]),
            })
    return list(invoices.values())


def find_invoice(database, uid):
    with connect(database) as db:
        return db.execute("""
            SELECT i.number, COALESCE(e.category, i.category), i.invoice_type, i.issued
            FROM invoices i LEFT JOIN invoice_edits e USING (number) WHERE i.uid = ?
        """, (uid,)).fetchone()


def set_booked(database, uid, booked):
    with connect(database) as db:
        return db.execute("UPDATE invoices SET booked = ? WHERE uid = ?", (booked, uid)).rowcount == 1


def set_selected_booked(database: Path, uids: set[str], booked: bool) -> int:
    with connect(database) as db:
        return db.executemany(
            "UPDATE invoices SET booked = ? WHERE uid = ? AND booked != ?",
            ((booked, uid, booked) for uid in uids),
        ).rowcount


def invoice_files(folder: Path, number: str) -> list[Path]:
    try:
        paths = sorted(folder.iterdir())
    except FileNotFoundError:
        return []
    return [
        path for path in paths
        if path.is_file() and (match := FILENAME.fullmatch(normalize("NFC", path.name))) and match["number"] == number
    ]


def move_invoice_files(
    roots, archive: Path, number: str, source_type: str, target_type: str, new_category: str | None, issued: str,
) -> list[tuple[Path, Path, bool]]:
    moved = []
    try:
        for root in dict.fromkeys(Path(root).resolve() for root in roots):
            rename = root == archive and new_category is not None
            if source_type == target_type and not rename:
                continue
            source_dir = root / source_type
            sources = invoice_files(source_dir, number)
            if root == archive:
                year_dir = source_dir / archive_year(issued)
                if not year_dir.is_symlink():
                    sources.extend(invoice_files(year_dir, number))
            for source in sources:
                name = f"{new_category}_{source.name.partition('_')[2]}" if rename else source.name
                destination_dir = root / target_type / source.parent.relative_to(source_dir)
                if destination_dir.is_symlink():
                    raise InvoiceError(f"目标目录不能是符号链接：{destination_dir}")
                destination = destination_dir / name
                if source.parent == destination.parent and normalize("NFC", source.name) == normalize("NFC", name):
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(source, destination)
                except FileExistsError as error:
                    # A case-insensitive filesystem can resolve both spellings to the same entry.
                    if (source.parent == destination.parent
                            and normalize("NFC", source.name).casefold() == normalize("NFC", name).casefold()
                            and destination.exists() and source.samefile(destination)
                            and not any(normalize("NFC", path.name) == normalize("NFC", name)
                                        for path in source.parent.iterdir())):
                        source.rename(destination)
                        moved.append((source, destination, True))
                        continue
                    raise InvoiceError(f"目标目录已存在同名文件 {target_type}/{name}，未移动或重命名发票文件") from error
                moved.append((source, destination, False))
        for source, _, renamed_in_place in moved:
            if not renamed_in_place:
                source.unlink()
    except BaseException:
        restore_invoice_files(moved)
        raise
    return moved


def restore_invoice_files(moved: list[tuple[Path, Path, bool]]) -> None:
    for source, destination, renamed_in_place in reversed(moved):
        if renamed_in_place:
            destination.rename(source)
            continue
        if not source.exists() and destination.exists():
            os.link(destination, source)
        destination.unlink(missing_ok=True)


def save_invoice_edit(
    database: Path, uid: str, invoice_type: str, kind: str, category: str, *, archive: Path, folder: Path,
) -> bool:
    # Imported kind/category stay intact for fingerprint checks; the stored type follows the archived file location.
    with connect(database) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT i.number, i.invoice_type, COALESCE(e.category, i.category), i.issued
            FROM invoices i LEFT JOIN invoice_edits e USING (number) WHERE i.uid = ?
        """, (uid,)).fetchone()
        if row is None:
            return False
        number, current_type, current_category, issued = row
        new_category = validate_category(category) if category != current_category else None
        if new_category is not None:
            category = new_category
        db.execute("""
            INSERT INTO invoice_edits (number, invoice_type, kind, category) VALUES (?, ?, ?, ?)
            ON CONFLICT(number) DO UPDATE SET invoice_type = excluded.invoice_type,
                kind = excluded.kind, category = excluded.category
        """, (number, invoice_type, kind, category))
        if invoice_type == current_type and new_category is None:
            return True
        if invoice_type != current_type:
            db.execute("UPDATE invoices SET invoice_type = ? WHERE number = ?", (invoice_type, number))
        archive = archive.resolve()
        moved = move_invoice_files((archive, folder), archive, number, current_type, invoice_type, new_category, issued)
        try:
            db.commit()
        except BaseException:
            restore_invoice_files(moved)
            raise
        return True
