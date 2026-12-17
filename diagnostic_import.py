"""Idempotent loader for the Diagnostic Lab's two source workbooks."""
from pathlib import Path

import pandas as pd

from models import db, Area, Item, Lab


def _text(value):
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def _code(value):
    text = _text(value)
    if text.casefold() in {"", "nan", "none", "-", "n/a", "na", "null"}:
        return ""
    try:
        numeric = float(text)
        if numeric.is_integer():
            return str(int(numeric))
    except ValueError:
        pass
    return text


def _number(value, default=0.0):
    try:
        number = float(value)
        return number if pd.notna(number) else default
    except (TypeError, ValueError):
        return default


def _date(value):
    if value is None or pd.isna(value):
        return None
    parsed = pd.to_datetime(value, errors="coerce", dayfirst=True)
    return None if pd.isna(parsed) else parsed.date()


def import_diagnostic_workbooks(valuation_path, biomedical_path):
    """Import missing records into Diagnostic Lab, preserving other labs' data.

    The valuation workbook's "slow moving report" is an overlapping report and
    is intentionally excluded. Existing Diagnostic inventory IDs are skipped,
    making repeat runs safe.
    """
    valuation_path = Path(valuation_path)
    biomedical_path = Path(biomedical_path)
    if not valuation_path.is_file() or not biomedical_path.is_file():
        raise FileNotFoundError("Both diagnostic source workbooks must be available.")

    diagnostic = Lab.query.filter_by(code="diagnostic").first()
    if diagnostic is None:
        raise ValueError("Diagnostic Lab has not been configured.")
    area = Area.query.filter_by(lab_id=diagnostic.id, name="Diagnostic Lab").first()
    if area is None:
        area = Area(name="Diagnostic Lab", lab_id=diagnostic.id, is_active=True, sort_order=0)
        db.session.add(area)
        db.session.flush()

    existing_ids = {value for (value,) in db.session.query(Item.inventory_id)
                    .filter(Item.lab_id == diagnostic.id).all()}
    added_reagents = added_equipment = skipped = 0

    reagent_rows = pd.read_excel(valuation_path, sheet_name="valuation", header=3)
    reagent_rows.columns = [str(column).strip() for column in reagent_rows.columns]
    required = {"Item Code", "Item Description", "Qty On Hand"}
    if not required.issubset(reagent_rows.columns):
        raise ValueError("The valuation sheet is missing its item code, description or quantity columns.")

    for row_number, row in reagent_rows.iterrows():
        code = _code(row.get("Item Code"))
        name = _text(row.get("Item Description"))
        if not code or not name:
            skipped += 1
            continue
        inventory_id = code[:30]
        if inventory_id in existing_ids:
            skipped += 1
            continue
        quantity = _number(row.get("Qty On Hand"))
        item = Item(
            lab_id=diagnostic.id, area_id=area.id, inventory_id=inventory_id,
            name=name[:200], category="Reagent", opening_qty=quantity,
            unit="units", expiry_date=_date(row.get("EXPIRY DATE")),
            unit_value=_number(row.get("Unit Cost")), condition_status="Active",
            is_archived=quantity <= 0,
            notes=f"Imported from Inventory_Valuation.xlsx, valuation row {row_number + 5}.",
        )
        db.session.add(item)
        existing_ids.add(inventory_id)
        added_reagents += 1

    equipment_rows = pd.read_excel(biomedical_path, sheet_name="Sheet1", header=6)
    equipment_rows.columns = [str(column).strip().upper() for column in equipment_rows.columns]
    if "ITEM DESCRIPTION" not in equipment_rows.columns:
        raise ValueError("The biomedical sheet is missing its item description column.")

    for row_number, row in equipment_rows.iterrows():
        name = _text(row.get("ITEM DESCRIPTION"))
        if not name:
            skipped += 1
            continue
        asset_code = _code(row.get("ASSET ID"))
        inventory_id = (asset_code or f"EQU-DIAG-{row_number + 1:04d}")[:30]
        if inventory_id in existing_ids:
            skipped += 1
            continue
        status = _text(row.get("STATUS")).upper()
        condition = {"BREAKDOWN": "Faulty", "IDLE": "Idle", "NOT IN USE": "Not in Use",
                     "IN USE": "In Use"}.get(status, "Unconfirmed")
        details = []
        for label, field in (("Model", "MODEL/ MAKE"), ("Serial", "SERIAL NO."),
                             ("Service provider", "SERVICE PROVIDER"),
                             ("Last service", "LAST SERVICE"),
                             ("Service frequency", "SERVICE FREQUENCY"), ("Comments", "COMMENTS")):
            value = _text(row.get(field))
            if value:
                details.append(f"{label}: {value}")
        location = _text(row.get("LOCATION"))
        item = Item(
            lab_id=diagnostic.id, area_id=area.id, inventory_id=inventory_id,
            name=name[:200], category="Equipment", opening_qty=1, unit="units",
            location=location[:80] or None, condition_status=condition,
            lot_serial=_code(row.get("SERIAL NO."))[:120] or None,
            service_due=_date(row.get("SERVICE DUE")), notes="\n".join(details) or None,
            is_archived=False,
        )
        db.session.add(item)
        existing_ids.add(inventory_id)
        added_equipment += 1

    db.session.commit()
    return {"reagents": added_reagents, "equipment": added_equipment, "skipped": skipped,
            "total_added": added_reagents + added_equipment}
