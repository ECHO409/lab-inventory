from datetime import date, datetime, timedelta
import json
from decimal import Decimal
from io import BytesIO
from flask import (Flask, render_template, redirect, url_for, flash,
                   request, abort, send_file, session)
from flask_login import LoginManager, login_required, current_user, logout_user
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.utils import secure_filename
from sqlalchemy.orm import selectinload, defer
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import case, func, inspect as sqlalchemy_inspect, LargeBinary

from config import Config
from models import (db, User, Item, Transaction, Area, AuditLog, Lab,
                    CATEGORIES, LOCATIONS, EXPIRY_CATEGORIES)
from forms import LoginForm, ItemForm, TransactionForm
from auth import auth_bp, role_required
from services import import_workbook, export_native, export_sop

login_manager = LoginManager()
csrf = CSRFProtect()
limiter = Limiter(key_func=get_remote_address)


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
        return User.query.get(int(uid))

    @app.after_request
    def add_security_headers(response):
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        return response

    app.register_blueprint(auth_bp)

    @app.before_request
    def require_lab_selection():
        if not current_user.is_authenticated:
            return None

        allowed = {"auth.login", "auth.logout", "health", "static"}
        if request.endpoint in allowed:
            return None

        if current_user.role not in {"admin", "technician"}:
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

        if request.endpoint == "lab_selection":
            return None
        if not session.get("lab_id"):
            return redirect(url_for("lab_selection"))
        return None

    @app.context_processor
    def inject_globals():
        return {"CATEGORIES": CATEGORIES, "LOCATIONS": LOCATIONS}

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

    with app.app_context():
        db.create_all()
        # create_all does not add columns to an existing inventory database.
        existing_columns = {column["name"] for column in sqlalchemy_inspect(db.engine).get_columns("items")}
        existing_area_columns = {column["name"] for column in sqlalchemy_inspect(db.engine).get_columns("areas")}
        with db.engine.begin() as connection:
            if "lab_id" not in existing_columns:
                connection.execute(db.text("ALTER TABLE items ADD COLUMN lab_id INTEGER"))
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
        bootstrap_admin(app)
        bootstrap_labs(app)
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
    }
    # The inventory label uses the common abbreviation while the PDF uses
    # the full chemical name.
    reviewed_sheets["hcl"] = reviewed_sheets["hydrochloric acid"]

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
        if Lab.query.count() == 0:
            bootstrap_labs(app)
        if current_user.role in {"admin", "technician"}:
            return Lab.query.filter_by(is_active=True).order_by(Lab.sort_order, Lab.name).all()
        return [lab for lab in current_user.labs if lab.is_active]

    def get_current_lab():
        labs = [lab for lab in accessible_labs() if lab.code not in {"diagnostic", "radiology"}]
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
            current_lab = get_current_lab()
            return {"LABS": labs, "CURRENT_LAB": current_lab}
        return {"LABS": [], "CURRENT_LAB": None}

    @app.route("/lab/<int:lab_id>/select", methods=["POST"])
    @login_required
    def select_lab(lab_id):
        lab = Lab.query.filter_by(id=lab_id, is_active=True).first_or_404()
        if current_user.role not in {"admin", "technician"} and lab not in current_user.labs:
            abort(403)
        if lab.code in {"diagnostic", "radiology"}:
            flash(f"{lab.name} is under development and is not available yet.", "warning")
            return redirect(request.referrer or url_for("index"))
        session["lab_id"] = lab.id
        flash(f"Switched to {lab.name}.", "success")
        referrer = request.referrer or ""
        if "/lab-selection" in referrer:
            return redirect(url_for("index"))
        return redirect(referrer or url_for("index"))

    @app.route("/health")
    def health():
        try:
            db.session.execute(db.text("SELECT 1"))
        except SQLAlchemyError:
            db.session.rollback()
            return {"status": "unavailable", "service": "lab-inventory"}, 503
        return {"status": "ok", "service": "lab-inventory"}, 200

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

    # ----- Dashboard ---------------------------------------------------------
    @app.route("/")
    @login_required
    def index():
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
                 .filter_by(category=category, is_archived=False))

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
        query = (Item.query.options(defer(Item.sds_file_data))
                 .filter(Item.category.in_(EXPIRY_CATEGORIES), Item.is_archived.is_(False)))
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
            "all": Item.query.filter(Item.category.in_(EXPIRY_CATEGORIES), Item.is_archived.is_(False)).count(),
            "available": Item.query.filter(Item.category.in_(EXPIRY_CATEGORIES), Item.is_archived.is_(False), has_sds).count(),
            "missing": Item.query.filter(Item.category.in_(EXPIRY_CATEGORIES), Item.is_archived.is_(False), ~has_sds).count(),
        }
        return render_template("sds_library.html", items=items, q=q, status=status, counts=counts)

    @app.route("/sds/<int:item_id>")
    @login_required
    def sds_view(item_id):
        item = Item.query.filter(Item.id == item_id, Item.category.in_(EXPIRY_CATEGORIES)).first_or_404()
        return render_template("sds_view.html", item=item)

    @app.route("/sds/<int:item_id>/document")
    @login_required
    def sds_document(item_id):
        item = Item.query.filter(Item.id == item_id, Item.category.in_(EXPIRY_CATEGORIES)).first_or_404()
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
        item = Item.query.get_or_404(item_id)
        form = ItemForm(obj=item)
        form.category.data = item.category
        if request.method == "GET":
            form.current_qty.data = item.current_qty
        form.area_id.choices = [(0, "—")] + [
            (a.id, a.name) for a in Area.query.filter_by(is_active=True)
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
        item = Item.query.get_or_404(item_id)
        tx_form = TransactionForm()
        tx_form.unit.data = item.unit
        areas = (Area.query.filter_by(is_active=True)
             .order_by(Area.sort_order).all())
        return render_template("item_detail.html", item=item,
                       tx_form=tx_form, areas=areas,
                       locations=LOCATIONS, today=date.today().isoformat())

    # ----- Log transaction ---------------------------------------------------
    @app.route("/item/<int:item_id>/transaction", methods=["POST"])
    @role_required("admin", "technician")
    def item_transaction(item_id):
        item = Item.query.filter_by(id=item_id).with_for_update().first_or_404()
        form = TransactionForm()

        if not form.validate_on_submit():
            flash("Please check the form values.", "error")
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
        item = Item.query.get_or_404(item_id)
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
        item = Item.query.get_or_404(item_id)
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
        item = Item.query.get_or_404(item_id)
        if item.current_qty > 0:
            flash("Only out-of-stock items can be archived.", "warning")
            return redirect(url_for("item_detail", item_id=item.id))
        before = item_snapshot(item)
        item.is_archived = True
        log_audit("ARCHIVE", "Item", item.id, before=before, after=item_snapshot(item))
        db.session.commit()
        flash(f"{item.inventory_id} moved to the archive.", "success")
        return redirect(url_for("archived"))

    @app.route("/item/<int:item_id>/delete", methods=["POST"])
    @role_required("admin")
    def item_delete(item_id):
        item = Item.query.get_or_404(item_id)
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
        item = Item.query.get_or_404(item_id)
        if not item.is_archived:
            flash("This item is not archived.", "warning")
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
        txs = (Transaction.query
               .order_by(Transaction.entry_date.desc())
               .limit(300).all())
        return render_template("transactions.html", txs=txs)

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
                summary = import_workbook(f, current_user.id)
                log_audit("IMPORT", "Item", None)
                db.session.commit()
                return render_template("import.html", summary=summary)
            except Exception as e:
                db.session.rollback()
                flash(f"Import failed: {e}", "error")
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
        buf = export_native()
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
        buf = export_sop()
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
                "under_development": lab.code in {"diagnostic", "radiology"},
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
