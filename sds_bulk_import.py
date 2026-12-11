import re
from difflib import SequenceMatcher
from pathlib import Path

from werkzeug.utils import secure_filename

from models import db, Item, CATEGORIES

MAX_SDS_FILE_BYTES = 10 * 1024 * 1024


def _normalize(text):
    text = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower())
    text = re.sub(r"\bhcl\b", "hydrochloric acid", text)
    return " ".join(text.split())


def _match_item(filename, items):
    stem = _normalize(Path(filename).stem)
    best = None
    best_score = 0.0

    for item in items:
        item_name = _normalize(item.name)
        if not item_name:
            continue

        if stem == item_name:
            return item

        if stem in item_name or item_name in stem:
            score = 0.92
        else:
            score = SequenceMatcher(None, stem, item_name).ratio()

        if score > best_score:
            best = item
            best_score = score

    return best if best_score >= 0.72 else None


def import_sds_files(file_entries, folder_path=None):
    """Attach PDF files to reagents and chemicals by normalized filename match."""
    items = Item.query.filter(Item.category.in_(["Reagent", "Chemical"])).all()
    matched = []
    unmatched = []
    invalid = []

    sources = []

    if folder_path:
        for pdf_path in sorted(Path(folder_path).glob("*.pdf"), key=lambda p: p.name.lower()):
            sources.append((pdf_path.name, pdf_path.read_bytes()))

    for uploaded in file_entries or []:
        filename = secure_filename(uploaded.filename or "")
        if not filename:
            continue
        pdf_data = uploaded.read()
        sources.append((filename, pdf_data))

    used_item_ids = set()

    for filename, pdf_data in sources:
        if not pdf_data.startswith(b"%PDF-"):
            invalid.append(filename)
            continue
        if len(pdf_data) > MAX_SDS_FILE_BYTES:
            invalid.append(f"{filename} (over 10 MB)")
            continue

        item = _match_item(filename, items)
        if item is None:
            unmatched.append(filename)
            continue
        if item.id in used_item_ids:
            unmatched.append(filename)
            continue

        item.sds_file_name = filename[:255]
        item.sds_file_data = pdf_data
        matched.append({"filename": filename, "item": item.name, "inventory_id": item.inventory_id})
        used_item_ids.add(item.id)

    db.session.commit()

    return {
        "matched": matched,
        "unmatched": unmatched,
        "invalid": invalid,
        "matched_count": len(matched),
    }
