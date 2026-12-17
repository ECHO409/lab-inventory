from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import case, or_, update

from models import db, StockCatalogItem, LabStockSetting, StockLocation, StockLot, StockLedger, Lab, DispatchLine, LabProduct, Item


class StockOperationError(ValueError):
    pass


def _quantity(value):
    try:
        quantity = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise StockOperationError("Enter a valid quantity.")
    if not quantity.is_finite():
        raise StockOperationError("Quantity must be a finite number.")
    return quantity


def active_lots_query(catalog_item_id, location_lab_id=None):
    query = (StockLot.query.join(StockLocation)
             .filter(StockLot.catalog_item_id == catalog_item_id,
                     StockLot.status == "ACTIVE",
                     StockLot.qty_on_hand > 0,
                     or_(StockLot.expiry_date.is_(None), StockLot.expiry_date > date.today())))
    if location_lab_id is not None:
        query = query.filter(StockLocation.lab_id == location_lab_id)
    return query


def stock_balance(catalog_item_id, lab_id=None, include_expired=False):
    query = db.session.query(db.func.coalesce(db.func.sum(StockLot.qty_on_hand), 0.0))\
        .join(StockLocation, StockLot.location_id == StockLocation.id)\
        .filter(StockLot.catalog_item_id == catalog_item_id, StockLot.qty_on_hand > 0)
    if lab_id is not None:
        query = query.filter(StockLocation.lab_id == lab_id)
    if not include_expired:
        query = query.filter(StockLot.status == "ACTIVE",
                             or_(StockLot.expiry_date.is_(None), StockLot.expiry_date > date.today()))
    return float(query.scalar() or 0)


def mark_expired_lots():
    """Keep lot state aligned with the calendar without changing its quantity."""
    return StockLot.query.filter(
        StockLot.status == "ACTIVE", StockLot.qty_on_hand > 0,
        StockLot.expiry_date.is_not(None), StockLot.expiry_date <= date.today(),
    ).update({StockLot.status: "EXPIRED"}, synchronize_session=False)


def record_receipt(*, catalog_item_id, location_id, lot_number, expiry_date, quantity,
                   supplier, delivery_note, actor_id):
    catalog = db.session.get(StockCatalogItem, catalog_item_id)
    location = db.session.get(StockLocation, location_id)
    if not catalog or not catalog.is_active:
        raise StockOperationError("Choose an active catalog item.")
    if not location or not location.is_active or location.lab_id is not None:
        raise StockOperationError("Receipts must be placed in an active central-store location.")
    quantity = _quantity(quantity)
    if quantity <= 0:
        raise StockOperationError("Received quantity must be greater than zero.")
    lot_number = (lot_number or "").strip()
    if not lot_number or len(lot_number) > 120:
        raise StockOperationError("Enter a lot number (up to 120 characters).")
    status = "EXPIRED" if expiry_date and expiry_date <= date.today() else "ACTIVE"
    lot = StockLot(catalog_item_id=catalog.id, location_id=location.id,
                   lot_number=lot_number, expiry_date=expiry_date,
                   qty_on_hand=float(quantity), status=status,
                   received_at=datetime.utcnow(), supplier=(supplier or "").strip() or None,
                   delivery_note=(delivery_note or "").strip() or None)
    db.session.add(lot)
    db.session.flush()
    db.session.add(StockLedger(lot_id=lot.id, action_type="RECEIVE",
                               qty_delta=float(quantity), reference=delivery_note,
                               reason_code="EXPIRED_ON_ARRIVAL" if status == "EXPIRED" else None,
                               performed_by_id=actor_id))
    return lot


def issue_fefo(*, supply, quantity, reference, actor_id):
    catalog_item_id, destination_lab_id = supply.item_id, supply.lab_id
    issued_to = supply.requester.full_name or supply.requester.username
    catalog = db.session.get(StockCatalogItem, catalog_item_id)
    destination = db.session.get(Lab, destination_lab_id)
    if not catalog or not catalog.is_active:
        raise StockOperationError("Choose an active catalog item.")
    if not destination or not destination.is_active or destination.code == "radiology":
        raise StockOperationError("Choose an active destination laboratory.")
    issued_to = (issued_to or "").strip()
    reference = (reference or "").strip()
    if not issued_to or len(issued_to) > 120:
        raise StockOperationError("Enter the receiving staff member's name.")
    if not reference or len(reference) > 120:
        raise StockOperationError("Enter an issue reference.")
    requested = _quantity(quantity)
    if requested <= 0:
        raise StockOperationError("Requested quantity must be greater than zero.")

    lots = (active_lots_query(catalog.id, None)
            .filter(StockLocation.lab_id.is_(None), StockLocation.is_active.is_(True))
            .order_by(case((StockLot.expiry_date.is_(None), 1), else_=0),
                      StockLot.expiry_date.asc(), StockLot.received_at.asc(), StockLot.id.asc())
            .with_for_update().all())
    available = sum((Decimal(str(lot.qty_on_hand)) for lot in lots), Decimal("0"))
    if available < requested:
        raise StockOperationError(f"Only {available:g} {catalog.unit} is available in central stock.")

    remaining = requested
    ledger_rows = []
    for source in lots:
        if remaining <= 0:
            break
        before = Decimal(str(source.qty_on_hand))
        moved = min(before, remaining)
        after = before - moved
        result = db.session.execute(update(StockLot).where(
            StockLot.id == source.id,
            StockLot.qty_on_hand == float(before),
            StockLot.status == "ACTIVE",
        ).values(qty_on_hand=float(after), status="DEPLETED" if after == 0 else "ACTIVE"))
        if result.rowcount != 1:
            raise StockOperationError("Central stock changed during this issue. Refresh and try again.")
        source.qty_on_hand = float(after)
        source.status = "DEPLETED" if after == 0 else "ACTIVE"

        issue = StockLedger(lot_id=source.id, action_type="ISSUE", qty_delta=-float(moved),
                            destination_lab_id=destination.id, issued_to=issued_to,
                            reference=reference, performed_by_id=actor_id)
        db.session.add(DispatchLine(supply=supply, issue=issue))
        ledger_rows.append(issue)
        remaining -= moved
    return ledger_rows


def linked_item(catalog, lab_id):
    if catalog.legacy_item and catalog.legacy_item.lab_id == lab_id:
        return catalog.legacy_item
    link = LabProduct.query.filter_by(lab_id=lab_id, catalog_id=catalog.id).first()
    return db.session.get(Item, link.item_id) if link else None


def approve_delivery(supply, actor_id, inventory_id=""):
    lines = [line for line in supply.dispatches if line.receipt_id is None]
    if not lines:
        # Pre-upgrade issues already generated their TRANSFER_IN entries.
        return
    catalog = StockCatalogItem.query.filter_by(id=supply.item_id).with_for_update().one()
    lab_id = supply.lab_id
    location = StockLocation.query.filter_by(lab_id=lab_id, name="Lab Store").first()
    if not location:
        location = StockLocation(lab_id=lab_id, name="Lab Store")
        db.session.add(location)
    item = linked_item(catalog, lab_id)
    if item is None:
        inventory_id = inventory_id.strip()
        if inventory_id:
            item = Item.query.filter_by(lab_id=lab_id, inventory_id=inventory_id).with_for_update().first()
            if not item or item.lot_balance is not None:
                raise StockOperationError("Choose an unlinked inventory ID in this laboratory.")
            if item.category != catalog.category or item.unit.casefold() != catalog.unit.casefold():
                raise StockOperationError("The inventory category and unit must match the delivery.")
            if item.current_qty < 0:
                raise StockOperationError("Reconcile the negative inventory balance before accepting.")
            if item.current_qty:
                # Preserve pre-link stock when converting from transaction to lot balances.
                opening = StockLot(catalog_item=catalog, location=location, lot_number=item.lot_serial or "Opening",
                                   qty_on_hand=item.current_qty, expiry_date=item.expiry_date,
                                   status="EXPIRED" if item.expiry_date and item.expiry_date <= date.today() else "ACTIVE")
                db.session.add(StockLedger(lot=opening, action_type="OPENING", qty_delta=item.current_qty,
                                           destination_lab_id=lab_id, performed_by_id=actor_id))
        else:
            code = catalog.sku if len(catalog.sku) <= 30 else f"STOCK-{catalog.id}"
            if Item.query.filter_by(lab_id=lab_id, inventory_id=code).first():
                raise StockOperationError("This SKU already exists in the lab. Select its inventory ID to link it.")
            item = Item(inventory_id=code, lab_id=lab_id, category=catalog.category, name=catalog.name,
                        unit=catalog.unit, manufacturer=catalog.manufacturer, location=location.name,
                        received_date=date.today())
            db.session.add(item)
            db.session.flush()
        db.session.add(LabProduct(item_id=item.id, lab_id=lab_id, catalog_id=catalog.id))
    item.is_archived = False
    if not LabStockSetting.query.filter_by(lab_id=lab_id, catalog_item_id=catalog.id).first():
        db.session.add(LabStockSetting(lab_id=lab_id, catalog_item_id=catalog.id,
                                       min_stock_threshold=item.min_level or 0, par_level=item.reorder_level or 0))
    for line in lines:
        issue = line.issue
        source = issue.lot
        if source.expiry_date and source.expiry_date <= date.today():
            raise StockOperationError("A dispatched lot has expired. Contact Stores before accepting it.")
        lot = StockLot(catalog_item=catalog, location=location, lot_number=source.lot_number,
                       expiry_date=source.expiry_date, qty_on_hand=-issue.qty_delta,
                       supplier=source.supplier, delivery_note=issue.reference)
        line.receipt = StockLedger(lot=lot, action_type="TRANSFER_IN", qty_delta=-issue.qty_delta,
                                   destination_lab_id=lab_id, issued_to=issue.issued_to,
                                   reference=issue.reference, performed_by_id=actor_id)
    db.session.flush()
    db.session.expire(item, ["lot_balance"])


def change_lab_lot(*, lot_id, action, quantity, actor_id, reason_code=None, reference=None, expected_qty=None):
    lot = StockLot.query.filter_by(id=lot_id).with_for_update().first()
    if lot is None:
        raise StockOperationError("Stock lot not found.")
    location = lot.location
    if location.lab_id is None and action not in {"WASTE", "ADJUST"}:
        raise StockOperationError("This operation is only available for stock held by a lab.")
    quantity = _quantity(quantity)
    if action not in {"USE", "WASTE", "RETURN", "ADJUST"}:
        raise StockOperationError("Unsupported lab stock action.")
    if action in {"WASTE", "ADJUST"} and not reason_code:
        raise StockOperationError("Choose a reason code for this stock adjustment.")
    if action == "USE" and lot.expiry_date and lot.expiry_date <= date.today():
        raise StockOperationError("Expired stock cannot be used; record it as waste instead.")
    before = Decimal(str(lot.qty_on_hand))
    if action == "ADJUST":
        if expected_qty is not None and before != _quantity(expected_qty):
            raise StockOperationError("The recorded quantity changed. Check the lot again before adjusting.")
        if quantity == 0:
            raise StockOperationError("Adjustment quantity cannot be zero; use a positive or negative correction.")
        after = before + quantity
        if after < 0:
            raise StockOperationError("An adjustment cannot reduce the lot below zero.")
        if lot.expiry_date and lot.expiry_date <= date.today() and after > 0:
            status = "EXPIRED"
        else:
            status = "ACTIVE" if after > 0 else "DEPLETED"
        result = db.session.execute(update(StockLot).where(
            StockLot.id == lot.id, StockLot.qty_on_hand == float(before),
        ).values(qty_on_hand=float(after), status=status))
        if result.rowcount != 1:
            raise StockOperationError("Stock changed during this operation. Refresh and try again.")
        lot.qty_on_hand = float(after)
        lot.status = status
        db.session.add(StockLedger(
            lot_id=lot.id, action_type="ADJUST", qty_delta=float(quantity),
            destination_lab_id=location.lab_id, reference=(reference or "").strip() or None,
            reason_code=reason_code, performed_by_id=actor_id,
        ))
        return lot
    if quantity <= 0:
        raise StockOperationError("Quantity must be greater than zero.")
    if before < quantity:
        raise StockOperationError(f"Only {before:g} {lot.catalog_item.unit} remains in this lot.")
    after = before - quantity
    expired_lot = bool(lot.expiry_date and lot.expiry_date <= date.today())
    new_status = "EXPIRED" if expired_lot or lot.status == "EXPIRED" else "DEPLETED" if after == 0 else lot.status
    result = db.session.execute(update(StockLot).where(
        StockLot.id == lot.id, StockLot.qty_on_hand == float(before),
    ).values(qty_on_hand=float(after), status=new_status))
    if result.rowcount != 1:
        raise StockOperationError("Stock changed during this operation. Refresh and try again.")
    lot.qty_on_hand = float(after)
    lot.status = new_status
    movement_ref = (reference or "").strip() or None
    db.session.add(StockLedger(
        lot_id=lot.id, action_type=action,
        qty_delta=-float(quantity), destination_lab_id=location.lab_id,
        reference=movement_ref, reason_code=reason_code, performed_by_id=actor_id,
    ))
    if action == "RETURN":
        central = StockLocation.query.filter_by(lab_id=None, name="Central Store").first()
        if central is None:
            central = StockLocation(lab_id=None, name="Central Store")
            db.session.add(central)
            db.session.flush()
        returned = StockLot(
            catalog_item_id=lot.catalog_item_id, location_id=central.id,
            lot_number=lot.lot_number, expiry_date=lot.expiry_date,
            qty_on_hand=float(quantity),
            status="EXPIRED" if lot.expiry_date and lot.expiry_date <= date.today() else "ACTIVE",
            received_at=lot.received_at, supplier=lot.supplier, delivery_note=movement_ref,
        )
        db.session.add(returned)
        db.session.flush()
        db.session.add(StockLedger(
            lot_id=returned.id, action_type="TRANSFER_IN", qty_delta=float(quantity),
            source_lab_id=location.lab_id, reference=movement_ref,
            performed_by_id=actor_id,
        ))
    return lot
