from datetime import date, datetime, timedelta
import json
from decimal import Decimal
from io import BytesIO, StringIO
import csv
from flask import (Flask, g, render_template, redirect, url_for, flash,
                   request, abort, send_file, session)
from flask_login import LoginManager, login_required, current_user, logout_user
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.utils import secure_filename
from sqlalchemy.orm import selectinload, defer
from sqlalchemy.exc import SQLAlchemyError, OperationalError, InterfaceError, TimeoutError as PoolTimeout
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError
from sqlalchemy import case, func, inspect as sqlalchemy_inspect, LargeBinary

from config import Config
from models import (db, User, Item, Transaction, Area, AuditLog, Lab,
                    StockCatalogItem, LabStockSetting, StockLocation, StockLot, StockLedger,
                    PurchaseOrder, CATEGORIES, LOCATIONS, EXPIRY_CATEGORIES)
from forms import LoginForm, ItemForm, TransactionForm, UserForm
from auth import auth_bp, role_required
from services import import_workbook, export_native, export_sop
from stock_services import (StockOperationError, change_lab_lot, issue_fefo,
                            mark_expired_lots, record_receipt)
from procurement import buy, apply_receipt, positive_number
from operations import ops
from stock_alerts import stock_exceptions
from models import Submission, LabProduct, SupplyRequest, RequestEvent
from sqlalchemy.exc import IntegrityError
from uuid import uuid4

login_manager = LoginManager()
csrf = CSRFProtect()
limiter = Limiter(key_func=get_remote_address)


def lab_balance(catalog_id, lab_id):
    """Share one aggregate across reports, dashboard cards and the navigation badge."""
    if "lab_balances" not in g:
        totals = (db.session.query(StockLot.catalog_item_id, StockLocation.lab_id,
                                   func.sum(StockLot.qty_on_hand))
                  .join(StockLocation, StockLocation.id == StockLot.location_id)
                  .filter(StockLocation.lab_id.isnot(None), StockLot.status == "ACTIVE",
                          StockLot.qty_on_hand > 0,
                          db.or_(StockLot.expiry_date.is_(None), StockLot.expiry_date > date.today()))
                  .group_by(StockLot.catalog_item_id, StockLocation.lab_id))
        g.lab_balances = {(item, lab): float(qty) for item, lab, qty in totals}
    return g.lab_balances.get((catalog_id, lab_id), 0.0)


def create_app(config_overrides=None):
    app = Flask(__name__)
    app.config.from_object(Config)
    if config_overrides:
        app.config.update(config_overrides)

    # Log which DB we're on at startup (password redacted)
    uri = app.config["SQLALCHEMY_DATABASE_URI"]
    shown = uri.split("@")[-1] if "@" in uri else uri
    app.logger.info("Database: %s", shown)

    db.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)
    login_manager.init_app(app)

    login_manager.login_view = "auth.login"
    login_manager.login_message = "Please sign in."
    login_manager.login_message_category = "warning"

    @login_manager.user_loader
    def load_user(uid):
        return db.session.get(User, int(uid))

    # Error pages must render even when user or navigation queries cannot run.
    fallback = app.jinja_env.get_template("recovery.html")

    @app.errorhandler(OperationalError)
    @app.errorhandler(InterfaceError)
    @app.errorhandler(PoolTimeout)
    @app.errorhandler(500)
    @app.errorhandler(413)
    @app.errorhandler(404)
    @app.errorhandler(403)
    def recover(error):
        status = getattr(error, "code", 500)
        if isinstance(error, SQLAlchemyError):
            status = 503
            app.logger.exception("Database unavailable at %s", request.endpoint)
        if status in (500, 503):
            try:
                db.session.rollback()
            except SQLAlchemyError:
                app.logger.exception("Failed to roll back database session")
        if request.is_json or request.accept_mimetypes.best == "application/json":
            return {"error": status}, status
        return fallback.render(status=status, home=url_for("index"),
                               css=url_for("static", filename="css/workspace.css")), status

    @app.after_request
    def add_security_headers(response):
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=(self)"
        return response

    app.register_blueprint(auth_bp)
    app.register_blueprint(buy)
    app.register_blueprint(ops)
    app.jinja_env.globals["submission_token"] = lambda: str(uuid4())

    @app.before_request
    def deduplicate_submission():
        if request.method != "POST" or not current_user.is_authenticated:
            return
        if request.blueprint not in ("ops", "buy") and request.endpoint not in {
            "stock_receive", "stock_issue", "stock_lot_action", "item_transaction", "import_page"
        }:
            return
        token = request.form.get("submission_token")
        if not token:
            if app.config["WTF_CSRF_ENABLED"]:
                abort(409, "Refresh the form before submitting.")
            return
        if len(token) != 36:
            abort(400)
        try:
            db.session.add(Submission(token=token, user_id=current_user.id))
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            abort(409, "Already submitted. Check the record before trying again.")

    @app.before_request
    def require_lab_selection():
        if request.endpoint in {"health", "static"}:
            return None
        if not current_user.is_authenticated:
            return None

        allowed = {"auth.login", "auth.logout", "health", "static"}
        if request.endpoint in allowed:
            return None
        if request.method == "POST" and request.endpoint in {"stock_receive", "stock_issue"} and current_user.role != "stock_staff":
            abort(403)
        if request.blueprint == "ops" and current_user.role in ("stock_staff", "procurement"):
            return None

        if current_user.role == "procurement":
            if request.endpoint == "staff_portal" or request.endpoint == "buy.dashboard" or request.endpoint in {"buy.create", "buy.update"}:
                return None
            abort(403)

        if current_user.role not in {"admin", "technician", "stock_staff"}:
            available_labs = [
                lab for lab in current_user.labs
                if lab.is_active and lab.code not in {"diagnostic", "radiology"}
            ]
            if available_labs:
                return None
            logout_user()
            session.pop("lab_id", None)
            flash("Your account has no available laboratory yet. Please sign in or contact an administrator.", "warning")
            return redirect(url_for("auth.login"))

        if current_user.role == "stock_staff":
            stock_endpoints = {
                "index", "stock_dashboard", "stock_report", "stock_movement_report",
                "stock_named_report", "stock_print_report", "stock_inventory",
                "stock_receive", "stock_issue", "stock_availability", "stock_lot_action",
                "stock_lacking", "stock_code_lookup", "stock_product_draft",
                "stock_history", "stock_suppliers",
                "staff_portal", "stock_alerts",
            }
            if request.endpoint in stock_endpoints:
                return None
            abort(403)
        if request.endpoint in {"lab_selection", "select_lab"}:
            return None
        if current_user.role == "admin" and (
            request.blueprint == "buy" or
            ((request.endpoint or "").startswith("stock_") and request.endpoint != "stock_review")
        ):
            return None
        if not session.get("lab_id"):
            return redirect(url_for("lab_selection"))
        return None

    @app.context_processor
    def inject_globals():
        stock_sidebar_lacking_count = 0
        if current_user.is_authenticated and (current_user.role == "stock_staff" or
                (request.endpoint or "").startswith("stock_")):
            settings = (LabStockSetting.query.join(Lab, LabStockSetting.lab_id == Lab.id)
                        .join(StockCatalogItem, LabStockSetting.catalog_item_id == StockCatalogItem.id)
                        .filter(Lab.is_active.is_(True), StockCatalogItem.is_active.is_(True),
                                LabStockSetting.min_stock_threshold > 0).all())
            stock_sidebar_lacking_count = sum(
                1 for setting in settings
                if lab_balance(setting.catalog_item_id, setting.lab_id) < setting.min_stock_threshold
            )
        endpoint = request.endpoint or ""
        stock_module = (endpoint.startswith("stock_") and endpoint != "stock_review") or current_user.is_authenticated and current_user.role == "stock_staff"
        return {"CATEGORIES": CATEGORIES, "LOCATIONS": LOCATIONS,
                "purchasing": request.blueprint == "buy" or (current_user.is_authenticated and current_user.role == "procurement"),
                "stock_sidebar_lacking_count": stock_sidebar_lacking_count,
                "stock_module": stock_module}

    @app.template_filter("quantity")
    def format_quantity(value):
        return format(Decimal(str(value or 0)).normalize(), "f")

    @app.template_filter("brief_sections")
    def format_brief_sections(value):
        sections = {"Hazards": "", "PPE": "", "Storage": "", "First aid": "", "Spill / Fire": ""}
        labels = {"hazards": "Hazards", "ppe": "PPE", "storage": "Storage", "first aid": "First aid", "spill/fire": "Spill / Fire", "spill / fire": "Spill / Fire"}
        current = None
        for raw_line in str(value or "").replace("\r", "").split("\n"):
            line = raw_line.strip()
            if ":" in line:
                label, text = line.split(":", 1)
                key = labels.get(label.strip().lower())
                if key:
                    current = key
                    sections[current] = text.strip()
                    continue
            if current and line:
                sections[current] = (sections[current] + " " + line).strip()
        return sections

    register_routes(app)

    @app.cli.command("migrate-legacy-stock")
    def migrate_legacy_stock_command():
        """Create stock catalog, lots and opening ledger rows from legacy items."""
        migrated = migrate_legacy_stock_data()
        app.logger.info("Legacy stock migration complete: %s item records migrated.", migrated)

    @app.cli.command("import-diagnostic-workbooks")
    def import_diagnostic_workbooks_command():
        """Load the supplied Diagnostic Lab valuation and equipment workbooks."""
        from diagnostic_import import import_diagnostic_workbooks

        result = import_diagnostic_workbooks(
            app.root_path + "/Inventory_Valuation.xlsx",
            app.root_path + "/Biomedical_Inventory.xlsx",
        )
        app.logger.info(
            "Diagnostic import complete: %s reagents, %s equipment, %s skipped.",
            result["reagents"], result["equipment"], result["skipped"],
        )

    with app.app_context():
        db.create_all()
        # create_all does not add columns to an existing inventory database.
        existing_columns = {column["name"] for column in sqlalchemy_inspect(db.engine).get_columns("items")}
        existing_area_columns = {column["name"] for column in sqlalchemy_inspect(db.engine).get_columns("areas")}
        existing_stock_setting_columns = {column["name"] for column in sqlalchemy_inspect(db.engine).get_columns("lab_stock_settings")}
        existing_stock_catalog_columns = {column["name"] for column in sqlalchemy_inspect(db.engine).get_columns("stock_catalog_items")}
        with db.engine.begin() as connection:
            if "lab_id" not in existing_columns:
                connection.execute(db.text("ALTER TABLE items ADD COLUMN lab_id INTEGER"))
            if "created_at" not in existing_columns:
                connection.execute(db.text(
                    "ALTER TABLE items ADD COLUMN created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP"
                ))
            if "updated_at" not in existing_columns:
                connection.execute(db.text(
                    "ALTER TABLE items ADD COLUMN updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP"
                ))
            if "lab_id" not in existing_area_columns:
                connection.execute(db.text("ALTER TABLE areas ADD COLUMN lab_id INTEGER"))
            if "sds_url" not in existing_columns:
                connection.execute(db.text("ALTER TABLE items ADD COLUMN sds_url VARCHAR(500)"))
            if "sds_file_name" not in existing_columns:
                connection.execute(db.text("ALTER TABLE items ADD COLUMN sds_file_name VARCHAR(255)"))
            if "sds_file_data" not in existing_columns:
                binary_type = LargeBinary().compile(dialect=db.engine.dialect)
                connection.execute(db.text(f"ALTER TABLE items ADD COLUMN sds_file_data {binary_type}"))
            if "sds_revision_date" not in existing_columns:
                connection.execute(db.text("ALTER TABLE items ADD COLUMN sds_revision_date DATE"))
            if "sds_brief" not in existing_columns:
                connection.execute(db.text("ALTER TABLE items ADD COLUMN sds_brief TEXT"))
            if "sds_reviewed" not in existing_columns:
                connection.execute(db.text("ALTER TABLE items ADD COLUMN sds_reviewed BOOLEAN DEFAULT FALSE NOT NULL"))
            if "critical" not in existing_stock_setting_columns:
                connection.execute(db.text("ALTER TABLE lab_stock_settings ADD COLUMN critical BOOLEAN DEFAULT FALSE NOT NULL"))
            if "barcode" not in existing_stock_catalog_columns:
                connection.execute(db.text("ALTER TABLE stock_catalog_items ADD COLUMN barcode VARCHAR(128)"))
            if "manufacturer" not in existing_stock_catalog_columns:
                connection.execute(db.text("ALTER TABLE stock_catalog_items ADD COLUMN manufacturer VARCHAR(160)"))
            if "product_source_url" not in existing_stock_catalog_columns:
                connection.execute(db.text("ALTER TABLE stock_catalog_items ADD COLUMN product_source_url VARCHAR(500)"))
            if "description" not in existing_stock_catalog_columns:
                connection.execute(db.text("ALTER TABLE stock_catalog_items ADD COLUMN description TEXT"))
            if "pack_size" not in existing_stock_catalog_columns:
                connection.execute(db.text("ALTER TABLE stock_catalog_items ADD COLUMN pack_size VARCHAR(120)"))
            connection.execute(db.text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_stock_catalog_items_barcode "
                "ON stock_catalog_items (barcode)"
            ))
        ensure_stock_ledger_immutable(app)
        bootstrap_admin(app)
        bootstrap_labs(app)
        bootstrap_stock_locations()
        bootstrap_areas(app)
        sync_inventory_sds_links(app)

    return app


def sync_inventory_sds_links(app):
    from sds_links import find_sds_url
    from pathlib import Path
    from datetime import date

    updated = 0
    items = Item.query.filter(Item.category.in_(["Reagent", "Chemical"]), Item.is_archived.is_(False)).all()
    folder = Path(app.root_path) / "sds_downloads"

    reviewed_sheets = {
        "methanol": {
            "brief": "Hazards: Highly flammable; toxic by swallowing, skin contact or inhalation; may cause damage to organs.\nPPE: Chemical-resistant gloves, splash goggles/face protection, protective clothing; use in a ventilated area or fume hood.\nStorage: Keep tightly closed in a cool, well-ventilated, fire-rated area away from ignition sources and oxidizers.\nFirst aid: Skin/eyes—remove contaminated clothing and rinse with plenty of water. Inhalation—move to fresh air and seek medical help. Swallowing—call poison control or physician immediately; do not induce vomiting.\nSpill/fire: Eliminate ignition sources, ventilate, absorb with inert material, and prevent entry to drains. Use dry chemical, CO2 or alcohol-resistant foam for fire.",
            "revision": date(2017, 12, 29),
        },
        "acetone": {
            "brief": "Hazards: Highly flammable; serious eye irritation; may cause drowsiness or dizziness. Vapors may spread and form explosive mixtures with air.\nPPE: Safety glasses/goggles, chemical-resistant gloves, protective clothing; use with good ventilation or a fume hood.\nStorage: Keep container tightly closed in a dry, cool, well-ventilated area away from heat, sparks and open flames.\nFirst aid: Inhalation—move to fresh air. Eyes—rinse with water for several minutes and seek care. Skin—remove contaminated clothing and rinse/shower. Swallowing—rinse mouth and seek medical advice.\nSpill/fire: Remove ignition sources, ventilate, prevent entry to drains, absorb with inert material, and dispose safely. Use CO2, foam or dry powder for fire.",
            "revision": date(2025, 3, 1),
        },
        "ethanol": {
            "brief": "Hazards: Highly flammable liquid and vapor; serious eye irritation; vapors may form explosive mixtures and travel to an ignition source.\nPPE: Safety goggles/face protection and protective gloves/clothing; use with adequate ventilation or a fume hood and explosion-proof equipment.\nStorage: Keep containers tightly closed in a dry, cool, well-ventilated flammables area away from heat, sparks and open flames.\nFirst aid: Eyes—rinse with plenty of water for at least 15 minutes and get medical attention. Skin—wash with water and remove contaminated clothing. Inhalation—move to fresh air. Ingestion—rinse mouth and drink water; seek medical advice.\nSpill/fire: Remove all ignition sources, ventilate, use spark-proof tools, and soak up with inert absorbent in a closed container. Use water spray, CO2, dry chemical or alcohol-resistant foam; never use a solid water stream.",
            "revision": date(2020, 12, 17),
        },
        "hydrochloric acid": {
            "brief": "Hazards: 32% aqueous hydrochloric acid is highly corrosive; causes severe skin and eye burns and respiratory tract injury. Mist or vapor is harmful and may be fatal at high exposure. Corrodes many metals and can release flammable hydrogen gas on contact with some metals.\nPPE: Chemical-resistant acid gloves, splash goggles and face shield, acid-resistant protective clothing; handle in a fume hood and keep an eyewash and safety shower nearby.\nStorage: Keep tightly closed in a compatible corrosion-resistant container in a cool, ventilated corrosives cabinet, segregated from bases, oxidizers, reactive metals and cyanides/sulfides.\nFirst aid: Eyes/skin: immediately flush with water for at least 15 minutes while removing contaminated clothing; obtain urgent medical attention. Inhalation: move to fresh air and get immediate medical help. Ingestion: rinse mouth, do not induce vomiting, and get emergency medical attention.\nSpill/fire: Evacuate, ventilate and use acid-resistant PPE; contain with compatible inert absorbent and prevent drain entry. Do not use metal tools or allow contact with incompatible metals. Use extinguishing media suitable for the surrounding fire; firefighters need full protective gear and SCBA.",
            "revision": None,
        },
        "hydrogen peroxide": {
            "brief": "Hazards: The inventory describes 20-volume hydrogen peroxide, approximately 6% aqueous solution. It can irritate eyes, skin and airways; avoid contact and ingestion. It is an oxidizer and can intensify fire if contaminated or concentrated.\nPPE: Chemical-resistant gloves, splash goggles and lab coat; use good ventilation and avoid splashes or mist.\nStorage: Keep in the original compatible, vented container in a cool, well-ventilated place, away from heat, light, metals, reducing agents, organic materials and other incompatible substances. Do not return unused material to the bottle.\nFirst aid: Eyes/skin: rinse promptly with plenty of water for at least 15 minutes and seek medical advice if irritation persists. Inhalation: move to fresh air. Ingestion: rinse mouth, do not induce vomiting, and contact a poison center or physician.\nSpill/fire: Keep combustibles away, ventilate, dilute/flush small spills with plenty of water if safe, and prevent uncontrolled release. Use water spray for fire exposure; firefighters should wear protective equipment and SCBA.",
            "revision": None,
        },
        "formalin": {
            "brief": "Hazards: 37% formaldehyde solution is toxic, corrosive and a known carcinogen/sensitizer; harmful by inhalation, ingestion or skin contact.\nPPE: Formaldehyde-compatible gloves, splash goggles/face protection, lab coat or apron and respiratory protection if ventilation is inadequate.\nStorage: Keep locked and tightly closed in a cool, well-ventilated flammables area away from heat, oxidizers, acids, metals and ignition sources.\nFirst aid: Inhalation—move to fresh air and seek immediate medical help. Eyes—rinse for several minutes and remove contact lenses. Skin—remove contaminated clothing and wash thoroughly. Ingestion—call poison control/physician immediately and do not induce vomiting.\nSpill/fire: Shut off ignition sources, isolate and ventilate, wear full PPE, and absorb with inert material for sealed disposal. Use dry chemical, CO2 or appropriate foam.",
            "revision": date(2015, 10, 29),
        },
        "chloroform": {
            "brief": "Hazards: Harmful if swallowed; toxic if inhaled; causes skin and eye irritation; suspected carcinogen and reproductive toxin; repeated exposure may damage organs.\nPPE: Chemical-resistant gloves, splash goggles/face protection and protective clothing; use only with adequate ventilation or a certified fume hood and respiratory protection if required.\nStorage: Store tightly closed in a cool, dry, well-ventilated area away from heat and incompatible materials.\nFirst aid: Inhalation—move to fresh air, keep warm and rest, and call a physician. Skin—wash immediately with water and seek help if irritation persists. Eyes—rinse with plenty of water and seek advice. Ingestion—rinse mouth, do not induce vomiting, and call a physician immediately.\nSpill/fire: Evacuate and ventilate, wear personal protection, and absorb with inert material into tightly closed containers. Use water spray, foam, CO2 or dry powder; fire may produce phosgene and hydrogen chloride.",
            "revision": date(2018, 9, 10),
        },
        # These PDFs are available in sds_downloads. Attach the full supplier
        # sheets automatically; leave the short safety brief unreviewed until
        # it has been checked against the exact product formulation.
        "gallic acid": {
            "brief": "Hazards: Causes skin and serious eye irritation; dust may irritate the respiratory tract. Avoid breathing dust and prevent environmental release.\nPPE: Protective gloves, lab coat and splash goggles; use in a well-ventilated area and minimize dust.\nStorage: Keep tightly closed in a cool, dry, well-ventilated place.\nFirst aid: Eyes: rinse cautiously with water for at least 15 minutes and obtain medical attention. Skin: wash with soap and water and remove contaminated clothing. Inhalation: move to fresh air and seek medical advice if unwell. Ingestion: rinse mouth and seek medical attention.\nSpill/fire: Avoid creating dust, collect into a closed container and keep out of drains. Use water spray, CO2, dry chemical or alcohol-resistant foam for fire.",
            "revision": date(2025, 12, 19),
        },
        "glucose": {
            "brief": "Hazards: Dextrose/glucose powder is not classified as hazardous under the cited Fisher SDS; avoid creating or inhaling dust and keep it away from heat and ignition sources.\nPPE: Safety glasses, gloves and lab coat; use adequate ventilation and minimize dust.\nStorage: Keep tightly closed in a cool, dry, well-ventilated place, away from strong oxidizers.\nFirst aid: Eyes: rinse with water for at least 15 minutes and seek care if irritation persists. Skin: wash with water. Inhalation: move to fresh air. Ingestion: rinse mouth and drink water; seek medical advice if symptoms occur.\nSpill/fire: Sweep gently without raising dust into a suitable closed container. Use water spray, CO2, dry chemical or alcohol-resistant foam; combustion may produce carbon monoxide and carbon dioxide.",
            "revision": date(2025, 12, 18),
        },
        "phenol reagent": {
            "brief": "Hazards: HiMedia Folin & Ciocalteu’s phenol reagent (Hi-LR, RM10822) is an approximately 2 N acidic aqueous reagent (pH below 0.5 for equivalent 2 N product); treat as corrosive. Causes severe skin burns and eye damage; mist may injure the respiratory tract.\nPPE: Acid-resistant gloves, splash goggles and face shield, lab coat or acid-resistant apron; handle in a fume hood.\nStorage: Keep tightly closed in the original compatible container in a cool, ventilated corrosives area, away from bases, reactive metals and incompatible materials.\nFirst aid: Eyes/skin: flush immediately with plenty of water for at least 15 minutes, remove contaminated clothing and obtain urgent medical attention. Inhalation: move to fresh air and seek immediate medical attention. Ingestion: rinse mouth, do not induce vomiting, and contact emergency medical services.\nSpill/fire: Isolate and ventilate; wear acid-resistant PPE, absorb with compatible inert material, and keep out of drains. Use media suitable for the surrounding fire; firefighters should wear SCBA.",
            "revision": None,
        },
        "vanillin": {
            "brief": "Hazards: Causes serious eye irritation. Fine powder can form combustible dust concentrations in air; dust may irritate the respiratory tract.\nPPE: Safety goggles, gloves and lab coat; provide adequate ventilation and avoid raising or breathing dust.\nStorage: Keep tightly closed in a cool, dry, well-ventilated place, protected from light and away from strong oxidizers, bases and reducing agents.\nFirst aid: Eyes: rinse cautiously with water for at least 15 minutes and seek medical advice if irritation persists. Skin: wash with plenty of water. Inhalation: move to fresh air. Ingestion: rinse mouth and seek medical advice if unwell.\nSpill/fire: Avoid dust formation and ignition sources, gently sweep into a closed container, and prevent release to drains. Use water spray, CO2, dry chemical or alcohol-resistant foam; firefighters should wear SCBA.",
            "revision": date(2025, 12, 18),
        },
        "acetic acid": {
            "brief": "Hazards: Flammable liquid and vapor; corrosive and causes severe skin burns and eye damage.\nPPE: Chemical-resistant gloves, protective clothing, goggles and face protection; handle in a chemical fume hood and avoid breathing vapors.\nStorage: Keep tightly closed in a cool, dry, well-ventilated corrosives area away from ignition sources, strong oxidizers, bases and metals.\nFirst aid: Eyes/skin: rinse with plenty of water for at least 15 minutes and get immediate medical attention. Inhalation: move to fresh air and call a physician. Swallowing: rinse mouth, do not induce vomiting and get immediate medical attention.\nSpill/fire: Evacuate and ventilate, wear PPE, keep people upwind, absorb with inert material into a closed disposal container. Use CO2, dry chemical, dry sand or alcohol-resistant foam for fire.",
            "revision": date(2025, 12, 18),
        },
        "butanol": {
            "brief": "Hazards: Flammable liquid and vapor; harmful if swallowed; irritates skin, causes serious eye damage and may cause respiratory irritation, drowsiness or dizziness.\nPPE: Gloves, protective clothing and eye/face protection; use with good ventilation and avoid breathing vapors.\nStorage: Keep tightly closed in a cool, dry, well-ventilated flammables area away from heat, sparks, flames and strong oxidizers.\nFirst aid: Eyes: rinse cautiously with water for at least 15 minutes and get medical attention. Skin: wash with plenty of water and remove contaminated clothing. Inhalation: move to fresh air. Swallowing: rinse mouth and call a poison center or doctor if unwell.\nSpill/fire: Remove ignition sources, ventilate, absorb with inert material into a closed disposal container. Use water spray, CO2, dry chemical or alcohol-resistant foam for fire.",
            "revision": date(2025, 12, 19),
        },
        "castor oil": {
            "brief": "Hazards: Not classified as hazardous under the cited OSHA SDS; avoid unnecessary contact and prevent releases to the environment.\nPPE: Wear protective gloves, clothing and safety glasses; ensure adequate ventilation.\nStorage: Keep container tightly closed in a cool, dry, well-ventilated place away from strong oxidizers.\nFirst aid: Eyes/skin: rinse with water for at least 15 minutes; seek medical attention if symptoms occur. Inhalation: move to fresh air. Swallowing: rinse mouth and drink water; seek medical attention if symptoms occur.\nSpill/fire: Sweep or shovel into a suitable container for disposal. Use water spray, CO2, dry chemical or chemical foam for fire.",
            "revision": date(2025, 12, 19),
        },
        "hexane": {
            "brief": "Hazards: Highly flammable; irritates skin and eyes; aspiration may be fatal if swallowed; suspected reproductive harm; repeated exposure can damage organs; vapors may cause dizziness.\nPPE: Chemical-resistant gloves, protective clothing and eye/face protection; use in a fume hood with explosion-proof equipment and avoid breathing vapors.\nStorage: Keep tightly closed in a cool, dry, well-ventilated flammables area away from heat, sparks, flames and strong oxidizers. Ground equipment and control static.\nFirst aid: Eyes/skin: rinse with plenty of water for at least 15 minutes. Inhalation: move to fresh air and get medical attention if symptoms occur. Swallowing: do not induce vomiting; call a poison center or doctor immediately because of aspiration hazard.\nSpill/fire: Remove ignition sources, prevent static discharge, ventilate and absorb with inert material using spark-proof tools; keep out of drains. Use CO2, dry chemical, dry sand or alcohol-resistant foam for fire; water may spread the fire.",
            "revision": date(2026, 3, 14),
        },
        "petroleum ether": {
            "brief": "Hazards: Highly flammable; aspiration may be fatal if swallowed; may cause respiratory irritation, drowsiness or dizziness; suspected reproductive harm and organ damage from prolonged or repeated exposure.\nPPE: Gloves, protective clothing and eye/face protection; handle in a fume hood with explosion-proof equipment and avoid breathing vapors.\nStorage: Keep tightly closed in a cool, dry, well-ventilated flammables area away from heat, sparks, flames and strong oxidizers. Ground equipment and control static.\nFirst aid: Eyes/skin: rinse with plenty of water for at least 15 minutes. Inhalation: move to fresh air and get medical attention. Swallowing: do not induce vomiting; call a poison center or doctor immediately because of aspiration hazard.\nSpill/fire: Remove ignition sources, ventilate, prevent static discharge, absorb with inert material using spark-proof tools and keep out of drains. Use water spray, CO2, dry chemical or alcohol-resistant foam; do not use a solid water stream.",
            "revision": date(2026, 1, 21),
        },
        # Additional reviewed summaries use the named Sigma/Millipore SDS as
        # their cited source. Confirm the container label and concentration
        # against the attached supplier PDF before relying on a summary.
        "2,4,6-tri(2-pyridyl)-s-triazine": {
            "brief": "Hazards: The cited Sigma SDS does not classify this solid as hazardous under GHS. Avoid breathing dust and unnecessary contact as a routine laboratory precaution.\nPPE: Safety glasses, laboratory coat and gloves; use good ventilation and minimize dust.\nStorage: Keep tightly closed in a cool, dry, well-ventilated place.\nFirst aid: Inhalation: move to fresh air. Skin: wash with soap and water. Eyes: rinse cautiously with water. Ingestion: rinse mouth and seek medical advice if unwell.\nSpill/fire: Avoid dust, collect gently into a closed container, and keep out of drains. Use extinguishing media suitable for the surrounding fire.",
            "revision": date(2025, 5, 12),
            "source": "https://www.sigmaaldrich.cn/CN/en/sds/sigma/t1253",
        },
        "aluminium chloride": {
            "brief": "Hazards: Corrosive; causes severe skin burns and serious eye damage. The cited SDS is for anhydrous aluminum chloride; confirm the container is the same form.\nPPE: Chemical-resistant gloves, splash goggles and face protection, and protective clothing; handle in a fume hood.\nStorage: Keep tightly closed and dry in a compatible corrosives area, separated from water, bases and incompatible materials.\nFirst aid: Eyes/skin: immediately flush with plenty of water, remove contaminated clothing and obtain urgent medical attention. Inhalation: move to fresh air and get medical help. Ingestion: rinse mouth; do not induce vomiting; obtain urgent medical help.\nSpill/fire: Isolate, avoid dust and contact, keep dry, collect with compatible dry methods and prevent drain entry. Use media suitable for the surrounding fire; responders need protective equipment.",
            "revision": date(2026, 7, 15),
            "source": "https://www.sigmaaldrich.com/US/en/sds/ALDRICH/563919",
        },
        "amylase": {
            "brief": "Hazards: Enzyme dust may cause allergy or asthma symptoms or breathing difficulty if inhaled. Avoid generating or breathing dust.\nPPE: Safety glasses, gloves and lab coat; handle powder in a fume hood or other effective containment. Use suitable respiratory protection if dust cannot be controlled.\nStorage: Keep tightly closed and dry; follow the container label for temperature and storage limits.\nFirst aid: Inhalation: move to fresh air; if breathing is difficult or respiratory symptoms occur, seek urgent medical advice. Skin: remove contaminated clothing and wash with water. Eyes: rinse with plenty of water. Ingestion: rinse mouth and seek medical advice.\nSpill/fire: Avoid raising dust, restrict access, collect carefully into a closed container and prevent drain entry. Fire responders should use self-contained breathing apparatus.",
            "revision": date(2025, 11, 6),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIGMA/A6380",
        },
        "ascorbic acid": {
            "brief": "Hazards: Powder may form combustible dust concentrations in air; dispersed dust can create a dust-explosion hazard.\nPPE: Safety glasses, gloves and lab coat; use ventilation and avoid creating or breathing dust.\nStorage: Keep tightly closed and dry, away from ignition sources and incompatible oxidizers.\nFirst aid: Inhalation: move to fresh air. Skin: remove contaminated clothing and rinse with water. Eyes: rinse with plenty of water. Ingestion: give water (up to two glasses) and seek medical advice if unwell.\nSpill/fire: Remove ignition sources, avoid raising dust, collect dry into a closed container and keep out of drains. Use water, foam, CO2 or dry powder for fire; responders should use self-contained breathing apparatus.",
            "revision": date(2023, 10, 19),
            "source": "https://www.sigmaaldrich.com/US/en/sds/sial/phr1008",
        },
        "beta carotene": {
            "brief": "Hazards: The cited Sigma SDS does not classify beta-carotene as hazardous under GHS. Avoid creating or inhaling powder dust and use normal laboratory hygiene.\nPPE: Safety glasses, gloves and lab coat; minimize dust and use adequate ventilation.\nStorage: Keep tightly closed in a cool, dry place and protect from light.\nFirst aid: Inhalation: move to fresh air. Skin: wash with water. Eyes: rinse cautiously with water. Ingestion: rinse mouth and seek medical advice if unwell.\nSpill/fire: Avoid dust formation, collect gently into a closed container and prevent drain entry. Use media suitable for the surrounding fire.",
            "revision": date(2023, 1, 3),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIGMA/22040",
        },
        "ferric chloride hexahydrate": {
            "brief": "Hazards: Harmful if swallowed; causes skin irritation and serious eye damage.\nPPE: Chemical-resistant gloves, safety goggles and lab coat; avoid breathing dust and use adequate ventilation.\nStorage: Keep tightly closed in a dry, well-ventilated place, away from incompatible bases and reactive materials.\nFirst aid: Eyes: rinse cautiously with water for several minutes and obtain urgent medical attention. Skin: remove contaminated clothing and wash with water. Inhalation: move to fresh air. Ingestion: rinse mouth and contact a poison center or physician.\nSpill/fire: Avoid dust, collect carefully into a closed container and prevent release to drains. Use media suitable for the surrounding fire.",
            "revision": date(2025, 5, 5),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIGALD/F2877",
        },
        "ferrous sulphate": {
            "brief": "Hazards: Harmful if swallowed; may irritate skin and eyes. The cited Sigma SDS identifies ferrous sulfate heptahydrate; check the container for hydration state and use its supplier SDS if it differs.\nPPE: Safety glasses, gloves and lab coat; avoid breathing dust and wash after handling.\nStorage: Keep tightly closed in a dry place.\nFirst aid: Eyes: rinse cautiously with water. Skin: wash with water. Inhalation: move to fresh air. Ingestion: rinse mouth and contact a poison center or physician.\nSpill/fire: Avoid raising dust, collect into a closed container and prevent release to drains. Use media suitable for the surrounding fire.",
            "revision": date(2024, 8, 5),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIAL/PHR1483",
        },
        "k2s2o8": {
            "brief": "Hazards: Oxidizing solid; may intensify fire. Harmful if swallowed and may irritate skin and eyes; may cause skin or respiratory sensitization and respiratory irritation. Keep away from combustible materials.\nPPE: Safety goggles, gloves and lab coat; avoid dust and use effective ventilation.\nStorage: Keep tightly closed and dry, segregated from combustible and reducing materials.\nFirst aid: Inhalation: move to fresh air and seek medical advice if symptoms occur. Skin: wash with plenty of water. Eyes: rinse cautiously with water for several minutes. Ingestion: rinse mouth and call a poison center or physician.\nSpill/fire: Keep combustibles away, avoid dust, collect without mixing with other materials and prevent drain entry. Use water for fire; responders should wear protective equipment.",
            "revision": date(2026, 8, 7),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIGALD/216224",
        },
        "linalool": {
            "brief": "Hazards: Combustible liquid; causes skin and eye irritation and may cause an allergic skin reaction. Harmful to aquatic life.\nPPE: Gloves, safety glasses and lab coat; avoid skin contact and provide good ventilation.\nStorage: Keep tightly closed in a cool, well-ventilated place away from ignition sources and incompatible oxidizers.\nFirst aid: Skin: wash with plenty of water and remove contaminated clothing; get medical advice if a rash develops. Eyes: rinse cautiously with water. Inhalation: move to fresh air. Ingestion: rinse mouth and seek medical advice if unwell.\nSpill/fire: Keep out of drains and the environment; absorb with inert material and place in a closed disposal container. Use foam, CO2 or dry powder for fire.",
            "revision": date(2024, 3, 11),
            "source": "https://www.sigmaaldrich.com/US/en/sds/ALDRICH/W263508",
        },
        "mannitol": {
            "brief": "Hazards: The cited Sigma SDS does not classify D-mannitol as hazardous under GHS. Avoid creating or inhaling powder dust and follow routine laboratory hygiene.\nPPE: Safety glasses, gloves and lab coat; minimize dust and use adequate ventilation.\nStorage: Keep tightly closed in a dry place.\nFirst aid: Inhalation: move to fresh air. Skin: wash with water. Eyes: rinse cautiously with water. Ingestion: rinse mouth and seek medical advice if unwell.\nSpill/fire: Avoid raising dust, collect into a closed container and prevent drain entry. Use media suitable for the surrounding fire.",
            "revision": date(2026, 3, 5),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIAL/M8429",
        },
        "potassium permanganate": {
            "brief": "Hazards: Strong oxidizer; may intensify fire and reacts dangerously with combustible or reducing materials. Harmful if swallowed; causes severe skin burns and eye damage.\nPPE: Chemical-resistant gloves, splash goggles and protective clothing; avoid dust and use adequate ventilation.\nStorage: Keep tightly closed in a cool, dry place, segregated from combustibles, organic materials, reducing agents and acids.\nFirst aid: Eyes/skin: immediately flush with plenty of water, remove contaminated clothing and obtain urgent medical attention. Inhalation: move to fresh air. Ingestion: rinse mouth; do not induce vomiting; call a poison center or physician immediately.\nSpill/fire: Keep away from combustibles and do not use sawdust or other organic absorbents. Collect carefully with compatible non-combustible tools and prevent drain entry. Use copious water for surrounding fire; responders need full protective equipment.",
            "revision": date(2026, 7, 13),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIGALD/238511",
        },
        "quercetin dihydrate": {
            "brief": "Hazards: Toxic if swallowed; causes skin and serious eye irritation. Avoid dust and do not eat, drink or smoke while handling.\nPPE: Gloves, safety goggles and lab coat; minimize dust and wash thoroughly after handling.\nStorage: Keep tightly closed and store securely in a dry place.\nFirst aid: Ingestion: rinse mouth and contact a poison center or physician immediately. Skin: wash with plenty of water. Eyes: rinse cautiously with water for several minutes and seek medical advice if irritation persists. Inhalation: move to fresh air.\nSpill/fire: Avoid dust, collect carefully into a closed container and prevent drain entry. Use media suitable for the surrounding fire; responders should use self-contained breathing apparatus.",
            "revision": date(2025, 4, 30),
            "source": "https://www.sigmaaldrich.com/sds/sial/y0001009",
        },
        "resazurin sodium salt": {
            "brief": "Hazards: Causes skin and eye irritation; dust may irritate the respiratory tract. Avoid breathing dust and prevent contact.\nPPE: Gloves, safety glasses and lab coat; handle powder with good ventilation and minimize dust.\nStorage: Keep tightly closed in a dry place.\nFirst aid: Skin: wash with plenty of water. Eyes: rinse cautiously with water for several minutes and get medical advice if irritation persists. Inhalation: move to fresh air. Ingestion: rinse mouth and seek medical advice if unwell.\nSpill/fire: Avoid raising dust, collect into a closed container and prevent release to drains. Use media suitable for the surrounding fire.",
            "revision": date(2025, 4, 28),
            "source": "https://www.sigmaaldrich.com/US/en/sds/ALDRICH/199303",
        },
        "sodium acetate trihydrate": {
            "brief": "Hazards: The cited Sigma SDS does not classify sodium acetate trihydrate as hazardous under GHS. Avoid creating or breathing dust and use routine laboratory precautions.\nPPE: Safety glasses, gloves and lab coat; minimize dust.\nStorage: Keep tightly closed in a dry place.\nFirst aid: Inhalation: move to fresh air. Skin: wash with water. Eyes: rinse cautiously with water. Ingestion: rinse mouth and seek medical advice if unwell.\nSpill/fire: Avoid raising dust, collect into a closed container and prevent drain entry. Use media suitable for the surrounding fire.",
            "revision": date(2024, 9, 8),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIAL/S1304",
        },
        "sodium acetate": {
            "brief": "Hazards: The cited Sigma SDS does not classify anhydrous sodium acetate as hazardous under GHS. Avoid creating or breathing dust and use routine laboratory precautions.\nPPE: Safety glasses, gloves and lab coat; minimize dust.\nStorage: Keep tightly closed in a dry place.\nFirst aid: Inhalation: move to fresh air. Skin: wash with water. Eyes: rinse cautiously with water. Ingestion: rinse mouth and seek medical advice if unwell.\nSpill/fire: Avoid raising dust, collect into a closed container and prevent drain entry. Use media suitable for the surrounding fire.",
            "revision": date(2024, 3, 1),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIAL/S2889",
        },
        "sodium carbonate": {
            "brief": "Hazards: Causes serious eye irritation. Avoid dust and eye contact.\nPPE: Safety glasses or goggles, gloves and lab coat; use adequate ventilation and wash after handling.\nStorage: Keep tightly closed and dry.\nFirst aid: Eyes: rinse cautiously with water for several minutes, remove contact lenses if easy, and continue rinsing; seek medical advice if irritation persists. Skin: wash with water. Inhalation: move to fresh air. Ingestion: rinse mouth and seek medical advice if unwell.\nSpill/fire: Avoid creating dust, collect into a closed container and prevent drain entry. Use media suitable for the surrounding fire.",
            "revision": date(2025, 4, 30),
            "source": "https://www.sigmaaldrich.com/US/en/sds/SIGALD/223530",
        },
    }
    # The inventory label uses the common abbreviation while the PDF uses
    # the full chemical name.
    reviewed_sheets["hcl"] = reviewed_sheets["hydrochloric acid"]
    reviewed_sheets["aluminum chloride"] = reviewed_sheets["aluminium chloride"]
    reviewed_sheets["potassium persulfate"] = reviewed_sheets["k2s2o8"]
    reviewed_sheets["ferrous sulfate"] = reviewed_sheets["ferrous sulphate"]
    reviewed_sheets["resazurin-sodium-salt"] = reviewed_sheets["resazurin sodium salt"]
    reviewed_sheets["beta-carotene"] = reviewed_sheets["beta carotene"]
    reviewed_sheets["β-carotene"] = reviewed_sheets["beta carotene"]
    reviewed_sheets["potasium permanganate"] = reviewed_sheets["potassium permanganate"]

    for item in items:
        fallback_url = None

        normalized = " ".join(str(item.name or "").lower().replace("~", " ").split())
        sheet_key = next((key for key in reviewed_sheets if key in normalized), None)
        if sheet_key:
            pdf_names = {
                "methanol": "Methanol.pdf",
                "acetone": "Acetone AR.pdf",
                "ethanol": "Ethanol.pdf",
                "hydrochloric acid": "Hydrochloric Acid.pdf",
                "hcl": "Hydrochloric Acid.pdf",
                "hydrogen peroxide": "Hydrogen Peroxide.pdf",
                "formalin": "Formalin.pdf",
                "chloroform": "Chloroform.pdf",
                "gallic acid": "Gallic acid.pdf",
                "glucose": "Glucose Powder.pdf",
                "phenol reagent": "Phenol Reagent.pdf",
                "vanillin": "Vanillin.pdf",
                "acetic acid": "Acetic acid.pdf",
                "butanol": "Butanol.pdf",
                "castor oil": "Castor oil.pdf",
                "hexane": "Hexane.pdf",
                "petroleum ether": "Petroleum ether.pdf",
                "2,4,6-tri(2-pyridyl)-s-triazine": "2,4,6-Tri(2-pyridyl)-s-triazine.pdf",
                "aluminium chloride": "Aluminium Chloride.pdf",
                "aluminum chloride": "Aluminium Chloride.pdf",
                "amylase": "Amylase.pdf",
                "ascorbic acid": "Ascorbic acid.pdf",
                "beta carotene": "Beta Carotene.pdf",
                "beta-carotene": "Beta Carotene.pdf",
                "β-carotene": "Beta Carotene.pdf",
                "ferric chloride hexahydrate": "Ferric chloride hexahydrate.pdf",
                "ferrous sulphate": "Ferrous sulphate.pdf",
                "ferrous sulfate": "Ferrous sulphate.pdf",
                "k2s2o8": "K2S2O8.pdf",
                "potassium persulfate": "K2S2O8.pdf",
                "linalool": "Linalool.pdf",
                "mannitol": "Mannitol.pdf",
                "potassium permanganate": "Potassium Permanganate.pdf",
                "potasium permanganate": "Potassium Permanganate.pdf",
                "quercetin dihydrate": "Quercetin dihydrate.pdf",
                "resazurin sodium salt": "Resazurin-sodium-salt.pdf",
                "resazurin-sodium-salt": "Resazurin-sodium-salt.pdf",
                "sodium acetate trihydrate": "Sodium acetate trihydrate AR.pdf",
                "sodium acetate": "Sodium acetate.pdf",
                "sodium carbonate": "sodium carbonate.pdf",
            }
            pdf_path = folder / pdf_names[sheet_key]
            sheet = reviewed_sheets[sheet_key]
            if pdf_path.exists() and not item.sds_file_data:
                item.sds_file_name = pdf_path.name
                item.sds_file_data = pdf_path.read_bytes()
            if sheet is not None:
                item.sds_brief = sheet["brief"]
                item.sds_reviewed = True
                item.sds_revision_date = sheet["revision"]
                if sheet.get("source") and not item.sds_url:
                    item.sds_url = sheet["source"]
            updated += 1

    db.session.commit()
    if updated:
        app.logger.info("Synced reviewed SDS briefs and PDFs for %s inventory updates.", updated)


def bootstrap_admin(app):
    if User.query.count() > 0:
        return
    u = User(
        username=app.config["ADMIN_USERNAME"],
        role="admin",
        full_name=app.config["ADMIN_FULLNAME"],
        is_active=True,
    )
    u.set_password(app.config["ADMIN_PASSWORD"])
    db.session.add(u)
    db.session.commit()
    app.logger.info(f"Bootstrap admin '{u.username}' created.")


def bootstrap_labs(app):
    labs = {}
    for code, name, sort_order in (
        ("research", "Research Lab", 0),
        ("diagnostic", "Diagnostic Lab", 1),
        ("radiology", "Radiology Lab", 2),
    ):
        lab = Lab.query.filter_by(code=code).first()
        if lab is None:
            lab = Lab(code=code, name=name, sort_order=sort_order, is_active=True)
            db.session.add(lab)
            db.session.flush()
        labs[code] = lab

    research = labs["research"]
    Item.query.filter(Item.lab_id.is_(None)).update({Item.lab_id: research.id}, synchronize_session=False)
    Area.query.filter(Area.lab_id.is_(None)).update({Area.lab_id: research.id}, synchronize_session=False)

    admin = User.query.filter_by(role="admin").first()
    if admin is not None:
        for lab in labs.values():
            if lab not in admin.labs:
                admin.labs.append(lab)

    db.session.commit()
    app.logger.info("Labs synchronized: Research, Diagnostic, and Radiology Labs")


def ensure_stock_ledger_immutable(app):
    """Enforce append-only ledger writes at the database boundary."""
    dialect = db.engine.dialect.name
    with db.engine.begin() as connection:
        if dialect == "sqlite":
            connection.exec_driver_sql("""
                CREATE TRIGGER IF NOT EXISTS trg_stock_ledger_no_update
                BEFORE UPDATE ON stock_ledger
                BEGIN SELECT RAISE(ABORT, 'stock_ledger is append-only'); END
            """)
            connection.exec_driver_sql("""
                CREATE TRIGGER IF NOT EXISTS trg_stock_ledger_no_delete
                BEFORE DELETE ON stock_ledger
                BEGIN SELECT RAISE(ABORT, 'stock_ledger is append-only'); END
            """)
        elif dialect == "postgresql":
            connection.exec_driver_sql("""
                CREATE OR REPLACE FUNCTION prevent_stock_ledger_mutation() RETURNS trigger AS $$
                BEGIN RAISE EXCEPTION 'stock_ledger is append-only'; END;
                $$ LANGUAGE plpgsql
            """)
            connection.exec_driver_sql("DROP TRIGGER IF EXISTS trg_stock_ledger_immutable ON stock_ledger")
            connection.exec_driver_sql("""
                CREATE TRIGGER trg_stock_ledger_immutable
                BEFORE UPDATE OR DELETE ON stock_ledger
                FOR EACH ROW EXECUTE FUNCTION prevent_stock_ledger_mutation()
            """)


def bootstrap_stock_locations():
    central_names = ("Central Store", "2–8°C Fridge", "-20°C Freezer")
    for name in central_names:
        if StockLocation.query.filter_by(lab_id=None, name=name).first() is None:
            db.session.add(StockLocation(lab_id=None, name=name))
    for lab in Lab.query.filter_by(is_active=True).all():
        if StockLocation.query.filter_by(lab_id=lab.id, name="Lab Store").first() is None:
            db.session.add(StockLocation(lab_id=lab.id, name="Lab Store"))
    db.session.commit()


def migrate_legacy_stock_data():
    """Migrate present-day legacy balances to per-lab opening lots, once per item."""
    legacy_items = Item.query.order_by(Item.id).all()
    pending = []
    for item in legacy_items:
        if item.lot_balance is not None:
            continue
        if not item.lab_id:
            raise ValueError(f"Legacy item {item.inventory_id} has no laboratory assignment.")
        current = item.current_qty
        if current < 0:
            raise ValueError(f"Legacy item {item.inventory_id} has negative balance {current:g}; reconcile it before migration.")
        pending.append((item, current))

    actor = User.query.filter_by(role="admin", is_active=True).order_by(User.id).first()
    if pending and actor is None:
        raise ValueError("An active admin account is required to attribute migration ledger entries.")

    migrated = 0
    for item, current in pending:
        lab = db.session.get(Lab, item.lab_id)
        sku = f"{(lab.code if lab else 'lab').upper()}-{item.inventory_id}"[:64]
        if StockCatalogItem.query.filter_by(sku=sku).first():
            sku = f"{sku[:52]}-{item.id}"
        catalog = StockCatalogItem(
            sku=sku,
            name=item.name,
            category=item.category,
            unit=item.unit,
            legacy_item_id=item.id,
        )
        db.session.add(catalog)
        db.session.flush()
        db.session.add(LabStockSetting(
            lab_id=item.lab_id,
            catalog_item_id=catalog.id,
            min_stock_threshold=max(0, item.min_level or 0),
            par_level=max(0, item.reorder_level or item.min_level or 0),
            critical=bool(item.critical),
        ))
        legacy_location = item.location or "Legacy Lab Store"
        location = StockLocation.query.filter_by(lab_id=item.lab_id, name=legacy_location).first()
        if location is None:
            location = StockLocation(lab_id=item.lab_id, name=legacy_location)
            db.session.add(location)
            db.session.flush()
        expired = bool(item.expiry_date and item.expiry_date < date.today())
        lot = StockLot(
            catalog_item_id=catalog.id,
            location_id=location.id,
            lot_number=item.lot_serial or f"LEGACY-{item.id}",
            expiry_date=item.expiry_date,
            qty_on_hand=current,
            status="EXPIRED" if expired and current > 0 else "ACTIVE" if current > 0 else "DEPLETED",
            received_at=datetime.combine(item.received_date, datetime.min.time()) if item.received_date else datetime.utcnow(),
            supplier=item.manufacturer,
            delivery_note="Migrated opening balance; historic lots were not tracked.",
        )
        db.session.add(lot)
        db.session.flush()
        if current > 0:
            db.session.add(StockLedger(
                lot_id=lot.id,
                action_type="ADJUST",
                qty_delta=current,
                destination_lab_id=item.lab_id,
                reference="LEGACY-MIGRATION",
                reason_code="LEGACY_OPENING_BALANCE",
                performed_by_id=actor.id,
            ))
        migrated += 1
    db.session.commit()
    return migrated


LAB_SELECTION_INFO = {
    "research": {
        "subtitle": "R&D, Academic & Discovery",
        "purpose": "For experimental work, academic projects, and discovery research.",
        "details": [
            "Manage research reagents, cell lines, and novel compounds",
            "Track equipment, chemical lots, and freezer stock",
            "Monitor protocol-specific supplies and expiry dates",
            "Keep safety data sheets and stock movements traceable",
        ],
        "short_label": "R&D",
    },
    "diagnostic": {
        "subtitle": "Clinical Testing & Patient Care",
        "purpose": "For diagnostic testing workflows and patient-care laboratory supplies.",
        "details": [
            "Manage assay kits, calibrators, controls, and diagnostic reagents",
            "Track analyzer consumables and specimen-collection supplies",
            "Monitor reagent lots, expiry dates, and reorder levels",
            "Maintain safety data sheets and traceable stock movements",
        ],
        "short_label": "Dx",
    },
    "radiology": {
        "subtitle": "Imaging, Diagnostics & Radiation Safety",
        "purpose": "For imaging services, radiology equipment, and radiation-safety supplies.",
        "details": [
            "Track imaging consumables, contrast media, and related supplies",
            "Monitor dosimetry badges, lead apparel, and shielding gear",
            "Record equipment service dates and stock expiry details",
            "Keep safety sheets and inventory movements traceable",
        ],
        "short_label": "IMG",
    },
}


DEFAULT_AREAS = [
    "Preparation Lab",
    "Microbio 1",
    "Microbio 2",
    "Biochemical Analysis 1",
    "Biochemical Analysis 2",
    "Biochemical Analysis 3",
]


def bootstrap_areas(app):
    research = Lab.query.filter_by(code="research").first()
    if research is None:
        bootstrap_labs(app)
        research = Lab.query.filter_by(code="research").first()
    areas_by_name = {area.name: area for area in Area.query.filter_by(lab_id=research.id).all()}
    for i, name in enumerate(DEFAULT_AREAS):
        area = areas_by_name.get(name)
        if area is None:
            area = Area(name=name, lab_id=research.id)
            db.session.add(area)
        area.sort_order = i
        area.is_active = True
    for area in areas_by_name.values():
        if area.name not in DEFAULT_AREAS:
            area.is_active = False
    db.session.commit()
    app.logger.info("Default areas synchronized.")


ID_PREFIX = {
    "Apparatus": "APP",
    "Equipment": "EQU",
    "Reagent": "RGT",
    "Chemical": "CHM",
    "Consumable": "CON",
}
MAX_SDS_FILE_BYTES = 10 * 1024 * 1024


def next_inventory_id(category, lab_id):
    prefix = ID_PREFIX.get(category, "ITM")
    existing = Item.query.filter(Item.lab_id == lab_id, Item.inventory_id.like(f"{prefix}-%")).all()
    max_n = 0
    for it in existing:
        try:
            n = int(it.inventory_id.split("-")[-1])
            max_n = max(max_n, n)
        except (ValueError, IndexError):
            continue
    return f"{prefix}-{max_n + 1:03d}"


def item_snapshot(item):
    fields = (
        "inventory_id", "name", "category", "area_id", "manufacturer", "sds_url", "sds_file_name", "sds_revision_date", "sds_brief", "sds_reviewed",
        "lot_serial", "opening_qty", "unit", "location", "received_date",
        "expiry_date", "min_level", "reorder_level", "critical",
        "condition_status", "service_due", "unit_value", "responsible", "notes",
        "is_archived",
    )
    return {field: getattr(item, field) for field in fields}


def find_duplicate_item(name, category, area_id, lab_id, exclude_item_id=None):
    if not name or not category or not area_id:
        return None
    name = name.strip()
    if not name:
        return None
    query = Item.query.filter(
        Item.lab_id == lab_id,
        Item.category == category,
        Item.area_id == area_id,
        Item.is_archived.is_(False),
        func.lower(Item.name) == name.lower(),
    )
    if exclude_item_id:
        query = query.filter(Item.id != exclude_item_id)
    return query.first()


def log_audit(action, entity_type=None, entity_id=None, before=None, after=None):
    db.session.add(AuditLog(
        user_id=current_user.id if current_user.is_authenticated else None,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_json=json.dumps(before, default=lambda value: value.isoformat()
                               if hasattr(value, "isoformat") else str(value)) if before is not None else None,
        after_json=json.dumps(after, default=lambda value: value.isoformat()
                              if hasattr(value, "isoformat") else str(value)) if after is not None else None,
        ip_address=request.remote_addr,
    ))


def register_routes(app):

    def accessible_labs():
        if "accessible_labs" not in g:
            if db.session.query(Lab.id).first() is None:
                bootstrap_labs(app)
            if current_user.role in {"admin", "technician", "stock_staff"}:
                g.accessible_labs = Lab.query.filter_by(is_active=True).order_by(Lab.sort_order, Lab.name).all()
            else:
                g.accessible_labs = [lab for lab in current_user.labs if lab.is_active]
        return g.accessible_labs

    def get_current_lab():
        if current_user.role == "stock_staff":
            abort(403)
        labs = accessible_labs()
        if not labs:
            abort(403)
        selected_id = session.get("lab_id")
        selected = next((lab for lab in labs if lab.id == selected_id), None)
        if selected is None:
            selected = labs[0]
            session["lab_id"] = selected.id
        return selected

    @app.context_processor
    def inject_lab_context():
        if not current_user.is_authenticated:
            return {}
        labs = accessible_labs()
        if labs:
            if current_user.role == "stock_staff":
                return {"LABS": labs, "CURRENT_LAB": None}
            current_lab = get_current_lab()
            return {"LABS": labs, "CURRENT_LAB": current_lab}
        return {"LABS": [], "CURRENT_LAB": None}

    @app.route("/lab/<int:lab_id>/select", methods=["POST"])
    @login_required
    def select_lab(lab_id):
        lab = Lab.query.filter_by(id=lab_id, is_active=True).first_or_404()
        if current_user.role not in {"admin", "technician"} and lab not in current_user.labs:
            abort(403)
        if lab.code in {"radiology"}:
            flash(f"{lab.name} is under development and is not available yet.", "warning")
            return redirect(request.referrer or url_for("index"))
        session["lab_id"] = lab.id
        flash(f"Switched to {lab.name}.", "success")
        if request.form.get("open") == "receipts" and current_user.role == "technician":
            return redirect(url_for("ops.requests", stage="open"))
        return redirect(url_for("index"))

    @app.route("/health")
    def health():
        try:
            db.session.execute(db.text("SELECT 1"))
        except SQLAlchemyError:
            db.session.rollback()
            return {"status": "unavailable", "service": "lab-inventory"}, 503
        return {"status": "ok", "service": "lab-inventory"}, 200

    @app.route("/staff-portal")
    @login_required
    def staff_portal():
        if current_user.role not in {"stock_staff", "procurement"}:
            abort(403)
        return render_template("staff_portal.html")

    @app.get("/search")
    @login_required
    def inventory_search():
        lab = get_current_lab()
        q = request.args.get("q", "").strip()[:200]
        query = Item.query.filter_by(lab_id=lab.id, is_archived=False)
        if q:
            linked = db.session.query(StockCatalogItem.legacy_item_id).filter(
                db.or_(StockCatalogItem.barcode == q, StockCatalogItem.sku == q))
            additional = db.session.query(LabProduct.item_id).join(StockCatalogItem).filter(
                db.or_(StockCatalogItem.barcode == q, StockCatalogItem.sku == q))
            query = query.filter(db.or_(Item.id.in_(linked), Item.id.in_(additional), *(field.icontains(q, autoescape=True)
                    for field in (Item.name, Item.inventory_id, Item.lot_serial, Item.location))))
        results = (query.options(defer(Item.sds_file_data), selectinload(Item.transactions))
                   .order_by(Item.category, Item.name, Item.id)
                   .paginate(per_page=30, error_out=False))
        return render_template("search.html", results=results, q=q, lab=lab)

    @app.get("/diagnostics")
    @login_required
    def diagnostics():
        from diagnostic_review import review
        lab = get_current_lab()
        if lab.code != "diagnostic":
            abort(403)
        try:
            rows, exceptions = review(app.root_path)
        except (OSError, KeyError, ValueError, BadZipFile, ParseError):
            app.logger.exception("Diagnostic workbook review unavailable")
            flash("Check the diagnostic workbooks and their sheet headings.", "error")
            return redirect(url_for("index"))
        views = {
            "stock": ("Stock lines", [r for r in rows if not r["asset"]]),
            "slow": ("Slow moving", [r for r in rows if r["slow"]]),
            "equipment": ("Equipment", [r for r in rows if r["asset"]]),
            "review": ("Check data", [r for r in rows if r["flags"]]),
        }
        view = request.args.get("view", "stock")
        if view not in views:
            abort(404)
        records = views[view][1]
        groups = sorted({r["group"] for r in records})
        states = sorted({r["state"] for r in records})
        q = request.args.get("q", "").strip()
        group = request.args.get("group", "")
        state = request.args.get("state", "")
        results = [r for r in records if (not group or group == r["group"])
                   and (not state or state == r["state"])
                   and q.casefold() in " ".join(str(v) for v in r.values()).casefold()]
        links = {(code, name): key for code, name, key in db.session.query(
            Item.inventory_id, Item.name, Item.id).filter_by(lab_id=lab.id)}
        return render_template("diagnostics.html", views=views, view=view, rows=results,
                               links=links, exceptions=exceptions, groups=groups, states=states,
                               q=q, group=group, state=state)

    def sync_archive_status(item):
        db.session.flush()
        db.session.expire(item, ["transactions"])
        should_archive = item.current_qty <= 0
        if item.is_archived == should_archive:
            return
        before = item_snapshot(item)
        item.is_archived = should_archive
        log_audit("ARCHIVE" if should_archive else "RESTORE", "Item", item.id,
                  before=before, after=item_snapshot(item))

    def stock_report_rows(kind, lab_id=None):
        today = date.today()
        if kind == "lacking":
            headers = ["Laboratory", "SKU", "Item", "Current Qty", "Unit", "Min Threshold", "Par Level", "Suggested Restock Qty"]
            rows = []
            settings_query = (LabStockSetting.query
                              .join(Lab, LabStockSetting.lab_id == Lab.id)
                              .join(StockCatalogItem, LabStockSetting.catalog_item_id == StockCatalogItem.id).filter(
                                  Lab.is_active.is_(True), StockCatalogItem.is_active.is_(True)))
            if lab_id:
                settings_query = settings_query.filter(LabStockSetting.lab_id == lab_id)
            for setting in settings_query.order_by(Lab.name, StockCatalogItem.name).all():
                current = lab_balance(setting.catalog_item_id, setting.lab_id)
                if current < setting.min_stock_threshold:
                    rows.append([setting.lab.name, setting.catalog_item.sku, setting.catalog_item.name,
                                 current, setting.catalog_item.unit, setting.min_stock_threshold,
                                 setting.par_level, max(0, setting.par_level - current)])
            return headers, rows
        if kind == "distribution":
            headers = ["Issued At", "Destination Lab", "SKU", "Item", "Lot", "Qty Issued", "Unit", "Issued To", "Reference", "Performed By"]
            query = (StockLedger.query.join(StockLot, StockLedger.lot_id == StockLot.id)
                     .join(StockCatalogItem, StockLot.catalog_item_id == StockCatalogItem.id)
                     .filter(StockLedger.action_type == "ISSUE"))
            if lab_id:
                query = query.filter(StockLedger.destination_lab_id == lab_id)
            rows = [[entry.created_at.isoformat(), entry.destination_lab.name if entry.destination_lab else "",
                     entry.lot.catalog_item.sku, entry.lot.catalog_item.name, entry.lot.lot_number,
                     abs(entry.qty_delta), entry.lot.catalog_item.unit, entry.issued_to or "",
                     entry.reference or "", entry.performed_by.username if entry.performed_by else ""]
                    for entry in query.order_by(StockLedger.created_at.desc()).all()]
            return headers, rows
        if kind == "expiry-waste":
            headers = ["Type", "Laboratory / Store", "SKU", "Item", "Lot", "Quantity", "Unit", "Expiry", "Reason", "Reference"]
            lot_query = (StockLot.query.join(StockCatalogItem, StockLot.catalog_item_id == StockCatalogItem.id)
                         .join(StockLocation, StockLot.location_id == StockLocation.id).filter(
                             StockLot.qty_on_hand > 0, StockLot.expiry_date.is_not(None),
                             StockLot.expiry_date <= today + timedelta(days=30)))
            if lab_id:
                lot_query = lot_query.filter(StockLocation.lab_id == lab_id)
            rows = []
            for lot in lot_query.order_by(StockLot.expiry_date).all():
                rows.append(["EXPIRED" if lot.expiry_date <= today else "NEAR EXPIRY",
                             lot.location.lab.name if lot.location.lab else "Central Store",
                             lot.catalog_item.sku, lot.catalog_item.name, lot.lot_number, lot.qty_on_hand,
                             lot.catalog_item.unit, lot.expiry_date.isoformat(), "", lot.delivery_note or ""])
            waste_query = (StockLedger.query.join(StockLot, StockLedger.lot_id == StockLot.id)
                           .join(StockCatalogItem, StockLot.catalog_item_id == StockCatalogItem.id)
                           .filter(StockLedger.action_type == "WASTE"))
            if lab_id:
                waste_query = waste_query.filter(StockLedger.destination_lab_id == lab_id)
            for entry in waste_query.order_by(StockLedger.created_at.desc()).all():
                rows.append(["WASTE", entry.destination_lab.name if entry.destination_lab else "Central Store",
                             entry.lot.catalog_item.sku, entry.lot.catalog_item.name, entry.lot.lot_number,
                             abs(entry.qty_delta), entry.lot.catalog_item.unit,
                             entry.lot.expiry_date.isoformat() if entry.lot.expiry_date else "",
                             entry.reason_code or "", entry.reference or ""])
            return headers, rows
        raise ValueError("Unknown stock report.")

    def stock_lacking_records(lab_id=None, term=""):
        today = date.today()
        settings_query = (LabStockSetting.query
                          .join(Lab, LabStockSetting.lab_id == Lab.id)
                          .join(StockCatalogItem, LabStockSetting.catalog_item_id == StockCatalogItem.id)
                          .filter(Lab.is_active.is_(True), StockCatalogItem.is_active.is_(True),
                                  LabStockSetting.min_stock_threshold > 0))
        if lab_id:
            settings_query = settings_query.filter(LabStockSetting.lab_id == lab_id)
        if term:
            settings_query = settings_query.filter(db.or_(
                StockCatalogItem.name.ilike(f"%{term}%"), StockCatalogItem.sku.ilike(f"%{term}%")))
        records = []
        for setting in settings_query.order_by(Lab.name, StockCatalogItem.name).all():
            quantity = lab_balance(setting.catalog_item_id, setting.lab_id)
            if quantity >= setting.min_stock_threshold:
                continue
            lots = (StockLot.query.join(StockLocation)
                    .filter(StockLot.catalog_item_id == setting.catalog_item_id,
                            StockLocation.lab_id == setting.lab_id,
                            StockLot.qty_on_hand > 0)
                    .order_by(case((StockLot.expiry_date.is_(None), 1), else_=0),
                              StockLot.expiry_date.asc(), StockLot.received_at.asc()).all())
            active_lots = [lot for lot in lots if lot.status == "ACTIVE" and
                           (lot.expiry_date is None or lot.expiry_date > today)]
            expiry_lots = [lot for lot in lots if lot.expiry_date]
            future_expiries = [lot.expiry_date for lot in expiry_lots if lot.expiry_date > today]
            nearest_expiry = min(future_expiries or [lot.expiry_date for lot in expiry_lots], default=None)
            days_to_expiry = (nearest_expiry - today).days if nearest_expiry else None
            is_expiring = any(lot.status == "ACTIVE" and lot.expiry_date and
                              today < lot.expiry_date <= today + timedelta(days=30) for lot in lots)
            is_expired = any(lot.expiry_date and lot.expiry_date <= today for lot in lots)
            is_out = quantity <= 0
            target = setting.par_level if setting.par_level > 0 else setting.min_stock_threshold
            location_lot = active_lots[0] if active_lots else (lots[0] if lots else None)
            records.append({
                "lab": setting.lab, "setting": setting, "item": setting.catalog_item,
                "quantity": quantity, "lots": lots, "location_lot": location_lot,
                "expiry": nearest_expiry, "days_to_expiry": days_to_expiry,
                "is_expiring": is_expiring, "is_expired": is_expired,
                "is_out": is_out,
                "critical": bool(setting.critical or is_out),
                "suggested": max(0, target - quantity),
            })
        return records

    # ----- Dashboard ---------------------------------------------------------
    @app.route("/")
    @login_required
    def index():
        if current_user.role == "stock_staff":
            return redirect(url_for("stock_dashboard"))
        if current_user.role == "admin" and not session.get("lab_id"):
            return redirect(url_for("lab_selection"))
        lab = get_current_lab()
        today = date.today()
        in_90_days = today.fromordinal(today.toordinal() + 90)
        in_30_days = today.fromordinal(today.toordinal() + 30)
        qty = Item.current_qty
        stock_status = Item.stock_status
        expiry_item = Item.category.in_(EXPIRY_CATEGORIES)
        not_expired = db.or_(
            ~expiry_item,
            Item.expiry_date.is_(None),
            Item.expiry_date >= today,
        )
        summary = db.session.query(
            func.count(Item.id),
            func.coalesce(func.sum(case((stock_status == "CRITICAL", 1), else_=0)), 0),
            func.coalesce(func.sum(case((stock_status == "REORDER", 1), else_=0)), 0),
            func.coalesce(func.sum(case((db.and_(stock_status == "OK", not_expired), 1), else_=0)), 0),
            func.coalesce(func.sum(case((db.and_(expiry_item, Item.expiry_date < today), 1), else_=0)), 0),
            func.coalesce(func.sum(case((db.and_(expiry_item, Item.expiry_date.between(today, in_90_days)), 1), else_=0)), 0),
            func.coalesce(func.sum(case((db.and_(Item.category == "Equipment", Item.service_due < today), 1), else_=0)), 0),
            func.coalesce(func.sum(case((db.and_(Item.category == "Equipment", Item.service_due.between(today, in_30_days)), 1), else_=0)), 0),
            func.coalesce(func.sum(qty * func.coalesce(Item.unit_value, 0.0)), 0.0),
        ).filter(Item.lab_id == lab.id, Item.is_archived.is_(False)).one()
        (total_lines, critical, reorder, ok, expired,
         near_expiry, service_overdue, service_due_30, total_value) = summary
        total_value = round(total_value, 2)
        archived_count = Item.query.filter_by(lab_id=lab.id, is_archived=True).count()
        stock_attention = total_lines - ok - expired
        cat_counts = dict(
            db.session.query(Item.category, func.count(Item.id))
            .filter(Item.lab_id == lab.id, Item.is_archived.is_(False)).group_by(Item.category).all()
        )
        cat_counts = {category: cat_counts.get(category, 0) for category in CATEGORIES}

        return render_template(
            "dashboard.html",
            total_lines=total_lines,
            critical=critical,
            reorder=reorder,
            ok=ok,
            near_expiry=near_expiry,
            expired=expired,
            service_due_30=service_due_30,
            service_overdue=service_overdue,
            total_value=total_value,
            archived_count=archived_count,
            stock_attention=stock_attention,
            total_records=total_lines + archived_count,
            cat_counts=cat_counts,
            categories=CATEGORIES,
        )

    @app.get("/stock/alerts")
    @role_required("stock_staff", "admin")
    def stock_alerts():
        data = stock_exceptions()
        lab = request.args.get("lab_id", type=int)
        kind = request.args.get("kind", "")
        query = request.args.get("q", "").strip().casefold()
        rows = [a for a in data["alerts"] if (lab is None or a["lab_id"] == lab)
                and (not kind or a["kind"] == kind)
                and (not query or any(query in (a[field] or "").casefold()
                                      for field in ("name", "code", "sku", "batch")))]
        page = max(1, request.args.get("page", 1, type=int))
        return render_template("stock_alerts.html", rows=rows[(page-1)*50:page*50], total=len(rows),
                               page=page, lab=lab, kind=kind, q=query, today=date.today(),
                               locations=data["labs"], labels=data["labels"])

    @app.route("/stock-dashboard")
    @role_required("admin", "stock_staff")
    def stock_dashboard():
        mark_expired_lots()
        db.session.commit()
        labs = Lab.query.filter_by(is_active=True).order_by(Lab.sort_order, Lab.name).all()
        today = date.today()
        month_start = today.replace(day=1)
        daily = request.args.get("period") == "month"
        if daily:
            try:
                since = datetime.strptime(request.args.get("month", ""), "%Y-%m").date()
            except ValueError:
                since = month_start
            since = min(since, month_start)
            until = (since + timedelta(days=32)).replace(day=1)
            dates = [since + timedelta(days=i) for i in range((until - since).days)]
            period_label = since.strftime("%B %Y")
        else:
            dates = []
            for offset in range(5, -1, -1):
                year, month = divmod(month_start.year * 12 + month_start.month - 1 - offset, 12)
                dates.append(date(year, month + 1, 1))
            since = dates[0]
            until = (month_start + timedelta(days=32)).replace(day=1)
            period_label = "the last six months"
        since_dt = datetime.combine(since, datetime.min.time())
        until_dt = datetime.combine(until, datetime.min.time())
        movement_window = (StockLedger.created_at >= since_dt, StockLedger.created_at < until_dt)
        selected_lab_id = request.args.get("lab_id", type=int)
        lab_ids = {lab.id for lab in labs}
        if selected_lab_id not in lab_ids:
            selected_lab_id = None
        units = [row[0] for row in db.session.query(StockCatalogItem.unit).filter(
            StockCatalogItem.is_active.is_(True)).distinct().order_by(StockCatalogItem.unit).all()]
        selected_unit = request.args.get("unit", "count")
        if selected_unit != "count" and selected_unit not in units:
            selected_unit = "count"
        exceptions = stock_exceptions()
        rows = [dict(lab=lab, total=exceptions["totals"][lab.id], counts=exceptions["counts"][lab.id])
                for lab in labs]
        central = exceptions["counts"][0]
        buckets = {day: {"label": day.day if daily else day.strftime("%b"), "received": 0.0, "issued": 0.0}
                   for day in dates}
        ledger = (StockLedger.query.join(StockLot, StockLedger.lot_id == StockLot.id)
                  .join(StockCatalogItem, StockLot.catalog_item_id == StockCatalogItem.id)
                  .filter(*movement_window))
        if selected_unit != "count":
            ledger = ledger.filter(StockCatalogItem.unit == selected_unit)
        if selected_lab_id:
            ledger = ledger.filter(StockLedger.destination_lab_id == selected_lab_id)
            received_actions, issued_actions = {"TRANSFER_IN"}, {"USE"}
        else:
            received_actions, issued_actions = {"RECEIVE"}, {"ISSUE"}
        for entry in ledger.all():
            day = entry.created_at.date()
            bucket = buckets[day if daily else day.replace(day=1)]
            if entry.action_type in received_actions:
                bucket["received"] += abs(entry.qty_delta) if selected_unit != "count" else 1
            if entry.action_type in issued_actions:
                bucket["issued"] += abs(entry.qty_delta) if selected_unit != "count" else 1
        trend = list(buckets.values())
        chart_max = max([entry["received"] for entry in trend] + [entry["issued"] for entry in trend] + [1])
        chart_max = max(5, ((int(chart_max) + 4) // 5) * 5)
        recent = (StockLedger.query.options(selectinload(StockLedger.lot).joinedload(StockLot.catalog_item),
                                            selectinload(StockLedger.lot).joinedload(StockLot.location).joinedload(StockLocation.lab),
                                            selectinload(StockLedger.performed_by), selectinload(StockLedger.destination_lab))
                  .order_by(StockLedger.created_at.desc(), StockLedger.id.desc()).limit(10).all())
        issue_rows = (db.session.query(StockLedger.destination_lab_id, db.func.count(StockLedger.id))
                      .filter(StockLedger.action_type == "ISSUE", *movement_window,
                              StockLedger.destination_lab_id.is_not(None))
                      .group_by(StockLedger.destination_lab_id).all())
        distribution_by_lab = dict(issue_rows)
        distribution = [{"lab": lab, "count": distribution_by_lab.get(lab.id, 0)} for lab in labs]
        issue_count = sum(distribution_by_lab.values())
        central_balances = (db.session.query(StockLot.catalog_item_id, db.func.sum(StockLot.qty_on_hand))
                            .join(StockLocation, StockLot.location_id == StockLocation.id)
                            .filter(StockLocation.lab_id.is_(None), StockLot.status == "ACTIVE",
                                    StockLot.qty_on_hand > 0,
                                    db.or_(StockLot.expiry_date.is_(None), StockLot.expiry_date > today))
                            .group_by(StockLot.catalog_item_id).all())
        available = sum(1 for _, quantity in central_balances if quantity > 0)
        return render_template(
            "stock_dashboard.html", lab_rows=rows, trend=trend,
            total_items=StockCatalogItem.query.filter_by(is_active=True).count(),
            summary=exceptions["summary"], labels=exceptions["labels"],
            total_expired=central["expired"], total_expiring=central["expiring"], total_out=central["out"],
            chart_max=chart_max, labs=labs, daily=daily, period_label=period_label,
            selected_month=since.isoformat()[:7], current_month=month_start.isoformat()[:7],
            selected_lab_id=selected_lab_id,
            units=units, selected_unit=selected_unit,
            recent=recent, distribution=distribution, issue_count=issue_count, available=available,
        )

    @app.route("/stock-report.csv")
    @role_required("admin", "stock_staff")
    def stock_report():
        lab_id = request.args.get("lab_id", type=int)
        query = (StockLot.query.join(StockCatalogItem, StockLot.catalog_item_id == StockCatalogItem.id)
                 .join(StockLocation, StockLot.location_id == StockLocation.id)
                 .filter(StockCatalogItem.is_active.is_(True), StockLot.qty_on_hand > 0))
        if lab_id and Lab.query.filter_by(id=lab_id, is_active=True).first():
            query = query.filter(StockLocation.lab_id == lab_id)
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(["Lab / Store", "SKU", "Item", "Category", "Lot", "Quantity", "Unit", "Status", "Expiry", "Storage location"])
        lots = query.order_by(StockLocation.lab_id, StockCatalogItem.name, StockLot.expiry_date).all()
        represented = set()
        for lot in lots:
            location = lot.location
            represented.add((lot.catalog_item_id, location.lab_id))
            writer.writerow([location.lab.name if location.lab else "Central Store", lot.catalog_item.sku,
                             lot.catalog_item.name, lot.catalog_item.category, lot.lot_number,
                             lot.qty_on_hand, lot.catalog_item.unit, lot.status,
                             lot.expiry_date.isoformat() if lot.expiry_date else "No expiry", location.name])
        settings_query = LabStockSetting.query.join(Lab, LabStockSetting.lab_id == Lab.id).filter(Lab.is_active.is_(True))
        if lab_id and Lab.query.filter_by(id=lab_id, is_active=True).first():
            settings_query = settings_query.filter(LabStockSetting.lab_id == lab_id)
        settings = settings_query.all()
        for setting in settings:
            key = (setting.catalog_item_id, setting.lab_id)
            if key not in represented:
                writer.writerow([setting.lab.name, setting.catalog_item.sku, setting.catalog_item.name,
                                 setting.catalog_item.category, "", 0, setting.catalog_item.unit,
                                 "OUT OF STOCK", "", "Lab Store"])
        log_audit("EXPORT", "StockLot", None)
        db.session.commit()
        return send_file(BytesIO(output.getvalue().encode("utf-8-sig")), mimetype="text/csv",
                         as_attachment=True, download_name="cross_lab_stock_report.csv")

    @app.route("/stock-movements.csv")
    @role_required("admin", "stock_staff")
    def stock_movement_report():
        lab_id = request.args.get("lab_id", type=int)
        query = (StockLedger.query.join(StockLot, StockLedger.lot_id == StockLot.id)
                 .join(StockCatalogItem, StockLot.catalog_item_id == StockCatalogItem.id)
                 .filter(StockLedger.created_at >= datetime.utcnow() - timedelta(days=365)))
        if lab_id and Lab.query.filter_by(id=lab_id, is_active=True).first():
            query = query.filter(StockLedger.destination_lab_id == lab_id)
        query = query.order_by(StockLedger.created_at.desc(), StockLedger.id.desc())
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(["Date", "Action", "Lab", "SKU", "Item", "Lot", "Qty Delta", "Unit", "Recipient", "Reference", "Reason", "Recorded By"])
        for entry in query.all():
            writer.writerow([entry.created_at.isoformat(), entry.action_type,
                             entry.destination_lab.name if entry.destination_lab else "Central Store",
                             entry.lot.catalog_item.sku, entry.lot.catalog_item.name,
                             entry.lot.lot_number, entry.qty_delta, entry.lot.catalog_item.unit,
                             entry.issued_to or "", entry.reference or "", entry.reason_code or "",
                             entry.performed_by.username if entry.performed_by else ""])
        log_audit("EXPORT", "StockLedger", None)
        db.session.commit()
        return send_file(BytesIO(output.getvalue().encode("utf-8-sig")), mimetype="text/csv",
                         as_attachment=True, download_name="cross_lab_stock_movements_12_months.csv")

    @app.route("/stock-report/<report_kind>.csv")
    @role_required("admin", "stock_staff")
    def stock_named_report(report_kind):
        if report_kind not in {"lacking", "distribution", "expiry-waste"}:
            abort(404)
        lab_id = request.args.get("lab_id", type=int)
        if lab_id and not Lab.query.filter_by(id=lab_id, is_active=True).first():
            lab_id = None
        headers, rows = stock_report_rows(report_kind, lab_id)
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)
        log_audit("EXPORT", "StockReport", None, after={"type": report_kind, "lab_id": lab_id})
        db.session.commit()
        return send_file(BytesIO(output.getvalue().encode("utf-8-sig")), mimetype="text/csv",
                         as_attachment=True, download_name=f"stock_{report_kind}_report.csv")

    @app.route("/stock-report/print/<report_kind>")
    @role_required("admin", "stock_staff")
    def stock_print_report(report_kind):
        titles = {"position": "Current Stock Position", "distribution": "Lab Distribution / Issue History",
                  "lacking": "Lacking Items / Requisition List", "expiry-waste": "Expiry / Wastage Report"}
        if report_kind not in titles:
            abort(404)
        lab_id = request.args.get("lab_id", type=int)
        if report_kind == "position":
            headers = ["Lab / Store", "SKU", "Item", "Lot", "Quantity", "Unit", "Status", "Expiry"]
            lots = (StockLot.query.join(StockCatalogItem, StockLot.catalog_item_id == StockCatalogItem.id)
                    .join(StockLocation, StockLot.location_id == StockLocation.id)
                    .filter(StockCatalogItem.is_active.is_(True), StockLot.qty_on_hand > 0))
            if lab_id and Lab.query.filter_by(id=lab_id, is_active=True).first():
                lots = lots.filter(StockLocation.lab_id == lab_id)
            rows = [[lot.location.lab.name if lot.location.lab else "Central Store", lot.catalog_item.sku,
                     lot.catalog_item.name, lot.lot_number, lot.qty_on_hand, lot.catalog_item.unit,
                     lot.status, lot.expiry_date.isoformat() if lot.expiry_date else "No expiry"]
                    for lot in lots.order_by(StockLocation.lab_id, StockCatalogItem.name).all()]
            represented = {(lot.catalog_item_id, lot.location.lab_id)
                           for lot in lots.order_by(StockLocation.lab_id, StockCatalogItem.name).all()}
            for setting in LabStockSetting.query.join(Lab, LabStockSetting.lab_id == Lab.id).filter(Lab.is_active.is_(True)).all():
                key = (setting.catalog_item_id, setting.lab_id)
                if key not in represented and (not lab_id or lab_id == setting.lab_id):
                    rows.append([setting.lab.name, setting.catalog_item.sku, setting.catalog_item.name,
                                 "", 0, setting.catalog_item.unit, "OUT OF STOCK", ""])
        else:
            headers, rows = stock_report_rows(report_kind, lab_id)
        return render_template("stock_print_report.html", title=titles[report_kind], headers=headers,
                               rows=rows, generated_at=datetime.now())

    @app.route("/stock-lacking")
    @role_required("admin", "stock_staff")
    def stock_lacking():
        mark_expired_lots()
        db.session.commit()
        labs = Lab.query.filter_by(is_active=True).order_by(Lab.sort_order, Lab.name).all()
        lab_id = request.args.get("lab_id", type=int)
        if lab_id not in {lab.id for lab in labs}:
            lab_id = None
        term = request.args.get("q", "").strip()
        alert_filter = request.args.get("alert", "below_min")
        if alert_filter not in {"below_min", "critical", "expiring", "expired", "out"}:
            alert_filter = "below_min"
        records = stock_lacking_records(lab_id=lab_id, term=term)
        total_lines = len(records)
        critical_count = sum(1 for row in records if row["critical"])
        expiring_count = sum(1 for row in records if row["is_expiring"])
        estimated_reorder = sum(row["suggested"] for row in records)
        if alert_filter == "critical":
            records = [row for row in records if row["critical"]]
        elif alert_filter == "out":
            records = [row for row in records if row["is_out"]]
        elif alert_filter == "expiring":
            records = [row for row in records if row["is_expiring"]]
        elif alert_filter == "expired":
            records = [row for row in records if row["is_expired"]]
        recent_issues = StockLedger.query.filter_by(action_type="ISSUE")
        if lab_id:
            recent_issues = recent_issues.filter_by(destination_lab_id=lab_id)
        recent_issues = recent_issues.order_by(StockLedger.created_at.desc()).limit(50).all()
        return render_template(
            "stock_lacking.html", labs=labs, lab_id=lab_id, term=term,
            alert_filter=alert_filter, rows=records, recent_issues=recent_issues,
            today=date.today(), total_lines=total_lines,
            critical_count=critical_count, expiring_count=expiring_count,
            estimated_reorder=estimated_reorder,
        )

    @app.route("/stock-inventory")
    @role_required("admin", "stock_staff")
    def stock_inventory():
        mark_expired_lots()
        db.session.commit()
        labs = Lab.query.filter_by(is_active=True).order_by(Lab.sort_order, Lab.name).all()
        raw_lab_id = request.args.get("lab_id", "")
        central = raw_lab_id == "store"
        lab_id = request.args.get("lab_id", type=int)
        if lab_id not in {lab.id for lab in labs}:
            lab_id = None
        if raw_lab_id and raw_lab_id != "store" and lab_id is None:
            central = False
        term = request.args.get("q", "").strip()
        status = request.args.get("status", "")
        if status not in {"all", "available", "low", "out", "expired", "expiring"}:
            status = "all"
        action = request.args.get("action", "")
        if action in {"returns", "count"}:
            lots_query = (StockLot.query.join(StockLocation).join(StockCatalogItem).options(
                selectinload(StockLot.catalog_item),
                selectinload(StockLot.location).joinedload(StockLocation.lab),
            ).filter(StockLot.qty_on_hand > 0))
            if lab_id:
                lots_query = lots_query.filter(StockLocation.lab_id == lab_id)
            elif central:
                lots_query = lots_query.filter(StockLocation.lab_id.is_(None))
            elif action == "returns":
                lots_query = lots_query.filter(StockLocation.lab_id.is_not(None))
            if action == "returns":
                lots_query = lots_query.filter(StockLot.status == "ACTIVE",
                                               db.or_(StockLot.expiry_date.is_(None), StockLot.expiry_date > date.today()))
            term = request.args.get("q", "").strip()
            if term:
                lots_query = lots_query.filter(db.or_(
                    StockLot.lot_number == term, StockCatalogItem.barcode == term,
                    StockCatalogItem.name.ilike(f"%{term}%"), StockCatalogItem.sku.ilike(f"%{term}%")))
            return render_template("stock_operations.html", labs=labs, lots=lots_query.order_by(
                StockCatalogItem.name, StockLot.expiry_date, StockLot.id).all(), selected_lab=lab_id,
                central=central, term=term, action=action)
        if action not in {"receive", "issue"}:
            action = ""
        catalog_query = StockCatalogItem.query.filter_by(is_active=True)
        if term:
            catalog_query = catalog_query.filter(db.or_(StockCatalogItem.name.ilike(f"%{term}%"),
                                                         StockCatalogItem.barcode == term,
                                                         StockCatalogItem.sku.ilike(f"%{term}%")))
        catalogs = catalog_query.order_by(StockCatalogItem.name).limit(1000).all()
        settings_by_item = {}
        for setting in LabStockSetting.query.all():
            settings_by_item.setdefault(setting.catalog_item_id, {})[setting.lab_id] = setting
        lots_by_item_lab = {}
        all_lots = (StockLot.query.join(StockLocation).filter(StockLot.qty_on_hand > 0)
                    .order_by(StockLot.expiry_date, StockLot.received_at).all())
        for lot in all_lots:
            key = (lot.catalog_item_id, lot.location.lab_id)
            lots_by_item_lab.setdefault(key, []).append(lot)
        rows = []
        for catalog in catalogs:
            lab_ids = {lab.id for lab in labs}
            if central:
                lab_ids = {None}
            elif lab_id:
                lab_ids = {lab_id}
            elif (catalog.id, None) in lots_by_item_lab:
                lab_ids.add(None)
            for scoped_lab_id in sorted(lab_ids, key=lambda value: value or 0):
                settings = settings_by_item.get(catalog.id, {})
                lots = lots_by_item_lab.get((catalog.id, scoped_lab_id), [])
                if scoped_lab_id not in settings and not lots and status != "out":
                    continue
                available_lots = [lot for lot in lots if lot.status == "ACTIVE" and
                                  (lot.expiry_date is None or lot.expiry_date > date.today())]
                qty = sum(lot.qty_on_hand for lot in available_lots)
                setting = settings.get(scoped_lab_id)
                threshold = setting.min_stock_threshold if setting else 0
                par_level = setting.par_level if setting else 0
                is_out = qty <= 0
                is_low = threshold > 0 and qty < threshold
                is_expired = any(lot.expiry_date and lot.expiry_date <= date.today() for lot in lots)
                is_expiring = any(lot.status == "ACTIVE" and lot.expiry_date and
                                  date.today() < lot.expiry_date <= date.today() + timedelta(days=30) for lot in lots)
                if status == "low" and not is_low:
                    continue
                if status == "available" and qty <= 0:
                    continue
                if status == "out" and not is_out:
                    continue
                if status == "expired" and not is_expired:
                    continue
                if status == "expiring" and not is_expiring:
                    continue
                rows.append({"item": catalog,
                             "lab": db.session.get(Lab, scoped_lab_id) if scoped_lab_id else None,
                             "quantity": qty, "threshold": threshold, "par_level": par_level,
                             "suggested": max(0, par_level - qty), "lots": lots,
                             "is_out": is_out, "is_low": is_low,
                             "is_expired": is_expired, "is_expiring": is_expiring})
        recent_issues = StockLedger.query.filter_by(action_type="ISSUE")
        if lab_id:
            recent_issues = recent_issues.filter_by(destination_lab_id=lab_id)
        recent_issues = (recent_issues.order_by(StockLedger.created_at.desc())
                         .limit(50).all())
        return render_template("stock_inventory.html", labs=labs, rows=rows, selected_lab="store" if central else lab_id,
                               central=central,
                               term=term, action=action, status=status, today=date.today(),
                               recent_issues=recent_issues)

    @app.route("/stock/receive", methods=["GET", "POST"])
    @role_required("admin", "stock_staff")
    def stock_receive():
        catalog = StockCatalogItem.query.filter_by(is_active=True).order_by(StockCatalogItem.name).all()
        locations = StockLocation.query.filter_by(lab_id=None, is_active=True).order_by(StockLocation.name).all()
        incoming_orders = PurchaseOrder.query.filter(PurchaseOrder.status.in_(("Ordered", "Partial"))).all()
        selected_order = next((o for o in incoming_orders if o.id == request.values.get("purchase_order_id", type=int)), None)
        selected_item_id = request.values.get("catalog_item_id", type=int)
        if selected_order and request.method == "GET":
            selected_item_id = selected_order.item_id
        if selected_item_id not in {item.id for item in catalog}:
            selected_item_id = None
        new_item_mode = False
        new_item_values = {}
        if request.method == "POST":
            try:
                if request.form.get("create_catalog_item") == "on":
                    new_item_mode = True
                    new_item_values = {
                        "name": (request.form.get("new_name") or "").strip(),
                        "sku": (request.form.get("new_sku") or "").strip(),
                        "barcode": (request.form.get("new_barcode") or "").strip(),
                        "manufacturer": (request.form.get("new_manufacturer") or "").strip(),
                        "description": (request.form.get("new_description") or "").strip(),
                        "pack_size": (request.form.get("new_pack_size") or "").strip(),
                        "category": (request.form.get("new_category") or "").strip(),
                        "unit": (request.form.get("new_unit") or "").strip(),
                        "source_url": (request.form.get("new_product_source") or "").strip(),
                    }
                    if request.form.get("verify_new_item") != "on":
                        raise ValueError("Review and confirm the product details before adding it to the catalog.")
                    if not new_item_values["name"] or not new_item_values["sku"] or not new_item_values["unit"]:
                        raise ValueError("Confirm the product name, SKU, and unit before receiving it.")
                    if new_item_values["category"] not in CATEGORIES:
                        raise ValueError("Choose a valid item category before receiving it.")
                    if (len(new_item_values["name"]) > 200 or len(new_item_values["sku"]) > 64 or
                            len(new_item_values["barcode"]) > 128 or
                            len(new_item_values["manufacturer"]) > 160 or
                            len(new_item_values["description"]) > 4000 or
                            len(new_item_values["pack_size"]) > 120 or len(new_item_values["unit"]) > 20 or
                            len(new_item_values["source_url"]) > 500):
                        raise ValueError("Keep product details within the allowed field lengths.")
                    duplicate = StockCatalogItem.query.filter(
                        db.or_(func.lower(StockCatalogItem.sku) == new_item_values["sku"].lower(),
                               db.and_(new_item_values["barcode"] != "",
                                       func.lower(StockCatalogItem.barcode) == new_item_values["barcode"].lower())),
                    ).first()
                    if duplicate:
                        if duplicate.is_active:
                            raise ValueError(f"{duplicate.name} ({duplicate.sku}) is already in the catalog. Select it from Item / SKU instead.")
                        raise ValueError(f"{duplicate.name} ({duplicate.sku}) is already registered but inactive. Ask an administrator to restore it before receiving stock.")
                    catalog_item = StockCatalogItem(
                        name=new_item_values["name"], sku=new_item_values["sku"],
                        barcode=new_item_values["barcode"] or None,
                        manufacturer=new_item_values["manufacturer"] or None,
                        description=new_item_values["description"] or None,
                        pack_size=new_item_values["pack_size"] or None,
                        product_source_url=new_item_values["source_url"] or None,
                        category=new_item_values["category"], unit=new_item_values["unit"],
                    )
                    db.session.add(catalog_item)
                    db.session.flush()
                else:
                    catalog_item = StockCatalogItem.query.filter_by(
                        id=request.form.get("catalog_item_id", type=int), is_active=True
                    ).first()
                    if catalog_item is None:
                        raise ValueError("Scan or select an active catalog item before receiving stock.")
                expiry_raw = (request.form.get("expiry_date") or "").strip()
                expiry = date.fromisoformat(expiry_raw) if expiry_raw else None
                lot = record_receipt(
                    catalog_item_id=catalog_item.id,
                    location_id=request.form.get("location_id", type=int),
                    lot_number=request.form.get("lot_number"), expiry_date=expiry,
                    quantity=request.form.get("quantity", type=float),
                    supplier=request.form.get("supplier"), delivery_note=request.form.get("delivery_note"),
                    actor_id=current_user.id,
                )
                order_id = request.form.get("purchase_order_id", "").strip()
                if order_id:
                    apply_receipt(order_id, lot)
                if new_item_mode:
                    log_audit("CREATE", "StockCatalogItem", catalog_item.id,
                              after={"sku": catalog_item.sku, "barcode": catalog_item.barcode,
                                     "source_url": catalog_item.product_source_url})
                log_audit("RECEIVE", "StockLot", lot.id)
                db.session.commit()
                flash("New item added to the catalog and delivery received." if new_item_mode else
                      "Delivery received and added to stock.", "success")
                return redirect(url_for("stock_inventory"))
            except (ValueError, TypeError) as exc:
                db.session.rollback()
                flash(str(exc) or "Check the delivery details.", "error")
            except SQLAlchemyError:
                db.session.rollback()
                flash("The catalog item or delivery could not be saved. Check for a duplicate code and try again.", "error")
        return render_template("stock_receive.html", catalog=catalog, locations=locations,
                               selected_item_id=selected_item_id, new_item_mode=new_item_mode,
                               new_item_values=new_item_values, categories=CATEGORIES,
                               incoming_orders=incoming_orders, selected_order=selected_order)

    @app.route("/api/stock/product-draft", methods=["POST"])
    @role_required("admin", "stock_staff")
    def stock_product_draft():
        from product_lookup import ProductPageLookupError, fetch_product_page_draft

        payload = request.get_json(silent=True) or {}
        source_url = (payload.get("url") or "").strip()
        code = (payload.get("code") or "").strip()
        try:
            product = fetch_product_page_draft(source_url, code=code)
        except ProductPageLookupError as exc:
            return {"found": False, "message": str(exc)}, 422
        return {"found": True, "product": product}

    @app.route("/stock/catalog/new", defaults={"catalog_item_id": None}, methods=["GET", "POST"])
    @app.route("/stock/catalog/<int:catalog_item_id>/edit", methods=["GET", "POST"])
    @role_required("admin")
    def stock_catalog_new(catalog_item_id):
        labs = Lab.query.filter_by(is_active=True).order_by(Lab.sort_order, Lab.name).all()
        catalog = (StockCatalogItem.query.filter_by(id=catalog_item_id, is_active=True).first_or_404()
                   if catalog_item_id else None)
        if request.method == "POST":
            sku = (request.form.get("sku") or "").strip()
            barcode = (request.form.get("barcode") or "").strip()
            manufacturer = (request.form.get("manufacturer") or "").strip()
            description = (request.form.get("description") or "").strip()
            pack_size = (request.form.get("pack_size") or "").strip()
            product_source_url = (request.form.get("product_source_url") or "").strip()
            name = (request.form.get("name") or "").strip()
            category = (request.form.get("category") or "").strip()
            unit = (request.form.get("unit") or "").strip()
            if not sku or not name or not category or not unit:
                flash("SKU, item name, category, and unit are required.", "error")
            elif (category not in CATEGORIES or len(sku) > 64 or len(unit) > 20 or len(barcode) > 128 or
                  len(manufacturer) > 160 or len(description) > 4000 or len(pack_size) > 120 or
                  len(product_source_url) > 500):
                flash("Choose a valid category and keep SKU, barcode, manufacturer, and unit within their length limits.", "error")
            elif StockCatalogItem.query.filter(func.lower(StockCatalogItem.sku) == sku.lower(),
                                               StockCatalogItem.id != (catalog.id if catalog else -1)).first():
                flash("That SKU already exists.", "error")
            elif barcode and StockCatalogItem.query.filter(
                    func.lower(StockCatalogItem.barcode) == barcode.lower(),
                    StockCatalogItem.id != (catalog.id if catalog else -1)).first():
                flash("That barcode is already assigned to another catalog item.", "error")
            else:
                if catalog is None:
                    catalog = StockCatalogItem(sku=sku, barcode=barcode or None,
                                               manufacturer=manufacturer or None, name=name,
                                               description=description or None, pack_size=pack_size or None,
                                               product_source_url=product_source_url or None,
                                               category=category, unit=unit)
                    db.session.add(catalog)
                    db.session.flush()
                else:
                    catalog.sku, catalog.name = sku, name
                    catalog.category, catalog.unit = category, unit
                    catalog.barcode = barcode or None
                    catalog.manufacturer = manufacturer or None
                    catalog.description = description or None
                    catalog.pack_size = pack_size or None
                    catalog.product_source_url = product_source_url or None
                try:
                    for lab in labs:
                        minimum = float(request.form.get(f"min_{lab.id}") or 0)
                        par = float(request.form.get(f"par_{lab.id}") or 0)
                        if minimum < 0 or par < 0:
                            raise ValueError("Lab stock thresholds cannot be negative.")
                        setting = LabStockSetting.query.filter_by(lab_id=lab.id, catalog_item_id=catalog.id).first()
                        if setting is None:
                            setting = LabStockSetting(lab_id=lab.id, catalog_item_id=catalog.id)
                            db.session.add(setting)
                        setting.min_stock_threshold, setting.par_level = minimum, par
                        setting.critical = request.form.get(f"critical_{lab.id}") == "on"
                    log_audit("UPDATE" if catalog_item_id else "CREATE", "StockCatalogItem", catalog.id)
                    db.session.commit()
                    flash("Catalog item saved.", "success")
                    return redirect(url_for("stock_inventory"))
                except (ValueError, TypeError) as exc:
                    db.session.rollback()
                    flash(str(exc), "error")
        settings = {setting.lab_id: setting for setting in catalog.lab_settings} if catalog else {}
        return render_template("stock_catalog_form.html", labs=labs, categories=CATEGORIES,
                               catalog=catalog, settings=settings)

    @app.route("/stock/issue", methods=["GET", "POST"])
    @role_required("admin", "stock_staff")
    def stock_issue():
        catalog = StockCatalogItem.query.filter_by(is_active=True).order_by(StockCatalogItem.name).all()
        labs = Lab.query.filter_by(is_active=True).filter(Lab.code != "radiology").order_by(Lab.sort_order, Lab.name).all()
        selected_item_id = request.values.get("catalog_item_id", type=int)
        if selected_item_id not in {item.id for item in catalog}:
            selected_item_id = None
        selected_lab_id = request.values.get("destination_lab_id", type=int)
        if selected_lab_id not in {lab.id for lab in labs}:
            selected_lab_id = None
        requested_quantity = request.values.get("quantity", type=float)
        if requested_quantity is not None and requested_quantity <= 0:
            requested_quantity = None
        if request.method == "POST":
            try:
                technician = User.query.filter_by(id=request.form.get("technician_id", type=int),
                                                  role="technician", is_active=True).first()
                if not technician or not selected_item_id or not selected_lab_id:
                    raise ValueError("Select a product, laboratory and receiving technician.")
                amount = positive_number("quantity", 6)
                supply = SupplyRequest(item_id=selected_item_id, lab_id=selected_lab_id, requester=technician,
                                       quantity=amount, sent=amount, stage="Awaiting receipt")
                db.session.add(supply)
                issue_rows = issue_fefo(supply=supply, quantity=amount, reference=request.form.get("reference"),
                                        actor_id=current_user.id)
                db.session.add(RequestEvent(supply=supply, user_id=current_user.id,
                                            note=f"Direct issue {issue_rows[0].reference} awaiting receipt"))
                db.session.flush()
                for entry in issue_rows:
                    log_audit("STOCK_ISSUE", "StockLedger", entry.id,
                              after={"lot_id": entry.lot_id, "qty_delta": entry.qty_delta})
                db.session.commit()
                flash(f"REQ-{supply.id} dispatched. Awaiting technician approval.", "success")
                return redirect(url_for("ops.requests", stage="open"))
            except (StockOperationError, ValueError, TypeError) as exc:
                db.session.rollback()
                flash(str(exc) or "Check the issue details.", "error")
            except SQLAlchemyError:
                db.session.rollback()
                flash("The stock issue could not be saved safely. Refresh and try again.", "error")
        technicians = User.query.filter_by(role="technician", is_active=True).order_by(User.username).all()
        return render_template("stock_issue.html", catalog=catalog, labs=labs, technicians=technicians,
                               selected_item_id=selected_item_id, selected_lab_id=selected_lab_id,
                               requested_quantity=requested_quantity)

    @app.route("/api/stock/lookup-code")
    @role_required("admin", "stock_staff")
    def stock_code_lookup():
        code = (request.args.get("code") or "").strip()
        if not code or len(code) > 256:
            return {"found": False, "message": "Scan or enter a barcode, QR value, or SKU."}, 400
        catalog = StockCatalogItem.query.filter(
            StockCatalogItem.is_active.is_(True),
            db.or_(func.lower(StockCatalogItem.barcode) == code.lower(),
                   func.lower(StockCatalogItem.sku) == code.lower()),
        ).first()
        if catalog is None:
            return {"found": False,
                    "message": "No catalog item matches that code. Check the item barcode or select it manually."}, 404
        return {"found": True, "id": catalog.id, "sku": catalog.sku,
                "barcode": catalog.barcode, "name": catalog.name, "unit": catalog.unit}

    @app.route("/api/stock/<int:catalog_item_id>/availability")
    @role_required("admin", "stock_staff")
    def stock_availability(catalog_item_id):
        from stock_services import active_lots_query
        catalog = StockCatalogItem.query.filter_by(id=catalog_item_id, is_active=True).first_or_404()
        lots = (active_lots_query(catalog.id, None)
                .filter(StockLocation.lab_id.is_(None), StockLocation.is_active.is_(True))
                .order_by(case((StockLot.expiry_date.is_(None), 1), else_=0),
                          StockLot.expiry_date.asc(), StockLot.received_at.asc(), StockLot.id.asc()).all())
        return {
            "sku": catalog.sku,
            "unit": catalog.unit,
            "available": sum(lot.qty_on_hand for lot in lots),
            "lots": [{"lot": lot.lot_number, "quantity": lot.qty_on_hand,
                      "expiry": lot.expiry_date.isoformat() if lot.expiry_date else "No expiry",
                      "location": lot.location.name} for lot in lots],
        }

    @app.route("/stock/lots/<int:lot_id>/action", methods=["POST"])
    @role_required("admin", "stock_staff")
    def stock_lot_action(lot_id):
        action = request.form.get("action", "")
        reason = request.form.get("reason_code", "").strip()
        quantity = request.form.get("quantity", type=float)
        if action == "ADJUST" and not reason and quantity is not None:
            reason = "COUNT_GAIN" if quantity > 0 else "COUNT_LOSS"
        allowed_reasons = {"EXPIRED", "DAMAGED", "CONTAMINATED", "RECALLED", "OTHER",
                           "COUNT_GAIN", "COUNT_LOSS", "DATA_CORRECTION"}
        if action in {"WASTE", "ADJUST"} and reason not in allowed_reasons:
            flash("Choose a valid reason for the stock change.", "error")
            return redirect(request.referrer or url_for("stock_inventory"))
        try:
            lot = change_lab_lot(
                lot_id=lot_id, action=action,
                quantity=quantity, actor_id=current_user.id,
                reason_code=reason or None, reference=request.form.get("reference"),
                expected_qty=request.form.get("expected_qty") or None,
            )
            log_audit(f"STOCK_{action}", "StockLedger", lot.id)
            db.session.commit()
            flash(f"{action.title()} recorded for lot {lot.lot_number}.", "success")
        except (StockOperationError, ValueError, TypeError) as exc:
            db.session.rollback()
            flash(str(exc) or "Check the stock action details.", "error")
        return redirect(request.referrer or url_for("stock_inventory"))

    @app.route("/stock/history")
    @role_required("admin", "stock_staff")
    def stock_history():
        actions = ["RECEIVE", "ISSUE", "TRANSFER_IN", "TRANSFER_OUT", "USE", "RETURN", "ADJUST", "WASTE"]
        action = request.args.get("action", "").upper()
        if action not in actions:
            action = ""
        query = StockLedger.query.options(
            selectinload(StockLedger.lot).joinedload(StockLot.catalog_item),
            selectinload(StockLedger.lot).joinedload(StockLot.location).joinedload(StockLocation.lab),
            selectinload(StockLedger.performed_by), selectinload(StockLedger.destination_lab),
        )
        if action:
            query = query.filter(StockLedger.action_type == action)
        history = query.order_by(StockLedger.created_at.desc(), StockLedger.id.desc()).paginate(
            page=max(request.args.get("page", 1, type=int), 1), per_page=50, error_out=False)
        return render_template("stock_history.html", history=history, actions=actions, action=action)

    @app.route("/stock/suppliers")
    @role_required("admin", "stock_staff")
    def stock_suppliers():
        suppliers = (db.session.query(StockLot.supplier, db.func.count(StockLot.id), db.func.max(StockLot.received_at))
                     .filter(StockLot.supplier.is_not(None), StockLot.supplier != "")
                     .group_by(StockLot.supplier).order_by(StockLot.supplier).all())
        return render_template("stock_suppliers.html", suppliers=suppliers)

    @app.route("/expiry")
    @login_required
    def expiry_items():
        today = date.today()
        in_90_days = today + timedelta(days=90)
        status = request.args.get("status", "expired")
        if status not in {"expired", "expiring"}:
            status = "expired"

        query = Item.query.filter(
            Item.lab_id == get_current_lab().id,
            Item.category.in_(EXPIRY_CATEGORIES),
            Item.is_archived.is_(False),
            Item.expiry_date.is_not(None),
        )
        if status == "expired":
            query = query.filter(Item.expiry_date < today)
        else:
            query = query.filter(Item.expiry_date >= today, Item.expiry_date <= in_90_days)

        page_obj = query.order_by(Item.expiry_date, Item.name).paginate(
            page=max(request.args.get("page", 1, type=int), 1),
            per_page=50,
            error_out=False,
        )
        counts_query = Item.query.filter(
            Item.lab_id == get_current_lab().id,
            Item.category.in_(EXPIRY_CATEGORIES),
            Item.is_archived.is_(False),
            Item.expiry_date.is_not(None),
        )
        counts = {
            "expired": counts_query.filter(Item.expiry_date < today).count(),
            "expiring": counts_query.filter(
                Item.expiry_date >= today, Item.expiry_date <= in_90_days
            ).count(),
        }
        return render_template(
            "expiry_items.html", page_obj=page_obj, status=status,
            counts=counts, today=today,
        )

    @app.route("/stock-review")
    @login_required
    def stock_review():
        lab_id = get_current_lab().id
        query = Item.query.filter(
            Item.lab_id == lab_id,
            Item.is_archived.is_(False),
            Item.stock_status.in_(("CRITICAL", "REORDER")),
        )
        page_obj = query.order_by(Item.category, Item.name).paginate(
            page=max(request.args.get("page", 1, type=int), 1),
            per_page=50,
            error_out=False,
        )
        counts = {
            "critical": query.filter(Item.stock_status == "CRITICAL").count(),
            "reorder": query.filter(Item.stock_status == "REORDER").count(),
        }
        return render_template("stock_review.html", page_obj=page_obj, counts=counts)

    @app.route("/service-schedule")
    @login_required
    def service_schedule():
        lab_id = get_current_lab().id
        today = date.today()
        in_30_days = today + timedelta(days=30)
        status = request.args.get("status", "all")
        if status not in {"all", "overdue", "due_soon", "upcoming"}:
            status = "all"
        query = Item.query.filter(
            Item.lab_id == lab_id,
            Item.category == "Equipment",
            Item.is_archived.is_(False),
            Item.service_due.is_not(None),
        )
        if status == "overdue":
            query = query.filter(Item.service_due < today)
        elif status == "due_soon":
            query = query.filter(Item.service_due >= today, Item.service_due <= in_30_days)
        elif status == "upcoming":
            query = query.filter(Item.service_due > in_30_days)

        page_obj = query.order_by(Item.service_due, Item.name).paginate(
            page=max(request.args.get("page", 1, type=int), 1),
            per_page=50,
            error_out=False,
        )
        counts_query = Item.query.filter(
            Item.lab_id == lab_id,
            Item.category == "Equipment", Item.is_archived.is_(False), Item.service_due.is_not(None)
        )
        counts = {
            "all": counts_query.count(),
            "overdue": counts_query.filter(Item.service_due < today).count(),
            "due_soon": counts_query.filter(Item.service_due >= today, Item.service_due <= in_30_days).count(),
            "upcoming": counts_query.filter(Item.service_due > in_30_days).count(),
        }
        return render_template("service_schedule.html", page_obj=page_obj,
                               status=status, counts=counts, today=today)

    # ----- Section -----------------------------------------------------------
    @app.route("/section/<category>")
    @login_required
    def section(category):
        if category not in CATEGORIES:
            flash("Unknown category.", "error")
            return redirect(url_for("index"))

        show = request.args.get("show", "active")
        uses_expiry_tabs = category in EXPIRY_CATEGORIES
        valid_show_values = {"active", "expired", "expiring", "out", "all"} if uses_expiry_tabs else {"active", "low", "out", "all"}
        if show not in valid_show_values:
            show = "active"
        area_id = request.args.get("area", type=int)
        q = request.args.get("q", "").strip()

        query = (Item.query.options(selectinload(Item.area), selectinload(Item.transactions))
                 .filter_by(category=category, is_archived=False,
                 lab_id=get_current_lab().id))

        if area_id:
            query = query.filter_by(area_id=area_id)

        if q:
            like = f"%{q}%"
            query = query.filter(db.or_(
                Item.name.ilike(like),
                Item.inventory_id.ilike(like),
                Item.lot_serial.ilike(like),
                Item.location.ilike(like),
            ))

        qty = Item.current_qty
        today = date.today()
        ninety_days = today + timedelta(days=90)

        if uses_expiry_tabs:
            if show == "active":
                query = query.filter(qty > 0)
            elif show == "expired":
                query = query.filter(Item.expiry_date.is_not(None), Item.expiry_date < today)
            elif show == "expiring":
                query = query.filter(
                    Item.expiry_date.is_not(None),
                    Item.expiry_date >= today,
                    Item.expiry_date <= ninety_days,
                )
            elif show == "out":
                query = query.filter(qty <= 0)
        else:
            if show == "active":
                query = query.filter(qty > 0)
            elif show == "low":
                query = query.filter(qty > 0, Item.stock_status.in_(("CRITICAL", "REORDER")))
            elif show == "out":
                query = query.filter(qty <= 0)

        if uses_expiry_tabs:
            counts_row = db.session.query(
                func.count(Item.id),
                func.coalesce(func.sum(case((qty > 0, 1), else_=0)), 0),
                func.coalesce(func.sum(case((db.and_(Item.expiry_date.is_not(None), Item.expiry_date < today), 1), else_=0)), 0),
                func.coalesce(func.sum(case((db.and_(Item.expiry_date.is_not(None), Item.expiry_date >= today, Item.expiry_date <= ninety_days), 1), else_=0)), 0),
                func.coalesce(func.sum(case((qty <= 0, 1), else_=0)), 0),
            ).filter(Item.category == category, Item.is_archived.is_(False)).one()
            counts = {"all": counts_row[0], "active": counts_row[1],
                      "expired": counts_row[2], "expiring": counts_row[3], "out": counts_row[4]}
        else:
            counts_row = db.session.query(
                func.count(Item.id),
                func.coalesce(func.sum(case((qty > 0, 1), else_=0)), 0),
                func.coalesce(func.sum(case((db.and_(qty > 0, Item.stock_status.in_(("CRITICAL", "REORDER"))), 1), else_=0)), 0),
                func.coalesce(func.sum(case((qty <= 0, 1), else_=0)), 0),
            ).filter(Item.category == category, Item.is_archived.is_(False)).one()
            counts = {"all": counts_row[0], "active": counts_row[1],
                      "low": counts_row[2], "out": counts_row[3]}
        page_obj = query.order_by(Item.name).paginate(
            page=max(request.args.get("page", 1, type=int), 1),
            per_page=50, error_out=False,
        )

        areas = (Area.query.filter_by(is_active=True)
             .order_by(Area.sort_order).all())

        return render_template(
            "section.html",
            category=category,
            items=page_obj.items,
            page_obj=page_obj,
            show=show,
            area_id=area_id,
            q=q,
            counts=counts,
            areas=areas,
        )

    @app.route("/sds")
    @login_required
    def sds_library():
        q = request.args.get("q", "").strip()
        status = request.args.get("status", "all")
        if status not in {"all", "available", "missing"}:
            status = "all"
        lab_id = get_current_lab().id
        query = (Item.query.options(defer(Item.sds_file_data))
                 .filter(Item.lab_id == lab_id, Item.category.in_(EXPIRY_CATEGORIES), Item.is_archived.is_(False)))
        has_sds = db.or_(Item.sds_file_name.is_not(None), Item.sds_url.is_not(None))
        if status == "available":
            query = query.filter(has_sds)
        elif status == "missing":
            query = query.filter(~has_sds)
        if q:
            like = f"%{q}%"
            query = query.filter(db.or_(Item.name.ilike(like), Item.inventory_id.ilike(like), Item.manufacturer.ilike(like)))
        items = query.order_by(Item.name).all()
        counts = {
            "all": Item.query.filter(Item.lab_id == lab_id, Item.category.in_(EXPIRY_CATEGORIES), Item.is_archived.is_(False)).count(),
            "available": Item.query.filter(Item.lab_id == lab_id, Item.category.in_(EXPIRY_CATEGORIES), Item.is_archived.is_(False), has_sds).count(),
            "missing": Item.query.filter(Item.lab_id == lab_id, Item.category.in_(EXPIRY_CATEGORIES), Item.is_archived.is_(False), ~has_sds).count(),
        }
        return render_template("sds_library.html", items=items, q=q, status=status, counts=counts)

    @app.route("/sds/<int:item_id>")
    @login_required
    def sds_view(item_id):
        item = Item.query.filter(Item.id == item_id, Item.lab_id == get_current_lab().id,
                                 Item.category.in_(EXPIRY_CATEGORIES)).first_or_404()
        return render_template("sds_view.html", item=item)

    @app.route("/sds/<int:item_id>/document")
    @login_required
    def sds_document(item_id):
        item = Item.query.filter(Item.id == item_id, Item.lab_id == get_current_lab().id,
                                 Item.category.in_(EXPIRY_CATEGORIES)).first_or_404()
        if not item.sds_file_data:
            abort(404)
        return send_file(BytesIO(item.sds_file_data), mimetype="application/pdf",
                         as_attachment=False, download_name=item.sds_file_name or "safety-data-sheet.pdf")

    # ----- Add Item ----------------------------------------------------------
    @app.route("/item/new/<category>", methods=["GET", "POST"])
    @role_required("admin")
    def item_new(category):
        lab = get_current_lab()
        if category not in CATEGORIES:
            abort(404)

        form = ItemForm()
        form.category.data = category
        form.area_id.choices = [(0, "—")] + [
            (a.id, a.name) for a in Area.query.filter_by(lab_id=lab.id, is_active=True)
            .order_by(Area.sort_order).all()
        ]

        if form.validate_on_submit():
            area_id = form.area_id.data or None
            duplicate = find_duplicate_item(form.name.data, category, area_id, lab.id)
            if duplicate:
                flash(f"{duplicate.name} already exists in this area and was not recorded again.", "warning")
                return redirect(url_for("item_detail", item_id=duplicate.id))

            item = Item()
            item.lab_id = lab.id
            item.category = category
            item.inventory_id = (form.inventory_id.data or "").strip() \
                                or next_inventory_id(category, get_current_lab().id)
            item.name = form.name.data.strip()
            item.area_id = area_id
            item.manufacturer = form.manufacturer.data
            item.sds_url = form.sds_url.data or None
            item.sds_revision_date = form.sds_revision_date.data
            item.sds_brief = form.sds_brief.data.strip() if form.sds_brief.data else None
            item.sds_reviewed = bool(form.sds_reviewed.data)
            uploaded_sds = form.sds_file.data
            if uploaded_sds:
                pdf_data = uploaded_sds.read()
                if not pdf_data.startswith(b"%PDF-"):
                    form.sds_file.errors.append("The uploaded file is not a valid PDF document.")
                    return render_template("item_form.html", form=form, category=category, item=None)
                if len(pdf_data) > MAX_SDS_FILE_BYTES:
                    form.sds_file.errors.append("SDS PDFs must be 10 MB or smaller.")
                    return render_template("item_form.html", form=form, category=category, item=None)
                item.sds_file_name = (secure_filename(uploaded_sds.filename) or "safety-data-sheet.pdf")[:255]
                item.sds_file_data = pdf_data
            item.lot_serial = form.lot_serial.data
            item.opening_qty = form.opening_qty.data or 0.0
            item.unit = form.unit.data
            item.location = form.location.data
            item.received_date = form.received_date.data
            item.expiry_date = form.expiry_date.data if category in EXPIRY_CATEGORIES else None
            item.min_level = form.min_level.data or 0.0
            item.reorder_level = form.reorder_level.data or 0.0
            item.critical = bool(form.critical.data)
            item.condition_status = form.condition_status.data
            item.service_due = form.service_due.data
            item.unit_value = form.unit_value.data or 0.0
            item.responsible = form.responsible.data
            item.notes = form.notes.data
            item.is_archived = item.opening_qty <= 0
            item.created_by_id = current_user.id

            db.session.add(item)
            db.session.flush()

            log_audit("CREATE", "Item", item.id, after=item_snapshot(item))
            db.session.commit()

            flash(f"Item {item.inventory_id} created.", "success")
            return redirect(url_for("item_detail", item_id=item.id))

        return render_template("item_form.html", form=form,
                               category=category, item=None)

    # ----- Edit Item ---------------------------------------------------------
    @app.route("/item/<int:item_id>/edit", methods=["GET", "POST"])
    @role_required("admin")
    def item_edit(item_id):
        item = Item.query.filter_by(id=item_id, lab_id=get_current_lab().id).first_or_404()
        form = ItemForm(obj=item)
        form.category.data = item.category
        if request.method == "GET":
            form.current_qty.data = item.current_qty
        form.area_id.choices = [(0, "—")] + [
            (a.id, a.name) for a in Area.query.filter_by(lab_id=item.lab_id, is_active=True)
            .order_by(Area.sort_order).all()
        ]
        if item.area and not item.area.is_active:
            form.area_id.choices.append((item.area.id, item.area.name))
        form.location.choices = [("", "—")] + [(loc, loc) for loc in LOCATIONS]
        if item.location and item.location not in LOCATIONS:
            form.location.choices.append((item.location, item.location))

        if form.validate_on_submit():
            duplicate = find_duplicate_item(
                form.name.data, item.category, form.area_id.data or None,
                item.lab_id, exclude_item_id=item.id,
            )
            if duplicate:
                flash(f"{duplicate.name} already exists in this area and was not duplicated.", "warning")
                return redirect(url_for("item_detail", item_id=duplicate.id))

            target_qty = form.current_qty.data
            if target_qty is None:
                flash("Enter the current quantity.", "error")
                return render_template("item_form.html", form=form,
                                       category=item.category, item=item)
            previous_qty = item.current_qty
            if item.lot_balance is not None and (target_qty != previous_qty or form.unit.data != item.unit):
                flash("This item is managed by stock lots. Use the stock ledger for corrections.", "warning")
                return redirect(url_for("item_detail", item_id=item.id))
            previous_unit = item.unit
            before = item_snapshot(item)
            item.inventory_id = (form.inventory_id.data or "").strip() or item.inventory_id
            item.name = form.name.data.strip()
            item.area_id = form.area_id.data or None
            item.manufacturer = form.manufacturer.data
            item.sds_url = form.sds_url.data or None
            item.sds_revision_date = form.sds_revision_date.data
            item.sds_brief = form.sds_brief.data.strip() if form.sds_brief.data else None
            item.sds_reviewed = bool(form.sds_reviewed.data)
            uploaded_sds = form.sds_file.data
            if uploaded_sds:
                pdf_data = uploaded_sds.read()
                if not pdf_data.startswith(b"%PDF-"):
                    form.sds_file.errors.append("The uploaded file is not a valid PDF document.")
                    return render_template("item_form.html", form=form, category=item.category, item=item)
                if len(pdf_data) > MAX_SDS_FILE_BYTES:
                    form.sds_file.errors.append("SDS PDFs must be 10 MB or smaller.")
                    return render_template("item_form.html", form=form, category=item.category, item=item)
                item.sds_file_name = (secure_filename(uploaded_sds.filename) or "safety-data-sheet.pdf")[:255]
                item.sds_file_data = pdf_data
            item.lot_serial = form.lot_serial.data
            item.unit = form.unit.data
            item.location = form.location.data
            item.received_date = form.received_date.data
            if item.category in EXPIRY_CATEGORIES:
                item.expiry_date = form.expiry_date.data
            item.min_level = form.min_level.data or 0.0
            item.reorder_level = form.reorder_level.data or 0.0
            item.critical = bool(form.critical.data)
            item.condition_status = form.condition_status.data
            item.service_due = form.service_due.data
            item.unit_value = form.unit_value.data or 0.0
            item.responsible = form.responsible.data
            item.notes = form.notes.data

            quantity_change = target_qty - previous_qty
            if quantity_change:
                transaction = Transaction(
                    item_id=item.id,
                    trans_date=date.today(),
                    trans_type="ADJUSTMENT IN" if quantity_change > 0 else "ADJUSTMENT OUT",
                    qty_in=max(quantity_change, 0),
                    qty_out=max(-quantity_change, 0),
                    unit=previous_unit,
                    reference_notes="Current quantity set from item edit.",
                    user_id=current_user.id,
                )
                db.session.add(transaction)
                db.session.flush()
                log_audit("CREATE", "Transaction", transaction.id)

            sync_archive_status(item)
            log_audit("UPDATE", "Item", item.id, before=before, after=item_snapshot(item))
            db.session.commit()

            flash("Item updated.", "success")
            return redirect(url_for("item_detail", item_id=item.id))

        return render_template("item_form.html", form=form,
                               category=item.category, item=item)

    # ----- Item detail -------------------------------------------------------
    @app.route("/item/<int:item_id>")
    @login_required
    def item_detail(item_id):
        item = Item.query.filter_by(id=item_id, lab_id=get_current_lab().id).first_or_404()
        tx_form = TransactionForm()
        tx_form.unit.data = item.unit
        areas = (Area.query.filter_by(lab_id=item.lab_id, is_active=True)
             .order_by(Area.sort_order).all())
        return render_template("item_detail.html", item=item,
                       tx_form=tx_form, areas=areas,
                       locations=LOCATIONS, today=date.today().isoformat())

    # ----- Log transaction ---------------------------------------------------
    @app.route("/item/<int:item_id>/transaction", methods=["POST"])
    @role_required("admin", "technician")
    def item_transaction(item_id):
        item = Item.query.filter_by(id=item_id, lab_id=get_current_lab().id).with_for_update().first_or_404()
        if item.lot_balance is not None:
            flash("Record movements against the linked stock lot.", "warning")
            return redirect(url_for("ops.balances"))
        form = TransactionForm()

        if not form.validate_on_submit():
            flash("Please check the form values.", "error")
            return redirect(url_for("item_detail", item_id=item.id))

        if current_user.role == "stock_staff":
            if form.trans_type.data not in {"RECEIVE", "ISSUE / USE"}:
                abort(403)
            if not (form.trans_ref.data or "").strip():
                flash("Enter a delivery or receiving lab reference.", "error")
                return redirect(url_for("item_detail", item_id=item.id))
            if form.trans_type.data == "ISSUE / USE" and item.expiry_status == "EXPIRED":
                flash("Expired stock cannot be issued. Quarantine it and contact the laboratory.", "error")
                return redirect(url_for("item_detail", item_id=item.id))

        qty_in = form.qty_in.data or 0.0
        qty_out = form.qty_out.data or 0.0
        if form.trans_type.data == "ADJUSTMENT OUT" and qty_in > 0 and qty_out == 0:
            qty_out, qty_in = qty_in, 0.0
        inflow_types = {"RECEIVE", "TRANSFER IN", "RETURN", "RELEASE", "ADJUSTMENT IN"}
        outflow_types = {"ISSUE / USE", "TRANSFER OUT", "QUARANTINE", "DISPOSE", "ADJUSTMENT OUT"}

        expected = "in" if form.trans_type.data in inflow_types else "out"
        if (expected == "in" and (qty_in <= 0 or qty_out != 0)) or \
                (expected == "out" and (qty_out <= 0 or qty_in != 0)):
            flash("Enter a positive quantity in the matching Qty In or Qty Out field only.", "error")
            return redirect(url_for("item_detail", item_id=item.id))

        if qty_out > item.current_qty:
            flash(f"Insufficient stock. Only {item.current_qty:g} {item.unit} is available.", "error")
            return redirect(url_for("item_detail", item_id=item.id))

        if form.unit.data and form.unit.data != item.unit:
            flash(f"This item is measured in {item.unit}. Use that unit for the movement.", "error")
            return redirect(url_for("item_detail", item_id=item.id))

        reference_notes = (form.reference_notes.data or "").strip()
        if form.trans_type.data.startswith("ADJUSTMENT") and not reference_notes:
            reference_notes = "Quick stock adjustment."

        tx = Transaction(
            item_id=item.id,
            trans_date=form.trans_date.data or date.today(),
            trans_type=form.trans_type.data,
            qty_in=qty_in,
            qty_out=qty_out,
            unit=form.unit.data or item.unit,
            from_location=form.from_location.data,
            to_location=form.to_location.data,
            trans_ref=form.trans_ref.data,
            reference_notes=reference_notes,
            user_id=current_user.id,
        )
        db.session.add(tx)
        db.session.flush()
        log_audit("CREATE", "Transaction", tx.id)
        sync_archive_status(item)
        db.session.commit()

        flash(f"Movement recorded for {item.inventory_id}.", "success")
        return redirect(url_for("item_detail", item_id=item.id))

    @app.route("/item/<int:item_id>/relocate", methods=["POST"])
    @role_required("admin", "technician")
    def item_relocate(item_id):
        item = Item.query.filter_by(id=item_id, lab_id=get_current_lab().id).first_or_404()
        area_id = request.form.get("area_id", type=int)
        area = Area.query.filter_by(id=area_id, is_active=True).first()
        location = request.form.get("location", "").strip()
        if area is None:
            flash("Choose a valid active area.", "error")
        elif location not in LOCATIONS:
            flash("Choose Shelf, Bench, or Fridge as the location.", "error")
        elif area.id != item.area_id or location != (item.location or ""):
            before = item_snapshot(item)
            item.area_id = area.id
            item.location = location
            log_audit("UPDATE", "Item", item.id, before=before,
                      after=item_snapshot(item))
            db.session.commit()
            flash(f"Area and location updated for {item.inventory_id}.", "success")
        return redirect(url_for("item_detail", item_id=item.id))

    @app.route("/item/<int:item_id>/location", methods=["POST"])
    @role_required("admin", "technician")
    def item_location_update(item_id):
        item = Item.query.filter_by(id=item_id, lab_id=get_current_lab().id).first_or_404()
        location = request.form.get("location", "").strip()
        archived_update = request.form.get("return_to") == "archived"
        if len(location) > 80:
            flash("Location must be 80 characters or fewer.", "error")
        elif not archived_update and location not in LOCATIONS and location != (item.location or ""):
            flash("Choose Shelf, Bench, or Fridge as the location.", "error")
        elif location != (item.location or ""):
            before = item_snapshot(item)
            item.location = location or None
            log_audit("UPDATE", "Item", item.id, before=before, after=item_snapshot(item))
            db.session.commit()
            flash(f"Location updated for {item.inventory_id}.", "success")
        if request.form.get("return_to") == "archived":
            return redirect(url_for("archived", page=request.form.get("page", "1")))
        return redirect(url_for(
            "section", category=item.category,
            show=request.form.get("show", "active"),
            area=request.form.get("area") or None,
            q=request.form.get("q", ""),
            page=request.form.get("page", "1"),
        ))

    @app.route("/item/<int:item_id>/archive", methods=["POST"])
    @role_required("admin", "technician")
    def item_archive(item_id):
        item = Item.query.filter_by(id=item_id, lab_id=get_current_lab().id).first_or_404()
        if item.current_qty > 0:
            flash("Only out-of-stock items can be moved to this list.", "warning")
            return redirect(url_for("item_detail", item_id=item.id))
        before = item_snapshot(item)
        item.is_archived = True
        log_audit("ARCHIVE", "Item", item.id, before=before, after=item_snapshot(item))
        db.session.commit()
        flash(f"{item.inventory_id} marked out of stock.", "success")
        return redirect(url_for("archived"))

    @app.route("/item/<int:item_id>/delete", methods=["POST"])
    @role_required("admin")
    def item_delete(item_id):
        item = Item.query.filter_by(id=item_id, lab_id=get_current_lab().id).first_or_404()
        if item.lot_balance is not None or item.service_events:
            flash("Linked stock or service history must be retained.", "warning")
            return redirect(url_for("item_detail", item_id=item.id))
        item_ref = item.inventory_id
        before = item_snapshot(item)
        log_audit("DELETE", "Item", item.id, before=before)
        db.session.delete(item)
        db.session.commit()
        flash(f"{item_ref} was permanently deleted from the system.", "error")
        return redirect(url_for("index"))

    @app.route("/item/<int:item_id>/restore", methods=["POST"])
    @role_required("admin", "technician")
    def item_restore(item_id):
        item = Item.query.filter_by(id=item_id, lab_id=get_current_lab().id).first_or_404()
        if not item.is_archived:
            flash("This item is already in inventory.", "warning")
            return redirect(url_for("item_detail", item_id=item.id))
        if item.current_qty <= 0:
            flash("Add stock before restoring this item to inventory.", "warning")
            return redirect(url_for("archived"))
        before = item_snapshot(item)
        item.is_archived = False
        log_audit("RESTORE", "Item", item.id, before=before, after=item_snapshot(item))
        db.session.commit()
        flash(f"{item.inventory_id} restored to inventory.", "success")
        return redirect(url_for("item_detail", item_id=item.id))

    # ----- Archived ----------------------------------------------------------
    @app.route("/archived")
    @login_required
    def archived():
        lab_id = get_current_lab().id
        page_obj = (Item.query.options(selectinload(Item.transactions))
                    .filter_by(lab_id=lab_id, is_archived=True)
                    .order_by(Item.category, Item.name)
                    .paginate(page=max(request.args.get("page", 1, type=int), 1),
                              per_page=50, error_out=False))
        return render_template("archived.html", items=page_obj.items, page_obj=page_obj)

    # ----- Transactions log --------------------------------------------------
    @app.route("/transactions")
    @login_required
    def transactions():
        txs = (Transaction.query.join(Item, Transaction.item_id == Item.id)
               .filter(Item.lab_id == get_current_lab().id)
               .order_by(Transaction.entry_date.desc())
               .limit(300).all())
        return render_template("transactions.html", txs=txs)

    # ----- User accounts -----------------------------------------------------
    @app.route("/users", methods=["GET", "POST"])
    @role_required("admin")
    def users():
        form = UserForm()
        if form.validate_on_submit():
            username = form.username.data.strip()
            password = form.password.data or ""
            if User.query.filter(func.lower(User.username) == username.lower()).first():
                flash("That username is already in use.", "error")
            elif len(password) < 12:
                flash("Set a password of at least 12 characters.", "error")
            else:
                user = User(username=username, full_name=(form.full_name.data or "").strip(),
                            role=form.role.data, is_active=form.is_active.data)
                user.set_password(password)
                db.session.add(user)
                db.session.flush()
                log_audit("CREATE", "User", user.id, after={"username": username, "role": user.role})
                db.session.commit()
                flash(f"Login created for {username}.", "success")
                return redirect(url_for("users"))
        accounts = User.query.order_by(User.role, User.username).all()
        return render_template("users.html", form=form, accounts=accounts)

    # ----- Import ------------------------------------------------------------
    @app.route("/import", methods=["GET", "POST"])
    @role_required("admin")
    def import_page():
        if request.method == "POST":
            f = request.files.get("file")
            if not f or f.filename == "":
                flash("Please choose a file.", "error")
                return redirect(url_for("import_page"))

            try:
                summary = import_workbook(f, get_current_lab().id)
                log_audit("IMPORT", "Item", None)
                db.session.commit()
                return render_template("import.html", summary=summary)
            except SQLAlchemyError:
                raise
            except Exception:
                db.session.rollback()
                app.logger.exception("Workbook import failed")
                flash("Import failed. Check the file type, sheet headings and values before retrying.", "error")
                return redirect(url_for("import_page"))

        return render_template("import.html", summary=None)

    # ----- Export ------------------------------------------------------------
    @app.route("/export")
    @login_required
    def export_page():
        return render_template("export.html")

    @app.route("/export/native")
    @login_required
    def export_native_route():
        buf = export_native(get_current_lab().id)
        log_audit("EXPORT", "Item", None)
        db.session.commit()
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        return send_file(
            buf,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=f"lab_inventory_native_{stamp}.xlsx",
        )

    @app.route("/export/sop")
    @login_required
    def export_sop_route():
        buf = export_sop(get_current_lab().id)
        log_audit("EXPORT", "Item", None)
        db.session.commit()
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        return send_file(
            buf,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=f"master_inventory_sop_{stamp}.xlsx",
        )

    # ----- Lab selection -----------------------------------------------------
    @app.route("/lab-selection")
    @login_required
    def lab_selection():
        if current_user.role not in {"admin", "technician"}:
            return redirect(url_for("index"))

        labs = accessible_labs()
        lab_cards = []
        for lab in labs:
            active_items = Item.query.filter_by(lab_id=lab.id, is_archived=False).count()
            item_total = Item.query.filter_by(lab_id=lab.id).count()
            area_total = Area.query.filter_by(lab_id=lab.id, is_active=True).count()
            lab_cards.append({
                "lab": lab,
                "active_items": active_items,
                "item_total": item_total,
                "area_total": area_total,
                "under_development": lab.code in {"radiology"},
                **LAB_SELECTION_INFO.get(lab.code, {
                    "subtitle": "Laboratory Inventory",
                    "purpose": "Manage stock, equipment, safety documents, and inventory records.",
                    "details": [
                        "Track active items and stock levels",
                        "Monitor expiry and equipment service dates",
                        "Maintain safety documents and traceable transactions",
                    ],
                    "short_label": "LAB",
                }),
            })

        return render_template("lab_selection.html", lab_cards=lab_cards)

    @app.route("/sds/bulk-import", methods=["POST"])
    @role_required("admin")
    def bulk_sds_import():
        from sds_bulk_import import import_sds_files

        folder_path = app.root_path + "/sds_downloads"
        uploaded_files = request.files.getlist("sds_files")

        try:
            result = import_sds_files(uploaded_files, folder_path if not uploaded_files else None)
        except Exception as e:
            db.session.rollback()
            flash(f"SDS import failed: {e}", "error")
            return redirect(url_for("import_page"))

        if result["matched_count"]:
            flash(f"Imported SDS PDFs for {result['matched_count']} item(s).", "success")
        if result["unmatched"]:
            flash("Could not match: " + ", ".join(result["unmatched"][:8]), "warning")
        if result["invalid"]:
            flash("Invalid PDFs or size: " + ", ".join(result["invalid"][:8]), "error")
        return redirect(url_for("import_page"))

    @app.route("/sds/sync-reviewed", methods=["POST"])
    @role_required("admin")
    def sync_reviewed_sds():
        sync_inventory_sds_links(app)
        log_audit("SDS_SYNC", "Item", None)
        db.session.commit()
        flash("Reviewed SDS briefs and PDF files synchronized.", "success")
        return redirect(url_for("sds_library"))

app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(__import__("os").getenv("PORT", "5000")), debug=app.config.get("DEBUG", False))
