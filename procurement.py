"""Purchasing workspace. Physical deliveries are recorded only by Stock."""
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
import re

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.exc import StaleDataError

from models import (db, Lab, LabStockSetting, PurchaseEvent, PurchaseOrder, SupplyRequest, RequestEvent,
                    StockCatalogItem, StockLocation, StockLot)

buy = Blueprint("buy", __name__, url_prefix="/procurement")
INCOMING = ("Ordered", "Partial")
OPEN = ("Pending", "Approved", *INCOMING)
TRANSITIONS = {
    "Pending": ("Ordered", "Cancelled"),
    "Approved": ("Ordered", "Cancelled"),
    "Ordered": ("Cancelled",),
    "Partial": ("Cancelled",),
}


@buy.before_request
def restrict_procurement_access():
    if request.method == "POST" and current_user.role != "procurement":
        abort(403)
    if current_user.role not in {"admin", "procurement"}:
        abort(403)


def incoming_orders():
    return (PurchaseOrder.query.options(joinedload(PurchaseOrder.item))
            .filter(PurchaseOrder.status.in_(INCOMING)).order_by(PurchaseOrder.due).all())


def event(order, note, lot=None):
    db.session.add(PurchaseEvent(order=order, status=order.status, user_id=current_user.id,
                                 note=note, lot_id=lot.id if lot else None))


def apply_receipt(order_id, lot):
    # Called inside the receipt transaction so a mismatch rolls back the lot and ledger too.
    order = PurchaseOrder.query.filter_by(id=int(order_id)).with_for_update().first()
    if not order or order.status not in INCOMING or lot.catalog_item_id != order.item_id:
        raise ValueError("Select an open order for the product received.")
    if (lot.supplier or "").casefold() != order.supplier.casefold():
        raise ValueError("The delivery supplier must match the purchase order.")
    amount = Decimal(str(lot.qty_on_hand))
    if amount > order.remaining or amount.as_tuple().exponent < -6:
        raise ValueError("Check the outstanding quantity and use at most six decimal places.")
    order.received += amount
    order.status = "Received" if not order.remaining else "Partial"
    event(order, f"Received {amount:f} against lot {lot.lot_number}", lot)
    if order.supply:
        supply = order.supply
        if order.status == "Received":
            supply.stage = "Stores"
        db.session.add(RequestEvent(supply=supply, user_id=current_user.id,
            note=f"PO-{order.id} · received {amount:f} at Stores · {order.status}"))


def shortages(orders):
    balances = {(item, lab): Decimal(str(qty)) for item, lab, qty in
                db.session.query(StockLot.catalog_item_id, StockLocation.lab_id,
                                 db.func.sum(StockLot.qty_on_hand))
                .join(StockLocation, StockLot.location_id == StockLocation.id)
                .filter(StockLot.status == "ACTIVE", StockLot.qty_on_hand > 0,
                        (StockLot.expiry_date.is_(None)) | (StockLot.expiry_date > date.today()))
                .group_by(StockLot.catalog_item_id, StockLocation.lab_id)}
    incoming, proposed = defaultdict(Decimal), defaultdict(Decimal)
    for order in orders:
        if order.status in INCOMING:
            incoming[order.item_id] += order.remaining
        elif order.status in ("Pending", "Approved"):
            proposed[order.item_id] += order.quantity
    settings = (LabStockSetting.query.join(Lab).join(StockCatalogItem)
                .options(joinedload(LabStockSetting.lab), joinedload(LabStockSetting.catalog_item))
                .filter(Lab.is_active.is_(True), StockCatalogItem.is_active.is_(True),
                        LabStockSetting.min_stock_threshold > 0)
                .order_by(StockCatalogItem.name, Lab.name))
    needs = {}
    for setting in settings:
        key = setting.catalog_item_id
        qty = balances.get((key, setting.lab_id), Decimal(0))
        minimum = Decimal(str(setting.min_stock_threshold))
        if qty >= minimum:
            continue
        gap = max(minimum, Decimal(str(setting.par_level))) - qty
        row = needs.setdefault(key, dict(item=setting.catalog_item, labs=[], need=Decimal(0),
                                         store=balances.get((key, None), 0), incoming=incoming[key],
                                         proposed=proposed[key], critical=False))
        row["labs"].append((setting.lab.name, gap))
        row["critical"] |= setting.critical or qty == 0
        row["need"] += gap
        row["buy"] = max(0, row["need"] - row["store"] - row["incoming"] - row["proposed"])
    return sorted(needs.values(), key=lambda r: (not r["buy"], not r["critical"], r["item"].name))


@buy.get("/")
@login_required
def dashboard():
    orders = (PurchaseOrder.query.options(joinedload(PurchaseOrder.item), joinedload(PurchaseOrder.requester),
                                          selectinload(PurchaseOrder.events).joinedload(PurchaseEvent.user))
              .order_by(PurchaseOrder.id.desc()).all())
    needs = shortages(orders)
    today = date.today()
    totals = defaultdict(Decimal)
    for order in orders:
        if order.status in INCOMING:
            totals[order.currency] += order.remaining * order.unit_price
    groups = {
        "all": orders,
        "draft": [o for o in orders if o.status in ("Pending", "Approved")],
        "incoming": [o for o in orders if o.status in INCOMING],
        "late": [o for o in orders if o.status in INCOMING and o.due < today],
        "received": [o for o in orders if o.status == "Received"],
    }
    group = request.args.get("view", "all")
    term = request.args.get("q", "").strip()
    queue = SupplyRequest.query.filter_by(stage="Procurement").order_by(SupplyRequest.id).all()
    selected = next((r for r in queue if r.id == request.args.get("req", type=int)), None)
    visible = [o for o in groups.get(group, orders)
               if term.casefold() in f"PO-{o.id} {o.item.name} {o.item.sku} {o.supplier}".casefold()]
    return render_template("procurement.html", needs=needs, orders=visible, groups=groups, queue=queue, selected=selected,
                           totals=totals, today=today, term=term, group=group, transitions=TRANSITIONS,
                           catalog=StockCatalogItem.query.filter_by(is_active=True).order_by(StockCatalogItem.name).all(),
                           suppliers=sorted({s for s, in db.session.query(StockLot.supplier).distinct() if s}
                                            | {o.supplier for o in orders}))


def positive_number(field, places):
    try:
        value = Decimal(request.form.get(field, ""))
    except InvalidOperation:
        raise ValueError("Enter a valid quantity and unit price.") from None
    if not value.is_finite() or not 0 < value < 10**12 or value.as_tuple().exponent < -places:
        raise ValueError(f"Enter a positive {field.replace('_', ' ')} with at most {places} decimal places.")
    return value


@buy.post("/orders")
@login_required
def create():
    item = StockCatalogItem.query.filter_by(id=request.form.get("item_id", type=int), is_active=True).first_or_404()
    supplier = request.form.get("supplier", "").strip()
    currency = request.form.get("currency", "").strip().upper()
    note = request.form.get("note", "").strip()
    try:
        if not 1 <= len(supplier) <= 160 or not re.fullmatch("[A-Z]{3}", currency):
            raise ValueError("Enter a supplier and a three-letter currency code.")
        if not 1 <= len(note) <= 300:
            raise ValueError("Include a reason or quotation reference of up to 300 characters.")
        due_raw = request.form.get("due", "")
        due = date.fromisoformat(due_raw)
        if due < date.today():
            raise ValueError("Choose today or a future delivery date.")
        order = PurchaseOrder(item=item, supplier=supplier, quantity=positive_number("quantity", 6),
                              unit_price=positive_number("unit_price", 4), currency=currency, due=due,
                              requested_by=current_user.id, status="Ordered")
        if request.form.get("req"):
            supply = SupplyRequest.query.filter_by(id=request.form.get("req", type=int)).with_for_update().first_or_404()
            if supply.stage != "Procurement" or supply.item_id != item.id or supply.remaining != order.quantity:
                raise ValueError("Check the outstanding requisition and quantity.")
            supply.order = order
            supply.stage = "On order"
            db.session.add(RequestEvent(supply=supply, user_id=current_user.id, note=f"Ordered from {supplier}"))
        event(order, note)
        db.session.commit()
        flash(f"PO-{order.id} recorded. Stores can receive deliveries.", "success")
    except StaleDataError:
        db.session.rollback()
        flash("This request has already changed. Refresh the queue.", "error")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "error")
    return redirect(url_for("buy.dashboard", view="incoming"))


@buy.post("/orders/<int:order_id>")
@login_required
def update(order_id):
    order = PurchaseOrder.query.filter_by(id=order_id).with_for_update().first_or_404()
    status = request.form.get("status")
    note = request.form.get("note", "").strip()
    if status not in TRANSITIONS.get(order.status, ()):
        abort(409)
    if not 1 <= len(note) <= 300:
        flash("Record a decision or supplier reference of up to 300 characters.", "error")
    else:
        order.status = status
        if status == "Cancelled" and order.supply:
            supply = order.supply
            supply.stage = "Stores"
            db.session.add(RequestEvent(supply=supply, user_id=current_user.id,
                                        note=f"PO-{order.id} cancelled · {note}"))
        event(order, note)
        try:
            db.session.commit()
            flash(f"PO-{order.id} updated to {status.lower()}.", "success")
        except StaleDataError:
            db.session.rollback()
            flash("The order changed. Review the latest entry and retry.", "warning")
    return redirect(url_for("buy.dashboard"))
