from datetime import datetime, date
from decimal import Decimal
from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHashError
from sqlalchemy import case, func, select, LargeBinary, CheckConstraint, event, Index, text
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import column_property

db = SQLAlchemy()
ph = PasswordHasher()


class Lab(db.Model):
    __tablename__ = "labs"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(30), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    areas = db.relationship("Area", backref="lab", lazy="dynamic")
    items = db.relationship("Item", backref="lab", lazy="dynamic")

    def __repr__(self):
        return f"<Lab {self.code} {self.name}>"


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="viewer")
    full_name = db.Column(db.String(120))
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_login_at = db.Column(db.DateTime)

    labs = db.relationship("Lab", secondary="user_lab_access",
                           backref=db.backref("users", lazy="dynamic"), lazy="select")

    def set_password(self, raw):
        self.password_hash = ph.hash(raw)

    def check_password(self, raw):
        if not self.password_hash or not raw:
            return False
        try:
            return ph.verify(self.password_hash, raw)
        except (VerifyMismatchError, InvalidHashError):
            return False

    def has_role(self, *roles):
        return self.role in roles

    def __repr__(self):
        return f"<User {self.username} ({self.role})>"


user_lab_access = db.Table(
    "user_lab_access",
    db.Column("user_id", db.Integer, db.ForeignKey("users.id"), primary_key=True),
    db.Column("lab_id", db.Integer, db.ForeignKey("labs.id"), primary_key=True),
)


class Area(db.Model):
    __tablename__ = "areas"

    id = db.Column(db.Integer, primary_key=True)
    lab_id = db.Column(db.Integer, db.ForeignKey("labs.id"), nullable=True, index=True)
    name = db.Column(db.String(80), nullable=False)
    sort_order = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    items = db.relationship("Item", backref="area", lazy="dynamic")

    __table_args__ = (
        db.UniqueConstraint("lab_id", "name", name="uq_area_lab_name"),
    )

    def __repr__(self):
        return f"<Area {self.name}>"


CATEGORIES = ["Apparatus", "Equipment", "Reagent", "Chemical", "Consumable"]
EXPIRY_CATEGORIES = ["Reagent", "Chemical"]

TRANSACTION_TYPES = [
    "RECEIVE", "ISSUE / USE", "TRANSFER IN", "TRANSFER OUT",
    "RETURN", "QUARANTINE", "RELEASE", "DISPOSE",
    "ADJUSTMENT IN", "ADJUSTMENT OUT",
]

UNITS = ["each", "box", "bottle", "pack", "kit",
         "L", "mL", "µL", "g", "mg", "µg",
         "pair", "roll", "sheet", "set", "pcs", "litres", "Rolls", "Boxes", "Pack"]

CONDITION_STATUSES = [
    "Active", "New", "Good", "Fair", "Faulty", "Out of Service",
    "In Use", "Idle", "Not in Use", "Unconfirmed",
    "Quarantined", "Near Expiry", "Expired",
    "Awaiting Repair", "Awaiting Disposal", "Disposed / Decommissioned",
]

LOCATIONS = ["Drawer", "Bench", "-8 degree fridge", "-25 degree fridge", "Shelf", "Fridge"]


class Item(db.Model):
    __tablename__ = "items"

    id = db.Column(db.Integer, primary_key=True)
    inventory_id = db.Column(db.String(30), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False, index=True)
    category = db.Column(db.String(30), nullable=False, index=True)
    area_id = db.Column(db.Integer, db.ForeignKey("areas.id"), index=True)
    lab_id = db.Column(db.Integer, db.ForeignKey("labs.id"), index=True)

    manufacturer = db.Column(db.String(120))
    sds_url = db.Column(db.String(500))
    sds_file_name = db.Column(db.String(255))
    sds_file_data = db.Column(LargeBinary)
    sds_revision_date = db.Column(db.Date)
    sds_brief = db.Column(db.Text)
    sds_reviewed = db.Column(db.Boolean, default=False, nullable=False)
    lot_serial = db.Column(db.String(120))
    opening_qty = db.Column(db.Float, default=0.0, nullable=False)
    unit = db.Column(db.String(20), default="each", nullable=False)
    location = db.Column(db.String(80))

    received_date = db.Column(db.Date)
    expiry_date = db.Column(db.Date)
    min_level = db.Column(db.Float, default=0.0)
    reorder_level = db.Column(db.Float, default=0.0)
    critical = db.Column(db.Boolean, default=False, nullable=False)

    condition_status = db.Column(db.String(40), default="Active")
    service_due = db.Column(db.Date)
    unit_value = db.Column(db.Float, default=0.0)
    responsible = db.Column(db.String(120))
    notes = db.Column(db.Text)

    is_archived = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("lab_id", "inventory_id", name="uq_item_lab_inventory_id"),
    )

    transactions = db.relationship(
        "Transaction", backref="item", cascade="all, delete-orphan",
        order_by="desc(Transaction.trans_date), desc(Transaction.id)"
    )

    @property
    def qty_in(self):
        return sum(t.qty_in or 0 for t in self.transactions)

    @property
    def qty_out(self):
        return sum(t.qty_out or 0 for t in self.transactions)

    @hybrid_property
    def current_qty(self):
        if self.lot_balance is not None:
            return self.lot_balance
        opening_qty = Decimal(str(self.opening_qty or 0))
        qty_in = sum(
            (Decimal(str(transaction.qty_in or 0)) for transaction in self.transactions),
            Decimal("0"),
        )
        qty_out = sum(
            (Decimal(str(transaction.qty_out or 0)) for transaction in self.transactions),
            Decimal("0"),
        )
        return float(opening_qty + qty_in - qty_out)

    @current_qty.expression
    def current_qty(cls):
        qty_in = (select(func.coalesce(func.sum(Transaction.qty_in), 0.0))
                  .where(Transaction.item_id == cls.id).scalar_subquery())
        qty_out = (select(func.coalesce(func.sum(Transaction.qty_out), 0.0))
                   .where(Transaction.item_id == cls.id).scalar_subquery())
        return func.coalesce(cls.lot_balance, func.coalesce(cls.opening_qty, 0.0) + qty_in - qty_out)

    @hybrid_property
    def stock_status(self):
        q = self.current_qty
        if q <= (self.min_level or 0) and self.critical:
            return "CRITICAL"
        if q <= (self.min_level or 0):
            return "REORDER"
        if q <= (self.reorder_level or 0):
            return "REORDER"
        return "OK"

    @stock_status.expression
    def stock_status(cls):
        q = cls.current_qty
        minimum = func.coalesce(cls.min_level, 0.0)
        reorder = func.coalesce(cls.reorder_level, 0.0)
        return case(
            (db.and_(q <= minimum, cls.critical.is_(True)), "CRITICAL"),
            (db.or_(q <= minimum, q <= reorder), "REORDER"),
            else_="OK",
        )

    @property
    def days_to_expiry(self):
        if self.category not in EXPIRY_CATEGORIES or not self.expiry_date:
            return None
        return (self.expiry_date - date.today()).days

    @property
    def expiry_status(self):
        if self.category not in EXPIRY_CATEGORIES or not self.expiry_date:
            return "N/A"
        d = (self.expiry_date - date.today()).days
        if d < 0:
            return "EXPIRED"
        if d <= 90:
            return "NEAR EXPIRY"
        return "OK"

    @property
    def service_status(self):
        if not self.service_due:
            return "N/A"
        d = (self.service_due - date.today()).days
        if d < 0:
            return "OVERDUE"
        if d <= 30:
            return "DUE <=30 DAYS"
        return "OK"

    @property
    def current_value(self):
        return round(self.current_qty * (self.unit_value or 0), 2)

    @property
    def is_low(self):
        return self.current_qty <= (self.reorder_level or 0)

    @property
    def is_out(self):
        return self.current_qty <= 0

    def __repr__(self):
        return f"<Item {self.inventory_id} {self.name}>"


class Transaction(db.Model):
    __tablename__ = "transactions"

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=False, index=True)
    trans_date = db.Column(db.Date, nullable=False, default=date.today)
    trans_ref = db.Column(db.String(40))
    trans_type = db.Column(db.String(30), nullable=False)
    qty_in = db.Column(db.Float, default=0.0)
    qty_out = db.Column(db.Float, default=0.0)
    unit = db.Column(db.String(20))
    from_location = db.Column(db.String(80))
    to_location = db.Column(db.String(80))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    reference_notes = db.Column(db.Text)
    entry_date = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id])

    def __repr__(self):
        return f"<Tx {self.trans_type} item={self.item_id}>"


class StockCatalogItem(db.Model):
    """Shared stock catalog entry, independent of a lab's physical holdings."""
    __tablename__ = "stock_catalog_items"

    id = db.Column(db.Integer, primary_key=True)
    sku = db.Column(db.String(64), unique=True, nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False, index=True)
    category = db.Column(db.String(30), nullable=False, index=True)
    unit = db.Column(db.String(20), nullable=False, default="each")
    barcode = db.Column(db.String(128), unique=True, index=True)
    manufacturer = db.Column(db.String(160))
    description = db.Column(db.Text)
    pack_size = db.Column(db.String(120))
    product_source_url = db.Column(db.String(500))
    legacy_item_id = db.Column(db.Integer, db.ForeignKey("items.id"), unique=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    legacy_item = db.relationship("Item", foreign_keys=[legacy_item_id])
    lots = db.relationship("StockLot", back_populates="catalog_item", lazy="select")
    lab_settings = db.relationship("LabStockSetting", back_populates="catalog_item", lazy="select")


class LabStockSetting(db.Model):
    __tablename__ = "lab_stock_settings"

    id = db.Column(db.Integer, primary_key=True)
    lab_id = db.Column(db.Integer, db.ForeignKey("labs.id"), nullable=False, index=True)
    catalog_item_id = db.Column(db.Integer, db.ForeignKey("stock_catalog_items.id"), nullable=False, index=True)
    min_stock_threshold = db.Column(db.Float, nullable=False, default=0.0)
    par_level = db.Column(db.Float, nullable=False, default=0.0)
    critical = db.Column(db.Boolean, nullable=False, default=False)

    lab = db.relationship("Lab")
    catalog_item = db.relationship("StockCatalogItem", back_populates="lab_settings")

    __table_args__ = (
        db.UniqueConstraint("lab_id", "catalog_item_id", name="uq_lab_stock_setting"),
        CheckConstraint("min_stock_threshold >= 0", name="ck_lab_stock_min_nonnegative"),
        CheckConstraint("par_level >= 0", name="ck_lab_stock_par_nonnegative"),
    )


class StockLocation(db.Model):
    __tablename__ = "stock_locations"

    id = db.Column(db.Integer, primary_key=True)
    lab_id = db.Column(db.Integer, db.ForeignKey("labs.id"), index=True)
    name = db.Column(db.String(120), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    lab = db.relationship("Lab")
    lots = db.relationship("StockLot", back_populates="location", lazy="select")

    __table_args__ = (
        db.UniqueConstraint("lab_id", "name", name="uq_stock_location_lab_name"),
        Index("uq_stock_location_central_name", "name", unique=True,
              postgresql_where=text("lab_id IS NULL"), sqlite_where=text("lab_id IS NULL")),
    )


class StockLot(db.Model):
    __tablename__ = "stock_lots"

    id = db.Column(db.Integer, primary_key=True)
    catalog_item_id = db.Column(db.Integer, db.ForeignKey("stock_catalog_items.id"), nullable=False, index=True)
    location_id = db.Column(db.Integer, db.ForeignKey("stock_locations.id"), nullable=False, index=True)
    lot_number = db.Column(db.String(120), nullable=False, index=True)
    expiry_date = db.Column(db.Date, index=True)
    qty_on_hand = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(20), nullable=False, default="ACTIVE", index=True)
    received_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    supplier = db.Column(db.String(160))
    delivery_note = db.Column(db.String(200))

    catalog_item = db.relationship("StockCatalogItem", back_populates="lots")
    location = db.relationship("StockLocation", back_populates="lots")
    ledger_entries = db.relationship("StockLedger", back_populates="lot", lazy="select")

    __table_args__ = (
        CheckConstraint("qty_on_hand >= 0", name="ck_stock_lot_nonnegative"),
        CheckConstraint("status IN ('ACTIVE', 'DEPLETED', 'EXPIRED')", name="ck_stock_lot_status"),
    )


class LabProduct(db.Model):
    """An additional laboratory's inventory record for a shared SKU."""
    item_id = db.Column(db.ForeignKey("items.id"), primary_key=True)
    lab_id = db.Column(db.ForeignKey("labs.id"), nullable=False)
    catalog_id = db.Column(db.ForeignKey("stock_catalog_items.id"), nullable=False)
    __table_args__ = (db.UniqueConstraint("lab_id", "catalog_id"),)


# Only explicitly linked master records use physical lot balances. Other labs
# holding this catalog item are excluded from the linked record's total.
Item.lot_balance = column_property(
    select(func.coalesce(func.sum(StockLot.qty_on_hand), 0.0))
    .select_from(StockCatalogItem)
    .outerjoin(StockLocation, StockLocation.lab_id == Item.lab_id)
    .outerjoin(StockLot, db.and_(StockLot.catalog_item_id == StockCatalogItem.id,
                                 StockLot.location_id == StockLocation.id))
    .where(db.or_(StockCatalogItem.legacy_item_id == Item.id,
                  StockCatalogItem.id == select(LabProduct.catalog_id)
                  .where(LabProduct.item_id == Item.id).correlate(Item).scalar_subquery()))
    .group_by(StockCatalogItem.id)
    .correlate(Item).scalar_subquery()
)


class StockLedger(db.Model):
    __tablename__ = "stock_ledger"

    id = db.Column(db.Integer, primary_key=True)
    lot_id = db.Column(db.Integer, db.ForeignKey("stock_lots.id"), nullable=False, index=True)
    action_type = db.Column(db.String(20), nullable=False, index=True)
    qty_delta = db.Column(db.Float, nullable=False)
    source_lab_id = db.Column(db.Integer, db.ForeignKey("labs.id"), index=True)
    destination_lab_id = db.Column(db.Integer, db.ForeignKey("labs.id"), index=True)
    issued_to = db.Column(db.String(120))
    reference = db.Column(db.String(120))
    reason_code = db.Column(db.String(40))
    performed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    lot = db.relationship("StockLot", back_populates="ledger_entries")
    source_lab = db.relationship("Lab", foreign_keys=[source_lab_id])
    destination_lab = db.relationship("Lab", foreign_keys=[destination_lab_id])
    performed_by = db.relationship("User", foreign_keys=[performed_by_id])

    __table_args__ = (
        CheckConstraint("action_type IN ('RECEIVE', 'ISSUE', 'TRANSFER_IN', 'TRANSFER_OUT', 'USE', 'RETURN', 'ADJUST', 'WASTE')",
                        name="ck_stock_ledger_action"),
        CheckConstraint("qty_delta <> 0", name="ck_stock_ledger_nonzero_delta"),
    )


def _immutable_stock_ledger(_mapper, _connection, _target):
    raise ValueError("Stock ledger entries are append-only.")


event.listen(StockLedger, "before_update", _immutable_stock_ledger)
event.listen(StockLedger, "before_delete", _immutable_stock_ledger)


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    action = db.Column(db.String(30), nullable=False)
    entity_type = db.Column(db.String(30))
    entity_id = db.Column(db.Integer)
    before_json = db.Column(db.Text)
    after_json = db.Column(db.Text)
    ip_address = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User", foreign_keys=[user_id])


class PurchaseOrder(db.Model):
    __tablename__ = "purchase_orders"

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey("stock_catalog_items.id"), nullable=False, index=True)
    item = db.relationship("StockCatalogItem")
    supplier = db.Column(db.String(160), nullable=False)
    quantity = db.Column(db.Numeric(18, 6), nullable=False)
    received = db.Column(db.Numeric(18, 6), nullable=False, default=0)
    unit_price = db.Column(db.Numeric(16, 4), nullable=False)
    currency = db.Column(db.String(3), nullable=False)
    due = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(16), nullable=False, default="Pending", index=True)
    requested_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    requester = db.relationship("User")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    version = db.Column(db.Integer, nullable=False)
    __mapper_args__ = {"version_id_col": version}
    __table_args__ = (
        CheckConstraint("quantity > 0 AND received >= 0 AND received <= quantity AND unit_price > 0"),
        CheckConstraint("status IN ('Pending','Approved','Ordered','Partial','Received','Rejected','Cancelled')"),
    )

    @property
    def remaining(self):
        return self.quantity - self.received


class PurchaseBudget(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    month = db.Column(db.Date, nullable=False)
    currency = db.Column(db.String(3), nullable=False)
    amount = db.Column(db.Numeric(16, 4), nullable=False)
    __table_args__ = (db.UniqueConstraint("month", "currency"),)


class SupplyRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    lab_id = db.Column(db.ForeignKey("labs.id"), nullable=False, index=True)
    lab = db.relationship("Lab")
    user_id = db.Column(db.ForeignKey("users.id"), nullable=False, index=True)
    requester = db.relationship("User")
    item_id = db.Column(db.ForeignKey("stock_catalog_items.id"), nullable=False)
    item = db.relationship("StockCatalogItem")
    quantity = db.Column(db.Numeric(18, 6), nullable=False)
    sent = db.Column(db.Numeric(18, 6), nullable=False, default=0)
    confirmed = db.Column(db.Numeric(18, 6), nullable=False, default=0)
    stage = db.Column(db.String(20), nullable=False, default="Stores", index=True)
    order_id = db.Column(db.ForeignKey("purchase_orders.id"), unique=True)
    order = db.relationship("PurchaseOrder", backref=db.backref("supply", uselist=False))
    version = db.Column(db.Integer, nullable=False)
    __mapper_args__ = {"version_id_col": version}
    __table_args__ = (CheckConstraint("quantity > 0 AND sent <= quantity AND confirmed <= sent AND confirmed >= 0"),)

    @property
    def remaining(self):
        return self.quantity - self.sent


class DispatchLine(db.Model):
    """An issued lot stays in transit until its technician accepts it."""
    issue_id = db.Column(db.ForeignKey("stock_ledger.id"), primary_key=True)
    issue = db.relationship("StockLedger", foreign_keys=[issue_id])
    request_id = db.Column(db.ForeignKey("supply_request.id"), nullable=False, index=True)
    supply = db.relationship("SupplyRequest", backref="dispatches")
    receipt_id = db.Column(db.ForeignKey("stock_ledger.id"), unique=True)
    receipt = db.relationship("StockLedger", foreign_keys=[receipt_id])


class RequestEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.ForeignKey("supply_request.id"), nullable=False, index=True)
    supply = db.relationship("SupplyRequest", backref=db.backref("events", order_by="RequestEvent.id"))
    user_id = db.Column(db.ForeignKey("users.id"), nullable=False)
    user = db.relationship("User")
    note = db.Column(db.String(500), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class EquipmentEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.ForeignKey("items.id"), nullable=False, index=True)
    item = db.relationship("Item", backref=db.backref("service_events", order_by="EquipmentEvent.id.desc()"))
    user_id = db.Column(db.ForeignKey("users.id"), nullable=False)
    user = db.relationship("User")
    kind = db.Column(db.String(30), nullable=False)
    note = db.Column(db.String(500), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class CountSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    location_id = db.Column(db.ForeignKey("stock_locations.id"), nullable=False)
    location = db.relationship("StockLocation")
    due = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(15), nullable=False, default="Scheduled")
    version = db.Column(db.Integer, nullable=False)
    __mapper_args__ = {"version_id_col": version}


class CountLine(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.ForeignKey("count_session.id"), nullable=False, index=True)
    session = db.relationship("CountSession", backref=db.backref("lines", order_by="CountLine.id"))
    lot_id = db.Column(db.ForeignKey("stock_lots.id"), nullable=False)
    lot = db.relationship("StockLot")
    expected = db.Column(db.Float, nullable=False)
    physical = db.Column(db.Float, nullable=False)
    reason = db.Column(db.String(200), nullable=False)
    __table_args__ = (db.UniqueConstraint("session_id", "lot_id"),)


class Submission(db.Model):
    token = db.Column(db.String(36), primary_key=True)
    user_id = db.Column(db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class PurchaseEvent(db.Model):
    __tablename__ = "purchase_events"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("purchase_orders.id"), nullable=False, index=True)
    order = db.relationship("PurchaseOrder", backref=db.backref("events", order_by="PurchaseEvent.id"))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    user = db.relationship("User")
    status = db.Column(db.String(16), nullable=False)
    note = db.Column(db.String(300), nullable=False)
    lot_id = db.Column(db.Integer, db.ForeignKey("stock_lots.id"), unique=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
