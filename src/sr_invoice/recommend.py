from collections import Counter, defaultdict
from pathlib import PurePosixPath
import re
from unicodedata import normalize

from .import_invoices import FILENAME, InvoiceError
from .invoice_db import connect
from .upload import validate_category


SUBJECT = re.compile(r"\*(?P<classification>[^*]+)\*(?P<name>.+)")


def subjects(projects):
    for item in projects.split(";"):
        item = normalize("NFC", item.strip())
        if item:
            yield item


def classification(subject):
    match = SUBJECT.fullmatch(subject)
    return match["classification"] if match else None


def load_category_history(database):
    """Count confirmed categories per invoice subject, tax classification and seller."""
    history = {"subject": defaultdict(Counter), "classification": defaultdict(Counter), "seller": defaultdict(Counter)}
    sellers = {}
    with connect(database) as db:
        rows = db.execute("""
            SELECT i.number, i.category, i.seller, d.projects
            FROM invoices i JOIN invoice_details d USING (number)
        """)
        for row in rows:
            category = row["category"].strip()
            if not category:
                continue
            for subject in subjects(row["projects"]):
                history["subject"][subject][category] += 1
                if kind := classification(subject):
                    history["classification"][kind][category] += 1
            if row["seller"].strip():
                sellers[row["number"]] = row["seller"].strip(), category
    for seller, category in sellers.values():
        history["seller"][seller][category] += 1
    return history


def unanimous(votes):
    ranked = votes.most_common(2)
    if ranked and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
        return ranked[0][0]
    return None


def recommend_category(name, rows, history, categories):
    """Return a suggested category and its reason, or None when the evidence is missing or ambiguous."""
    match = FILENAME.fullmatch(normalize("NFC", PurePosixPath(name.replace("\\", "/")).name))
    if match and match["number"] == rows[0][2]:
        try:
            return {"category": validate_category(match["category"]), "reason": "已标准化文件名"}
        except InvoiceError:
            pass

    items = list(dict.fromkeys(subject for row in rows for subject in subjects(row[9])))
    seller = rows[0][10].strip()
    sources = (
        ("历史相同发票科目", "subject", items),
        ("历史相同税收分类", "classification", [kind for item in items if (kind := classification(item))]),
        ("历史同一销售方", "seller", [seller] if seller else []),
    )
    for reason, table, keys in sources:
        votes = Counter()
        for key in dict.fromkeys(keys):
            votes.update(history[table].get(key, {}))
        if category := unanimous(votes):
            return {"category": category, "reason": reason}

    names = [(parts["name"] if (parts := SUBJECT.fullmatch(item)) else item) for item in items]
    found = {category for category in categories if any(category in item for item in names)}
    longest = max(map(len, found), default=0)
    found = [category for category in found if len(category) == longest]
    if len(found) == 1:
        return {"category": found[0], "reason": "发票科目包含类别名称"}
    return None
