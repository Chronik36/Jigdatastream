"""Books export: one Excel workbook with your sales, purchases, expenses, bank activity, owner money and
what you still hold, laid out like a hand-kept bookkeeping sheet (monthly P&L, a tab per area, a review list).

Built on this Mac with the standard library only (an .xlsx is a zip of XML) and sent straight to the browser;
nothing is saved or uploaded. The totals are real Excel formulas, so edits you make in Excel recalculate.
These are bookkeeping tabs for you and your preparer, not tax advice.
"""
import io
import json
import zipfile
from collections import defaultdict
from datetime import date
from xml.sax.saxutils import escape

from . import bank, books, sales

HEADER, MONEY, BOLD, MONEYBOLD, WRAP = 1, 2, 3, 4, 5  # style ids in STYLES
STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="1"><numFmt numFmtId="164" formatCode="&quot;$&quot;#,##0.00;[Red]\\-&quot;$&quot;#,##0.00"/></numFmts>
<fonts count="3"><font><sz val="10"/><name val="Arial"/></font><font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Arial"/></font><font><b/><sz val="10"/><name val="Arial"/></font></fonts>
<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF1F6B43"/></patternFill></fill></fills>
<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="6"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>
<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>
<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="164" fontId="2" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1"/>
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment wrapText="1" vertical="top"/></xf>
</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>"""


class F:
    """A formula cell: F("SUM(B2:B9)", MONEYBOLD)."""
    def __init__(self, text, style=0):
        self.text, self.style = text, style


class M(float):
    """A money amount (formatted as dollars)."""


def _col(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(ref, v, style=0):
    if isinstance(v, F):
        return f'<c r="{ref}" s="{v.style}"><f>{escape(v.text)}</f></c>'
    if v is None or v == "":
        return f'<c r="{ref}" s="{style}"/>' if style else ""
    if isinstance(v, M):
        return f'<c r="{ref}" s="{MONEY if not style else style}"><v>{round(float(v), 2)}</v></c>'
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, (int, float)):
        return f'<c r="{ref}" s="{style}"><v>{v}</v></c>'
    return f'<c r="{ref}" t="inlineStr" s="{style}"><is><t xml:space="preserve">{escape(str(v))}</t></is></c>'


def sheet_xml(rows, widths=None, header_rows=1):
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">']
    if header_rows:
        out.append(f'<sheetViews><sheetView workbookViewId="0"><pane ySplit="{header_rows}" topLeftCell="A{header_rows + 1}" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>')
    if widths:
        out.append("<cols>" + "".join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths, 1)) + "</cols>")
    out.append("<sheetData>")
    for r, row in enumerate(rows, 1):
        style = HEADER if r <= header_rows else 0
        out.append(f'<row r="{r}">' + "".join(_cell(f"{_col(c)}{r}", v, style) for c, v in enumerate(row, 1)) + "</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def workbook_bytes(tabs):
    """tabs: [(name, rows, widths, header_rows)] -> .xlsx bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        n = len(tabs)
        z.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1, n + 1)) + "</Types>")
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml", '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join(f'<sheet name="{escape(t[0][:31])}" sheetId="{i}" r:id="rId{i}"/>' for i, t in enumerate(tabs, 1)) + '</sheets><calcPr fullCalcOnLoad="1"/></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, n + 1))
                   + f'<Relationship Id="rId{n + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        z.writestr("xl/styles.xml", STYLES)
        for i, (_, rows, widths, hdr) in enumerate(tabs, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", sheet_xml(rows, widths, hdr))
    return buf.getvalue()


def _month(d):
    return (d or "")[:7]


def build(con, year=None, today=None):
    """The workbook for `year` (or every year) as bytes."""
    sales.ensure(con)
    bank.ensure(con)
    books.setup(con)
    ok = lambda d: bool(d) and (not year or d[:4] == str(year))
    sale_rows = [s for s in sales.rows(con) if s["counted"] != 0 and ok(s["date"])]
    orders = [dict(r) for r in con.execute("SELECT * FROM tracked_orders ORDER BY order_date") if ok(r["order_date"])]
    exp = [dict(r) for r in con.execute("SELECT * FROM expenses ORDER BY date") if ok(r["date"])]
    tx = [dict(r) for r in con.execute(
        "SELECT t.*, a.name AS acct, a.mask FROM bank_transactions t LEFT JOIN bank_accounts a ON a.id = t.account_id ORDER BY t.date") if ok(r["date"])]
    equity = [dict(r) for r in con.execute("SELECT * FROM book_equity ORDER BY date") if ok(r["date"])]
    lots = books.inventory(con)

    # --- Sales
    t_sales = [["Date", "Platform", "Item", "Sale price", "Fees", "Money in", "Cost", "Profit", "Source", "Order #"]]
    for i, s in enumerate(sale_rows, 2):
        t_sales.append([s["date"], s["platform"], s["item"], M(s["sale_price"] or 0), M(s["fees"] or 0), M(s["money_in"]),
                        M(s["cost"]) if s["cost"] is not None else None,
                        F(f'IF(G{i}="","",F{i}-G{i})', MONEY), s["source"], s["order_number"]])
    n = len(t_sales)
    t_sales.append(["Total", "", "", F(f"SUM(D2:D{n})", MONEYBOLD), F(f"SUM(E2:E{n})", MONEYBOLD), F(f"SUM(F2:F{n})", MONEYBOLD),
                    F(f"SUM(G2:G{n})", MONEYBOLD), F(f"SUM(H2:H{n})", MONEYBOLD)])

    # --- Purchases
    t_buy = [["Date", "Retailer", "Order #", "Items", "Total", "Status", "Account"]]
    for o in orders:
        items = "; ".join(f'{i.get("quantity", 1)}x {i.get("name", "")}' for i in json.loads(o["items"] or "[]"))
        t_buy.append([o["order_date"], o["retailer"], o["order_number"], items, M(o["total"] or 0), o["shipping_status"], o["account"]])
    t_buy.append(["Total", "", "", "", F(f"SUM(E2:E{len(t_buy)})", MONEYBOLD)])

    # --- Expenses
    t_exp = [["Date", "Vendor", "Category", "Description", "Amount"]]
    for e in exp:
        t_exp.append([e["date"], e["vendor"], e["category"], e["description"], M((e["amount"] or 0) - (e.get("refunded") or 0))])
    t_exp.append(["Total", "", "", "", F(f"SUM(E2:E{len(t_exp)})", MONEYBOLD)])

    # --- Bank
    t_bank = [["Date", "Account", "Description", "Charge (+) / money in (-)", "Pending", "Matched to", "How", "Looks like"]]
    for t in tx:
        looks = books.classify_deposit(t["description"], -t["amount"]) if t["amount"] < 0 else ""
        t_bank.append([t["date"][:10], f'{t["acct"] or ""} {t["mask"] or ""}'.strip(), t["description"], M(t["amount"]),
                       "yes" if t["pending"] else "", t["match_kind"], t["match_how"], looks.replace("_", " ")])

    # --- Owner money
    t_eq = [["Date", "Kind", "Amount", "Note"]] + [[e["date"], e["kind"].replace("_", " "), M(e["amount"]), e["note"]] for e in equity]
    t_eq += [[], ["Put in by you", "", F('SUMIF(B2:B500,"contribution",C2:C500)', MONEYBOLD)],
             ["Taken out by you", "", F('SUMIF(B2:B500,"draw",C2:C500)', MONEYBOLD)],
             ["Your capital", "", F(f"C{len(t_eq) + 2}-C{len(t_eq) + 3}", MONEYBOLD)]]

    # --- Inventory
    t_lot = [["Bought", "Store", "Item", "Units", "Left", "Each", "Value left"]]
    for i, l in enumerate(lots, 2):
        t_lot.append([l["day"], l["store"], l["item"], l["bought"], l["left"], M(l["unit_cost"]), F(f"E{i}*F{i}", MONEY)])
    t_lot.append(["Total", "", "", "", "", "", F(f"SUM(G2:G{len(t_lot)})", MONEYBOLD)])

    # --- Monthly P&L (formulas read the Sales and Expenses tabs)
    months = sorted({_month(s["date"]) for s in sale_rows} | {_month(e["date"]) for e in exp})
    cats = sorted({e["category"] or "other" for e in exp})
    head = ["Line"] + months + ["Total"]
    last = _col(len(months) + 1)
    pl = [head]

    def line(label, fn, bold=False):
        r = len(pl) + 1
        cells = [fn(m) for m in months]
        pl.append([label] + cells + [F(f"SUM(B{r}:{last}{r})", MONEYBOLD if bold else MONEY)])
    sr, er = len(t_sales) - 1, len(t_exp) - 1
    line("Sales (money in)", lambda m: F(f'SUMPRODUCT((LEFT(Sales!$A$2:$A${sr},7)="{m}")*Sales!$F$2:$F${sr})', MONEY))
    line("Cost of goods sold", lambda m: F(f'SUMPRODUCT((LEFT(Sales!$A$2:$A${sr},7)="{m}")*Sales!$G$2:$G${sr})', MONEY))
    for c in cats:
        line(f"Expense: {c}", lambda m, c=c: F(f'SUMPRODUCT((LEFT(Expenses!$A$2:$A${er},7)="{m}")*(Expenses!$C$2:$C${er}="{c}")*Expenses!$E$2:$E${er})', MONEY))
    top, bottom = len(pl) - len(cats) + 1, len(pl)
    r = len(pl) + 1
    pl.append(["Profit"] + [F(f"{_col(i + 2)}2-{_col(i + 2)}3-SUM({_col(i + 2)}{top}:{_col(i + 2)}{bottom})" if cats
                              else f"{_col(i + 2)}2-{_col(i + 2)}3", MONEYBOLD) for i in range(len(months))]
              + [F(f"SUM(B{r}:{last}{r})", MONEYBOLD)])

    # --- Review
    t_rev = [["To review", "", ""]]
    t_rev += [["Deposits with no decision:"]] + [[d["date"][:10], d["description"], M(-d["amount"])] for d in tx if d["amount"] < 0 and not d["match_kind"] and d["match_how"] != "ignored"]
    t_rev += [[], ["Sales with no cost:"]] + [[s["date"], s["item"], M(s["money_in"])] for s in sale_rows if s["cost"] is None]
    t_rev += [[], ["Charges nothing explains:"]] + [[t["date"][:10], t["description"], M(t["amount"])] for t in tx if t["amount"] > 0 and not t["match_kind"] and t["match_how"] != "ignored" and not t["pending"]][:300]

    notes = [["How these tabs are kept"], ["A deposit is not a sale: check deposits are usually your own money (Owner money), cash deposits are matched to in-person sales."],
             ["Transfers between your accounts, card payments and money to family for household bills are not income or expenses."],
             ["Venmo costs 3% when funded by a credit card and 1.75% for an instant cash-out; both are card fees."],
             ["Cost of goods sold is what the units you sold cost (first bought, first sold), not what you bought."],
             ["Shared costs such as a vehicle count only your business share. Keep a log to support it."],
             ["Bookkeeping classifications for you and your preparer, not tax advice."],
             [f"Built {today or date.today().isoformat()}" + (f" for {year}" if year else "")]]
    return workbook_bytes([
        ("Monthly P&L", pl, [34] + [13] * (len(months) + 1), 1), ("Sales", t_sales, [11, 14, 40, 12, 10, 12, 12, 12, 12, 16], 1),
        ("Purchases", t_buy, [11, 22, 18, 60, 12, 14, 16], 1), ("Expenses", t_exp, [11, 22, 18, 40, 12], 1),
        ("Bank", t_bank, [11, 22, 50, 16, 9, 12, 10, 22], 1), ("Owner money", t_eq, [14, 16, 14, 50], 1),
        ("Inventory", t_lot, [11, 18, 44, 8, 8, 12, 14], 1), ("To review", t_rev, [14, 60, 14], 1), ("Notes", notes, [110], 1)])
