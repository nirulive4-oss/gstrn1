#!/usr/bin/env python3
"""
app.py — Flask API for the GSTR-1 Multi-Branch Consolidation System.

Reads the local SQLite file produced by tally_xml_to_db.py and serves the
dashboard plus a JSON API.  Binds to 0.0.0.0 so other laptops on the same
office WiFi can reach it.  No internet required.
"""

import os
import re
import socket
import sqlite3

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:                                              # pragma: no cover
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.environ.get("DB_FILE", "gstr1.db")
if not os.path.isabs(DB_FILE):
    DB_FILE = os.path.join(BASE_DIR, DB_FILE)
PORT = int(os.environ.get("PORT", "5000"))
DEBUG = os.environ.get("FLASK_DEBUG", "false").strip().lower() in ("1", "true", "yes")

app = Flask(__name__, static_folder=None)
CORS(app)

# Tally "non-values" treated as a blank company GSTIN (matches the parser and
# the dashboard's isBlankVal rule).
_BLANKISH = {"", "not applicable", "na", "n/a", "0"}


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ok(data, meta=None):
    body = {"status": "ok", "data": data}
    if meta is not None:
        body["meta"] = meta
    return jsonify(body)


def err(message, code=400):
    return jsonify({"status": "error", "message": message}), code


def rows_to_dicts(rows):
    return [dict(r) for r in rows]


def company_clause(alias="v"):
    """A (sql, value) pair selecting one company. Prefers the `company` arg
    (the company identifier = GSTIN if present, else company name); falls back
    to the legacy `gstin` arg. Returns (None, None) when neither is given."""
    company = request.args.get("company")
    if company:
        return (f"COALESCE(NULLIF({alias}.company_gstin,''),"
                f"{alias}.company_name) = ?", company)
    gstin = request.args.get("gstin")
    if gstin:
        return (f"{alias}.company_gstin = ?", gstin)
    return (None, None)


def voucher_filters(alias="v", sales_only=False):
    """WHERE fragment + params from company / month / branch query args."""
    where = [f"{alias}.is_cancelled = 0"]
    params = []
    csql, cval = company_clause(alias)
    month = request.args.get("month")
    branch = request.args.get("branch")
    if csql:
        where.append(csql)
        params.append(cval)
    if month:
        where.append(f"substr({alias}.voucher_date,1,7) = ?")
        params.append(month)
    if branch:
        where.append(f"{alias}.branch = ?")
        params.append(branch)
    if sales_only:
        # Tables 4A/5A/7/6A/8/12 are sales only — credit notes go to CDN /
        # the Sales Summary, never into the B2B/B2C sales tables.
        where.append(f"{alias}.txn_type = 'SALES'")
    return " AND ".join(where), params


def paging():
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    try:
        per_page = min(500, max(1, int(request.args.get("per_page", 50))))
    except ValueError:
        per_page = 50
    return page, per_page


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except OSError:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip = "127.0.0.1"
    finally:
        s.close()
    return ip


# computed per-voucher money columns (correlated subqueries avoid row blow-up)
_MONEY_COLS = """
    (SELECT COALESCE(SUM(amount),0) FROM invoice_items i WHERE i.voucher_id=v.id) AS taxable_value,
    (SELECT COALESCE(SUM(amount),0) FROM tax_entries t WHERE t.voucher_id=v.id AND t.tax_type='IGST') AS igst,
    (SELECT COALESCE(SUM(amount),0) FROM tax_entries t WHERE t.voucher_id=v.id AND t.tax_type='CGST') AS cgst,
    (SELECT COALESCE(SUM(amount),0) FROM tax_entries t WHERE t.voucher_id=v.id AND t.tax_type='SGST') AS sgst,
    (SELECT COALESCE(SUM(amount),0) FROM tax_entries t WHERE t.voucher_id=v.id AND t.tax_type='CESS') AS cess,
    (SELECT COUNT(*) FROM validation_flags f WHERE f.voucher_id=v.id AND f.is_resolved=0) AS flag_count
"""


# ---------------------------------------------------------------------------
# Static / dashboard
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(BASE_DIR, "dashboard.html")


@app.route("/dashboard.html")
def dashboard():
    return send_from_directory(BASE_DIR, "dashboard.html")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

@app.route("/api/health")
def health():
    info = {"status": "running", "db_file": DB_FILE, "db_found": os.path.exists(DB_FILE)}
    if info["db_found"]:
        try:
            conn = get_db()
            info["voucher_count"] = conn.execute(
                "SELECT COUNT(*) c FROM vouchers").fetchone()["c"]
            conn.close()
        except sqlite3.Error as e:
            info["db_found"] = False
            info["error"] = str(e)
    return ok(info)


@app.route("/api/network-info")
def network_info():
    ip = local_ip()
    return ok({
        "local_ip": ip,
        "port": PORT,
        "url": f"http://{ip}:{PORT}",
        "message": "Other laptops on same WiFi can access this URL",
    })


@app.route("/api/companies")
def companies():
    conn = get_db()
    # Every company, including ones with a blank GSTIN. Identity = GSTIN if
    # present, else company name.
    rows = conn.execute(
        """SELECT COALESCE(NULLIF(company_gstin,''), company_name) AS company_id,
                  MAX(COALESCE(company_gstin,'')) AS gstin,
                  MAX(COALESCE(company_name,''))  AS company_name,
                  MAX(COALESCE(supplier_state,'')) AS supplier_state,
                  COUNT(*) AS voucher_count,
                  MIN(voucher_date) AS first_date, MAX(voucher_date) AS last_date
           FROM vouchers
           GROUP BY COALESCE(NULLIF(company_gstin,''), company_name)
           ORDER BY voucher_count DESC""").fetchall()
    conn.close()
    data = []
    for r in rows:
        d = dict(r)
        gstin = (d.get("gstin") or "").strip()
        if gstin.lower() in _BLANKISH:          # treat Tally non-values as blank
            gstin = ""
        name = (d.get("company_name") or "").strip() or "(unnamed company)"
        d["gstin"] = gstin
        d["company_name"] = name
        gpart = gstin if gstin else "No GSTIN"
        d["label"] = f"{name} — {gpart} — {d['voucher_count']:,} vouchers"
        data.append(d)
    return ok(data)


@app.route("/api/branches")
def branches():
    where, params = voucher_filters()
    conn = get_db()
    rows = conn.execute(
        f"SELECT branch, COUNT(*) c FROM vouchers v WHERE {where} "
        f"GROUP BY branch ORDER BY branch", params).fetchall()
    conn.close()
    return ok([{"branch": r["branch"], "count": r["c"]} for r in rows])


@app.route("/api/periods")
def periods():
    # branch/month deliberately ignored — periods depend only on the client
    where = ["is_cancelled = 0"]
    params = []
    csql, cval = company_clause("vouchers")
    if csql:
        where.append(csql)
        params.append(cval)
    conn = get_db()
    rows = conn.execute(
        f"SELECT substr(voucher_date,1,7) AS period, COUNT(*) c FROM vouchers "
        f"WHERE {' AND '.join(where)} GROUP BY period ORDER BY period DESC",
        params).fetchall()
    conn.close()
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    data = []
    for r in rows:
        p = r["period"]
        try:
            y, m = p.split("-")
            label = f"{months[int(m) - 1]} {y}"
        except (ValueError, IndexError):
            label = p
        data.append({"period": p, "label": label, "count": r["c"]})
    return ok(data)


@app.route("/api/summary")
def summary():
    where, params = voucher_filters(sales_only=True)
    conn = get_db()

    kpi = conn.execute(
        f"""SELECT COUNT(*) AS total_invoices,
                   COALESCE(SUM(total_invoice_amount),0) AS total_invoice_value,
                   SUM(gst_classification='B2B') AS b2b_count,
                   SUM(gst_classification='B2C_LARGE') AS b2c_large_count,
                   SUM(gst_classification='B2C_SMALL') AS b2c_small_count,
                   SUM(gst_classification='EXPORT') AS export_count,
                   SUM(gst_classification='EXEMPT') AS exempt_count,
                   SUM(gst_status_uncertain) AS uncertain_count,
                   SUM(has_conflict) AS conflict_count
            FROM vouchers v WHERE {where}""", params).fetchone()

    tax = conn.execute(
        f"""SELECT
              COALESCE(SUM(CASE WHEN t.tax_type='CGST' THEN t.amount END),0) AS cgst_total,
              COALESCE(SUM(CASE WHEN t.tax_type='SGST' THEN t.amount END),0) AS sgst_total,
              COALESCE(SUM(CASE WHEN t.tax_type='IGST' THEN t.amount END),0) AS igst_total,
              COALESCE(SUM(CASE WHEN t.tax_type='CESS' THEN t.amount END),0) AS cess_total
            FROM tax_entries t JOIN vouchers v ON v.id=t.voucher_id
            WHERE {where}""", params).fetchone()

    flags = conn.execute(
        f"""SELECT
              COALESCE(SUM(f.severity='Error' AND f.is_resolved=0),0) AS error_count,
              COALESCE(SUM(f.severity='Warning' AND f.is_resolved=0),0) AS warning_count,
              COALESCE(SUM(f.is_resolved=0),0) AS unresolved_count
            FROM validation_flags f JOIN vouchers v ON v.id=f.voucher_id
            WHERE {where}""", params).fetchone()

    # branch comparison ignores the branch filter (shows all branches)
    bwhere = ["v.is_cancelled = 0", "v.txn_type = 'SALES'"]
    bparams = []
    bcsql, bcval = company_clause("v")
    if bcsql:
        bwhere.append(bcsql)
        bparams.append(bcval)
    if request.args.get("month"):
        bwhere.append("substr(v.voucher_date,1,7) = ?")
        bparams.append(request.args.get("month"))
    bclause = " AND ".join(bwhere)
    branch_rows = conn.execute(
        f"""SELECT v.branch,
                   COUNT(*) AS invoices,
                   COALESCE(SUM(v.total_invoice_amount),0) AS total_value,
                   (SELECT COALESCE(SUM(t.amount),0) FROM tax_entries t
                    JOIN vouchers v2 ON v2.id=t.voucher_id
                    WHERE v2.branch=v.branch AND {bclause.replace('v.','v2.')}) AS total_tax
            FROM vouchers v WHERE {bclause}
            GROUP BY v.branch ORDER BY total_value DESC""",
        bparams + bparams).fetchall()

    # monthly trend ignores month filter (respects gstin + branch)
    twhere = ["v.is_cancelled = 0", "v.txn_type = 'SALES'"]
    tparams = []
    tcsql, tcval = company_clause("v")
    if tcsql:
        twhere.append(tcsql)
        tparams.append(tcval)
    if request.args.get("branch"):
        twhere.append("v.branch = ?")
        tparams.append(request.args.get("branch"))
    trend_rows = conn.execute(
        f"""SELECT substr(v.voucher_date,1,7) AS period,
                   COUNT(*) AS invoice_count,
                   COALESCE(SUM(v.total_invoice_amount),0) AS total_value
            FROM vouchers v WHERE {' AND '.join(twhere)}
            GROUP BY period ORDER BY period DESC LIMIT 12""", tparams).fetchall()

    conn.close()
    return ok({
        "kpi": {k: (round(v, 2) if isinstance(v, float) else (v or 0))
                for k, v in dict(kpi).items()},
        "tax": {**{k: round(v, 2) for k, v in dict(tax).items()},
                "total_tax": round(sum(dict(tax).values()), 2)},
        "flags": {k: (v or 0) for k, v in dict(flags).items()},
        "branches": [dict(r) for r in branch_rows],
        "monthly_trend": list(reversed([dict(r) for r in trend_rows])),
    })


@app.route("/api/sales-summary")
def sales_summary():
    """Split every figure into Sales vs Credit Note (by txn_type) and the
    net (sales - CN), plus the tax break-up and rate-wise slabs the cards
    drill into."""
    where, params = voucher_filters()
    conn = get_db()

    # voucher counts + net amount (incl GST) per txn_type
    counts = {"SALES": 0, "CREDIT_NOTE": 0}
    net_amt = {"SALES": 0.0, "CREDIT_NOTE": 0.0}
    for r in conn.execute(
            f"""SELECT txn_type, COUNT(*) c,
                       COALESCE(SUM(total_invoice_amount),0) amt
                FROM vouchers v WHERE {where} GROUP BY txn_type""", params):
        counts[r["txn_type"]] = r["c"]
        net_amt[r["txn_type"]] = r["amt"]

    # taxable (gross) per txn_type
    taxable = {"SALES": 0.0, "CREDIT_NOTE": 0.0}
    for r in conn.execute(
            f"""SELECT v.txn_type, COALESCE(SUM(i.amount),0) t
                FROM invoice_items i JOIN vouchers v ON v.id=i.voucher_id
                WHERE {where} GROUP BY v.txn_type""", params):
        taxable[r["txn_type"]] = r["t"]

    # tax per txn_type per head
    tax = {"SALES": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0},
           "CREDIT_NOTE": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0}}
    for r in conn.execute(
            f"""SELECT v.txn_type, t.tax_type, COALESCE(SUM(t.amount),0) amt
                FROM tax_entries t JOIN vouchers v ON v.id=t.voucher_id
                WHERE {where} GROUP BY v.txn_type, t.tax_type""", params):
        tax[r["txn_type"]][r["tax_type"].lower()] = r["amt"]

    def breakup(kind):
        b = {"taxable": taxable[kind], **tax[kind]}
        b["total_gst"] = b["cgst"] + b["sgst"] + b["igst"] + b["cess"]
        b["net"] = b["taxable"] + b["total_gst"]
        return b

    sales_b = breakup("SALES")
    cn_b = breakup("CREDIT_NOTE")
    net_b = {k: round(sales_b[k] - cn_b[k], 2) for k in sales_b}

    # rate-wise (per GST slab) per txn_type
    slab_expr = ("CAST(ROUND(CASE WHEN i.cgst_rate>0 OR i.sgst_rate>0 "
                 "THEN i.cgst_rate+i.sgst_rate ELSE i.igst_rate END) AS INT)")
    rate = {"SALES": {}, "CREDIT_NOTE": {}}
    for r in conn.execute(
            f"""SELECT v.txn_type, {slab_expr} slab,
                       COALESCE(SUM(i.amount),0) taxable,
                       COALESCE(SUM(i.amount*i.cgst_rate/100.0),0) cgst,
                       COALESCE(SUM(i.amount*i.sgst_rate/100.0),0) sgst,
                       COALESCE(SUM(i.amount*i.igst_rate/100.0),0) igst,
                       0 cess
                FROM invoice_items i JOIN vouchers v ON v.id=i.voucher_id
                WHERE {where} GROUP BY v.txn_type, slab""", params):
        rate[r["txn_type"]][r["slab"]] = {
            "slab": r["slab"],
            "taxable": round(r["taxable"], 2), "cgst": round(r["cgst"], 2),
            "sgst": round(r["sgst"], 2), "igst": round(r["igst"], 2),
            "cess": round(r["cess"], 2)}

    # Tally-style output-tax breakup: every (tax_type, tax_rate) component
    # from the tax ledgers, per txn_type. Output tax only — Input/ITC ledgers
    # are never imported, and we hard-limit to the four output heads anyway.
    comp = {"SALES": {}, "CREDIT_NOTE": {}}
    for r in conn.execute(
            f"""SELECT v.txn_type, t.tax_type, t.tax_rate,
                       COALESCE(SUM(t.amount),0) amt
                FROM tax_entries t JOIN vouchers v ON v.id=t.voucher_id
                WHERE {where} AND t.tax_type IN ('CGST','SGST','IGST','CESS')
                GROUP BY v.txn_type, t.tax_type, t.tax_rate""", params):
        comp[r["txn_type"]][(r["tax_type"], r["tax_rate"])] = r["amt"]
    conn.close()

    slabs = sorted(set([0, 5, 12, 18, 28])
                   | set(rate["SALES"]) | set(rate["CREDIT_NOTE"]))

    def rate_rows(kind):
        out = []
        for s in slabs:
            row = rate[kind].get(s)
            if row is None:
                row = {"slab": s, "taxable": 0.0, "cgst": 0.0, "sgst": 0.0,
                       "igst": 0.0, "cess": 0.0}
            out.append(row)
        return out

    def net_rate_rows():
        out = []
        for s in slabs:
            sa = rate["SALES"].get(s, {})
            cn = rate["CREDIT_NOTE"].get(s, {})
            out.append({"slab": s, **{k: round((sa.get(k, 0) or 0)
                        - (cn.get(k, 0) or 0), 2)
                        for k in ("taxable", "cgst", "sgst", "igst", "cess")}})
        return out

    def r2(d):
        return {k: round(v, 2) for k, v in d.items()}

    # Output-tax components per (tax_type, rate), ordered CGST, SGST, IGST,
    # CESS then ascending rate — matches Tally's Duties & Taxes summary.
    tax_order = {"CGST": 0, "SGST": 1, "IGST": 2, "CESS": 3}

    def comp_key(k):
        (tt, rt) = k
        return (tax_order.get(tt, 9), rt)

    def components(kind):
        return [{"tax_type": tt, "rate": rt, "amount": round(comp[kind][(tt, rt)], 2)}
                for (tt, rt) in sorted(comp[kind], key=comp_key)]

    def net_components():
        keys = set(comp["SALES"]) | set(comp["CREDIT_NOTE"])
        out = []
        for (tt, rt) in sorted(keys, key=comp_key):
            amt = (comp["SALES"].get((tt, rt), 0) or 0) \
                - (comp["CREDIT_NOTE"].get((tt, rt), 0) or 0)
            out.append({"tax_type": tt, "rate": rt, "amount": round(amt, 2)})
        return out

    return ok({
        "counts": {"sales_invoices": counts["SALES"],
                   "credit_notes": counts["CREDIT_NOTE"]},
        "net_amount": {"sales": round(net_amt["SALES"], 2),
                       "credit_note": round(net_amt["CREDIT_NOTE"], 2),
                       "net_sales": round(net_amt["SALES"]
                                          - net_amt["CREDIT_NOTE"], 2)},
        "tax_breakup": {"sales": r2(sales_b), "credit_note": r2(cn_b),
                        "net_sales": net_b},
        "rate_wise": {"sales": rate_rows("SALES"),
                      "credit_note": rate_rows("CREDIT_NOTE"),
                      "net_sales": net_rate_rows()},
        "tax_components": {"sales": components("SALES"),
                           "credit_note": components("CREDIT_NOTE"),
                           "net_sales": net_components()},
    })


def _records(conn, where, params, classification):
    rows = conn.execute(
        f"""SELECT v.id, v.voucher_number, v.voucher_date, v.party_name,
                   v.party_gstin, v.place_of_supply, v.branch,
                   v.total_invoice_amount, {_MONEY_COLS}
            FROM vouchers v
            WHERE {where} AND v.gst_classification=?
            ORDER BY v.voucher_date, v.voucher_number""",
        params + [classification]).fetchall()
    recs = [dict(r) for r in rows]
    totals = _sum_totals(recs)
    return {"count": len(recs), "totals": totals, "records": recs}


def _records_by_pos(conn, where, params, classification):
    rows = conn.execute(
        f"""SELECT v.place_of_supply,
                   COUNT(*) AS invoice_count,
                   COALESCE(SUM(v.total_invoice_amount),0) AS total_value,
                   COALESCE(SUM((SELECT COALESCE(SUM(amount),0) FROM tax_entries t
                       WHERE t.voucher_id=v.id AND t.tax_type='IGST')),0) AS igst,
                   COALESCE(SUM((SELECT COALESCE(SUM(amount),0) FROM tax_entries t
                       WHERE t.voucher_id=v.id AND t.tax_type='CGST')),0) AS cgst,
                   COALESCE(SUM((SELECT COALESCE(SUM(amount),0) FROM tax_entries t
                       WHERE t.voucher_id=v.id AND t.tax_type='SGST')),0) AS sgst,
                   COALESCE(SUM((SELECT COALESCE(SUM(amount),0) FROM tax_entries t
                       WHERE t.voucher_id=v.id AND t.tax_type='CESS')),0) AS cess
            FROM vouchers v
            WHERE {where} AND v.gst_classification=?
            GROUP BY v.place_of_supply ORDER BY total_value DESC""",
        params + [classification]).fetchall()
    recs = [dict(r) for r in rows]
    totals = {}
    for key in ("invoice_count", "total_value", "igst", "cgst", "sgst", "cess"):
        totals[key] = round(sum(r.get(key, 0) or 0 for r in recs), 2)
    return {"count": len(recs), "totals": totals, "records": recs}


def _records_all(conn, where, params):
    """Every invoice (all GSTR-1 buckets) for the current filters — the 'All'
    tab. Invoice-level, regardless of gst_classification."""
    rows = conn.execute(
        f"""SELECT v.id, v.voucher_number, v.voucher_date, v.party_name,
                   v.party_gstin, v.place_of_supply, v.branch,
                   v.gst_classification, v.txn_type,
                   v.total_invoice_amount, {_MONEY_COLS}
            FROM vouchers v
            WHERE {where}
            ORDER BY v.voucher_date, v.voucher_number""", params).fetchall()
    recs = [dict(r) for r in rows]
    return {"count": len(recs), "totals": _sum_totals(recs), "records": recs}


def _sum_totals(recs):
    totals = {}
    for key in ("taxable_value", "igst", "cgst", "sgst", "cess",
                "total_invoice_amount"):
        totals[key] = round(sum(r.get(key, 0) or 0 for r in recs), 2)
    return totals


@app.route("/api/return-view")
def return_view():
    where, params = voucher_filters(sales_only=True)
    conn = get_db()

    all_inv = _records_all(conn, where, params)
    b2b = _records(conn, where, params, "B2B")
    b2c_large = _records(conn, where, params, "B2C_LARGE")
    b2c_small = _records_by_pos(conn, where, params, "B2C_SMALL")
    # invoice-level rows behind the B2C Small POS summary, for the on-screen
    # drill-down only (the filed/summary output stays as b2c_small above).
    b2c_small_invoices = _records(conn, where, params, "B2C_SMALL")["records"]
    exports = _records(conn, where, params, "EXPORT")
    exempt = _records_by_pos(conn, where, params, "EXEMPT")

    # Credit notes (txn_type='CREDIT_NOTE')
    where_cn, params_cn = voucher_filters(sales_only=False)
    cdnr = _records(conn, where_cn + " AND v.txn_type = 'CREDIT_NOTE'", params_cn, "B2B")
    cdnur = _records(conn, where_cn + " AND v.txn_type = 'CREDIT_NOTE'", params_cn, "B2C_SMALL")

    hsn_rows = conn.execute(
        f"""SELECT i.hsn_code,
                   MAX(i.stock_item_name) AS description,
                   MAX(i.unit) AS unit,
                   COALESCE(SUM(i.quantity),0) AS quantity,
                   COALESCE(SUM(i.amount),0) AS taxable_value,
                   MAX(i.cgst_rate) AS cgst_rate,
                   MAX(i.sgst_rate) AS sgst_rate,
                   MAX(i.igst_rate) AS igst_rate,
                   COALESCE(SUM(i.amount*i.cgst_rate/100.0),0) AS cgst_amt,
                   COALESCE(SUM(i.amount*i.sgst_rate/100.0),0) AS sgst_amt,
                   COALESCE(SUM(i.amount*i.igst_rate/100.0),0) AS igst_amt,
                   0 AS cess_amt
            FROM invoice_items i JOIN vouchers v ON v.id=i.voucher_id
            WHERE {where}
            GROUP BY i.hsn_code ORDER BY taxable_value DESC""", params).fetchall()
    hsn_recs = [dict(r) for r in hsn_rows]
    for r in hsn_recs:
        if not r["hsn_code"]:
            r["hsn_code"] = "(no HSN)"
        for k in ("cgst_amt", "sgst_amt", "igst_amt", "taxable_value", "quantity"):
            r[k] = round(r[k], 2)
    hsn_totals = {}
    for key in ("quantity", "taxable_value", "cgst_amt", "sgst_amt", "igst_amt", "cess_amt"):
        hsn_totals[key] = round(sum(r.get(key, 0) or 0 for r in hsn_recs), 2)

    conn.close()
    return ok({
        "b2b":        {"table": "4A", **b2b},
        "b2c_large":  {"table": "5A", **b2c_large},
        "b2c_small":  {"table": "7",  **b2c_small, "invoices": b2c_small_invoices},
        "exports":    {"table": "6A", **exports},
        "exempt":     {"table": "8",  **exempt},
        "cdnr":       {"table": "9B", **cdnr},
        "cdnur":      {"table": "9C", **cdnur},
        "hsn_summary": {"table": "12", "count": len(hsn_recs),
                        "totals": hsn_totals, "records": hsn_recs},
    })


@app.route("/api/flags")
def flags():
    where, params = voucher_filters()
    extra = []
    sev = request.args.get("severity")
    code = request.args.get("flag_code")
    resolved = request.args.get("resolved")
    if sev:
        extra.append("f.severity = ?")
        params2_extra = [sev]
    else:
        params2_extra = []
    if code:
        extra.append("f.flag_code = ?")
        params2_extra.append(code)
    if resolved is not None and resolved != "":
        extra.append("f.is_resolved = ?")
        params2_extra.append(1 if resolved in ("1", "true", "yes") else 0)
    extra_clause = (" AND " + " AND ".join(extra)) if extra else ""

    page, per_page = paging()
    conn = get_db()
    base = f"""FROM validation_flags f JOIN vouchers v ON v.id=f.voucher_id
               WHERE {where}{extra_clause}"""
    full_params = params + params2_extra
    total = conn.execute(f"SELECT COUNT(*) c {base}", full_params).fetchone()["c"]
    rows = conn.execute(
        f"""SELECT f.id, f.flag_code, f.severity, f.description, f.is_resolved,
                   f.voucher_number, v.party_name, v.branch,
                   v.total_invoice_amount, v.id AS voucher_id, v.voucher_date, v.party_gstin, v.voucher_type
            {base}
            ORDER BY (f.severity='Error') DESC, (f.severity='Warning') DESC,
                     f.flag_code, f.id
            LIMIT ? OFFSET ?""",
        full_params + [per_page, (page - 1) * per_page]).fetchall()
    conn.close()
    
    data = []
    for r in rows:
        d = dict(r)
        desc = d["description"]
        fc = d["flag_code"]
        
        item_name = ""
        field_name = ""
        expected_value = ""
        actual_value = ""
        
        m = re.search(r"'([^']+)'", desc)
        if m:
            item_name = m.group(1)
            
        if fc == "F-01":
            field_name = "party_gstin"
            expected_value = "15-character GSTIN"
            actual_value = str(d.get("party_gstin") or "blank")
        elif fc == "F-02":
            field_name = "place_of_supply"
            expected_value = "Match Supplier State"
            actual_value = "Mismatch"
        elif fc == "F-03":
            field_name = "voucher_number"
            expected_value = "Unique voucher number"
            actual_value = str(d.get("voucher_number") or "")
        elif fc == "F-04":
            field_name = "voucher_date"
            expected_value = "Within selected month"
            actual_value = str(d.get("voucher_date") or "")
        elif fc == "F-05":
            field_name = "tax_entries"
            expected_value = "IGST OR CGST+SGST"
            actual_value = "Both present"
        elif fc == "F-06":
            field_name = "tax_type"
            expected_value = "CGST+SGST (Intra-state)"
            actual_value = "IGST"
        elif fc == "F-07":
            field_name = "tax_type"
            expected_value = "IGST (Inter-state)"
            actual_value = "CGST+SGST"
        elif fc == "F-08":
            field_name = "igst_amount"
            expected_value = "> 0 for Export"
            actual_value = "0.0"
        elif fc == "F-09":
            field_name = "shipping_bill"
            expected_value = "Shipping Bill / Port Code"
            actual_value = "Missing"
        elif fc == "F-10":
            field_name = "tax_amount"
            expected_value = "< Total invoice value"
            actual_value = "Exceeds total value"
        elif fc == "F-11":
            field_name = "gst_classification"
            expected_value = "B2C_LARGE"
            actual_value = "B2C_SMALL"
        elif fc == "F-12":
            field_name = "hsn_code"
            expected_value = "Valid HSN/SAC"
            actual_value = "Blank"
        elif fc == "F-13":
            field_name = "hsn_code"
            expected_value = "4+ digits"
            actual_value = "< 4 digits"
        elif fc == "F-14":
            field_name = "tax_rate"
            expected_value = "Standard slab (5/12/18/28%)"
            actual_value = "Non-standard rate"
        elif fc == "F-15":
            field_name = "mandatory_fields"
            expected_value = "Party Name, POS, Company GSTIN"
            actual_value = "Missing field"
        elif fc == "F-16":
            field_name = "party_gstin"
            expected_value = "GSTIN required for Reverse Charge"
            actual_value = "Blank"
        elif fc == "F-17":
            field_name = "branch"
            expected_value = "Single branch for voucher"
            actual_value = "Multiple branches"
        elif fc == "F-18":
            field_name = "operator_gstin"
            expected_value = "Operator GSTIN for e-commerce"
            actual_value = "Missing"
        elif fc == "F-19":
            field_name = "taxable_amount"
            expected_value = "> 0"
            actual_value = "0.0"
        elif fc == "F-20":
            field_name = "gst_status"
            expected_value = "Determined / Certain"
            actual_value = "Uncertain in Tally"
        elif fc == "F-22":
            field_name = "tax_amount"
            m_f22 = re.search(
                r"Tally auto-computed tax of ₹([0-9.]+) from line items \(Taxable: ₹([0-9.]+)\) but ₹([0-9.]+) was recorded.*Difference: ₹([0-9.]+)\)\. "
                r"\[CGST: ([^|]+) \| comp: ([0-9.]+) \| act: ([0-9.]+) \| diff: ([0-9.]+)\] "
                r"\[SGST: ([^|]+) \| comp: ([0-9.]+) \| act: ([0-9.]+) \| diff: ([0-9.]+)\]", desc)
            if m_f22:
                expected_value = f"₹{m_f22.group(1)}"
                actual_value = f"₹{m_f22.group(3)}"
                d["expected_tax"] = f"(-){m_f22.group(1)}"
                d["taxable_amount"] = f"(-){m_f22.group(2)}"
                d["modified_tax"] = f"(-){m_f22.group(3)}"
                d["diff_tax"] = f"(-){m_f22.group(4)}"
                d["cgst_part"] = m_f22.group(5).strip()
                d["cgst_expected"] = f"(-){m_f22.group(6)}"
                d["cgst_modified"] = f"(-){m_f22.group(7)}"
                d["cgst_diff"] = f"(-){m_f22.group(8)}"
                d["sgst_part"] = m_f22.group(9).strip()
                d["sgst_expected"] = f"(-){m_f22.group(10)}"
                d["sgst_modified"] = f"(-){m_f22.group(11)}"
                d["sgst_diff"] = f"(-){m_f22.group(12)}"
            else:
                # Fallback format: parse from description or use voucher columns
                m_f22b = re.search(
                    r"computed CGST ₹([0-9.]+) from line items but ₹([0-9.]+) recorded.*Difference: ₹([0-9.]+)", desc)
                if m_f22b:
                    c_cmp  = float(m_f22b.group(1))
                    c_rec  = float(m_f22b.group(2))
                    c_diff = float(m_f22b.group(3))
                else:
                    # Last resort: read directly from vouchers table columns
                    conn2 = get_db()
                    vrow = conn2.execute(
                        "SELECT cgst_recorded, cgst_computed, total_invoice_amount "
                        "FROM vouchers WHERE id=?", [d["voucher_id"]]).fetchone()
                    conn2.close()
                    c_rec  = abs(vrow["cgst_recorded"]) if vrow else 0.0
                    c_cmp  = abs(vrow["cgst_computed"])  if vrow else 0.0
                    c_diff = abs(c_rec - c_cmp)

                total_computed = round(c_cmp * 2, 2)   # CGST + SGST
                total_recorded = round(c_rec * 2, 2)
                total_diff     = round(c_diff * 2, 2)

                # taxable_amount: read from vouchers table
                conn3 = get_db()
                vrow2 = conn3.execute(
                    "SELECT total_invoice_amount FROM vouchers WHERE id=?",
                    [d["voucher_id"]]).fetchone()
                conn3.close()
                taxable = abs(vrow2["total_invoice_amount"]) if vrow2 else 0.0

                def fmt(v):
                    return f"(-){v:.2f}"

                expected_value = f"₹{total_computed:.2f}"
                actual_value   = f"₹{total_recorded:.2f}"
                d["expected_tax"]  = fmt(total_computed)
                d["taxable_amount"] = fmt(taxable)
                d["modified_tax"]  = fmt(total_recorded)
                d["diff_tax"]      = fmt(total_diff)
                d["cgst_part"]     = "CGST @ 9 %"
                d["cgst_expected"] = fmt(c_cmp)
                d["cgst_modified"] = fmt(c_rec)
                d["cgst_diff"]     = fmt(c_diff)
                d["sgst_part"]     = "SGST/UTGST @ 9 %"
                d["sgst_expected"] = fmt(c_cmp)
                d["sgst_modified"] = fmt(c_rec)
                d["sgst_diff"]     = fmt(c_diff)
        elif fc == "F-23":
            field_name = "gst_rate"
            expected_value = "Configured GST rate (e.g. 18%)"
            actual_value = "Not Available / 0%"
        elif fc == "F-24":
            field_name = "gst_applicability"
            expected_value = "Applicable / Configured"
            actual_value = "No GST configuration"
        elif fc == "F-25":
            field_name = "tax_rate_source"
            expected_value = "Tally Masters / Item"
            actual_value = "Ledger name fallback / 0"
        elif fc == "F-26":
            field_name = "total_invoice_amount"
            m_bal = re.search(r"party amount ([^ ]+) but sum of sales \+ charges \+ tax = ([^.]+)", desc)
            if m_bal:
                expected_value = m_bal.group(1)
                actual_value = m_bal.group(2)
            else:
                expected_value = "Invoice balances"
                actual_value = "Mismatch"
        elif fc == "F-27":
            field_name = "has_orig_reference"
            expected_value = "Linked to original invoice"
            actual_value = "Missing original invoice reference"
        elif fc == "F-28":
            field_name = "place_of_supply"
            expected_value = "Valid State Name"
            actual_value = "Blank"
        elif fc == "F-29":
            field_name = "hsn_code"
            expected_value = "Service SAC (99xxxx)"
            actual_value = "Goods HSN (<= 97)"
        elif fc == "F-30":
            field_name = "has_irn"
            expected_value = "IRN / e-invoice generated"
            actual_value = "Missing IRN"
        else:
            field_name = "general"
            expected_value = "Valid"
            actual_value = "Invalid"
            
        d["item_name"] = item_name
        d["field_name"] = field_name
        d["expected_value"] = expected_value
        d["actual_value"] = actual_value
        data.append(d)

    return ok(data, meta={
        "page": page, "per_page": per_page, "total": total,
        "pages": max(1, (total + per_page - 1) // per_page),
    })


@app.route("/api/flags/<int:flag_id>/resolve", methods=["POST"])
def resolve_flag(flag_id):
    return _set_resolved(flag_id, 1)


@app.route("/api/flags/<int:flag_id>/unresolve", methods=["POST"])
def unresolve_flag(flag_id):
    return _set_resolved(flag_id, 0)


def _set_resolved(flag_id, value):
    conn = get_db()
    cur = conn.execute("UPDATE validation_flags SET is_resolved=? WHERE id=?",
                       (value, flag_id))
    conn.commit()
    affected = cur.rowcount
    conn.close()
    if affected == 0:
        return err(f"Flag {flag_id} not found", 404)
    return ok({"id": flag_id, "is_resolved": value})


@app.route("/api/vouchers")
def vouchers():
    where, params = voucher_filters()
    classification = request.args.get("classification")
    search = request.args.get("search")
    has_flags = request.args.get("has_flags")
    txn_type = request.args.get("txn_type")
    slab = request.args.get("slab")
    if classification:
        where += " AND v.gst_classification = ?"
        params.append(classification)
    if txn_type:
        where += " AND v.txn_type = ?"
        params.append(txn_type)
    if slab is not None and slab != "":
        # vouchers that contain a line item at this GST slab (%)
        where += (" AND EXISTS (SELECT 1 FROM invoice_items i WHERE "
                  "i.voucher_id=v.id AND CAST(ROUND(CASE WHEN "
                  "i.cgst_rate>0 OR i.sgst_rate>0 THEN i.cgst_rate+i.sgst_rate "
                  "ELSE i.igst_rate END) AS INT) = ?)")
        try:
            params.append(int(round(float(slab))))
        except ValueError:
            params.append(-1)
    if search:
        where += " AND (v.party_name LIKE ? OR v.voucher_number LIKE ? OR v.party_gstin LIKE ?)"
        like = f"%{search}%"
        params += [like, like, like]
    if has_flags == "1":
        where += " AND (SELECT COUNT(*) FROM validation_flags f WHERE f.voucher_id=v.id AND f.is_resolved=0) > 0"
    elif has_flags == "0":
        where += " AND (SELECT COUNT(*) FROM validation_flags f WHERE f.voucher_id=v.id AND f.is_resolved=0) = 0"

    page, per_page = paging()
    conn = get_db()
    total = conn.execute(
        f"SELECT COUNT(*) c FROM vouchers v WHERE {where}", params).fetchone()["c"]
    rows = conn.execute(
        f"""SELECT v.id, v.voucher_number, v.voucher_date, v.party_name,
                   v.party_gstin, v.branch, v.gst_classification, v.txn_type,
                   v.total_invoice_amount, {_MONEY_COLS}
            FROM vouchers v WHERE {where}
            ORDER BY v.voucher_date, v.voucher_number
            LIMIT ? OFFSET ?""",
        params + [per_page, (page - 1) * per_page]).fetchall()
    conn.close()
    data = []
    for r in rows:
        d = dict(r)
        d["total_tax"] = round((d.get("igst", 0) or 0) + (d.get("cgst", 0) or 0)
                               + (d.get("sgst", 0) or 0) + (d.get("cess", 0) or 0), 2)
        data.append(d)
    return ok(data, meta={
        "page": page, "per_page": per_page, "total": total,
        "pages": max(1, (total + per_page - 1) // per_page),
    })


@app.route("/api/vouchers/<int:voucher_id>")
def voucher_detail(voucher_id):
    conn = get_db()
    v = conn.execute(
        f"SELECT v.*, {_MONEY_COLS} FROM vouchers v WHERE v.id=?",
        (voucher_id,)).fetchone()
    if v is None:
        conn.close()
        return err(f"Voucher {voucher_id} not found", 404)
    items = conn.execute(
        "SELECT * FROM invoice_items WHERE voucher_id=? ORDER BY id",
        (voucher_id,)).fetchall()
    # Fetch all tax entries (including the rate_source column)
    taxes = conn.execute(
        "SELECT * FROM tax_entries WHERE voucher_id=? ORDER BY id",
        (voucher_id,)).fetchall()
    vflags = conn.execute(
        "SELECT * FROM validation_flags WHERE voucher_id=? ORDER BY flag_code",
        (voucher_id,)).fetchall()
    conn.close()
    data = dict(v)
    data["total_tax"] = round((data.get("igst", 0) or 0) + (data.get("cgst", 0) or 0)
                              + (data.get("sgst", 0) or 0) + (data.get("cess", 0) or 0), 2)
    data["items"] = rows_to_dicts(items)
    data["taxes"] = rows_to_dicts(taxes)
    data["flags"] = rows_to_dicts(vflags)
    return ok(data)


@app.route("/api/vouchers/<int:voucher_id>/tax-breakup")
def voucher_tax_breakup(voucher_id):
    conn = get_db()
    rows = conn.execute(
        "SELECT line_name, line_amount, cgst_rate, sgst_rate, igst_rate, cess_rate, "
        "       cgst_amount, sgst_amount, igst_amount, cess_amount, source_type "
        "FROM invoice_item_tax "
        "WHERE voucher_id=? "
        "ORDER BY source_type, line_name",
        (voucher_id,)).fetchall()
    conn.close()
    
    lines = [dict(r) for r in rows]
    
    totals = {
        "cgst": sum(r["cgst_amount"] for r in lines),
        "sgst": sum(r["sgst_amount"] for r in lines),
        "igst": sum(r["igst_amount"] for r in lines),
        "cess": sum(r["cess_amount"] for r in lines)
    }
    for k in totals:
        totals[k] = round(totals[k], 2)
        
    return ok({
        "lines": lines,
        "totals": totals
    })


@app.errorhandler(404)
def not_found(_e):
    if request.path.startswith("/api/"):
        return err("Not found", 404)
    return send_from_directory(BASE_DIR, "dashboard.html")


if __name__ == "__main__":
    ip = local_ip()
    print("=" * 56)
    print("  GSTR-1 API server — Trofeo Solution")
    print(f"  Database : {DB_FILE}  (found={os.path.exists(DB_FILE)})")
    print(f"  Local    : http://127.0.0.1:{PORT}")
    print(f"  Network  : http://{ip}:{PORT}   <- use this on other laptops")
    print("=" * 56)
    app.run(host="0.0.0.0", port=PORT, debug=DEBUG)
