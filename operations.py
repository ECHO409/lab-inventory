"""Role-scoped requests, counts, service records and operational reports."""
from datetime import date, timedelta
from decimal import Decimal
from collections import defaultdict
from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from sqlalchemy.exc import IntegrityError
from flask_login import current_user, login_required
from sqlalchemy.orm import selectinload, joinedload
from sqlalchemy.orm.exc import StaleDataError

from models import (db, SupplyRequest, RequestEvent, StockCatalogItem, StockLot, StockLocation,
                    StockLedger, Lab, Item, Transaction, PurchaseOrder, EquipmentEvent,
                    CountSession, CountLine, AuditLog, PurchaseBudget)
from stock_services import approve_delivery, linked_item, issue_fefo, change_lab_lot, _quantity
from procurement import positive_number
from stock_alerts import stock_exceptions, LABELS

ops = Blueprint("ops", __name__, url_prefix="/operations")


def require(*roles):
    if current_user.role not in roles:
        abort(403)


def selected_lab():
    return Lab.query.filter_by(id=session.get("lab_id"), is_active=True).first_or_404()


def log(action, record):
    db.session.flush()
    db.session.add(AuditLog(action=action, entity_type=type(record).__name__,
                            entity_id=record.id, user_id=current_user.id))


def note(field="note", limit=300):
    text = request.form.get(field, "").strip()
    if not 0 < len(text) <= limit:
        raise ValueError(f"Enter a note of up to {limit} characters.")
    return text


def record(supply, text):
    db.session.add(RequestEvent(supply=supply, user_id=current_user.id, note=text))


@ops.errorhandler(IntegrityError)
@ops.errorhandler(StaleDataError)
@ops.errorhandler(ValueError)
def conflict(error):
    db.session.rollback()
    flash("This record changed. Refresh before retrying." if isinstance(error, (StaleDataError, IntegrityError))
          else str(error), "error")
    return redirect(url_for({"ops.equipment": "service_schedule", "ops.counts": "ops.counts",
                             "ops.consume": "ops.balances", "ops.budget": "ops.analytics",
                             "ops.bulk": "index", "ops.preferences":"ops.preferences"}.get(request.endpoint, "ops.requests")))


def visible_requests():
    query = SupplyRequest.query
    if current_user.role == "technician":
        query = query.filter_by(user_id=current_user.id, lab_id=selected_lab().id)
    elif current_user.role == "procurement":
        query = query.filter(db.or_(SupplyRequest.stage == "Procurement", SupplyRequest.order_id.isnot(None)))
    return query


@ops.app_context_processor
def request_badge():
    if not current_user.is_authenticated or current_user.role not in ("admin","stock_staff","procurement","technician"):
        return {}
    query = SupplyRequest.query
    if current_user.role == "technician":
        query = query.filter(SupplyRequest.user_id==current_user.id,
                             SupplyRequest.sent>SupplyRequest.confirmed)
    elif current_user.role == "admin":
        query = query.filter(SupplyRequest.stage!="Closed")
    else:
        query = query.filter_by(stage="Stores" if current_user.role=="stock_staff" else "Procurement")
    count = query.count()
    if current_user.role == "stock_staff":
        count += len(stock_exceptions()["alerts"])
    return {"request_badge": count}


@ops.get("/requests")
@login_required
def requests():
    require("technician", "stock_staff", "procurement", "admin")
    query = visible_requests()
    if request.args.get("stage") == "open":
        query = query.filter(SupplyRequest.stage != "Closed")
    page = (query.options(joinedload(SupplyRequest.item), joinedload(SupplyRequest.lab),
                          joinedload(SupplyRequest.requester), selectinload(SupplyRequest.events).joinedload(RequestEvent.user))
            .order_by(SupplyRequest.id.desc()).paginate(per_page=25, error_out=False))
    catalog = StockCatalogItem.query.filter_by(is_active=True).order_by(StockCatalogItem.name).all() if current_user.role == "technician" else []
    options = {}
    if current_user.role == "technician":
        for row in page.items:
            if row.sent > row.confirmed and any(not line.receipt_id for line in row.dispatches):
                target = linked_item(row.item, row.lab_id)
                if target:
                    options[row.id] = {"target": target}
                else:
                    options[row.id] = {"choices": (Item.query.with_entities(Item.inventory_id, Item.name, Item.is_archived)
                                       .filter(Item.lab_id == row.lab_id, Item.category == row.item.category,
                                               db.func.lower(Item.unit) == row.item.unit.lower(),
                                               Item.lot_balance.is_(None)).order_by(Item.name).all())}
    return render_template("requests.html", page=page, catalog=catalog, options=options)


@ops.post("/requests")
@login_required
def submit():
    require("technician")
    item = StockCatalogItem.query.filter_by(id=request.form.get("item_id", type=int), is_active=True).first_or_404()
    supply = SupplyRequest(lab=selected_lab(), item=item, quantity=positive_number("quantity", 6),
                           user_id=current_user.id)
    record(supply, "Requested · " + note())
    db.session.commit()
    flash(f"REQ-{supply.id} sent to Stores.", "success")
    return redirect(url_for("ops.requests"))


@ops.post("/requests/<int:key>")
@login_required
def move(key):
    require("technician", "stock_staff")
    row = visible_requests().filter_by(id=key).with_for_update().first_or_404()
    if row.version != request.form.get("version", type=int):
        abort(409)
    action = request.form.get("action")
    if action == "confirm":
        require("technician")
        if row.sent <= row.confirmed:
            abort(409)
        inventory_id = request.form.get("inventory_id", "")
        approve_delivery(row, current_user.id, "" if inventory_id == "__new__" else inventory_id)
        row.confirmed = row.sent
        if not row.remaining:
            row.stage = "Closed"
        record(row, f"Receipt confirmed · {row.confirmed:f} total")
    else:
        require("stock_staff")
        if row.stage != "Stores" or not row.remaining:
            abort(409)
        if action == "forward":
            row.stage = "Procurement"
            record(row, f"Sent to Procurement · {row.remaining:f} outstanding · " + note())
        elif action == "issue":
            amount = positive_number("quantity", 6)
            if amount > row.remaining:
                raise ValueError("Issue only the outstanding quantity.")
            issue_fefo(supply=row, quantity=amount,
                       reference=f"REQ-{row.id}-{row.version}", actor_id=current_user.id)
            row.sent += amount
            if not row.remaining:
                row.stage = "Awaiting receipt"
            record(row, f"Stores issued {amount:f} {row.item.unit}")
        else:
            abort(400)
    db.session.commit()
    return redirect(url_for("ops.requests"))


@ops.get("/alerts")
@login_required
def alerts():
    role = current_user.role
    require("technician", "stock_staff", "procurement", "admin")
    today = date.today()
    alerts = []
    other_deliveries = []
    if role == "technician":
        other_deliveries = (db.session.query(Lab, db.func.count(SupplyRequest.id))
                            .join(SupplyRequest, SupplyRequest.lab_id == Lab.id)
                            .filter(Lab.is_active.is_(True), Lab.id != session.get("lab_id"),
                                    SupplyRequest.user_id == current_user.id,
                                    SupplyRequest.sent > SupplyRequest.confirmed)
                            .group_by(Lab.id).all())
    def add(label, count, endpoint, **params):
        if count:
            alerts.append((label, count, url_for(endpoint, **params)))
    active = visible_requests().filter(SupplyRequest.stage != "Closed")
    add("Open requisitions", active.count(), "ops.requests", stage="open")
    if role in ("admin", "technician"):
        add("Deliveries awaiting confirmation", active.filter(SupplyRequest.sent > SupplyRequest.confirmed).count(),
            "ops.requests", stage="open")
        items = Item.query.filter_by(lab_id=selected_lab().id, is_archived=False)
        add("Expired items", items.filter(Item.expiry_date < today).count(), "expiry_items", status="expired")
        add("Low stock", items.filter(Item.stock_status.in_(("CRITICAL", "REORDER"))).count(), "stock_review")
        add("Expiring within 90 days", items.filter(Item.expiry_date.between(today,today+timedelta(days=90))).count(),
            "expiry_items", status="expiring")
        add("Overdue equipment", items.filter(Item.category == "Equipment", Item.service_due < today).count(),
            "service_schedule", status="overdue")
    if role in ("admin", "stock_staff"):
        add("Stocktakes due", CountSession.query.filter(CountSession.status != "Closed", CountSession.due <= today).count(), "ops.counts")
        for kind, count in stock_exceptions()["summary"].items():
            add(LABELS[kind], count, "stock_alerts", kind=kind)
        add("Incoming orders", PurchaseOrder.query.filter(PurchaseOrder.status.in_(("Partial","Ordered"))).count(), "stock_receive")
    if role in ("admin", "procurement"):
        add("Supplier orders overdue", PurchaseOrder.query.filter(PurchaseOrder.status.in_(("Partial","Ordered")),
            PurchaseOrder.due < today).count(), "buy.dashboard", view="late")
    return render_template("operations.html", mode="Notifications", alerts=alerts, other_deliveries=other_deliveries)


@ops.route("/counts", methods=["GET", "POST"])
@login_required
def counts():
    require("admin", "stock_staff")
    if request.method == "POST":
        require("stock_staff")
        action = request.form.get("action")
        if action == "schedule":
            location = StockLocation.query.filter_by(id=request.form.get("location", type=int), is_active=True).first_or_404()
            job = CountSession(location=location, due=date.fromisoformat(request.form.get("due", "")))
            db.session.add(job)
        else:
            job = CountSession.query.filter_by(id=request.form.get("job", type=int)).with_for_update().first_or_404()
            if job.version != request.form.get("version", type=int):
                abort(409)
            if action == "submit" and job.status == "Scheduled":
                lots = StockLot.query.filter_by(location_id=job.location_id).filter(StockLot.qty_on_hand > 0).order_by(StockLot.id).with_for_update().all()
                if not lots:
                    raise ValueError("No open lots to count.")
                if {field for field in request.form if field.startswith("expected")} != {f"expected{lot.id}" for lot in lots}:
                    raise ValueError("The list of lots changed. Reopen the session and recount.")
                for lot in lots:
                    expected = _quantity(request.form.get(f"expected{lot.id}"))
                    physical = _quantity(request.form.get(f"physical{lot.id}"))
                    if expected != _quantity(lot.qty_on_hand) or not 0 <= physical < 10**12 or physical.as_tuple().exponent < -6:
                        raise ValueError("Stock changed or count is invalid. Refresh and recount.")
                    reason = note(f"reason{lot.id}", 200) if physical != expected else "Matched"
                    db.session.add(CountLine(session=job, lot=lot, expected=float(expected),
                                             physical=float(physical), reason=reason))
                job.status = "Review"
            elif action == "post" and job.status == "Review":
                current = (StockLot.query.filter_by(location_id=job.location_id)
                           .filter(StockLot.qty_on_hand>0).order_by(StockLot.id).with_for_update().all())
                if {lot.id:lot.qty_on_hand for lot in current} != {line.lot_id:line.expected for line in job.lines}:
                    raise ValueError("Stock changed after the count. Reopen the session and choose Recount.")
                for line in job.lines:
                    delta = _quantity(line.physical) - _quantity(line.expected)
                    if delta:
                        change_lab_lot(lot_id=line.lot_id, action="ADJUST", quantity=delta, expected_qty=line.expected,
                                       reason_code="COUNT_GAIN" if delta > 0 else "COUNT_LOSS",
                                       reference=f"COUNT-{job.id}", actor_id=current_user.id)
                job.status = "Closed"
            elif action == "recount" and job.status == "Review":
                CountLine.query.filter_by(session_id=job.id).delete()
                job.status = "Scheduled"
            else:
                abort(409)
        log("COUNT_" + action.upper(), job)
        db.session.commit()
        return redirect(url_for("ops.counts", job=job.id))
    job = db.session.get(CountSession, request.args.get("job", type=int)) if request.args.get("job") else None
    lots = StockLot.query.filter_by(location_id=job.location_id).filter(StockLot.qty_on_hand > 0).order_by(StockLot.id).all() if job and job.status == "Scheduled" else []
    return render_template("counts.html", job=job, lots=lots, today=date.today(),
                           locations=StockLocation.query.filter_by(is_active=True).all(),
                           jobs=CountSession.query.order_by(CountSession.id.desc()).all())


@ops.post("/equipment/<int:key>")
@login_required
def equipment(key):
    require("technician", "admin")
    item = Item.query.filter_by(id=key, lab_id=selected_lab().id, category="Equipment").with_for_update().first_or_404()
    kind = request.form.get("kind")
    if kind not in ("Breakdown", "Maintenance", "Calibration", "Returned to service"):
        abort(400)
    event = EquipmentEvent(item=item, kind=kind, note=note(), user_id=current_user.id)
    if kind == "Breakdown":
        item.condition_status = "Faulty"
    elif kind == "Returned to service":
        item.condition_status = "In Use"
    if request.form.get("due"):
        item.service_due = date.fromisoformat(request.form["due"])
    db.session.add(event)
    log("EQUIPMENT_EVENT", event)
    db.session.commit()
    return redirect(url_for("item_detail", item_id=key))


@ops.get("/balances")
@login_required
def balances():
    require("technician", "admin")
    lab = selected_lab()
    lots = (StockLot.query.join(StockLocation).join(StockCatalogItem)
            .filter(StockLocation.lab_id == lab.id, StockLot.qty_on_hand > 0)
            .options(joinedload(StockLot.catalog_item), joinedload(StockLot.location)))
    term = request.args.get("q", "").strip()
    if term:
        lots = lots.filter(db.or_(*(field.icontains(term, autoescape=True) for field in
            (StockCatalogItem.name, StockCatalogItem.barcode, StockCatalogItem.sku, StockLot.lot_number))))
    return render_template("operations.html", mode="Lab stock", lab=lab, term=term,
                           today=date.today(), lots=lots.order_by(StockCatalogItem.name, StockLot.expiry_date).all())


@ops.post("/use/<int:key>")
@login_required
def consume(key):
    require("technician")
    lot = StockLot.query.join(StockLocation).filter(StockLot.id == key, StockLocation.lab_id == selected_lab().id).first_or_404()
    change_lab_lot(lot_id=lot.id, action="USE", quantity=positive_number("quantity", 6),
                   actor_id=current_user.id, reference=note(limit=120))
    log("LAB_USE", lot)
    db.session.commit()
    return redirect(url_for("ops.balances"))


@ops.route("/preferences", methods=["GET", "POST"])
@login_required
def preferences():
    require("admin", "technician", "stock_staff", "procurement")
    if request.method == "POST":
        current_user.full_name = note("name", 120)
        log("PROFILE", current_user)
        db.session.commit()
        flash("Profile saved.", "success")
        return redirect(url_for("ops.preferences"))
    return render_template("preferences.html")


@ops.post("/budget")
@login_required
def budget():
    require("admin")
    currency = request.form.get("currency","").strip().upper()
    if not currency.isascii() or not currency.isalpha() or len(currency)!=3:
        abort(400)
    month = date.fromisoformat(request.form.get("month","")+"-01")
    limit = PurchaseBudget.query.filter_by(month=month,currency=currency).with_for_update().first()
    if limit is None:
        limit = PurchaseBudget(month=month,currency=currency)
        db.session.add(limit)
    limit.amount = positive_number("amount",4)
    log("BUDGET",limit)
    db.session.commit()
    return redirect(url_for("ops.analytics"))


@ops.get("/analytics")
@login_required
def analytics():
    from flask import Response
    import csv
    from io import StringIO
    require("admin", "technician", "stock_staff", "procurement")
    role = current_user.role
    today = date.today()
    try:
        start = date.fromisoformat(request.args.get("start") or str(today-timedelta(days=89)))
        end = date.fromisoformat(request.args.get("end") or str(today))
        until = end + timedelta(days=1)
        if start > end:
            raise ValueError
    except (ValueError, OverflowError):
        flash("Choose a valid reporting period.", "error")
        return redirect(url_for("ops.analytics"))
    reports = {}
    if role != "procurement":
        lab = selected_lab().id if role == "technician" else request.args.get("lab", type=int)
        items = Item.query.filter_by(is_archived=False)
        tx = (db.session.query(Transaction.trans_date, Item.name, Item.unit, Transaction.qty_out,
                               Transaction.trans_type, Item.unit_value)
              .join(Item).filter(Transaction.trans_date.between(start,end),
                                 Transaction.trans_type.in_(("ISSUE / USE","DISPOSE"))))
        movements = (db.session.query(StockLedger.created_at, StockCatalogItem.name, StockCatalogItem.unit,
                                      StockLedger.qty_delta, StockLedger.action_type)
                     .select_from(StockLedger).join(StockLot).join(StockCatalogItem).join(StockLocation)
                     .filter(StockLedger.created_at >= start, StockLedger.created_at < until,
                             StockLedger.action_type.in_(("USE","WASTE"))))
        if lab:
            items = items.filter(Item.lab_id == lab)
            tx = tx.filter(Item.lab_id == lab)
            movements = movements.filter(StockLocation.lab_id == lab)
        reports["Inventory value by lab · master records (USD)"] = [
            (name, round(total or 0, 2)) for name,total in items.join(Lab).with_entities(
                Lab.name, db.func.sum(Item.current_qty*Item.unit_value)).group_by(Lab.name)]
        reports["Expired inventory value · master records (USD)"] = [
            (name, round(total or 0, 2)) for name,total in items.join(Lab).filter(Item.expiry_date < today)
            .with_entities(Lab.name, db.func.sum(Item.current_qty*Item.unit_value)).group_by(Lab.name)]
        reports["Equipment by condition"] = items.filter(Item.category=="Equipment").with_entities(
            Item.condition_status, db.func.count(Item.id)).group_by(Item.condition_status).all()
        monthly, used, waste = defaultdict(float), defaultdict(float), defaultdict(float)
        def total(day, name, unit, quantity, action):
            key = f"{name} ({unit})"
            if action in ("USE", "ISSUE / USE"):
                monthly[f"{day:%Y-%m} · {unit}"] += abs(quantity)
                used[key] += abs(quantity)
            else:
                waste[key] += abs(quantity)
        for day,name,unit,quantity,action,_ in tx:
            total(day,name,unit,quantity,action)
        for row in movements:
            total(*row)
        reports["Monthly consumption by unit"] = sorted(monthly.items())
        reports["Most used items · quantities by unit"] = sorted(used.items(), key=lambda r:-r[1])[:20]
        reports["Waste and disposals by unit"] = sorted(waste.items())
        # Forecast only actual use. Transfers, adjustments and waste are excluded.
        period = (end-start).days+1
        consumption = (db.session.query(StockLocation.lab_id, StockLot.catalog_item_id,
                                        db.func.sum(-StockLedger.qty_delta).label("used"))
                       .select_from(StockLedger).join(StockLot).join(StockLocation)
                       .filter(StockLedger.action_type=="USE", StockLedger.created_at>=start,
                               StockLedger.created_at<until)
                       .group_by(StockLocation.lab_id,StockLot.catalog_item_id).subquery())
        coverage = (db.session.query(Lab.name,StockCatalogItem.sku,consumption.c.used,
                                     db.func.sum(db.case((db.and_(StockLot.status=="ACTIVE",
                                         db.or_(StockLot.expiry_date.is_(None),StockLot.expiry_date>today)),
                                         StockLot.qty_on_hand),else_=0)))
                    .select_from(StockLot).join(StockLocation).join(Lab).join(StockCatalogItem)
                    .join(consumption,db.and_(consumption.c.lab_id==Lab.id,
                                              consumption.c.catalog_item_id==StockCatalogItem.id))
                    .group_by(Lab.name,StockCatalogItem.sku,consumption.c.used))
        if lab:
            coverage = coverage.filter(Lab.id==lab)
        reports["Estimated days left · usable lots / average daily use"] = sorted(
            [(f"{name} · {sku}",round(qty*period/rate,1)) for name,sku,rate,qty in coverage if rate>0],
            key=lambda row:row[1])
    if role in ("admin", "procurement"):
        orders = PurchaseOrder.query.filter(PurchaseOrder.created_at >= start, PurchaseOrder.created_at < until,
                                            PurchaseOrder.status.in_(("Received","Ordered","Partial","Cancelled")))
        spent, delivered, late = defaultdict(Decimal), defaultdict(int), defaultdict(int)
        for order in orders.options(selectinload(PurchaseOrder.events)):
            spent[f"{order.created_at:%Y-%m} · {order.currency}"] += order.received * order.unit_price
            if order.status=="Cancelled":
                continue
            completed = next((e.created_at.date() for e in order.events if e.status=="Received"), None)
            if completed:
                delivered[order.supplier] += 1
            if (completed or today) > order.due:
                late[order.supplier] += 1
        reports["Received value by order month and currency"] = sorted(spent.items())
        reports["Completed orders by supplier"] = sorted(delivered.items())
        reports["Late or overdue orders by supplier"] = sorted(late.items())
        budgets = PurchaseBudget.query.filter(PurchaseBudget.month.between(start.replace(day=1),end))
        reports["Remaining budget · full order months including commitments"] = []
        for limit in budgets.order_by(PurchaseBudget.month,PurchaseBudget.currency):
            following = (limit.month+timedelta(days=32)).replace(day=1)
            committed = db.session.query(db.func.sum(PurchaseOrder.unit_price*db.case(
                (PurchaseOrder.status=="Cancelled",PurchaseOrder.received),else_=PurchaseOrder.quantity
            ))).filter(PurchaseOrder.currency==limit.currency, PurchaseOrder.created_at>=limit.month,
                       PurchaseOrder.created_at<following, PurchaseOrder.status!="Rejected").scalar() or 0
            reports["Remaining budget · full order months including commitments"].append(
                (f"{limit.month:%Y-%m} · {limit.currency}",limit.amount-committed))
    if request.args.get("format") == "csv":
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(["MSU NPRDC", str(start), str(end)])
        writer.writerow(["Measure", "Group", "Value"])
        for title, entries in reports.items():
            for label, value in entries:
                label = str(label)
                writer.writerow([title, "'" + label if label.lstrip().startswith(("=","+","-","@")) else label, value])
        return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition":"attachment; filename=inventory-report.csv"})
    return render_template("analytics.html", reports=reports, start=start, end=end, today=today,
                           labs=Lab.query.filter_by(is_active=True).all() if role in ("admin","stock_staff") else [])


@ops.post("/bulk")
@login_required
def bulk():
    from flask import Response
    from io import StringIO
    import csv
    require("admin", "technician")
    keys = set(request.form.getlist("item", type=int))
    if not keys or len(keys) > 500:
        flash("Select between 1 and 500 records.", "warning")
        return redirect(url_for("index"))
    records = Item.query.filter(Item.id.in_(keys), Item.lab_id==selected_lab().id).order_by(Item.id).all()
    if len(records)!=len(keys):
        abort(404)
    if request.form.get("action") == "export":
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(["ID","Name","Category","Quantity","Unit","Location"])
        for item in records:
            fields = [item.inventory_id, item.name, item.category, item.current_qty, item.unit, item.location]
            writer.writerow(["'"+s if isinstance(s,str) and s.lstrip().startswith(("=","+","-","@")) else s for s in fields])
        return Response(output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition":"attachment; filename=selected-inventory.csv"})
    require("admin")
    if request.form.get("action") != "assign":
        abort(400)
    officer = note("name", 120)
    for item in records:
        item.responsible = officer
        log("BULK_ASSIGN",item)
    db.session.commit()
    flash(f"Assigned {len(records)} items to {officer}.","success")
    return redirect(url_for("section",category=records[0].category))


