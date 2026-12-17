"""Build a separate review copy from both original workbooks."""
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from diagnostic_review import review


def build(root):
    rows, exceptions = review(root)
    stock = [r for r in rows if not r["asset"]]
    equipment = [r for r in rows if r["asset"]]
    book = Workbook()
    book.remove(book.active)

    def sheet(title, subtitle, headers, widths, data, accent="08756D"):
        ws = book.create_sheet(title)
        ws.sheet_view.showGridLines = False
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.sheet_properties.tabColor = accent
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.print_title_rows = "1:3"
        ws.freeze_panes = "C4" if len(widths) > 3 else "A4"
        for col, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(col)].width = width
        for i, text in enumerate(["DIAGNOSTIC LAB    /    " + title.upper(), subtitle], 1):
            ws.merge_cells(start_row=i, end_row=i, start_column=1, end_column=len(widths))
            ws.cell(i, 1, text)
        ws.append(headers)
        for values in data:
            ws.append(values)
        ws.auto_filter.ref = f"A3:{get_column_letter(len(widths))}{ws.max_row}"
        for i, cells in enumerate(ws.rows, 1):
            ws.row_dimensions[i].height = 36 if i != 3 else 26
            for c in cells:
                bg = {1:"12394F", 2:"E1F1F2", 3:accent}.get(i, "F0F6F8" if i%2 else "FFFFFF")
                if c.value in ("Breakdown", "Expired", "Overdue"):
                    bg = "FFDAD6"
                if c.value in ("Unconfirmed", "No date", "Due soon", "Idle"):
                    bg = "FFF0C7"
                c.fill = PatternFill("solid", fgColor=bg)
                c.font = Font(name="Calibri", size=15 if i == 1 else 11,
                              bold=i in (1,3) or c.column == 1,
                              color="FFFFFF" if i in (1,3) else "19394B")
                c.alignment = Alignment(vertical="center", wrap_text=True, indent=1)
                if isinstance(c.value, date):
                    c.number_format = "dd mmm yyyy"
                elif isinstance(c.value, float):
                    c.number_format = "#,##0.0000"
                elif i > 3 and isinstance(c.value, str) and c.column <= len(widths):
                    lines = sum(1 + len(part)//max(8, widths[c.column-1]-5) for part in c.value.splitlines())
                    ws.row_dimensions[i].height = max(ws.row_dimensions[i].height, 16*lines+6)
        return ws

    summary = [
        ("Stock lines", len(stock), "Valuation rows with a code and description. Suggested groups use item names."),
        ("Slow moving", sum(r["slow"] for r in stock), "Included in Stock. Filter Slow moving to Yes. Do not add these quantities twice."),
        ("Biomedical assets", len(equipment), "Sheet1. EQU-DIAG codes are row references for missing asset IDs."),
        ("Breakdowns", sum(r["group"] == "Breakdown" for r in equipment), "Filter Equipment by status for service notes."),
        ("Check data", sum(bool(r["flags"]) for r in rows), "See Checks for missing IDs, statuses, invalid or additional dates and missing values."),
        ("Item values", round(sum(r["value"] or 0 for r in stock),4), "Sum of supplied line values only. Missing values are excluded."),
    ]
    for line, label, value in exceptions:
        summary.append((label, value, f"Valuation row {line}. Source amount shown separately for reconciliation."))
    sheet("Overview", f"Workbook snapshot  /  {date.today():%d %b %Y}     •     Source figures only, independent of live balances.",
          ["Measure","Source count / value","Reading the figures"], [26,25,78], summary)
    sheet("Stock", "Inventory_Valuation.xlsx   /   valuation     •     Expiry within 90 days is marked Due soon.",
          ["Code","Description","Suggested group","Warehouse","Qty","Unit cost","Source value","Expiry","Date status","Slow moving","Checks","Source row"],
          [18,53,29,16,11,18,19,18,16,17,39,15],
          [(r["code"],r["name"],r["group"],r["location"],r["qty"],r["cost"],r["value"],r["due"],
            r["state"],"Yes" if r["slow"] else "No",r["flags"],r["line"]) for r in stock])
    sheet("Equipment", "Biomedical_Inventory.xlsx   /   Sheet1     •     Service within 30 days is marked Due soon.",
          ["Asset / reference","Description","Status","Model","Serial","Location","Last service","Provider","Service due","Date status","Frequency","Comments","Checks","Source row"],
          [23,46,18,24,25,15,18,20,18,17,18,60,32,15],
          [tuple(r[k] for k in "code name group model serial location last provider due state frequency comments flags line".split())
           for r in equipment], "28558A")
    sheet("Checks", "Confirm uncertain fields against original records. An unlabeled date has no assumed meaning.",
          ["Code / reference","Description","Source sheet","Row","Primary date","Check"],
          [22,48,19,10,18,48],
          [(r["code"],r["name"],"Sheet1" if r["asset"] else "valuation",r["line"],r["due"],r["flags"])
           for r in rows if r["flags"]], "99551B")
    book.save(root / "Diagnostic_Review.xlsx")


if __name__ == "__main__":
    build(Path(__file__).parent)
