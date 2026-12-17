"""Read-only workbook review. Never post spreadsheet quantities to live stock."""
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
import re

import pandas as pd

from diagnostic_import import _code, _date, _text


GROUPS = {
    "Controls & standards": r"CONTROL|CALIBRATOR|STANDARD",
    "Clinical chemistry": r"PAIRS|^ALB|^CK|^ISE |^TOTAL |CALCIUM ARSENOID|CREATININE|INORGANIC PHOSPHORUS|HBA1C",
    "Blood & coagulation": r"^ANTI-(A|AB|B|D)$|^LISS$|^ESR |^M-5|LYSE|THROMBIN|FIBRINOGEN|APTT|HAEMOLYIZING",
    "Histology supplies": r"^WAX |DPX MOUNTING|STEELCASSETTE|TRICHROME|VAN GIESON|ORANGE G6|EMBEDDING",
    "Cleaning solutions": r"CLEANER|CLEANING|WASH SOLUTION|^JIK ",
    "Imaging supplies": r"OMNIPAQUE|ULTRASOUND GEL|IMAGING FILM|X-RAY",
    "Lab accessories": r"^ICE PACKS|ICE PACKS|ROCKING TILES|COUNTING CHAMBER|TRAY|MARKER|LOOPS|STOPWATCH|AUTOCLAVE TAPE|MEMBRANE FILTER",
    "Clinical supplies": r"COTTON WOOL|TONGUE DEPRESSOR|STRAPPING|SPECULUM|CONDOM|CAPILLARY|VIRAL TRANSPORT",
    "PPE & hygiene": r"GLOVES|MASK|GOWN|FACE SHIELD|WIPE|TOWEL|BIN LINER|SHARPS|LINEN SAVER",
    "Collection & injection": r"NEEDLE|SYRING|SRYNGE|CANNULA|COLLECTION|URINE JAR|SPECIMEN BAG|SWAB|SERUM POT|TORNIQUET",
    "Labware & supplies": r"BEAKER|CYLINDER|PIPETTE|TIP.? RACK|SLIDE|COVER SLIP|PETRI DISH|BOTTLE|RACK|SCISSOR|BLADE|FORCEPS|FUNNEL|CONTAINER|PAPER|ENVELOPE|FILM|TEST TUBE|MICROPLATE|JARS|WASTE BAG",
    "Chemicals & solvents": r"METHANOL|ETHANOL|XYLENE|FORMALIN|^HCL$|ALCOHOL|METHYLATED|^JIK |NUCLEASE FREE WATER",
    "Stains & media": r"STAIN(?!LESS)|AGAR|BROTH| MEDIA|HAEMATOXYLIN|PAPANICOLAOU|INDIA INK|CLED|MANNITOL SALT|^SDA$|TCBS|^XLD",
    "Assays & kits": r"KIT|RAPID|TEST|PCR|BIOBASE|ACCESS|STRIPS|ANTIBOD|ANTIGEN| AG\b|^HIV |^HCG |^TB LAM|^ASOT",
}


def stock_group(name):
    return next((group for group, pattern in GROUPS.items() if re.search(pattern, name, re.I)),
                "Other stock")


def review(root):
    files = [Path(root) / name for name in ("Inventory_Valuation.xlsx", "Biomedical_Inventory.xlsx")]
    return _read(*files, tuple(f.stat().st_mtime_ns for f in files), date.today())


@lru_cache(maxsize=2)
def _read(stock_file, equipment_file, versions, today):
    with pd.ExcelFile(stock_file) as book:
        stock = book.parse("valuation", header=3, keep_default_na=False)
        slow = book.parse("slow moving report", header=3, keep_default_na=False)
    equipment = pd.read_excel(equipment_file, header=6, keep_default_na=False)
    for frame in (stock, slow, equipment):
        frame.columns = frame.columns.str.strip().str.upper()
    slow_codes = {_code(r["ITEM CODE"]) for _, r in slow.iterrows() if _text(r["ITEM DESCRIPTION"])}
    rows, exceptions = [], []
    for asset, frame in ((False, stock), (True, equipment)):
        for i, r in frame.iterrows():
            line = i + (8 if asset else 5)
            name = _text(r["ITEM DESCRIPTION"])
            code = _code(r["ASSET ID" if asset else "ITEM CODE"])
            if not name or (not asset and not code):
                if not asset and _text(r["VALUE"]):
                    exceptions.append((line, code or "Unassigned value", r["VALUE"]))
                continue
            flags = []
            raw = r["SERVICE DUE" if asset else "EXPIRY DATE"]
            due = _date(raw)
            if not due:
                state = "No date"
                if _code(raw):
                    flags.append("Invalid date: " + _text(raw))
            elif due < today:
                state = "Overdue" if asset else "Expired"
            elif due <= today + timedelta(days=30 if asset else 90):
                state = "Due soon"
            else:
                state = "Current"
            if asset:
                status = _text(r["STATUS"]).title() or "Unconfirmed"
                if not code:
                    flags.append("No asset ID")
                if not _text(r["STATUS"]):
                    flags.append("No status")
                extra = dict(model=_text(r["MODEL/ MAKE"]), serial=_code(r["SERIAL NO."]),
                             location=_text(r["LOCATION"]), provider=_text(r["SERVICE PROVIDER"]),
                             last=r["LAST SERVICE"], frequency=_text(r["SERVICE FREQUENCY"]),
                             comments=_text(r["COMMENTS"]))
            else:
                status = stock_group(name)
                second = r.get("UNNAMED: 8")
                if _text(second):
                    flags.append("Unlabeled date: " + str(_date(second) or second))
                if not _text(r["VALUE"]):
                    flags.append("Missing value")
                extra = dict(location=r["WHSE"], qty=r["QTY ON HAND"], cost=r["UNIT COST"],
                             value=r["VALUE"], comments=_text(r.get("COMMENT")))
            rows.append(dict(asset=asset, line=line, name=name, code=code or f"EQU-DIAG-{i+1:04d}",
                             group=status, due=due, state=state, slow=not asset and code in slow_codes,
                             flags=" · ".join(flags), **extra))
    return sorted(rows, key=lambda r: (r["group"], r["name"].casefold(), r["code"])), exceptions
