"""Live, read-only stock exceptions across lab inventory and physical lots."""
from collections import Counter, defaultdict
from datetime import date, timedelta

from flask import g
from models import db, Item, Lab, LabProduct, LabStockSetting, StockCatalogItem, StockLocation, StockLot

LABELS = {"out": "Out of stock", "low": "Below threshold", "expired": "Expired",
          "expiring": "Expiring within 30 days", "service": "Service overdue or due within 30 days",
          "archived": "Archived"}


def stock_exceptions():
    if "stock_exceptions" in g:
        return g.stock_exceptions
    today = date.today()
    soon = today + timedelta(days=30)
    labs = {lab.id: lab.name for lab in Lab.query.filter_by(is_active=True).order_by(Lab.sort_order, Lab.name)}
    labs[0] = "Central store"
    alerts = []
    totals = Counter()
    counts = defaultdict(Counter)
    catalog = {p.id: p for p in StockCatalogItem.query.all()}
    links = {p.legacy_item_id: p.id for p in catalog.values() if p.legacy_item_id}
    links.update(dict(db.session.query(LabProduct.item_id, LabProduct.catalog_id).all()))
    settings = {(s.lab_id, s.catalog_item_id): s.min_stock_threshold for s in LabStockSetting.query.all()}
    lots = defaultdict(list)
    for lot, lab_id in (db.session.query(StockLot, StockLocation.lab_id).join(StockLocation)
                        .filter(StockLot.qty_on_hand > 0)):
        lots[lab_id or 0, lot.catalog_item_id].append(lot)

    def inspect(lab_id, product, item=None):
        if lab_id not in labs:
            return
        key = (lab_id, product.id if product else None)
        record = item or product
        code = item.inventory_id if item else product.sku
        inventory_limit = max(item.min_level or 0, item.reorder_level or 0) if item else 0
        threshold = max(settings.get(key, 0), inventory_limit)

        def add(kind, qty, due=None, batch=None):
            counts[lab_id][kind] += 1
            alerts.append(dict(lab_id=lab_id, kind=kind, name=record.name, code=code,
                               sku=product.sku if product else None, unit=product.unit if product else item.unit,
                               qty=qty, threshold=threshold, due=due, batch=batch,
                               location=item.location if item else None,
                               responsible=item.responsible if item else None,
                               product_id=product.id if product and product.is_active else None))
        batches = lots.get(key, [])
        qty = sum(lot.qty_on_hand for lot in batches if lot.status == "ACTIVE"
                  and (not lot.expiry_date or lot.expiry_date > today)) if product else item.balance
        if (item and item.is_archived) or (not item and not product.is_active):
            add("archived", qty)
            return
        totals[lab_id] += 1
        if qty <= 0:
            add("out", qty)
        elif qty < settings.get(key, 0) or qty <= inventory_limit:
            add("low", qty)
        if item and item.service_due and item.service_due <= soon:
            add("service", qty, item.service_due, item.lot_serial)
        if product:
            for lot in batches:
                if lot.expiry_date and lot.expiry_date <= soon:
                    add("expired" if lot.expiry_date <= today else "expiring",
                        lot.qty_on_hand, lot.expiry_date, lot.lot_number)
        elif item.expiry_date and item.expiry_date <= soon:
            add("expired" if item.expiry_date <= today else "expiring", qty, item.expiry_date, item.lot_serial)

    seen = set()
    items = db.session.query(Item.id, Item.lab_id, Item.inventory_id, Item.name, Item.unit, Item.location,
                             Item.responsible, Item.lot_serial, Item.service_due, Item.expiry_date,
                             Item.min_level, Item.reorder_level, Item.is_archived, Item.current_qty.label("balance"))
    for item in items.filter(Item.lab_id.in_(labs)):
        product = catalog.get(links.get(item.id))
        if product:
            seen.add((item.lab_id, product.id))
        inspect(item.lab_id, product, item)
    for lab_id, product_id in (set(settings) | set(lots) | {(0, p) for p in catalog}) - seen:
        inspect(lab_id, catalog[product_id])
    alerts.sort(key=lambda a: (labs[a["lab_id"]], a["name"], a["due"] or date.max))
    g.stock_exceptions = dict(alerts=alerts, counts=counts, totals=totals, labs=labs,
                              labels=LABELS, summary=Counter(a["kind"] for a in alerts))
    return g.stock_exceptions
