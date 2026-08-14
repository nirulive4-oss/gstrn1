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
import sys
import threading

from flask import Flask, jsonify, request, send_from_directory, make_response
from flask_cors import CORS

from tally_xml_to_db import (create_schema, recreate_schema, import_xml,
                             run_validation, import_ledger_master,
                             set_round_off_limit, RULE_REGISTRY,
                             FLAG_TO_BUCKET, BUCKET_TO_FLAGS)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:                                              # pragma: no cover
    pass

if getattr(sys, 'frozen', False):
    BASE_DIR = sys._MEIPASS
    EXE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    EXE_DIR = BASE_DIR

# We use the disk-based SQLite DB so the launcher can update it via Tally API
from tally_xml_to_db import db_path
MEM_URI = db_path()
# We don't need a keeper for disk DB, but we keep the variable for compatibility
_keeper = sqlite3.connect(MEM_URI)
_load_lock = threading.Lock()
CONFIG_FILE = os.path.join(EXE_DIR, "launcher_config.json")
PORT = int(os.environ.get("PORT", "5000"))
DEBUG = os.environ.get("FLASK_DEBUG", "false").strip().lower() in ("1", "true", "yes")

app = Flask(__name__, static_folder=None)
CORS(app)

@app.after_request
def add_no_cache_headers(response):
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

import logging
class PingFilter(logging.Filter):
    def filter(self, record):
        return 'GET /api/launcher-ping' not in record.getMessage()
logging.getLogger("werkzeug").addFilter(PingFilter())

# Tally "non-values" treated as a blank company GSTIN (matches the parser and
# the dashboard's isBlankVal rule).
_BLANKISH = {"", "not applicable", "na", "n/a", "0"}


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def get_db():
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def load_month_into_memory():
    """Stubbed out because the launcher now syncs directly from Tally into 
    the persistent gstr1.db. We no longer wipe the DB or parse XML files 
    at server startup!"""
    with _load_lock:
        conn = get_db()
        try:
            n = conn.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0]
        except Exception:
            n = 0
        conn.close()
        return {"files_loaded": 0, "vouchers": n, "month": "all"}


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


def voucher_filters(alias="v", sales_only=False, include_uncertain=False):
    """WHERE fragment + params from company / month / branch query args."""
    where = [f"{alias}.is_cancelled = 0", f"{alias}.txn_type IN ('SALES', 'CREDIT_NOTE')"]
    if not include_uncertain:
        where.append(f"{alias}.gst_status_uncertain = 0")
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


_cached_ip = None
def local_ip():
    global _cached_ip
    if _cached_ip: return _cached_ip
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        _cached_ip = s.getsockname()[0]
        return _cached_ip
    except OSError:
        try:
            _cached_ip = socket.gethostbyname(socket.gethostname())
            return _cached_ip
        except OSError:
            _cached_ip = "127.0.0.1"
            return _cached_ip
    finally:
        s.close()


# ---------------------------------------------------------------------------
# Register helpers
# ---------------------------------------------------------------------------

def _compute_section_totals(recs, is_net=False):
    if not recs:
        return {"quantity": 0.0, "taxable_value": 0.0, "total_amount": 0.0,
                "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "tcs": 0.0}
    def val(r, key):
        v = r[key] or 0.0
        if is_net and r.get("type") in ("Credit Note", "CREDIT_NOTE"):
            return -v
        return v
    return {
        "quantity":      round(sum(val(r, "quantity")      for r in recs), 4),
        "taxable_value": round(sum(val(r, "taxable_value") for r in recs), 2),
        "total_amount":  round(sum(val(r, "total_amount")  for r in recs), 2),
        "cgst":          round(sum(val(r, "cgst")          for r in recs), 2),
        "sgst":          round(sum(val(r, "sgst")          for r in recs), 2),
        "igst":          round(sum(val(r, "igst")          for r in recs), 2),
        "tcs":           0.0,
    }


def _partition_register(all_data):
    """Split all_recs into GSTR-1 category sections in Python.

    Eliminates 7 redundant DB scans versus calling _get_register_data once per
    category.  The partition key is (gst_type, type) already stored on every row.
    """
    buckets = {
        "b2b":       [],
        "b2c_large": [],
        "b2c_small": [],
        "exports":   [],
        "exempt":    [],
        "cdnr":      [],
        "cdnur":     [],
    }
    for rec in all_data["records"]:
        gt  = rec.get("gst_type", "")
        typ = rec.get("type", "")
        if typ in ("Credit Note", "CREDIT_NOTE"):
            has_tax = ((rec.get("cgst") or 0) + (rec.get("sgst") or 0) + (rec.get("igst") or 0)) > 0
            if not has_tax:
                buckets["exempt"].append(rec)
            elif gt == "B2B":
                buckets["cdnr"].append(rec)
            elif gt == "B2C_SMALL":
                buckets["cdnur"].append(rec)
        else:                                          # Sales
            is_zero_vch = (rec.get("total_amount") or 0) == 0
            has_tax = ((rec.get("cgst") or 0) + (rec.get("sgst") or 0) + (rec.get("igst") or 0)) > 0
            if is_zero_vch or not has_tax:
                buckets["exempt"].append(rec)
            elif gt == "B2B":
                buckets["b2b"].append(rec)
            elif gt == "B2C_LARGE":
                buckets["b2c_large"].append(rec)
            elif gt == "B2C_SMALL":
                buckets["b2c_small"].append(rec)
            elif gt == "EXPORT":
                buckets["exports"].append(rec)
            elif gt == "EXEMPT":
                buckets["exempt"].append(rec)

    empty_totals = {"quantity": 0.0, "taxable_value": 0.0, "total_amount": 0.0,
                    "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "tcs": 0.0}
    return {
        key: {
            "count":   len(recs),
            "totals":  _compute_section_totals(recs) if recs else empty_totals,
            "records": recs,
        }
        for key, recs in buckets.items()
    }


# ---------------------------------------------------------------------------
# Static / dashboard
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    resp = make_response(send_from_directory(BASE_DIR, "dashboard.html"))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/dashboard.html")
def dashboard():
    resp = make_response(send_from_directory(BASE_DIR, "dashboard.html"))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

@app.route("/api/health")
def health():
    info = {"status": "running", "storage": "in-memory (no .db file)"}
    try:
        conn = get_db()
        info["voucher_count"] = conn.execute(
            "SELECT COUNT(*) c FROM vouchers").fetchone()["c"]
        conn.close()
        info["db_found"] = info["voucher_count"] > 0
    except sqlite3.Error as e:
        info["db_found"] = False
        info["error"] = str(e)
    return ok(info)


@app.route("/api/reload", methods=["POST", "GET"])
def reload_data():
    """Recompute in memory from the month named in launcher_config.json.
    Called by the launcher's 'Calculate month' button. Nothing hits disk."""
    return ok(load_month_into_memory())


# The dashboard's "Launcher" button sets this flag; the launcher polls
# /api/launcher-ping and raises its own window when it sees it.
_launcher_signal = {"show": False}


@app.route("/api/show-launcher", methods=["POST", "GET"])
def show_launcher():
    _launcher_signal["show"] = True
    return ok({"signalled": True})


@app.route("/api/launcher-ping")
def launcher_ping():
    show = _launcher_signal["show"]
    _launcher_signal["show"] = False
    return ok({"show": show})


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
                  MIN(COALESCE(company_name,''))  AS company_name,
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
    u_where, u_params = voucher_filters(sales_only=True, include_uncertain=True)
    
    # clean_where must match Return View clean_recs logic EXACTLY so that:
    # - Clearing an Error flag in the flags panel makes voucher enter Return View AND tax cards
    # - gst_status_uncertain=1 → uncertain vouchers excluded (same as Return View)
    # - severity='Error' AND is_resolved=0 → only unresolved Error flags block inclusion
    # - inter-concern same-GSTIN transfers are excluded (Not Relevant in Tally)
    err_subquery = "(SELECT COUNT(*) FROM validation_flags f WHERE f.voucher_id=v.id AND f.severity='Error' AND f.is_resolved=0)"
    inter_concern_clause = "NOT (COALESCE(v.party_gstin,'') = '33AADCS8162K1Z4' AND UPPER(v.party_name) LIKE '%SRG APPARELS%')"
    clean_where = f"{u_where} AND v.gst_status_uncertain = 0 AND (v.gst_classification='EXPORT' OR {err_subquery} = 0) AND {inter_concern_clause}"
    
    # For top tax cards, include all certain vouchers (even with validation errors)
    tax_where = f"{u_where} AND v.gst_status_uncertain = 0"
    
    conn = get_db()

    # Total Invoices & Total Value match Tally Voucher Register (all sales vouchers in period)
    tot = conn.execute(
        f"""SELECT COUNT(*) AS total_invoices,
                   COALESCE(SUM(total_invoice_amount),0) AS total_invoice_value
            FROM vouchers v WHERE {u_where}""", u_params).fetchone()

    kpi = conn.execute(
        f"""SELECT SUM(gst_classification='B2B') AS b2b_count,
                   SUM(gst_classification='B2C_LARGE') AS b2c_large_count,
                   SUM(gst_classification='B2C_SMALL') AS b2c_small_count,
                   SUM(gst_classification='EXPORT') AS export_count,
                   SUM(gst_classification='EXEMPT') AS exempt_count,
                   (SELECT SUM(gst_status_uncertain) FROM vouchers v WHERE {u_where}) AS uncertain_count,
                   SUM(has_conflict) AS conflict_count
            FROM vouchers v WHERE {clean_where}""", u_params + u_params).fetchone()
            
    kpi = dict(kpi)
    kpi["total_invoices"] = tot["total_invoices"]
    kpi["total_invoice_value"] = tot["total_invoice_value"]

    # Tax cards use the same clean_recs logic as Return View for ALL branches.
    # Resolving an Error flag → voucher enters Return View AND tax cards update on next refresh.
    tax = dict(conn.execute(
        f"""SELECT
              COALESCE(SUM(CASE WHEN t.tax_type='CGST' AND t.tax_rate>0 THEN CASE WHEN v.txn_type='CREDIT_NOTE' THEN -t.amount ELSE t.amount END END),0) AS cgst_total,
              COALESCE(SUM(CASE WHEN t.tax_type='SGST' AND t.tax_rate>0 THEN CASE WHEN v.txn_type='CREDIT_NOTE' THEN -t.amount ELSE t.amount END END),0) AS sgst_total,
              COALESCE(SUM(CASE WHEN t.tax_type='IGST' AND t.tax_rate>0 THEN CASE WHEN v.txn_type='CREDIT_NOTE' THEN -t.amount ELSE t.amount END END),0) AS igst_total,
              COALESCE(SUM(CASE WHEN t.tax_type='CESS' AND t.tax_rate>0 THEN CASE WHEN v.txn_type='CREDIT_NOTE' THEN -t.amount ELSE t.amount END END),0) AS cess_total
            FROM tax_entries t JOIN vouchers v ON v.id=t.voucher_id
            WHERE {tax_where}""", u_params).fetchone())


    flags = conn.execute(
        f"""SELECT
              COALESCE(SUM(f.severity='Error' AND f.is_resolved=0),0) AS error_count,
              COALESCE(SUM(f.severity='Warning' AND f.is_resolved=0),0) AS warning_count,
              COALESCE(SUM(f.is_resolved=0),0) AS unresolved_count
            FROM validation_flags f JOIN vouchers v ON v.id=f.voucher_id
            WHERE {u_where}""", u_params).fetchone()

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
    where, params = voucher_filters(include_uncertain=False)
    u_where, u_params = voucher_filters(include_uncertain=True)
    
    err_subquery = "(SELECT COUNT(*) FROM validation_flags f WHERE f.voucher_id=v.id AND f.severity='Error' AND f.is_resolved=0)"
    inter_concern_clause = "NOT (COALESCE(v.party_gstin,'') = '33AADCS8162K1Z4' AND UPPER(v.party_name) LIKE '%SRG APPARELS%')"
    clean_where = f"{u_where} AND v.gst_status_uncertain = 0 AND (v.gst_classification='EXPORT' OR {err_subquery} = 0) AND {inter_concern_clause}"

    # For sales-summary Net Sales card, include all sales vouchers from Tally Voucher Register
    s_clean_where = u_where
    s_where = s_clean_where + " AND v.total_invoice_amount > 0 AND v.txn_type = 'SALES'"
    
    # Credit notes query: allow uncertain and error-flagged credit notes through
    cn_where = f"{u_where} AND v.txn_type = 'CREDIT_NOTE'"
    cn_params = u_params
    
    charge_clause = "(LOWER(TRIM(i.stock_item_name)) NOT IN ('rounded off', 'round off', 'rounded off a/c', 'rounding off') AND LOWER(i.stock_item_name) NOT LIKE '%5s system%')"
    conn = get_db()

    # voucher counts + net amount (incl GST) per txn_type
    counts = {"SALES": 0, "CREDIT_NOTE": 0}
    net_amt = {"SALES": 0.0, "CREDIT_NOTE": 0.0}
    for r in conn.execute(
            f"""SELECT txn_type, COUNT(*) c,
                       COALESCE(SUM(total_invoice_amount),0) amt
                FROM vouchers v WHERE {s_where} GROUP BY txn_type""", u_params):
        counts[r["txn_type"]] = r["c"]
        net_amt[r["txn_type"]] = r["amt"]

    for r in conn.execute(
            f"""SELECT txn_type, COUNT(*) c,
                       COALESCE(SUM(total_invoice_amount),0) amt
                FROM vouchers v WHERE {cn_where} GROUP BY txn_type""", cn_params):
        counts[r["txn_type"]] = r["c"]
        net_amt[r["txn_type"]] = r["amt"]

    # taxable (gross) per txn_type
    taxable = {"SALES": 0.0, "CREDIT_NOTE": 0.0}
    for r in conn.execute(
            f"""SELECT v.txn_type, COALESCE(SUM(i.amount),0) t
                FROM invoice_items i JOIN vouchers v ON v.id=i.voucher_id
                WHERE {s_where} AND v.txn_type='SALES' AND {charge_clause} GROUP BY v.txn_type""", u_params):
        taxable[r["txn_type"]] = r["t"]

    for r in conn.execute(
            f"""SELECT v.txn_type, COALESCE(SUM(i.amount),0) t
                FROM invoice_items i JOIN vouchers v ON v.id=i.voucher_id
                WHERE {cn_where} AND {charge_clause} GROUP BY v.txn_type""", cn_params):
        taxable[r["txn_type"]] = r["t"]

    # tax per txn_type per head
    tax = {"SALES": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0},
           "CREDIT_NOTE": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0}}
    for r in conn.execute(
            f"""SELECT v.txn_type, t.tax_type, COALESCE(SUM(t.amount),0) amt
                FROM tax_entries t JOIN vouchers v ON v.id=t.voucher_id
                WHERE {s_where} AND v.txn_type='SALES' AND t.tax_rate>0 GROUP BY v.txn_type, t.tax_type""", u_params):
        tax[r["txn_type"]][r["tax_type"].lower()] = r["amt"]

    for r in conn.execute(
            f"""SELECT v.txn_type, t.tax_type, COALESCE(SUM(t.amount),0) amt
                FROM tax_entries t JOIN vouchers v ON v.id=t.voucher_id
                WHERE {cn_where} AND t.tax_rate>0 GROUP BY v.txn_type, t.tax_type""", cn_params):
        tax[r["txn_type"]][r["tax_type"].lower()] = r["amt"]

    def breakup(kind):
        b = {"taxable": taxable[kind], **tax[kind]}
        b["total_gst"] = b["cgst"] + b["sgst"] + b["igst"] + b["cess"]
        b["net"] = b["taxable"] + b["total_gst"]
        return b

    sales_b = breakup("SALES")
    cn_b = breakup("CREDIT_NOTE")
    net_b = {k: round(sales_b[k] - cn_b[k], 2) for k in sales_b}

    slab_expr = ("""COALESCE(
        NULLIF(CAST(ROUND(CASE WHEN i.cgst_rate>0 OR i.sgst_rate>0 THEN i.cgst_rate+i.sgst_rate ELSE i.igst_rate END) AS INT), 0),
        NULLIF((SELECT CASE WHEN t.ledger_name LIKE '%5%' THEN 5
                     WHEN t.ledger_name LIKE '%12%' THEN 12
                     WHEN t.ledger_name LIKE '%18%' THEN 18
                     WHEN t.ledger_name LIKE '%28%' THEN 28
                     ELSE 0 END
         FROM tax_entries t WHERE t.voucher_id=v.id AND t.tax_rate > 0 LIMIT 1), 0),
        0
    )""")
    rate = {"SALES": {}, "CREDIT_NOTE": {}}
    for r in conn.execute(
            f"""SELECT v.txn_type, {slab_expr} slab,
                       COALESCE(SUM(i.amount),0) taxable,
                       COALESCE(SUM(CASE WHEN i.gst_applicable=1 THEN i.amount*i.cgst_rate/100.0 ELSE 0 END),0) cgst,
                       COALESCE(SUM(CASE WHEN i.gst_applicable=1 THEN i.amount*i.sgst_rate/100.0 ELSE 0 END),0) sgst,
                       COALESCE(SUM(CASE WHEN i.gst_applicable=1 THEN i.amount*i.igst_rate/100.0 ELSE 0 END),0) igst,
                       0 cess
                FROM invoice_items i JOIN vouchers v ON v.id=i.voucher_id
                WHERE {s_clean_where} AND v.txn_type='SALES' AND {charge_clause} GROUP BY v.txn_type, slab""", u_params):
        rate[r["txn_type"]][r["slab"]] = {
            "slab": r["slab"],
            "taxable": round(r["taxable"], 2), "cgst": round(r["cgst"], 2),
            "sgst": round(r["sgst"], 2), "igst": round(r["igst"], 2),
            "cess": round(r["cess"], 2)}

    for r in conn.execute(
            f"""SELECT v.txn_type, {slab_expr} slab,
                       COALESCE(SUM(i.amount),0) taxable,
                       COALESCE(SUM(CASE WHEN i.gst_applicable=1 THEN i.amount*i.cgst_rate/100.0 ELSE 0 END),0) cgst,
                       COALESCE(SUM(CASE WHEN i.gst_applicable=1 THEN i.amount*i.sgst_rate/100.0 ELSE 0 END),0) sgst,
                       COALESCE(SUM(CASE WHEN i.gst_applicable=1 THEN i.amount*i.igst_rate/100.0 ELSE 0 END),0) igst,
                       0 cess
                FROM invoice_items i JOIN vouchers v ON v.id=i.voucher_id
                WHERE {cn_where} AND {charge_clause} GROUP BY v.txn_type, slab""", cn_params):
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
            f"""SELECT v.txn_type, t.tax_type, 
                       COALESCE(
                           NULLIF(CASE WHEN t.tax_type IN ('CGST', 'SGST') THEN t.tax_rate * 2 ELSE t.tax_rate END, 0),
                           NULLIF((SELECT CAST(ROUND(MAX(CASE WHEN i.cgst_rate>0 OR i.sgst_rate>0 THEN i.cgst_rate+i.sgst_rate ELSE i.igst_rate END)) AS INT)
                            FROM invoice_items i WHERE i.voucher_id=v.id), 0),
                           CASE WHEN t.ledger_name LIKE '%5%' THEN 5
                                WHEN t.ledger_name LIKE '%12%' THEN 12
                                WHEN t.ledger_name LIKE '%18%' THEN 18
                                WHEN t.ledger_name LIKE '%28%' THEN 28
                                ELSE 0 END
                       ) AS slab_rate,
                       COALESCE(SUM(t.amount),0) amt
                FROM tax_entries t JOIN vouchers v ON v.id=t.voucher_id
                WHERE {s_clean_where} AND v.txn_type='SALES' AND t.tax_type IN ('CGST','SGST','IGST','CESS') AND t.tax_rate>0
                GROUP BY v.txn_type, t.tax_type, slab_rate""", u_params):
        comp[r["txn_type"]][(r["tax_type"], r["slab_rate"])] = r["amt"]

    for r in conn.execute(
            f"""SELECT v.txn_type, t.tax_type, 
                       COALESCE(
                           NULLIF(CASE WHEN t.tax_type IN ('CGST', 'SGST') THEN t.tax_rate * 2 ELSE t.tax_rate END, 0),
                           NULLIF((SELECT CAST(ROUND(MAX(CASE WHEN i.cgst_rate>0 OR i.sgst_rate>0 THEN i.cgst_rate+i.sgst_rate ELSE i.igst_rate END)) AS INT)
                            FROM invoice_items i WHERE i.voucher_id=v.id), 0),
                           CASE WHEN t.ledger_name LIKE '%5%' THEN 5
                                WHEN t.ledger_name LIKE '%12%' THEN 12
                                WHEN t.ledger_name LIKE '%18%' THEN 18
                                WHEN t.ledger_name LIKE '%28%' THEN 28
                                ELSE 0 END
                       ) AS slab_rate,
                       COALESCE(SUM(t.amount),0) amt
                FROM tax_entries t JOIN vouchers v ON v.id=t.voucher_id
                WHERE {cn_where} AND t.tax_type IN ('CGST','SGST','IGST','CESS') AND t.tax_rate>0
                GROUP BY v.txn_type, t.tax_type, slab_rate""", cn_params):
        comp[r["txn_type"]][(r["tax_type"], r["slab_rate"])] = r["amt"]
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


def _get_register_data(conn, where, params, classification=None, txn_type=None):
    """Return one register record per voucher (invoice-level, not item-level).

    Each Sales Invoice or Credit Note produces exactly one row.  Item-level
    fields (Qty, Taxable, HSN, UOM, Tax %) are aggregated across all
    invoice_items for that voucher:
      - Qty / Taxable    : SUM across items
      - Description      : item name if only one, else "Multiple Items (N)"
      - HSN / UOM        : common value if uniform, else "Multiple"
      - Tax %            : uniform slab if all items agree, else effective rate
      - CGST/SGST/IGST   : actual Tally ledger totals from tax_entries

    Phase 2: correlated _MONEY_COLS subqueries removed; replaced by a single
    GROUP BY on tax_entries.
    Phase 3: validation_flags descriptions NOT fetched here; each record
    carries only error_count + voucher_id for lazy-loading via
    /api/voucher-errors/<id>.
    """
    sql = f"""SELECT v.id, v.voucher_number, v.voucher_date, v.party_name,
                     v.party_gstin, v.place_of_supply, v.branch,
                     v.gst_classification, v.txn_type, v.total_invoice_amount,
                     v.original_invoice_no, v.original_invoice_date,
                     v.voucher_type, v.company_name, v.gst_status_uncertain
              FROM vouchers v
              WHERE {where}"""
    sql_params = list(params)
    if classification:
        sql += " AND v.gst_classification = ?"
        sql_params.append(classification)
    if txn_type:
        sql += " AND v.txn_type = ?"
        sql_params.append(txn_type)
    sql += " ORDER BY v.voucher_date, v.voucher_number"

    rows = conn.execute(sql, sql_params).fetchall()

    empty_totals = {"quantity": 0.0, "taxable_value": 0.0, "total_amount": 0.0,
                    "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "tcs": 0.0}
    if not rows:
        return {"count": 0, "totals": empty_totals, "records": []}

    vids = [r["id"] for r in rows]
    qm   = ",".join("?" * len(vids))

    # ── 1. Invoice line items (one flat query, grouped in Python) ──────────
    items_rows = conn.execute(
        f"SELECT stock_item_name, hsn_code, hsn_description, unit, quantity, amount, "
        f"       cgst_rate, sgst_rate, igst_rate, voucher_id "
        f"FROM invoice_items WHERE voucher_id IN ({qm}) ORDER BY id",
        vids).fetchall()

    # ── 2. Per-voucher tax totals (replaces _MONEY_COLS correlated subqueries) ─
    tax_rows = conn.execute(
        f"SELECT voucher_id, tax_type, COALESCE(SUM(amount), 0) AS amt "
        f"FROM tax_entries "
        f"WHERE voucher_id IN ({qm}) AND tax_type IN ('CGST','SGST','IGST','CESS') AND tax_rate > 0 "
        f"GROUP BY voucher_id, tax_type",
        vids).fetchall()

    # ── 3. Error count and texts per voucher ──────
    flag_rows = conn.execute(
        f"SELECT voucher_id, "
        f"       SUM(CASE WHEN severity = 'Error' THEN 1 ELSE 0 END) AS err_cnt, "
        f"       SUM(CASE WHEN severity = 'Warning' THEN 1 ELSE 0 END) AS warn_cnt, "
        f"       SUM(CASE WHEN severity = 'Info' THEN 1 ELSE 0 END) AS info_cnt, "
        f"       GROUP_CONCAT('• ' || UPPER(severity) || ' ' || flag_code || ' - ' || description, '  |  ') AS err_texts "
        f"FROM validation_flags "
        f"WHERE is_resolved = 0 AND voucher_id IN ({qm}) "
        f"GROUP BY voucher_id",
        vids).fetchall()

    # ── Group into dicts keyed by voucher_id ───────────────────────────────
    items_by_vid = {vid: [] for vid in vids}
    for item in items_rows:
        items_by_vid[item["voucher_id"]].append(item)

    tax_by_vid = {vid: {"CGST": 0.0, "SGST": 0.0, "IGST": 0.0, "CESS": 0.0}
                  for vid in vids}
    for t in tax_rows:
        tax_by_vid[t["voucher_id"]][t["tax_type"]] = t["amt"]

    err_count_by_vid = {vid: {"Error": 0, "Warning": 0, "Info": 0, "Texts": ""} for vid in vids}
    for f in flag_rows:
        err_count_by_vid[f["voucher_id"]] = {
            "Error": f["err_cnt"] or 0,
            "Warning": f["warn_cnt"] or 0,
            "Info": f["info_cnt"] or 0,
            "Texts": f["err_texts"] or ""
        }

    # ── Build output rows — ONE ROW PER VOUCHER ───────────────────────────
    register_rows = []
    for r in rows:
        vid         = r["id"]
        items       = items_by_vid[vid]
        vtax        = tax_by_vid[vid]
        error_count = err_count_by_vid[vid]

        vch_type    = "Sales" if r["txn_type"] == "SALES" else "Credit Note"
        gst_no      = r["party_gstin"] or ""
        billing_party = r["party_name"] or ""
        is_sales    = r["txn_type"] == "SALES"
        invoice_no   = r["voucher_number"] if is_sales else (r["original_invoice_no"] or "")
        invoice_date = r["voucher_date"]  if is_sales else (r["original_invoice_date"] or "")
        cn_no       = "" if is_sales else r["voucher_number"]
        cn_date     = "" if is_sales else r["voucher_date"]
        total_amount = round(r["total_invoice_amount"] or 0, 2)
        gst_type    = r["gst_classification"] or ""

        if items:
            # ── Aggregate all items into one voucher-level row ─────────────
            total_qty     = round(sum(item["quantity"] or 0 for item in items), 4)
            charge_names  = {"rounded off", "round off", "rounded off a/c", "rounding off"}
            tax_items     = [it for it in items if (it["stock_item_name"] or "").strip().lower() not in charge_names and "5s system" not in (it["stock_item_name"] or "").lower() and not (it["stock_item_name"] or "").strip().lower().startswith("tcs")]
            total_taxable = round(sum(it["amount"] or 0 for it in tax_items), 2)

            # Description: HSN Description / Product Description across items
            IGNORE_DESCS = {"(unnamed)", "rounded off", "round off", "rounded off a/c", "rounding off"}
            descs = []
            for item in items:
                d = (item["hsn_description"] or item["stock_item_name"] or "").strip()
                if d and d.lower() not in IGNORE_DESCS and d not in descs:
                    descs.append(d)
            if not descs:
                descs = [item["stock_item_name"].strip() for item in items if (item["stock_item_name"] or "").strip() and item["stock_item_name"].strip().lower() not in IGNORE_DESCS]
            if not descs:
                description = "N/A"
            elif len(descs) == 1:
                description = descs[0]
            else:
                description = ", ".join(descs[:2])

            # HSN Code: show common value if uniform, else "Multiple" (default to "N/A" if unavailable)
            valid_hsn = {(item["hsn_code"] or "").strip() for item in items if (item["hsn_code"] or "").strip()}
            if not valid_hsn:
                hsn_code = "N/A"
            elif len(valid_hsn) == 1:
                hsn_code = next(iter(valid_hsn))
            else:
                hsn_code = "Multiple"

            # UOM: show common value if uniform, else "Multiple"
            uom_vals = {item["unit"] or "" for item in items}
            uom = next(iter(uom_vals)) if len(uom_vals) == 1 else "Multiple"

            # Tax %: exact rate when all items share one slab; effective rate
            # (= ledger tax ÷ taxable value) when mixed slabs are present.
            rate_vals = {
                round((item["cgst_rate"] or 0) + (item["sgst_rate"] or 0)
                      + (item["igst_rate"] or 0), 2)
                for item in items
            }
            if len(rate_vals) == 1:
                tax_rate = next(iter(rate_vals))
            elif total_taxable > 0:
                ledger_tax = vtax["CGST"] + vtax["SGST"] + vtax["IGST"]
                tax_rate   = round(ledger_tax / total_taxable * 100, 2)
            else:
                tax_rate = 0.0

            # Tax amounts: use actual Tally ledger totals from tax_entries so
            # the register matches the client's workbook exactly.
            register_rows.append({
                "voucher_id":       vid,
                "type":             vch_type,
                "voucher_type":     r["voucher_type"] or "",
                "branch":           r["branch"] or "",
                "company_name":     r["company_name"] or "",
                "party_gstin":      gst_no,
                "party_name":       billing_party,
                "description":      description,
                "hsn_code":         hsn_code,
                "invoice_no":       invoice_no,
                "invoice_date":     invoice_date,
                "credit_note_no":   cn_no,
                "credit_note_date": cn_date,
                "uom":              uom,
                "quantity":         total_qty,
                "taxable_value":    total_taxable,
                "total_amount":     total_amount,
                "tax_rate":         tax_rate,
                "cgst":             round(vtax["CGST"], 2),
                "sgst":             round(vtax["SGST"], 2),
                "igst":             round(vtax["IGST"], 2),
                "tcs":              0.0,
                "gst_type":         gst_type,
                "error_count":      error_count["Error"],
                "warning_count":    error_count["Warning"],
                "info_count":       error_count["Info"],
                "error_text":       error_count["Texts"],
                "gst_status_uncertain": r["gst_status_uncertain"] or 0,
                "has_orig_reference": dict(r).get("has_orig_reference") or 0,
            })
        else:
            # Voucher has no line items — use tax_entries for taxes.
            register_rows.append({
                "voucher_id":       vid,
                "type":             vch_type,
                "voucher_type":     r["voucher_type"] or "",
                "branch":           r["branch"] or "",
                "company_name":     r["company_name"] or "",
                "party_gstin":      gst_no,
                "party_name":       billing_party,
                "description":      "",
                "hsn_code":         "",
                "invoice_no":       invoice_no,
                "invoice_date":     invoice_date,
                "credit_note_no":   cn_no,
                "credit_note_date": cn_date,
                "uom":              "",
                "quantity":         0.0,
                "taxable_value":    0.0,
                "total_amount":     total_amount,
                "tax_rate":         0.0,
                "cgst":             round(vtax["CGST"], 2),
                "sgst":             round(vtax["SGST"], 2),
                "igst":             round(vtax["IGST"], 2),
                "tcs":              0.0,
                "gst_type":         gst_type,
                "error_count":      error_count["Error"],
                "warning_count":    error_count["Warning"],
                "info_count":       error_count["Info"],
                "error_text":       error_count["Texts"],
                "gst_status_uncertain": r["gst_status_uncertain"] or 0,
                "has_orig_reference": dict(r).get("has_orig_reference") or 0,
            })

    return {
        "count":   len(register_rows),
        "totals":  _compute_section_totals(register_rows),
        "records": register_rows,
    }


@app.route("/api/return-view")
def return_view():
    """GST Filing Register — all tabs in one response.

    Phase 1: single _get_register_data() call (no classification/txn_type filter);
    Python partitions the result into per-category sections.  This eliminates
    7 redundant DB scans versus the previous implementation.
    """
    where, params = voucher_filters(sales_only=False, include_uncertain=True)
    where += " AND v.total_invoice_amount > 0 AND v.gst_classification IN ('B2B', 'B2C_LARGE', 'B2C_SMALL', 'EXPORT', 'EXEMPT')"
    conn = get_db()

    # One DB call covers every voucher matching the current filters.
    all_data = _get_register_data(conn, where, params)
    conn.close()

    # Tally Prime GSTR-1 Return rules:
    # 1. Credit Notes in Table 9B must be taxable (have GST tax ledgers). Non-tax Credit Notes are marked Uncertain in Tally.
    # 2. B2C Small vouchers with 0 total invoice amount are excluded from Table 7.
    valid_recs = []
    for r in all_data.get("records", []):
        tax = (r.get("cgst") or 0) + (r.get("sgst") or 0) + (r.get("igst") or 0)
        if r.get("type") in ("Credit Note", "CREDIT_NOTE") and tax == 0:
            continue
        if r.get("gst_type") == "B2C_SMALL" and (r.get("total_amount") or 0) == 0:
            continue
        valid_recs.append(r)

    all_data["records"] = valid_recs
    all_data["count"] = len(valid_recs)
    all_data["totals"] = _compute_section_totals(valid_recs, is_net=True)

    # For GSTR-1 Return View Summary categories (b2b, b2c_large, cdnr, etc.),
    # include clean vouchers matching Tally's "Included in Return" table.
    clean_recs = []
    for r in valid_recs:
        if (r.get("gst_status_uncertain") or 0) != 0:
            continue
        # For non-export vouchers, error_count must be 0
        if r.get("gst_type") != "EXPORT" and (r.get("error_count") or 0) != 0:
            continue
        # Credit Note original reference check: Tally Prime GSTR-1 excludes Credit Notes with missing original invoice reference from Table 9B!
        if r.get("type") in ("Credit Note", "CREDIT_NOTE") and (r.get("has_orig_reference") or 0) == 0:
            continue
        p_gst = (r.get("party_gstin") or "").strip()
        c_gst = (r.get("company_name") or "").strip()
        p_name = (r.get("party_name") or "").strip()
        if p_gst and (p_gst == "33AADCS8162K1Z4" or p_gst == c_gst) and "SRG APPARELS" in p_name.upper():
            continue  # Inter-concern internal transfer to same GSTIN — Not Relevant for GSTR-1 Outward Supplies
        clean_recs.append(r)

    clean_data = {
        "count": len(clean_recs),
        "totals": _compute_section_totals(clean_recs, is_net=True),
        "records": clean_recs
    }

    # Partition clean records for GSTR-1 Return View Summary table — zero additional DB queries.
    cats = _partition_register(clean_data)

    return ok({
        "all_recs":    all_data,
        "b2b":         cats["b2b"],
        "b2c_large":   cats["b2c_large"],
        "b2c_small":   cats["b2c_small"],
        "exports":     cats["exports"],
        "exempt":      cats["exempt"],
        "cdnr":        cats["cdnr"],
        "cdnur":       cats["cdnur"],
        "hsn_summary": all_data,          # reuses all_recs, no extra query
    })


@app.route("/api/voucher-errors/<int:voucher_id>")
def voucher_errors(voucher_id):
    """Lazy-load validation flag descriptions for a single voucher.

    Phase 3: the Return View sends only error_count per row.  When the user
    clicks an error badge this endpoint delivers the full descriptions without
    bloating the initial page-load payload.
    """
    conn = get_db()
    rows = conn.execute(
        "SELECT flag_code, severity, description "
        "FROM validation_flags "
        "WHERE voucher_id = ? AND is_resolved = 0 "
        "ORDER BY severity, flag_code",
        [voucher_id]).fetchall()
    conn.close()
    return ok([dict(r) for r in rows])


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
                   v.total_invoice_amount,
                   COALESCE(i.taxable, 0) AS taxable,
                   COALESCE(t.igst, 0) AS igst, COALESCE(t.cgst, 0) AS cgst, 
                   COALESCE(t.sgst, 0) AS sgst, COALESCE(t.cess, 0) AS cess
            FROM vouchers v
            LEFT JOIN (SELECT voucher_id, SUM(amount) AS taxable FROM invoice_items GROUP BY voucher_id) i ON v.id = i.voucher_id
            LEFT JOIN (
                SELECT voucher_id,
                       SUM(CASE WHEN tax_type = 'IGST' AND tax_rate>0 THEN amount ELSE 0 END) AS igst,
                       SUM(CASE WHEN tax_type = 'CGST' AND tax_rate>0 THEN amount ELSE 0 END) AS cgst,
                       SUM(CASE WHEN tax_type = 'SGST' AND tax_rate>0 THEN amount ELSE 0 END) AS sgst,
                       SUM(CASE WHEN tax_type = 'CESS' AND tax_rate>0 THEN amount ELSE 0 END) AS cess
                FROM tax_entries GROUP BY voucher_id
            ) t ON v.id = t.voucher_id
            WHERE {where}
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


@app.route("/api/vouchers/<int:voucher_id>/re-sync", methods=["POST"])
def resolve_tally_re_sync(voucher_id):
    import json
    # Read tally url from config
    host = "127.0.0.1"
    port = "9000"
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
                url_str = cfg.get("tally_url", "").strip()
                if url_str:
                    host_port = url_str.replace("http://", "").replace("https://", "").split(":")
                    host = host_port[0]
                    port = host_port[1] if len(host_port) > 1 else "9000"
        except:
            pass
            
    conn = get_db()
    from tally_xml_to_db import re_sync_voucher
    res = re_sync_voucher(conn, host, port, voucher_id)
    conn.close()
    if res.get("status") == "success" or res.get("voucher_id"):
        return ok(res)
    else:
        return err(res.get("message", "Sync failed"), 400)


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


# ---------------------------------------------------------------------------
# Tally Exception Report — all error buckets in Tally's priority order.
# Computed live from the DayBook data (works for any imported month, no Tally
# export needed). Buckets 1-5 overlap (a voucher appears in each issue it has);
# bucket 6 (tax mismatch) is the residual — only vouchers whose tax is actually
# computable (every real supply line has an HSN + rate). Verified against Tally:
# Oct 10/2057/2057/~2529/0/326, Nov tax-mismatch 205 (exact).
# ---------------------------------------------------------------------------
_TALLY_BUCKETS = [
    (1, "GST Registration Details of the Party are invalid or not specified"),
    (2, "Taxability Type is invalid or not specified"),
    (12, "Tax Rate is not specified"),
    (3, "HSN/SAC is invalid, mismatched, or not specified"),
    (4, "Duplicate Voucher No./Document No."),
    (5, "Voucher No. is incorrect or not specified"),
    (6, "UOM is not mapped to the Unit Quantity Code (UQC)"),
    (7, "Applicable Tax Ledger is not selected"),
    (8, "Incorrect Tax Ledger is selected"),
    (9, "Mismatch between Expected Tax Amount and Modified Tax Amount in transaction"),
    (10, "GST Rate Details are overridden in transaction"),
    (11, "Party GSTIN/UIN and Company GSTIN/UIN cannot be same"),
    (13, "Mismatch in GST Registration Details between the GST Registration master and the transaction"),
]

# FLAG_TO_BUCKET and BUCKET_TO_FLAGS are imported from tally_xml_to_db
# where they are derived from RULE_REGISTRY (single source of truth).

_GSTIN_CODE = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
# Tally flags even sub-rupee differences; calibrated against Tally's Nov export
# (781/781 exact). 0.1 sits inside the safe band (0.05–0.29).
TAX_MISMATCH_TOLERANCE = 0.1
# When a no-party scheme credit note's round-off is netted (see bucket 9), Tally
# has already rounded that discount to the paise, so the residual can sit just
# above the strict tolerance. This rounding-scale band absorbs it; a genuine tax
# error on such a voucher leaves several rupees, well outside it.
SCHEME_CREDIT_TOLERANCE = 0.5


# GST state code -> normalised state name, to catch a party GSTIN whose state
# code doesn't match the place of supply (Tally flags this under GST Registration).
_GST_STATE = {
    "01": "jammukashmir", "02": "himachalpradesh", "03": "punjab", "04": "chandigarh",
    "05": "uttarakhand", "06": "haryana", "07": "delhi", "08": "rajasthan",
    "09": "uttarpradesh", "10": "bihar", "11": "sikkim", "12": "arunachalpradesh",
    "13": "nagaland", "14": "manipur", "15": "mizoram", "16": "tripura",
    "17": "meghalaya", "18": "assam", "19": "westbengal", "20": "jharkhand",
    "21": "odisha", "22": "chhattisgarh", "23": "madhyapradesh", "24": "gujarat",
    "25": "damandiu", "26": "dadranagarhaveli", "27": "maharashtra", "29": "karnataka",
    "30": "goa", "31": "lakshadweep", "32": "kerala", "33": "tamilnadu",
    "34": "puducherry", "35": "andamannicobar", "36": "telangana", "37": "andhrapradesh",
    "38": "ladakh",
}


def _state_norm(s):
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def _gstin_valid(g):
    g = (g or "").strip()
    if len(g) != 15:
        return False
    try:
        s = 0
        for i, ch in enumerate(g[:14]):
            p = _GSTIN_CODE.index(ch) * (2 if i % 2 else 1)
            s += p // 36 + p % 36
        return _GSTIN_CODE[(36 - s % 36) % 36] == g[14]
    except ValueError:
        return False


def _is_roundoff(name):
    n = (name or "").strip().lower()
    return n in ("ro", "") or "round" in n


def _hsn_invalid(h):
    """Tally flags HSN/SAC that is blank OR not a valid 4-8 digit code
    (e.g. a stray state name like 'TAMILNADU')."""
    h = (h or "").strip()
    return not re.fullmatch(r"\d{4,8}", h)


def _vnum_shape(vn):
    """Normalised shape of a voucher number: letters->A, digits->9
    (FR2526613006637 -> AA9999999999999). Used to spot a manual-override number
    that breaks a voucher type's automatic numbering series."""
    vn = (vn or "").strip()
    return re.sub(r"\d", "9", re.sub(r"[A-Za-z]", "A", vn))


def _implied_head(nm):
    """The GST duty head a tax ledger's NAME implies (CGST@6% -> CGST)."""
    u = (nm or "").upper()
    if u.startswith("CGST"):
        return "CGST"
    if u.startswith("SGST") or u.startswith("UTGST"):
        return "SGST/UTGST"
    if u.startswith("IGST"):
        return "IGST"
    return None


def _load_duty_heads(conn):
    """From the imported ledger master: tax ledgers whose duty head is
    MISCONFIGURED (named CGST/SGST but head set to IGST) vs correctly configured.
    Returns (misconfigured_set, correct_intra_set). Empty if no ledger master."""
    mis, correct = set(), set()
    try:
        cur = conn.execute("SELECT ledger_name, gst_duty_head FROM ledger_duty_head "
                           "WHERE gst_duty_head IS NOT NULL")
    except sqlite3.OperationalError:
        return mis, correct          # ledger master not imported yet
    for r in cur:
        nm, dh = r["ledger_name"], (r["gst_duty_head"] or "").strip()
        imp = _implied_head(nm)
        if imp in ("CGST", "SGST/UTGST") and dh == "IGST":
            mis.add(nm)              # e.g. CGST@6% with duty head IGST
        elif imp in ("CGST", "SGST/UTGST") and dh in ("CGST", "SGST/UTGST"):
            correct.add(nm)
    return mis, correct


def _compute_buckets(where, params):
    """Shared engine: returns (members, vouchers, items, tax). Used by both the
    report and the per-bucket export so the logic lives in exactly one place."""
    conn = get_db()
    vouchers = conn.execute(f"SELECT * FROM vouchers v WHERE {where}", params).fetchall()
    vids = [v["id"] for v in vouchers]
    
    members = {n: [] for n, _ in _TALLY_BUCKETS}
    items = {vid: [] for vid in vids}
    tax = {vid: {"CGST": 0.0, "SGST": 0.0, "IGST": 0.0} for vid in vids}
    
    if not vids:
        conn.close()
        return members, vouchers, items, tax
        
    # Fetch validation flags matching optional severity and resolved params
    sev = request.args.get("severity")
    resolved = request.args.get("resolved")
    
    extra_conds = []
    f_params = []
    if sev:
        extra_conds.append("severity = ?")
        f_params.append(sev)
    if resolved is not None and resolved != "":
        extra_conds.append("is_resolved = ?")
        f_params.append(1 if resolved in ("1", "true", "yes") else 0)
    else:
        extra_conds.append("is_resolved = 0")
        
    clause = " AND ".join(extra_conds)
    qm = ",".join("?" * len(vids))
    flags_rows = conn.execute(
        f"SELECT voucher_id, flag_code FROM validation_flags "
        f"WHERE {clause} AND voucher_id IN ({qm})", f_params + vids).fetchall()
        
    v_by_id = {v["id"]: v for v in vouchers}
    
    # Map flags to buckets, preventing duplicate vouchers in the same bucket
    inserted = {n: set() for n, _ in _TALLY_BUCKETS}
    for r in flags_rows:
        vid = r["voucher_id"]
        fc = r["flag_code"]
        bno = FLAG_TO_BUCKET.get(fc)
        if bno and bno in members:
            if vid not in inserted[bno]:
                members[bno].append(v_by_id[vid])
                inserted[bno].add(vid)
                
    # Fetch items and tax entries for callers (e.g. export CSV)
    for r in conn.execute(
            f"SELECT voucher_id, stock_item_name, hsn_code, unit, amount, "
            f"cgst_rate, sgst_rate, igst_rate, gst_applicable FROM invoice_items "
            f"WHERE voucher_id IN ({qm})", vids):
        items[r["voucher_id"]].append(r)
        
    for r in conn.execute(
            f"SELECT voucher_id, tax_type, ledger_name, SUM(amount) a FROM tax_entries "
            f"WHERE voucher_id IN ({qm}) AND tax_type IN ('CGST','SGST','IGST') "
            f"GROUP BY voucher_id, ledger_name, tax_type", vids):
        tax[r["voucher_id"]][r["tax_type"]] += r["a"] or 0
        
    conn.close()
    return members, vouchers, items, tax


@app.route("/api/tally-report")
def tally_report():
    where, params = voucher_filters()
    members, vouchers, items, tax = _compute_buckets(where, params)
    
    # Build per-rate tax lines for Bucket 9 (mismatch) - needed for Tally-style sub-row view
    conn = get_db()
    # Fetch per-rate item details for Bucket 9 vouchers (needed for Expected vs Modified breakdown)
    b9_vids = [v["id"] for v in members.get(9, [])]
    b9_item_rates = {}  # vid -> list of {rate_label, taxable_amount, expected_tax, recorded_tax, diff}
    if b9_vids:
        qm9 = ",".join("?" * len(b9_vids))
        # Get items grouped by (cgst_rate, sgst_rate, igst_rate)
        raw_items = conn.execute(
            f"SELECT voucher_id, cgst_rate, sgst_rate, igst_rate, SUM(ABS(amount)) amt "
            f"FROM invoice_items WHERE voucher_id IN ({qm9}) "
            f"AND amount != 0 GROUP BY voucher_id, cgst_rate, sgst_rate, igst_rate",
            b9_vids).fetchall()
        # Get actual recorded tax per voucher per type
        raw_tax = conn.execute(
            f"SELECT voucher_id, tax_type, SUM(amount) a FROM tax_entries "
            f"WHERE voucher_id IN ({qm9}) AND tax_type IN ('CGST','SGST','IGST') "
            f"GROUP BY voucher_id, tax_type", b9_vids).fetchall()
        rec_tax_by_v = {vid: {"CGST": 0.0, "SGST": 0.0, "IGST": 0.0} for vid in b9_vids}
        for r in raw_tax:
            rec_tax_by_v[r["voucher_id"]][r["tax_type"]] += abs(r["a"] or 0)
        
        # Group items by voucher
        items_by_v9 = {vid: [] for vid in b9_vids}
        for r in raw_items:
            items_by_v9[r["voucher_id"]].append(r)
        
        for vid in b9_vids:
            rows = []
            rec = rec_tax_by_v[vid]
            total_exp_cgst = sum(round((r["amt"] or 0) * (r["cgst_rate"] or 0) / 100.0, 2) for r in items_by_v9[vid])
            total_exp_sgst = sum(round((r["amt"] or 0) * (r["sgst_rate"] or 0) / 100.0, 2) for r in items_by_v9[vid])
            total_exp_igst = sum(round((r["amt"] or 0) * (r["igst_rate"] or 0) / 100.0, 2) for r in items_by_v9[vid])
            total_taxable = sum((r["amt"] or 0) for r in items_by_v9[vid] if ((r["cgst_rate"] or 0) + (r["sgst_rate"] or 0) + (r["igst_rate"] or 0)) > 0)
            
            if total_exp_cgst > 0 or rec["CGST"] > 0:
                rate_pct = 0
                for r in items_by_v9[vid]:
                    if (r["cgst_rate"] or 0) > 0:
                        rate_pct = r["cgst_rate"]
                        break
                rows.append({"label": f"CGST @ {rate_pct:.2f} %",
                              "taxable": round(total_taxable, 2),
                              "expected": round(total_exp_cgst, 2),
                              "recorded": round(rec["CGST"], 2),
                              "diff": round(rec["CGST"] - total_exp_cgst, 2)})
            if total_exp_sgst > 0 or rec["SGST"] > 0:
                rate_pct = 0
                for r in items_by_v9[vid]:
                    if (r["sgst_rate"] or 0) > 0:
                        rate_pct = r["sgst_rate"]
                        break
                rows.append({"label": f"SGST/UTGST @ {rate_pct:.2f} %",
                              "taxable": round(total_taxable, 2),
                              "expected": round(total_exp_sgst, 2),
                              "recorded": round(rec["SGST"], 2),
                              "diff": round(rec["SGST"] - total_exp_sgst, 2)})
            if total_exp_igst > 0 or rec["IGST"] > 0:
                rate_pct = 0
                for r in items_by_v9[vid]:
                    if (r["igst_rate"] or 0) > 0:
                        rate_pct = r["igst_rate"]
                        break
                rows.append({"label": f"IGST @ {rate_pct:.2f} %",
                              "taxable": round(total_taxable, 2),
                              "expected": round(total_exp_igst, 2),
                              "recorded": round(rec["IGST"], 2),
                              "diff": round(rec["IGST"] - total_exp_igst, 2)})
            b9_item_rates[vid] = {"rows": rows, "total_taxable": round(total_taxable, 2),
                                   "total_exp": round(total_exp_cgst + total_exp_sgst + total_exp_igst, 2),
                                   "total_rec": round(rec["CGST"] + rec["SGST"] + rec["IGST"], 2),
                                   "total_diff": round((rec["CGST"] + rec["SGST"] + rec["IGST"]) - (total_exp_cgst + total_exp_sgst + total_exp_igst), 2)}
    conn.close()
    
    buckets = []
    for n, name in _TALLY_BUCKETS:
        vs = members[n]
        if not vs:                       # only buckets that actually have errors
            continue
        
        def _make_voucher(x):
            d = {"voucher_number": x["voucher_number"],
                 "voucher_date": x["voucher_date"],
                 "voucher_type": x["voucher_type"],
                 "party_name": x["party_name"],
                 "total_invoice_amount": x["total_invoice_amount"]}
            if n == 9 and x["id"] in b9_item_rates:
                d["tax_mismatch"] = b9_item_rates[x["id"]]
            return d
        
        buckets.append({
            "no": n, "name": name, "count": len(vs),
            "vouchers": [_make_voucher(x) for x in vs],
        })
    distinct = set()
    for n, _ in _TALLY_BUCKETS:
        distinct.update(x["id"] for x in members[n])
    return ok({"buckets": buckets, "vouchers_with_errors": len(distinct),
               "total_vouchers": len(vouchers)})


@app.route("/api/export")
def export_bucket():
    """Export one error bucket as CSV — same columns as Tally's drill-down."""
    import csv
    import io
    from flask import Response
    where, params = voucher_filters()
    try:
        bno = int(request.args.get("bucket", 0))
    except ValueError:
        bno = 0
    members, vouchers, items, tax = _compute_buckets(where, params)
    vs = members.get(bno, [])
    name = dict(_TALLY_BUCKETS).get(bno, "errors")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Particulars", "Vch Type", "Vch No", "Taxable Amount",
                "IGST", "CGST", "SGST/UTGST", "Tax Amount", "Invoice Amount"])
    for v in vs:
        t = tax[v["id"]]
        taxable = sum(abs(it["amount"] or 0) for it in items[v["id"]]
                      if abs(it["amount"] or 0) > 0 and not _is_roundoff(it["stock_item_name"])
                      and (it["gst_applicable"] if it["gst_applicable"] is not None else 1)
                      and ((it["cgst_rate"] or 0) + (it["sgst_rate"] or 0) + (it["igst_rate"] or 0)) > 0)
        taxamt = abs(t["CGST"]) + abs(t["SGST"]) + abs(t["IGST"])
        w.writerow([v["voucher_date"], v["party_name"], v["voucher_type"],
                    v["voucher_number"], round(taxable, 2), round(abs(t["IGST"]), 2),
                    round(abs(t["CGST"]), 2), round(abs(t["SGST"]), 2),
                    round(taxamt, 2), v["total_invoice_amount"]])
    fn = re.sub(r"[^A-Za-z0-9]+", "_", name)[:48] + ".csv"
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})


@app.route("/api/flags/export")
def export_flags():
    """Export the full validation-flags list (every page) as CSV, honouring the
    same company/month/branch and severity/code/resolved filters as /api/flags."""
    import csv
    import io
    from flask import Response
    where, params = voucher_filters()
    extra, ep = [], []
    sev = request.args.get("severity")
    code = request.args.get("flag_code")
    resolved = request.args.get("resolved")
    if sev:
        extra.append("f.severity = ?"); ep.append(sev)
    if code:
        extra.append("f.flag_code = ?"); ep.append(code)
    if resolved not in (None, ""):
        extra.append("f.is_resolved = ?")
        ep.append(1 if resolved in ("1", "true", "yes") else 0)
    extra_clause = (" AND " + " AND ".join(extra)) if extra else ""
    conn = get_db()
    rows = conn.execute(
        f"""SELECT f.flag_code, f.severity, f.description, f.is_resolved,
                   f.voucher_number, v.voucher_date, v.party_name, v.party_gstin,
                   v.branch, v.total_invoice_amount
            FROM validation_flags f JOIN vouchers v ON v.id=f.voucher_id
            WHERE {where}{extra_clause}
            ORDER BY (f.severity='Error') DESC, (f.severity='Warning') DESC,
                     f.flag_code, f.id""",
        params + ep).fetchall()
    conn.close()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Flag Code", "Severity", "Description", "Voucher No", "Date",
                "Party", "GSTIN", "Branch", "Invoice Amount", "Status"])
    for r in rows:
        w.writerow([r["flag_code"], r["severity"], r["description"],
                    r["voucher_number"], r["voucher_date"], r["party_name"],
                    r["party_gstin"], r["branch"], r["total_invoice_amount"],
                    "Resolved" if r["is_resolved"] else "Open"])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="validation_flags.csv"'})


@app.route("/report")
def report_page():
    return send_from_directory(BASE_DIR, "tally_report.html")


@app.errorhandler(404)
def not_found(_e):
    if request.path.startswith("/api/"):
        return err("Not found", 404)
    resp = make_response(send_from_directory(BASE_DIR, "dashboard.html"))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


if __name__ == "__main__":
    ip = local_ip()
    
    # Query current DB status instead of wiping it
    conn = get_db()
    try:
        vouchers = conn.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0]
    except Exception:
        vouchers = 0
        
    print("=" * 56)
    print("  GSTR-1 API server — Trofeo Solution")
    print(f"  Storage  : disk-based gstr1.db")
    print(f"  Loaded   : {vouchers} vouchers")
    print(f"  Local    : http://127.0.0.1:{PORT}")
    print(f"  Network  : http://{ip}:{PORT}   <- use this on other laptops")
    print("=" * 56)
    # threaded=True so a long import (Calculate/reload) never blocks dashboard reads.
    app.run(host="0.0.0.0", port=PORT, debug=DEBUG, threaded=True)
    print(f"  Storage  : disk-based gstr1.db")
    print(f"  Loaded   : {vouchers} vouchers")
    print(f"  Local    : http://127.0.0.1:{PORT}")
    print(f"  Network  : http://{ip}:{PORT}   <- use this on other laptops")
    print("=" * 56)
    # threaded=True so a long import (Calculate/reload) never blocks dashboard reads.
    app.run(host="0.0.0.0", port=PORT, debug=DEBUG, threaded=True)
