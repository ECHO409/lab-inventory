import pandas as pd
from app import create_app
from models import db, Item, Lab, Area

app = create_app()

with app.app_context():
    diag = Lab.query.filter_by(code="diagnostic").first()
    area = Area.query.filter_by(lab_id=diag.id, name="Diagnostic Lab").first()
    if not area:
        area = Area(name="Diagnostic Lab", lab_id=diag.id, is_active=True, sort_order=0)
        db.session.add(area)
        db.session.commit()
    print(f"Diagnostic Lab ID: {diag.id}")
    print("\n--- Importing Reagents ---")
    df1 = pd.read_excel("Inventory_Valuation.xlsx", sheet_name="valuation", header=3)
    df1.columns = [str(c).strip() for c in df1.columns]
    print("Reagent Columns:", list(df1.columns))
    count1 = 0
    for _, row in df1.iterrows():
        code = str(row.get("Item Code", "")).strip()
        name = str(row.get("Item Description", "")).strip()
        if not name or name.lower() == "nan" or code.lower() == "nan":
            continue
        exists = Item.query.filter_by(lab_id=diag.id, inventory_id=code).first()
        if exists:
            continue
        try:
            qty = float(row.get("Qty On Hand", 0)) if pd.notna(row.get("Qty On Hand", 0)) else 0.0
        except:
            qty = 0.0
        expiry_date = None
        if pd.notna(row.get("EXPIRY DATE")):
            try:
                expiry_date = pd.to_datetime(row.get("EXPIRY DATE")).date()
            except:
                expiry_date = None
        try:
            unit_value = float(row.get("Unit Cost", 0)) if pd.notna(row.get("Unit Cost", 0)) else 0.0
        except:
            unit_value = 0.0
        item = Item(lab_id=diag.id, inventory_id=code, name=name, category="Reagent", area_id=area.id, opening_qty=qty, unit="units", expiry_date=expiry_date, unit_value=unit_value, is_archived=False)
        db.session.add(item)
        count1 += 1
    db.session.commit()
    print(f"Imported {count1} reagents")
    print("\n--- Importing Equipment ---")
    raw = pd.read_excel("Biomedical_Inventory.xlsx", header=None)
    header_row = None
    for i, row in raw.iterrows():
        row_vals = [str(v).strip() for v in row.values]
        if any("ITEM DESCRIPTION" in v.upper() for v in row_vals):
            header_row = i
            break
    print(f"Found Equipment header at row: {header_row}")
    df2 = pd.read_excel("Biomedical_Inventory.xlsx", header=header_row)
    df2.columns = [str(c).strip().upper() for c in df2.columns]
    print("Equipment Columns:", list(df2.columns))
    count2 = 0
    for _, row in df2.iterrows():
        desc = str(row.get("ITEM DESCRIPTION", "")).strip()
        if not desc or desc.lower() == "nan":
            continue
        asset_id = str(row.get("ASSET ID", "")).strip()
        if asset_id and asset_id.lower() != "nan":
            inv_id = asset_id
            exists = Item.query.filter_by(lab_id=diag.id, inventory_id=inv_id).first()
            if exists:
                continue
        else:
            inv_id = f"EQU-DIAG-{count2 + 1:03d}"
        status_raw = str(row.get("STATUS", "IN USE")).strip().upper()
        condition = status_raw if status_raw in ["IN USE", "BREAKDOWN", "NOT IN USE"] else "IN USE"
        service_due_date = None
        if pd.notna(row.get("SERVICE DUE")):
            try:
                service_due_date = pd.to_datetime(row.get("SERVICE DUE")).date()
            except:
                service_due_date = None
        provider = str(row.get("SERVICE PROVIDER", "")).strip()
        location = str(row.get("LOCATION", "")).strip()
        serial = str(row.get("SERIAL NO.", "")).strip()
        model = str(row.get("MODEL/ MAKE", "")).strip()
        notes = f"Model: {model} | Serial: {serial} | Provider: {provider} | Last Service: {row.get('LAST SERVICE')}"
        item = Item(lab_id=diag.id, inventory_id=inv_id, name=desc, category="Equipment", area_id=area.id, opening_qty=1, unit="units", location=location if location.lower() != "nan" else None, condition_status=condition, service_due=service_due_date, notes=notes, is_archived=False)
        db.session.add(item)
        count2 += 1
    db.session.commit()
    print(f"Imported {count2} equipment")
    print("\nDONE!")