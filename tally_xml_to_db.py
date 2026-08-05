#!/usr/bin/env python3
"""
tally_xml_to_db.py — Tally DayBook.xml → local SQLite (gstr1.db).

Parses a Tally "Day Book" XML export and loads sales invoices AND credit
notes into a single local SQLite file. Pure standard library + lxml.

The XML is huge (hundreds of MB) and uses UTF-16 with stray control-char
references like "&#4;" that break strict XML parsers, so we stream the file
one <VOUCHER>..</VOUCHER> block at a time, scrub the bad characters, and
parse each small block on its own. Memory stays flat regardless of file size.

Usage:
    python tally_xml_to_db.py --schema
    python tally_xml_to_db.py --xml DayBook.xml
    python tally_xml_to_db.py --xml DayBook.xml --month 2025-04
    python tally_xml_to_db.py --xml DayBook.xml --recreate
    python tally_xml_to_db.py --validate
    python tally_xml_to_db.py --validate --month 2025-04
"""

import argparse
import ast
import inspect
import sys
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET

from lxml import etree

# Windows consoles/pipes default to cp1252, which can't encode characters like
# the rupee sign (₹) or an em-dash. Never let an un-encodable character in a
# progress line crash an import — replace it instead of raising.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:
        pass

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def db_path():
    """Resolve DB_FILE from .env (default gstr1.db), relative to this folder."""
    db = "gstr1.db"
    env = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env):
        with open(env, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("DB_FILE="):
                    db = line.split("=", 1)[1].strip()
    return db if os.path.isabs(db) else os.path.join(BASE_DIR, db)


# Branch detection — dynamic, no hardcoding of company structure.
# Map a Tally voucher type name to a friendly branch name. Anything not
# listed here falls back to the company name.
BRANCH_MAP = {
    # "Tally Voucher Type Name": "Display Branch Name"
    "Sales - Haleon": "Haleon",
    "Sales-Haleon": "Haleon",
    "Sales-Ferrero": "Ferrero",
    "Sales - Ferrero": "Ferrero",
    "Credit Note - Ferrero": "Ferrero",
    "Credit Note-Ferrero": "Ferrero",
    "Credit Note - Haleon": "Haleon",
    "Credit Note-Haleon": "Haleon",
}

UNREGISTERED = {"UNREGISTERED", "CONSUMER", "UNREGISTERED/CONSUMER", ""}
STANDARD_SLABS = {0, 5, 12, 18, 28}

_GSTIN_CODE = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
def _gstin_valid(g):
    g = (g or "").strip().upper()
    if len(g) != 15:
        return False
    try:
        s = 0
        for i, ch in enumerate(g[:14]):
            p = _GSTIN_CODE.index(ch) * (2 if i % 2 else 1)
            s += p // 36 + p % 36
        return _GSTIN_CODE[(36 - s % 36) % 36] == g[14]
    except (ValueError, IndexError):
        return False

# F-22 tolerance (in ₹). F-22 reproduces Tally's "Expected vs Modified Tax"
# exception by COMPUTING it from the DayBook — no Tally export needed — using
# Tally's error PRIORITY ORDER: a voucher only reaches this check if its tax is
# actually computable (every real supply line has an HSN and a GST rate). If any
# line lacks them, Tally files the voucher under a higher-priority error
# (Taxability / HSN not specified), so it must be excluded here.
#   expected = Σ(line amount × line GST rate);  recorded = Σ(CGST+SGST+IGST)
#   flag if |expected - recorded| > tolerance
# Verified to reproduce Tally EXACTLY (0 false positives, 0 missed):
#   October  326/326,  November 205/205  — stable for tolerance 0.1 .. 0.5.
# When Tally's Uncertain-Transactions XML *is* present it overrides this compute.
F22_TAX_MISMATCH_TOLERANCE = 0.5

SCHEMA = """
CREATE TABLE IF NOT EXISTS vouchers (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_number        TEXT     NOT NULL,
    voucher_date          TEXT     NOT NULL,
    voucher_type          TEXT     NOT NULL,
    txn_type              TEXT     NOT NULL DEFAULT 'SALES'
                          CHECK (txn_type IN ('SALES','CREDIT_NOTE')),
    branch                TEXT     NOT NULL,
    party_name            TEXT     NOT NULL,
    party_gstin           TEXT,
    gstin_type            TEXT,
    place_of_supply       TEXT,
    supplier_state        TEXT,
    company_gstin         TEXT,
    company_name          TEXT,
    is_cancelled          INTEGER  NOT NULL DEFAULT 0,
    is_reverse_charge     INTEGER  NOT NULL DEFAULT 0,
    invoice_type          TEXT,
    is_ecommerce          INTEGER  NOT NULL DEFAULT 0,
    gst_overridden        INTEGER  NOT NULL DEFAULT 0,
    gst_classification    TEXT     NOT NULL DEFAULT 'B2C_SMALL'
                          CHECK (gst_classification IN
                              ('B2B','B2C_LARGE','B2C_SMALL','EXEMPT','EXPORT')),
    gst_status_uncertain  INTEGER  NOT NULL DEFAULT 0,
    gst_status_included   INTEGER  NOT NULL DEFAULT 0,
    gst_status_excluded   INTEGER  NOT NULL DEFAULT 0,
    has_conflict          INTEGER  NOT NULL DEFAULT 0,
    total_invoice_amount  NUMERIC  NOT NULL DEFAULT 0,
    raw_balance           NUMERIC  NOT NULL DEFAULT 0,
    party_raw             NUMERIC  NOT NULL DEFAULT 0,
    has_orig_reference    INTEGER  NOT NULL DEFAULT 0,
    has_irn               INTEGER  NOT NULL DEFAULT 0,
    original_invoice_no   TEXT,
    original_invoice_date TEXT,
    cgst_recorded         REAL     NOT NULL DEFAULT 0,
    cgst_computed         REAL     NOT NULL DEFAULT 0,
    guid                  TEXT     UNIQUE,
    imported_at           TEXT     DEFAULT CURRENT_TIMESTAMP
);
-- We use Tally's native GUID to uniquely identify vouchers, completely 
-- preventing false deduplication for empty-voucher-number transactions.
CREATE UNIQUE INDEX IF NOT EXISTS idx_voucher_guid ON vouchers(guid);
CREATE INDEX IF NOT EXISTS idx_date           ON vouchers(voucher_date);
CREATE INDEX IF NOT EXISTS idx_branch         ON vouchers(branch);
CREATE INDEX IF NOT EXISTS idx_classification ON vouchers(gst_classification);
CREATE INDEX IF NOT EXISTS idx_company_gstin  ON vouchers(company_gstin);
CREATE INDEX IF NOT EXISTS idx_txn_type       ON vouchers(txn_type);

CREATE TABLE IF NOT EXISTS invoice_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id       INTEGER NOT NULL,
    voucher_number   TEXT    NOT NULL,
    stock_item_name  TEXT    NOT NULL,
    hsn_code         TEXT,
    hsn_description  TEXT,
    quantity         NUMERIC NOT NULL DEFAULT 0,
    unit             TEXT,
    rate             NUMERIC NOT NULL DEFAULT 0,
    amount           NUMERIC NOT NULL DEFAULT 0,
    sales_ledger     TEXT,
    cgst_rate        NUMERIC NOT NULL DEFAULT 0,
    sgst_rate        NUMERIC NOT NULL DEFAULT 0,
    igst_rate        NUMERIC NOT NULL DEFAULT 0,
    rate_source      TEXT,
    gst_applicable   INTEGER NOT NULL DEFAULT 1,
    hsn_source       TEXT,
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_item_voucher_id ON invoice_items(voucher_id);
CREATE INDEX IF NOT EXISTS idx_hsn             ON invoice_items(hsn_code);

CREATE TABLE IF NOT EXISTS tax_entries (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id       INTEGER NOT NULL,
    voucher_number   TEXT    NOT NULL,
    ledger_name      TEXT    NOT NULL,
    tax_type         TEXT    NOT NULL
                     CHECK (tax_type IN ('CGST','SGST','IGST','CESS')),
    tax_rate         NUMERIC NOT NULL DEFAULT 0,
    amount           NUMERIC NOT NULL DEFAULT 0,
    rate_source      TEXT,
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_tax_voucher_id ON tax_entries(voucher_id);
CREATE INDEX IF NOT EXISTS idx_tax_type       ON tax_entries(tax_type);

CREATE TABLE IF NOT EXISTS invoice_item_tax (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id INTEGER NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
    line_name TEXT,        -- stock item name or ledger name
    line_amount REAL,      -- taxable amount for this line
    cgst_rate REAL,
    sgst_rate REAL,
    igst_rate REAL,
    cess_rate REAL,
    cgst_amount REAL,
    sgst_amount REAL,
    igst_amount REAL,
    cess_amount REAL,
    source_type TEXT,      -- 'inventory' or 'ledger'
    rate_source TEXT,
    gst_appropriate_to TEXT,
    hsn_code TEXT,
    gst_rate_infer TEXT,
    gst_applicable INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_item_tax_voucher_id ON invoice_item_tax(voucher_id);

CREATE TABLE IF NOT EXISTS validation_flags (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_id       INTEGER NOT NULL,
    voucher_number   TEXT    NOT NULL,
    flag_code        TEXT    NOT NULL,
    severity         TEXT    NOT NULL
                     CHECK (severity IN ('Error','Warning','Info')),
    description      TEXT    NOT NULL,
    flagged_at       TEXT    DEFAULT CURRENT_TIMESTAMP,
    is_resolved      INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_flag_voucher_id ON validation_flags(voucher_id);
CREATE INDEX IF NOT EXISTS idx_flag_code       ON validation_flags(flag_code);
CREATE INDEX IF NOT EXISTS idx_severity        ON validation_flags(severity);
CREATE INDEX IF NOT EXISTS idx_resolved        ON validation_flags(is_resolved);
"""


# --------------------------------------------------------------------------
# DB helpers
# --------------------------------------------------------------------------
def connect():
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def create_schema(conn):
    # An older DB (created before the company_name column) can't have the new
    # COALESCE unique index added on top. Rather than die on a cryptic
    # "no such column: company_name", tell the user to recreate.
    has_v = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                         "AND name='vouchers'").fetchone()
    if has_v:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(vouchers)")]
        if "company_name" not in cols:
            sys.exit("This database uses an OLDER schema (no 'company_name' "
                     "column), so company GSTIN/name can't be stored correctly.\n"
                     "Re-run with --recreate  (tick 'Recreate schema (wipe & "
                     "reload)' in the launcher) to upgrade and reload.")
    conn.executescript(SCHEMA)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(vouchers)")]
    if "original_invoice_no" not in cols:
        conn.execute("ALTER TABLE vouchers ADD COLUMN original_invoice_no TEXT")
    if "original_invoice_date" not in cols:
        conn.execute("ALTER TABLE vouchers ADD COLUMN original_invoice_date TEXT")
    cols_tax = [r[1] for r in conn.execute("PRAGMA table_info(invoice_item_tax)")]
    if "gst_applicable" not in cols_tax:
        conn.execute("ALTER TABLE invoice_item_tax ADD COLUMN gst_applicable INTEGER NOT NULL DEFAULT 1")
    cols_items = [r[1] for r in conn.execute("PRAGMA table_info(invoice_items)")]
    if "hsn_source" not in cols_items:
        conn.execute("ALTER TABLE invoice_items ADD COLUMN hsn_source TEXT")
    # Tax-ledger master (GST duty-head config). Imported separately via
    # --ledger-master and deliberately NOT dropped by recreate_schema, so it
    # survives monthly DayBook re-imports.
    conn.execute("""CREATE TABLE IF NOT EXISTS ledger_duty_head (
        ledger_name   TEXT PRIMARY KEY,
        gst_duty_head TEXT,
        party_gstin   TEXT,
        party_regtype TEXT)""")
    
    # Stock Item master (HSN, Taxability config). Imported separately.
    conn.execute("""CREATE TABLE IF NOT EXISTS stock_item_master (
        item_name      TEXT PRIMARY KEY,
        hsn_code       TEXT,
        taxability     TEXT,
        gst_rate       REAL)""")
    
    # Voucher Type master. Maps custom voucher types to their base parent
    conn.execute("""CREATE TABLE IF NOT EXISTS voucher_type_master (
        voucher_type_name TEXT PRIMARY KEY,
        parent_type       TEXT
    )""")
    # Per-company round-off limit (₹). A round-off ("Ro") line up to this size is
    # a legitimate presentation round-off (FMCG ~1, steel ~10); a larger one on an
    # internal no-party credit note is a scheme discount Tally nets before GST.
    # Set from the launcher; NOT dropped by recreate_schema so it survives reloads.
    conn.execute("""CREATE TABLE IF NOT EXISTS company_settings (
        company_gstin   TEXT PRIMARY KEY,
        round_off_limit REAL NOT NULL DEFAULT 1.0)""")
    for col in ("cgst_recorded", "cgst_computed"):
        try:
            conn.execute(f"ALTER TABLE vouchers ADD COLUMN {col} REAL NOT NULL DEFAULT 0")
        except Exception:
            pass  # column already exists
    conn.commit()


def recreate_schema(conn):
    conn.executescript("""
        DROP TABLE IF EXISTS validation_flags;
        DROP TABLE IF EXISTS invoice_item_tax;
        DROP TABLE IF EXISTS tax_entries;
        DROP TABLE IF EXISTS invoice_items;
        DROP TABLE IF EXISTS vouchers;
    """)
    conn.commit()
    create_schema(conn)


# --------------------------------------------------------------------------
# Text scrubbing / small parsers
# --------------------------------------------------------------------------
# Numeric char refs for control chars (0-8, 11, 12, 14-31) are illegal in XML.
_BAD_REF = re.compile(r"&#(?:0?[0-8]|1[124-9]|2[0-9]|3[01]);")
_NUM = re.compile(r"-?\d+(?:\.\d+)?")
_RATE_AT = re.compile(r"@\s*(\d+(?:\.\d+)?)\s*%")


def scrub(block):
    """Remove illegal control-char references and raw control chars."""
    block = _BAD_REF.sub(" ", block)
    return "".join(ch for ch in block if ch >= " " or ch in "\t\n\r")


def text(el, tag, default=""):
    child = el.find(tag)
    if child is None or child.text is None:
        return default
    return child.text.strip()


def to_num(s):
    """First number out of strings like '103.17/Pcs', ' 2 Pcs', '-56.38'."""
    if not s:
        return 0.0
    m = _NUM.search(s)
    return float(m.group()) if m else 0.0


def qty_unit(s):
    """' 2 Pcs' -> (2.0, 'Pcs'). '1 Box' -> (1.0, 'Box')."""
    if not s:
        return 0.0, ""
    q = to_num(s)
    unit = re.sub(r"[-\d.\s]", "", s).strip()
    return q, unit


def tax_type_of(ledger):
    """Map a tax ledger name to CGST/SGST/IGST/CESS, or None if not a tax."""
    up = ledger.upper()
    if "IGST" in up:
        return "IGST"
    if "CGST" in up:
        return "CGST"
    if "UTGST" in up or "SGST" in up:
        return "SGST"
    if "CESS" in up:
        return "CESS"
    return None


def rate_from_ledger(ledger):
    """'CGST@9%' -> 9.0 ; 'IGST @ 18 %' -> 18.0 ; else 0.0"""
    m = _RATE_AT.search(ledger)
    return float(m.group(1)) if m else 0.0


# Tally "non-values" that should be treated the same as blank for the company
# GSTIN, so the company identifier (GSTIN-else-name) is consistent everywhere.
_BLANKISH = {"", "not applicable", "na", "n/a", "0"}
_LEDGER_HSN_MAP = {}
_LEDGER_HSN_DESC_MAP = {}


def norm_blank(value):
    """Normalize a Tally non-value (NA, N/A, Not Applicable, 0, blank) to ''."""
    s = (value or "").strip()
    return "" if s.lower() in _BLANKISH else s


def yn(el, tag):
    return 1 if text(el, tag).upper() == "YES" else 0


_COMPANY_TAG = re.compile(r"<SVCURRENTCOMPANY>(.*?)</SVCURRENTCOMPANY>",
                          re.IGNORECASE | re.DOTALL)


def find_company_name(path):
    """Company name for this export: the Tally header's <SVCURRENTCOMPANY>,
    falling back to the source file name (without extension)."""
    try:
        with open(path, "r", encoding="utf-16", errors="replace") as fh:
            head = fh.read(16384)
        m = _COMPANY_TAG.search(scrub(head))
        if m:
            name = m.group(1).strip()
            if name:
                return name
    except OSError:
        pass
    return os.path.splitext(os.path.basename(path))[0]


# --------------------------------------------------------------------------
# Voucher extraction
# --------------------------------------------------------------------------
def classify(txn_type, gstin_type, party_gstin, place_of_supply,
             supplier_state, voucher_type, total, total_gst, item_rates, country_of_residence=None):
    """Return a gst_classification value valid for the schema CHECK."""
    registration = (gstin_type or "").strip().upper()
    has_gstin = (
        bool(party_gstin)
        and party_gstin.strip().lower() not in {
            "",
            "na",
            "n/a",
            "not applicable",
            "0",
            "-",
            "--",
            "---"
        }
    )
    if registration == "":
        registered = has_gstin
    else:
        registered = has_gstin and registration not in UNREGISTERED

    # Credit notes route to CDN tables (9B/9C) by registration; we still
    # store a schema-valid classification but return-view filters on txn_type.
    if txn_type == "CREDIT_NOTE":
        return "B2B" if registered else "B2C_SMALL"

    # 1. Registered party -> B2B
    if registered:
        return "B2B"
    # 2. No GSTIN, inter-state, > 2.5 lakh -> B2C Large
    if not party_gstin and place_of_supply and supplier_state \
            and place_of_supply.upper() != supplier_state.upper() \
            and total > 250000:
        return "B2C_LARGE"
    # 3. Export voucher type or foreign country
    if "EXPORT" in (voucher_type or "").upper() or (country_of_residence and country_of_residence.strip().upper() not in ("", "INDIA")):
        return "EXPORT"
    # 4. Nil / exempt supply (no GST anywhere)
    if total_gst == 0 and item_rates and all(r == 0 for r in item_rates):
        return "EXEMPT"
    # 5. Everything else
    return "B2C_SMALL"


def parse_voucher(el, company_name="", ledger_master=None, base_type=None):
    """Turn one <VOUCHER> element into dicts: (voucher, items, taxes)."""
    raw_date = text(el, "DATE")
    if len(raw_date) == 8 and raw_date.isdigit():
        vdate = f"{raw_date[0:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
    else:
        vdate = raw_date

    voucher_type = text(el, "VOUCHERTYPENAME")
    
    # Use base_type if provided, else fallback to the voucher_type itself
    _vt = (base_type if base_type else voucher_type).upper()
    
    # "Damage" (and similar goods-return types) are credit-note class: they carry
    # output GST + a customer and reduce outward supply, so GSTR-1 treats them as
    # credit notes. Classify them as CREDIT_NOTE, not SALES.
    txn_type = "CREDIT_NOTE" if ("CREDIT NOTE" in _vt or "DAMAGE" in _vt) else "SALES"
    # Branch = use BRANCH_MAP if present, else fall back to the company name.
    if voucher_type in BRANCH_MAP:
        branch = BRANCH_MAP[voucher_type]
    else:
        branch = company_name

    party_gstin = text(el, "PARTYGSTIN")
    if not party_gstin:
        # Tally often only fills the GSTREGISTRATION attribute for the party.
        reg = el.find("GSTREGISTRATION")
        if reg is not None:
            party_gstin = (reg.get("TAXREGISTRATION") or "").strip()
        # but never mistake the company's own GSTIN for the party's
        if party_gstin and party_gstin == text(el, "CMPGSTIN"):
            party_gstin = ""

    place_of_supply = text(el, "PLACEOFSUPPLY")
    supplier_state = text(el, "STATENAME")
    country_of_residence = text(el, "COUNTRYOFRESIDENCE")
    intra = bool(place_of_supply) and bool(supplier_state) \
        and place_of_supply.upper() == supplier_state.upper()

    # ---- global voucher elements for F-26, F-27, F-30 ----
    raw_balance = 0.0
    for le in el.findall("LEDGERENTRIES.LIST") + el.findall("ALLLEDGERENTRIES.LIST"):
        raw_balance += to_num(text(le, "AMOUNT"))
    for inv in el.findall("ALLINVENTORYENTRIES.LIST") + el.findall("INVENTORYENTRIES.LIST"):
        for alloc in inv.findall("ACCOUNTINGALLOCATIONS.LIST"):
            raw_balance += to_num(text(alloc, "AMOUNT"))
            
    orig_invoice = text(el, "ORIGINALINVOICENO") or text(el, "REFERENCE")
    if not orig_invoice:
        for orig in el.findall(".//ORIGINVOICEDETAILS.LIST"):
            if text(orig, "ORIGINALINVOICENO"):
                orig_invoice = text(orig, "ORIGINALINVOICENO")
                break

    raw_ref_date = text(el, "REFERENCEDATE") or text(el, "ORIGINALINVOICEDATE")
    if not raw_ref_date:
        for orig in el.findall(".//ORIGINVOICEDETAILS.LIST"):
            if text(orig, "ORIGINALINVOICEDATE"):
                raw_ref_date = text(orig, "ORIGINALINVOICEDATE")
                break
    if len(raw_ref_date) == 8 and raw_ref_date.isdigit():
        orig_invoice_date = f"{raw_ref_date[0:4]}-{raw_ref_date[4:6]}-{raw_ref_date[6:8]}"
    else:
        orig_invoice_date = raw_ref_date or ""

    has_orig = bool(orig_invoice) or el.find(".//REFERENCEDETAILS.LIST") is not None
    
    irn_exported = text(el, "IRNJSONEXPORTED")
    has_irn = irn_exported.upper() == "YES" if irn_exported else False

    # ---- line items + per-item GST rates ----
    items = []
    item_rates = []
    item_taxes = []
    for inv in el.findall("ALLINVENTORYENTRIES.LIST"):
        qty, unit = qty_unit(text(inv, "BILLEDQTY"))
        ledger = ""
        alloc = inv.find("ACCOUNTINGALLOCATIONS.LIST")
        if alloc is not None:
            ledger = text(alloc, "LEDGERNAME")
        # Tally lists CGST, SGST and IGST rates side by side (the "what if"
        # for both regimes), but only one regime actually applies. Read them
        # all, then keep CGST/SGST for intra-state or IGST for inter-state.
        rate_source = "none"
        c_raw = s_raw = i_raw = cess_raw = 0.0
        for rd in inv.findall("RATEDETAILS.LIST"):
            head = text(rd, "GSTRATEDUTYHEAD").upper()
            rate = to_num(text(rd, "GSTRATE"))
            if not rate:
                continue
            if "CGST" in head:
                c_raw = rate
            elif "SGST" in head or "UTGST" in head:
                s_raw = rate
            elif "IGST" in head:
                i_raw = rate
            elif "CESS" in head:
                cess_raw = rate
        if c_raw or s_raw or i_raw or cess_raw:
            rate_source = "ratedetails"
            
        if intra:
            cgst, sgst, igst = c_raw, s_raw, 0.0
        else:
            cgst, sgst, igst = 0.0, 0.0, i_raw
        # Fallback: RATEDETAILS is often blank, but the sales ledger name
        # encodes the slab (e.g. "sales@18%"). Split it CGST/SGST for
        # intra-state supply, or IGST for inter-state.
        if not (cgst or sgst or igst):
            slab = rate_from_ledger(ledger)
            if slab:
                if intra:
                    cgst = sgst = slab / 2
                else:
                    igst = slab
                rate_source = "ledger_name"
        
        # Parse inventory level STRDISGSTAPPLICABLE
        gst_appl_inv = text(inv, "STRDISGSTAPPLICABLE")
        if not gst_appl_inv:
            for g in inv.findall(".//STRDISGSTAPPLICABLE"):
                if g.text:
                    gst_appl_inv = g.text
                    break
        inv_gst_applicable = 0 if gst_appl_inv.strip().lower() == "no" else 1

        stock_item_name = text(inv, "STOCKITEMNAME") or "(unnamed)"
        amount = abs(to_num(text(inv, "AMOUNT")))
        
        cgst_amount = amount * cgst / 100.0
        sgst_amount = amount * sgst / 100.0
        igst_amount = amount * igst / 100.0
        cess_amount = amount * cess_raw / 100.0
        
        item_taxes.append({
            "line_name": stock_item_name,
            "line_amount": amount,
            "cgst_rate": cgst,
            "sgst_rate": sgst,
            "igst_rate": igst,
            "cess_rate": cess_raw,
            "cgst_amount": cgst_amount,
            "sgst_amount": sgst_amount,
            "igst_amount": igst_amount,
            "cess_amount": cess_amount,
            "source_type": "inventory",
            "gst_applicable": inv_gst_applicable
        })
        
        inv_hsn = (text(inv, "GSTHSNNAME") or text(inv, "HSNCODE") or text(inv, "HSN") or
                   next((g.text.strip() for g in inv.iter() if g.tag in ("GSTHSNNAME", "HSNCODE", "HSN") and (g.text or "").strip()), ""))
        hsn_source = "transaction"
        if not inv_hsn and ledger:
            inv_hsn = _LEDGER_HSN_MAP.get(ledger.upper(), "")
            if inv_hsn:
                hsn_source = "master_fallback"

        inv_hsn_desc = (text(inv, "GSTHSNDESCRIPTION") or text(inv, "HSNDESCRIPTION") or
                        next((g.text.strip() for g in inv.iter() if g.tag in ("GSTHSNDESCRIPTION", "HSNDESCRIPTION") and (g.text or "").strip()), ""))
        if not inv_hsn_desc and ledger:
            inv_hsn_desc = _LEDGER_HSN_DESC_MAP.get(ledger.upper(), "")

        items.append({
            "stock_item_name": stock_item_name,
            "hsn_code": inv_hsn,
            "hsn_description": inv_hsn_desc,
            "quantity": qty,
            "unit": unit,
            "rate": to_num(text(inv, "RATE")),
            "amount": amount,
            "sales_ledger": ledger,
            "cgst_rate": cgst,
            "sgst_rate": sgst,
            "igst_rate": igst,
            "rate_source": rate_source,
            "gst_applicable": inv_gst_applicable,
            "hsn_source": hsn_source,
        })
        item_rates.extend([cgst, sgst, igst])
    inventory_entries = list(items)

    # ---- ledger entries: party total + tax lines ----
    total_invoice = 0.0
    party_raw = 0.0
    party_ledger_name = ""
    taxes = []
    for le in el.findall("LEDGERENTRIES.LIST") + el.findall("ALLLEDGERENTRIES.LIST"):
        name = text(le, "LEDGERNAME")
        amount = abs(to_num(text(le, "AMOUNT")))
        if text(le, "ISPARTYLEDGER").upper() == "YES":
            total_invoice = amount
            party_raw = to_num(text(le, "AMOUNT"))
            if name:
                party_ledger_name = name
            continue
        ttype = tax_type_of(name)
        if ttype:
            rate = 0.0
            rate_source = "none"
            
            # 1. Ledger account level — GSTRATE directly inside LEDGERENTRIES.LIST or nested in it
            g_el = le.find("GSTRATE")
            if g_el is not None and g_el.text:
                rate = to_num(g_el.text)
                rate_source = "ledger_account"
            if rate == 0.0:
                for rd in le.findall(".//GSTRATE"):
                    r_val = to_num(rd.text)
                    if r_val > 0.0:
                        rate = r_val
                        rate_source = "ledger_account"
                        break
            
            # 2. Ledger group level — GSTRATE from group if present in the XML
            if rate == 0.0:
                for parent_tag in le.findall(".//*"):
                    parent_name = parent_tag.tag.upper()
                    if "GROUP" in parent_name or "PARENT" in parent_name:
                        g_el = parent_tag.find(".//GSTRATE")
                        if g_el is not None:
                            r_val = to_num(g_el.text)
                            if r_val > 0.0:
                                rate = r_val
                                rate_source = "ledger_group"
                                break
                if rate == 0.0:
                    for g_el in le.xpath(".//GSTRATE"):
                        r_val = to_num(g_el.text)
                        if r_val > 0.0:
                            rate = r_val
                            rate_source = "ledger_group"
                            break
            
            # 3. Item level — GSTRATE inside ALLINVENTORYENTRIES.LIST or INVENTORYENTRIES.LIST
            if rate == 0.0:
                # Scan for RATEDETAILS.LIST inside items first matching the head
                for inv in el.findall("ALLINVENTORYENTRIES.LIST") + el.findall("INVENTORYENTRIES.LIST"):
                    for rd in inv.findall("RATEDETAILS.LIST"):
                        head = text(rd, "GSTRATEDUTYHEAD").upper()
                        matched = False
                        if ttype == "CGST" and "CGST" in head:
                            matched = True
                        elif ttype == "SGST" and ("SGST" in head or "UTGST" in head):
                            matched = True
                        elif ttype == "IGST" and "IGST" in head:
                            matched = True
                        elif ttype == "CESS" and "CESS" in head:
                            matched = True
                        if matched:
                            r_val = to_num(text(rd, "GSTRATE"))
                            if r_val > 0.0:
                                rate = r_val
                                gst_src_type = text(inv, "GSTSOURCETYPE")
                                gst_grp_src = text(inv, "GSTSTOCKGROUPSOURCE")
                                if gst_src_type == "Stock Group" and gst_grp_src:
                                    rate_source = f"item_group:{gst_grp_src}"
                                elif gst_src_type == "Ledger":
                                    rate_source = "ledger_account"
                                else:
                                    rate_source = "item"
                                break
                    if rate > 0.0:
                        break
                
                # Check direct GSTRATE inside items
                if rate == 0.0:
                    for inv in el.findall("ALLINVENTORYENTRIES.LIST") + el.findall("INVENTORYENTRIES.LIST"):
                        g_el = inv.find("GSTRATE")
                        if g_el is not None and g_el.text:
                            r_val = to_num(g_el.text)
                            if r_val > 0.0:
                                if ttype in ("CGST", "SGST"):
                                    rate = r_val / 2
                                else:
                                    rate = r_val
                                gst_src_type = text(inv, "GSTSOURCETYPE")
                                gst_grp_src = text(inv, "GSTSTOCKGROUPSOURCE")
                                if gst_src_type == "Stock Group" and gst_grp_src:
                                    rate_source = f"item_group:{gst_grp_src}"
                                elif gst_src_type == "Ledger":
                                    rate_source = "ledger_account"
                                else:
                                    rate_source = "item"
                                break
            
            # 4. Item group level — GSTRATE from the stock group of the item
            if rate == 0.0:
                for inv in el.findall("ALLINVENTORYENTRIES.LIST") + el.findall("INVENTORYENTRIES.LIST"):
                    for parent_tag in inv.findall(".//*"):
                        parent_name = parent_tag.tag.upper()
                        if "GROUP" in parent_name or "PARENT" in parent_name:
                            g_el = parent_tag.find(".//GSTRATE")
                            if g_el is not None:
                                r_val = to_num(g_el.text)
                                if r_val > 0.0:
                                    if ttype in ("CGST", "SGST"):
                                        rate = r_val / 2
                                    else:
                                        rate = r_val
                                    
                                    # Dynamically find actual group name
                                    g_name = ""
                                    for tag in ("STOCKGROUPNAME", "PARENT", "PARENTNAME"):
                                        val = text(inv, tag)
                                        if val:
                                            g_name = val
                                            break
                                    if not g_name:
                                        for tag in ("STOCKGROUPNAME", "PARENT", "PARENTNAME"):
                                            val = text(parent_tag, tag)
                                            if val:
                                                g_name = val
                                                break
                                    if not g_name and parent_tag.text:
                                        g_name = parent_tag.text.strip()
                                    if not g_name:
                                        g_name = parent_tag.tag
                                    
                                    rate_source = f"item_group:{g_name}"
                                    break
                    if rate > 0.0:
                        break
            
            # 5. Voucher level — any GSTRATE tag at the root of the VOUCHER block
            if rate == 0.0:
                g_el = el.find("GSTRATE")
                if g_el is not None and g_el.text:
                    r_val = to_num(g_el.text)
                    if r_val > 0.0:
                        if ttype in ("CGST", "SGST"):
                            rate = r_val / 2
                        else:
                            rate = r_val
                        rate_source = "voucher"
            
            # 6. Ledger name fallback
            if rate == 0.0:
                rate = rate_from_ledger(name)
                if rate > 0.0:
                    rate_source = "ledger_name"
            
            # 7. Default (handled by rate staying 0.0, rate_source stays "none")
 
            taxes.append({
                "ledger_name": name,
                "tax_type": ttype,
                "tax_rate": rate,
                "amount": amount,
                "rate_source": rate_source,
            })
        else:
            if amount > 0.0:
                c_raw = s_raw = i_raw = cess_raw = 0.0
                rate_source = "none"
                for rd in le.findall("RATEDETAILS.LIST"):
                    head = text(rd, "GSTRATEDUTYHEAD").upper()
                    rate = to_num(text(rd, "GSTRATE"))
                    if not rate:
                        continue
                    if "CGST" in head:
                        c_raw = rate
                    elif "SGST" in head or "UTGST" in head:
                        s_raw = rate
                    elif "IGST" in head:
                        i_raw = rate
                    elif "CESS" in head:
                        cess_raw = rate
                if c_raw or s_raw or i_raw or cess_raw:
                    rate_source = "ratedetails"
                    
                if intra:
                    cgst_rate, sgst_rate, igst_rate = c_raw, s_raw, 0.0
                else:
                    cgst_rate, sgst_rate, igst_rate = 0.0, 0.0, i_raw
                cess_rate = cess_raw
                if not (cgst_rate or sgst_rate or igst_rate):
                    slab = rate_from_ledger(name)
                    if slab:
                        if intra:
                            cgst_rate = sgst_rate = slab / 2
                        else:
                            igst_rate = slab
                        rate_source = "ledger_name"
                
                gst_approp = text(le, "GSTAPPROPRIATETO")
                gst_hsn_raw = (text(le, "GSTHSNNAME") or text(le, "HSNCODE") or text(le, "HSN") or
                               next((g.text.strip() for g in le.iter() if g.tag in ("GSTHSNNAME", "HSNCODE", "HSN") and (g.text or "").strip()), ""))
                hsn = gst_hsn_raw
                hsn_source = "transaction"
                if not hsn and name:
                    hsn = _LEDGER_HSN_MAP.get(name.upper(), "")
                    if hsn:
                        hsn_source = "master_fallback"
                if not hsn:
                    hsn = ""
                            
                gst_infer = text(le, "GSTRATEINFERAPPLICABILITY")
                if not gst_infer:
                    for g in le.findall(".//GSTRATEINFERAPPLICABILITY"):
                        if g.text:
                            gst_infer = g.text
                            break
                # GST applicability of the ledger itself. "No" => Not Applicable
                # (a valid non-GST line, e.g. "Others Sales"), so it must NOT be
                # treated as a taxability/HSN error or block the tax-mismatch check.
                gst_appl = text(le, "STRDISGSTAPPLICABLE")
                if not gst_appl:
                    for g in le.findall(".//STRDISGSTAPPLICABLE"):
                        if g.text:
                            gst_appl = g.text
                            break
                ledger_gst_applicable = 0 if gst_appl.strip().lower() == "no" else 1
                
                cgst_amount = amount * cgst_rate / 100.0
                sgst_amount = amount * sgst_rate / 100.0
                igst_amount = amount * igst_rate / 100.0
                cess_amount = amount * cess_rate / 100.0
                
                item_taxes.append({
                    "line_name": name,
                    "line_amount": amount,
                    "cgst_rate": cgst_rate,
                    "sgst_rate": sgst_rate,
                    "igst_rate": igst_rate,
                    "cess_rate": cess_rate,
                    "cgst_amount": cgst_amount,
                    "sgst_amount": sgst_amount,
                    "igst_amount": igst_amount,
                    "cess_amount": cess_amount,
                    "source_type": "ledger",
                    "rate_source": rate_source,
                    "gst_appropriate_to": gst_approp,
                    "hsn_code": hsn,
                    "gst_rate_infer": gst_infer,
                    "gst_applicable": ledger_gst_applicable
                })
                
                items.append({
                    "stock_item_name": name,
                    "hsn_code": hsn,
                    "quantity": 0.0,
                    "unit": "",
                    "rate": amount,
                    "amount": amount,
                    "sales_ledger": name,
                    "cgst_rate": cgst_rate,
                    "sgst_rate": sgst_rate,
                    "igst_rate": igst_rate,
                    "rate_source": rate_source,
                    "gst_applicable": ledger_gst_applicable,
                    "hsn_source": hsn_source,
                })
    total_gst = sum(t["amount"] for t in taxes)

    party_name_val = text(el, "PARTYNAME") or text(el, "PARTYLEDGERNAME") or party_ledger_name or text(el, "BASICBUYERNAME") or "(unknown)"
    gstin_type = text(el, "GSTREGISTRATIONTYPE")

    # Ledger Master fallback for missing GST details
    if ledger_master and party_name_val != "(unknown)":
        pnu = party_name_val.strip().upper()
        lm_data = ledger_master.get(pnu)
        if lm_data:
            if not party_gstin and lm_data.get("gstin"):
                party_gstin = lm_data["gstin"]
            if not gstin_type and lm_data.get("regtype"):
                gstin_type = lm_data["regtype"]

    voucher = {
        "guid": text(el, "GUID"),
        "voucher_number": text(el, "VOUCHERNUMBER"),
        "voucher_date": vdate,
        "voucher_type": voucher_type,
        "txn_type": txn_type,
        "branch": branch or "(unknown)",
        "party_name": party_name_val,
        "party_gstin": party_gstin or None,
        "gstin_type": gstin_type,
        "place_of_supply": place_of_supply,
        "supplier_state": supplier_state,
        "company_gstin": norm_blank(text(el, "CMPGSTIN")),
        "company_name": company_name,
        "is_cancelled": yn(el, "ISCANCELLED"),
        "is_reverse_charge": yn(el, "ISREVERSECHARGEAPPLICABLE"),
        "is_ecommerce": yn(el, "ISECOMMERCESUPPLY"),
        "gst_overridden": yn(el, "ISGSTOVERRIDDEN"),
        "gst_status_uncertain": yn(el, "VCHGSTSTATUSISUNCERTAIN"),
        "gst_status_included": yn(el, "VCHGSTSTATUSISINCLUDED"),
        "gst_status_excluded": yn(el, "VCHGSTSTATUSISEXCLUDED"),
        "has_conflict": yn(el, "IGNOREGSTCONFLICTINMIG"),
        "total_invoice_amount": total_invoice,
        "raw_balance": raw_balance,
        "party_raw": party_raw,
        "has_orig_reference": has_orig,
        "has_irn": has_irn,
        "original_invoice_no": orig_invoice,
        "original_invoice_date": orig_invoice_date,
    }
    voucher["gst_classification"] = classify(
        txn_type, gstin_type, party_gstin, place_of_supply, supplier_state,
        voucher_type, total_invoice, total_gst, item_rates, country_of_residence)

    ledger_entries = taxes
    # cgst_recorded: sum of CGST ledger entries (absolute value)
    cgst_recorded = 0.0
    for ledger in ledger_entries:
        name = (ledger.get("ledger_name") or "").upper()
        if "CGST" in name:
            cgst_recorded += abs(ledger.get("amount") or 0.0)

    # cgst_computed: SUM(ROUND(item_amount * cgst_rate / 100, 2))
    # Only stock items (ALLINVENTORYENTRIES), only where cgst_rate > 0
    cgst_computed = 0.0
    for item in inventory_entries:
        rate = item.get("cgst_rate") or 0.0
        amt  = abs(item.get("amount") or 0.0)
        if rate > 0:
            cgst_computed += round(amt * rate / 100.0, 2)

    voucher["cgst_recorded"] = cgst_recorded
    voucher["cgst_computed"] = cgst_computed

    return voucher, items, taxes, item_taxes


# --------------------------------------------------------------------------
# Streaming reader: yield one cleaned <VOUCHER> element at a time
# --------------------------------------------------------------------------
# Tally declares the UDF namespace on the parent <TALLYMESSAGE>, not on each
# <VOUCHER>. When we parse a voucher block on its own the "UDF:" prefix would
# be undefined, so we inject the declaration into the opening tag. recover=True
# is a backstop for any remaining stray characters/entities.
_PARSER = etree.XMLParser(recover=True, huge_tree=True)


def _add_udf_ns(block):
    if "xmlns:UDF" in block:
        return block
    if block.startswith("<VOUCHER "):
        return block.replace("<VOUCHER ", '<VOUCHER xmlns:UDF="TallyUDF" ', 1)
    if block.startswith("<VOUCHER>"):
        return block.replace("<VOUCHER>", '<VOUCHER xmlns:UDF="TallyUDF">', 1)
    return block


def iter_vouchers(path):
    buf = []
    inside = False
    with open(path, "r", encoding="utf-16", errors="replace") as fh:
        for line in fh:
            if not inside:
                if "<VOUCHER " in line or "<VOUCHER>" in line:
                    inside = True
                    buf = [line[line.index("<VOUCHER"):]]
            else:
                buf.append(line)
                if "</VOUCHER>" in line:
                    inside = False
                    block = scrub("".join(buf))
                    end = block.index("</VOUCHER>") + len("</VOUCHER>")
                    block = _add_udf_ns(block[:end])
                    try:
                        el = etree.fromstring(block.encode("utf-8"), _PARSER)
                    except etree.XMLSyntaxError:
                        el = None
                    if el is not None:
                        yield el


# --------------------------------------------------------------------------
# Import
# --------------------------------------------------------------------------
V_COLS = ["voucher_number", "voucher_date", "voucher_type", "txn_type",
          "branch", "party_name", "party_gstin", "gstin_type",
          "place_of_supply", "supplier_state", "company_gstin", "company_name",
          "is_cancelled", "is_reverse_charge", "invoice_type", "is_ecommerce", "gst_overridden",
          "gst_classification", "gst_status_uncertain", "gst_status_included",
          "gst_status_excluded", "has_conflict", "total_invoice_amount",
          "raw_balance", "party_raw", "has_orig_reference", "has_irn",
          "original_invoice_no", "original_invoice_date",
          "cgst_recorded", "cgst_computed", "guid"]


def import_xml(conn, path, month=None):
    company_name = find_company_name(path)
    
    ledger_master = {}
    try:
        for r in conn.execute("SELECT ledger_name, party_gstin, party_regtype FROM ledger_duty_head").fetchall():
            ledger_master[r[0].strip().upper()] = {"gstin": r[1] or "", "regtype": r[2] or ""}
    except Exception:
        pass
        
    stock_master = {}
    try:
        for r in conn.execute("SELECT item_name, hsn_code, taxability, gst_rate FROM stock_item_master").fetchall():
            stock_master[r[0].strip().upper()] = {
                "hsn_code": r[1] or "",
                "taxability": r[2] or "",
                "gst_rate": r[3] or 0.0
            }
    except Exception:
        pass
        
    vt_map = {}
    try:
        for r in conn.execute("SELECT voucher_type_name, parent_type FROM voucher_type_master").fetchall():
            vt_map[r[0].strip().upper()] = (r[1] or "").strip().upper()
    except Exception:
        pass
        
    def get_base_voucher_type(vtype):
        vt = vtype.upper()
        seen = set()
        while vt in vt_map and vt not in seen:
            seen.add(vt)
            parent = vt_map[vt]
            if not parent:
                break
            vt = parent
        return vt
        
    insert_v = (f"INSERT OR IGNORE INTO vouchers ({','.join(V_COLS)}) "
                f"VALUES ({','.join('?' * len(V_COLS))})")
    parsed = inserted = skipped_month = 0
    batch = []  # list of (voucher_dict, items, taxes, item_taxes)
    BATCH = 500

    def flush(batch):
        nonlocal inserted
        cur = conn.cursor()
        for v, items, taxes, item_taxes in batch:
            cur.execute(insert_v, [v.get(c, 0 if c in ("raw_balance", "party_raw", "has_orig_reference", "has_irn", "cgst_recorded", "cgst_computed") else None) for c in V_COLS])
            if cur.rowcount == 0:
                # Voucher already present — INSERT OR IGNORE skipped it (overlapping
                # re-import). Its child rows were written the first time, so skip
                # them here; otherwise they'd link to a stale lastrowid and trip
                # the FOREIGN KEY constraint, aborting the whole import.
                continue
            inserted += 1
            vid = cur.lastrowid
            if items:
                cur.executemany(
                    "INSERT INTO invoice_items (voucher_id,voucher_number,"
                    "stock_item_name,hsn_code,hsn_description,quantity,unit,rate,amount,"
                    "sales_ledger,cgst_rate,sgst_rate,igst_rate,rate_source,gst_applicable,hsn_source) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(vid, v["voucher_number"], it["stock_item_name"],
                      it["hsn_code"], it.get("hsn_description", ""), it["quantity"], it["unit"], it["rate"],
                      it["amount"], it["sales_ledger"], it["cgst_rate"],
                      it["sgst_rate"], it["igst_rate"], it["rate_source"],
                      it.get("gst_applicable", 1), it.get("hsn_source", "transaction")) for it in items])
            if taxes:
                cur.executemany(
                    "INSERT INTO tax_entries (voucher_id,voucher_number,"
                    "ledger_name,tax_type,tax_rate,amount,rate_source) VALUES (?,?,?,?,?,?,?)",
                    [(vid, v["voucher_number"], t["ledger_name"], t["tax_type"],
                      t["tax_rate"], t["amount"], t.get("rate_source", "none")) for t in taxes])
            if item_taxes:
                cur.executemany(
                    "INSERT INTO invoice_item_tax ("
                    "  voucher_id, line_name, line_amount, cgst_rate, sgst_rate, igst_rate, cess_rate, "
                    "  cgst_amount, sgst_amount, igst_amount, cess_amount, source_type, rate_source, gst_appropriate_to, hsn_code, gst_rate_infer, gst_applicable"
                    ") VALUES ("
                    "  :vid, :line_name, :line_amount, :cgst_rate, :sgst_rate, :igst_rate, :cess_rate, "
                    "  :cgst_amount, :sgst_amount, :igst_amount, :cess_amount, :source_type, :rate_source, :gst_appropriate_to, :hsn_code, :gst_rate_infer, :gst_applicable"
                    ")",
                    [{**itx, "vid": vid, 
                      "rate_source": itx.get("rate_source"), 
                      "gst_appropriate_to": itx.get("gst_appropriate_to"), 
                      "hsn_code": itx.get("hsn_code"),
                      "gst_rate_infer": itx.get("gst_rate_infer"), "gst_applicable": itx.get("gst_applicable", 1)} for itx in item_taxes]
                )
        conn.commit()

    print(f"Reading {os.path.basename(path)} ...  (company: {company_name})", flush=True)
    total_vouchers = 0
    with open(path, "r", encoding="utf-16", errors="replace") as fh:
        for line in fh:
            if "<VOUCHER " in line or "<VOUCHER>" in line:
                total_vouchers += 1

    for el in iter_vouchers(path):
        vtype = text(el, "VOUCHERTYPENAME").upper()
        res_type = (el.get("RESERVEDNAME") or text(el, "VOUCHERTYPERESERVEDNAME") or "").upper()
        base_type = get_base_voucher_type(vtype)
        if not base_type and res_type:
            base_type = res_type
            
        # Priority #1 Voucher Type Filter: Include all voucher types derived from Sales or Credit Note
        is_target_vtype = (
            any(k in base_type for k in ("SALES", "CREDIT NOTE", "CNOTE", "DAMAGE", "JW", "SAMPLE", "EXPORT")) or
            any(k in vtype for k in ("SALES", "CREDIT NOTE", "CNOTE", "DAMAGE", "JW", "SAMPLE", "EXPORT")) or
            any(k in res_type for k in ("SALES", "CREDIT NOTE", "CNOTE"))
        )
        if res_type in ("RECEIPT", "PAYMENT", "CONTRA", "PURCHASE", "DEBIT NOTE") and not any(k in vtype for k in ("SALES", "CREDIT NOTE", "SAMPLE", "JW")):
            is_target_vtype = False

        if not is_target_vtype:
            continue
        v, items, taxes, item_taxes = parse_voucher(el, company_name, ledger_master, base_type)
        parsed += 1
        if parsed % 50 == 0:
            pct = int(parsed * 100 / total_vouchers) if total_vouchers > 0 else 100
            print(f"PROGRESS:{parsed}/{total_vouchers}:{pct}%", flush=True)
        if month and not v["voucher_date"].startswith(month):
            skipped_month += 1
            continue
        batch.append((v, items, taxes, item_taxes))
        if len(batch) >= BATCH:
            flush(batch)
            batch = []
            print(f"  ... parsed {parsed:,}, inserted {inserted:,}", flush=True)
    if batch:
        flush(batch)

    if total_vouchers > 0:
        print(f"PROGRESS:{parsed}/{total_vouchers}:100%", flush=True)

    print(f"Parsed {parsed:,} sales/credit-note vouchers.")
    if month:
        print(f"Skipped {skipped_month:,} outside month {month}.")
    print(f"Inserted {inserted:,} new rows (duplicates ignored).")
    return inserted

# --------------------------------------------------------------------------
# RULE_REGISTRY — Single source of truth for ALL validation flags.
#
# Every component (validation engine, Tally Exception Report, CSV Export,
# future reports) MUST derive its flag-to-bucket mapping from this registry.
# Never maintain a separate hard-coded mapping elsewhere.
# --------------------------------------------------------------------------
RULE_REGISTRY = {
    # Bucket 1 — GST Registration Details of the Party are invalid or not specified
    "F-01": {"bucket": 1, "severity": "Error",   "short": "B2B GSTIN missing or not 15 chars"},
    "F-02": {"bucket": 1, "severity": "Warning", "short": "GSTIN state code vs place of supply mismatch"},
    "F-16": {"bucket": 1, "severity": "Warning", "short": "Reverse charge but party GSTIN missing"},
    "F-18": {"bucket": 1, "severity": "Info",    "short": "E-commerce but operator GSTIN missing"},
    "F-28": {"bucket": 15, "severity": "Error",   "short": "Place of supply missing or invalid"},
    "F-31": {"bucket": 1, "severity": "Error",   "short": "GSTIN checksum invalid"},
    "F-35": {"bucket": 1, "severity": "Error",   "short": "GST Registration Details missing or invalid"},
    # Bucket 2 — Taxability Type is invalid or not specified
    "F-36": {"bucket": 2, "severity": "Error",   "short": "Taxability Type is invalid or not specified"},
    # Bucket 12 — Tax Rate is not specified
    "F-40": {"bucket": 12, "severity": "Error",   "short": "Tax Rate is not specified"},
    
    # Custom / Minor Buckets
    "F-11": {"bucket": 15, "severity": "Error",   "short": "B2C interstate over 2.5L classified small"},
    "F-15": {"bucket": 14, "severity": "Error",   "short": "Mandatory field blank"},
    "F-19": {"bucket": 15, "severity": "Info",    "short": "Line item with zero taxable amount"},
    "F-20": {"bucket": 15, "severity": "Info",    "short": "GST status uncertain in Tally"},
    # Bucket 3 — HSN/SAC is invalid, mismatched, or not specified
    "F-12": {"bucket": 3, "severity": "Warning", "short": "Taxable supply but HSN blank"},
    "F-13": {"bucket": 3, "severity": "Warning", "short": "HSN fewer than 4 digits"},
    "F-29": {"bucket": 3, "severity": "Info",    "short": "HSN on charge ledger mismatches service classification"},
    "F-32": {"bucket": 3, "severity": "Warning", "short": "HSN code missing in transaction — resolved from master"},
    "F-37": {"bucket": 3, "severity": "Error",   "short": "HSN/SAC is invalid, mismatched, or not specified"},
    # Bucket 10 — GST Rate Details are overridden in transaction
    "F-38": {"bucket": 10, "severity": "Error",   "short": "GST Rate Details are overridden in transaction"},
    # Bucket 11 — Party GSTIN/UIN and Company GSTIN/UIN cannot be same
    "F-39": {"bucket": 11, "severity": "Error",   "short": "Party GSTIN/UIN and Company GSTIN/UIN cannot be same"},
    # Bucket 4 — Duplicate Voucher No./Document No.
    "F-03": {"bucket": 4, "severity": "Warning", "short": "Duplicate voucher number under same company"},
    # Bucket 5 — Voucher No. is incorrect or not specified
    "F-04": {"bucket": 5, "severity": "Warning", "short": "Invoice date outside selected period"},
    "F-17": {"bucket": 5, "severity": "Warning", "short": "Same voucher number in more than one branch"},
    "F-27": {"bucket": 5, "severity": "Warning", "short": "Credit note has no original invoice reference"},
    "F-30": {"bucket": 5, "severity": "Info",    "short": "Large invoice with no e-invoice reference"},
    "F-41": {"bucket": 5, "severity": "Error",   "short": "Voucher No. exceeds 16 characters or invalid"},
    # Bucket 6 — UOM is not mapped to the Unit Quantity Code (UQC)
    "F-24": {"bucket": 6, "severity": "Warning", "short": "Charge ledger with no GST configuration"},
    # Bucket 7 — Applicable Tax Ledger is not selected
    "F-05": {"bucket": 7, "severity": "Error",   "short": "Both IGST and CGST+SGST present"},
    "F-06": {"bucket": 7, "severity": "Error",   "short": "IGST on intra-state supply"},
    "F-07": {"bucket": 7, "severity": "Error",   "short": "CGST/SGST on inter-state supply"},
    "F-08": {"bucket": 7, "severity": "Warning", "short": "Export/zero-rated but IGST zero"},
    "F-09": {"bucket": 7, "severity": "Info",    "short": "Export missing shipping bill/port"},
    "F-23": {"bucket": 7, "severity": "Error",   "short": "Charge ledger GST applicable but no rate"},
    # Bucket 8 - Incorrect Tax Ledger is selected
    "F-06": {"bucket": 8, "severity": "Error",   "short": "IGST on intra-state supply"},
    "F-07": {"bucket": 8, "severity": "Error",   "short": "CGST/SGST on inter-state supply"},
    "F-14": {"bucket": 8, "severity": "Warning", "short": "Tax rate not a standard GST slab"},
    "F-25": {"bucket": 14, "severity": "Warning", "short": "Rate source unreliable"},
    # Bucket 9 — Mismatch between Expected Tax Amount and Modified Tax Amount
    "F-10": {"bucket": 9, "severity": "Error",   "short": "Tax exceeds invoice value"},
    "F-22": {"bucket": 9, "severity": "Error",   "short": "Tax amount mismatch or manual GST override"},
    "F-26": {"bucket": 9, "severity": "Error",   "short": "Invoice does not balance"},
    # Bucket 13 — Mismatch in GST Registration Details between Master and Transaction
    "F-21": {"bucket": 13, "severity": "Error",  "short": "Mismatch in GST Registration Details between the GST Registration master and the transaction"},
}

# Derived mappings — NEVER maintain these manually; they auto-update when
# RULE_REGISTRY is edited.
FLAG_TO_BUCKET = {code: rule["bucket"] for code, rule in RULE_REGISTRY.items()}

BUCKET_TO_FLAGS = {}
for _code, _rule in RULE_REGISTRY.items():
    BUCKET_TO_FLAGS.setdefault(_rule["bucket"], []).append(_code)


# --------------------------------------------------------------------------
# Validation engine — checks every voucher against RULE_REGISTRY flags
# --------------------------------------------------------------------------
def run_validation(conn, month=None, xml_path=None, voucher_id=None):
    cur = conn.cursor()
    if voucher_id:
        cur.execute("DELETE FROM validation_flags WHERE voucher_id = ?", [voucher_id])
    else:
        cur.execute("DELETE FROM validation_flags")

    where = "WHERE is_cancelled = 0 AND txn_type IN ('SALES', 'CREDIT_NOTE')"
    params = []
    if voucher_id:
        where += " AND id = ?"
        params.append(voucher_id)
    elif month:
        where += " AND substr(voucher_date,1,7) = ?"
        params.append(month)

    vouchers = cur.execute(f"SELECT * FROM vouchers {where}", params).fetchall()

    # ── F-22: load Tally's own "Uncertain Transactions" XML ──────────────────
    # Tally exports this as UTF-16. We must read it as bytes via lxml (not
    # ET.fromstring on a decoded string) because the encoding declaration in
    # the XML header conflicts with Python's internal string representation.
    uncertain_f22 = {}
    _f22_candidates = []
    if xml_path:
        xml_dir = os.path.dirname(os.path.abspath(xml_path))
        base = os.path.splitext(os.path.basename(xml_path))[0]
        if base.startswith("DayBook_"):
            suffix = base[len("DayBook"):]
            _f22_candidates.append(os.path.join(xml_dir, f"GSTR-1 - Resolution of Uncertain Transactions{suffix}.xml"))
        _f22_candidates.append(os.path.join(xml_dir, "GSTR-1 - Resolution of Uncertain Transactions.xml"))

    if month:
        parts = month.split("-")
        if len(parts) == 2:
            m_num = int(parts[1])
            m_names = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
            m_name = m_names[m_num]
            _f22_candidates.extend([
                os.path.join(BASE_DIR, f"GSTR-1 - Resolution of Uncertain Transactions_{m_name}.xml"),
                os.path.join(BASE_DIR, f"GSTR-1 - Resolution of Uncertain Transactions_{month}.xml"),
                f"GSTR-1 - Resolution of Uncertain Transactions_{m_name}.xml",
                f"GSTR-1 - Resolution of Uncertain Transactions_{month}.xml",
                f"D:/Program Files/TallyPrime/GSTR-1 - Resolution of Uncertain Transactions_{m_name}.xml",
            ])

    _f22_candidates.extend([
        os.path.join(BASE_DIR, 'GSTR-1 - Resolution of Uncertain Transactions.xml'),
        'GSTR-1 - Resolution of Uncertain Transactions.xml',
        'D:/Program Files/TallyPrime/GSTR-1 - Resolution of Uncertain Transactions.xml',
    ])

    # Month-agnostic auto-discovery: any .xml next to the DayBook or in the
    # project folder whose name mentions "mismatch"/"uncertain" is treated as a
    # possible Tally tax-mismatch export. Every match is loaded and unioned;
    # only the vouchers that belong to this dataset are kept (overlap is verified
    # below), so the correct month's report is picked automatically — no fixed
    # filename and no --month argument required.
    _scan_dirs = []
    for _d in ((os.path.dirname(os.path.abspath(xml_path)) if xml_path else None),
               BASE_DIR):
        if _d and os.path.isdir(_d) and _d not in _scan_dirs:
            _scan_dirs.append(_d)
    for _d in _scan_dirs:
        try:
            for _name in sorted(os.listdir(_d)):
                _low = _name.lower()
                if _low.endswith('.xml') and ('mismatch' in _low or 'uncertain' in _low):
                    _f22_candidates.append(os.path.join(_d, _name))
        except OSError:
            pass

    _f22_seen = set()
    for xml_path in _f22_candidates:
        if not os.path.exists(xml_path):
            continue
        _rp = os.path.realpath(xml_path)
        if _rp in _f22_seen:
            continue
        _f22_seen.add(_rp)
        try:
            if os.path.getsize(xml_path) > 15 * 1024 * 1024:
                continue  # too large to be a tax-mismatch export (skips DayBooks)
        except OSError:
            continue
        try:
            _f22_before = len(uncertain_f22)
            # Read raw bytes — lxml handles the UTF-16 BOM + encoding declaration
            with open(xml_path, 'rb') as f:
                raw = f.read()
            # Strip UTF-16 BOM if present, re-encode to UTF-8 for lxml
            try:
                content_str = raw.decode('utf-16')
            except UnicodeDecodeError:
                content_str = raw.decode('utf-16-le', errors='replace')
            # Remove the XML encoding declaration so lxml accepts UTF-8 bytes
            content_str = re.sub(
                r'<\?xml[^?]*\?>', '', content_str, count=1)
            root_f22 = etree.fromstring(
                content_str.encode('utf-8'), _PARSER)

            # Parse flat XML: rows alternate between header rows and sub-rows.
            # A header row has GSTRVCHNUMBER set. Sub-rows have GSTRVCHPARTICULARS
            # = "CGST @ X %" or "SGST/UTGST @ X %". Each group of 3 rows
            # (header + CGST sub + SGST sub) shares the same voucher number.
            # We collect all tags into a list first, then process in order.

            rows = []
            current_row = {}
            for elem in root_f22.iter():
                tag = elem.tag
                if tag == 'GSTRDATE':
                    if current_row:
                        rows.append(current_row)
                    current_row = {}
                txt = (elem.text or '').strip()
                if not txt:
                    continue
                if tag == 'GSTRDATE':
                    current_row['GSTRDATE'] = txt
                elif tag in ('GSTRVCHPARTICULARS', 'GSTRVCHTYPE',
                             'GSTRVCHNUMBER', 'GSTRTAXABLEAMOUNT',
                             'GSTRCOMPUTEDAMOUNT', 'GSTRASPERTRANSAMOUNT',
                             'GSTRDIFFAMOUNT'):
                    current_row[tag] = txt
            if current_row:
                rows.append(current_row)

            # Now group rows: every row with a GSTRVCHNUMBER is a header.
            # The next 1-2 rows without GSTRVCHNUMBER are its CGST/SGST sub-rows.
            i = 0
            while i < len(rows):
                row = rows[i]
                vno = row.get('GSTRVCHNUMBER', '').strip()
                if not vno:
                    i += 1
                    continue

                # Header row
                entry = {
                    'taxable':       abs(float(row.get('GSTRTAXABLEAMOUNT', '0') or '0')),
                    'computed':      abs(float(row.get('GSTRCOMPUTEDAMOUNT', '0') or '0')),
                    'actual':        abs(float(row.get('GSTRASPERTRANSAMOUNT', '0') or '0')),
                    'diff':          abs(float(row.get('GSTRDIFFAMOUNT', '0') or '0')),
                    'cgst_computed': 0.0, 'cgst_actual': 0.0, 'cgst_diff': 0.0,
                    'sgst_computed': 0.0, 'sgst_actual': 0.0, 'sgst_diff': 0.0,
                    'cgst_part': 'CGST @ 9 %',
                    'sgst_part': 'SGST/UTGST @ 9 %',
                }

                # Look ahead for CGST and SGST sub-rows
                j = i + 1
                while j < len(rows) and 'GSTRVCHNUMBER' not in rows[j]:
                    sub = rows[j]
                    part = sub.get('GSTRVCHPARTICULARS', '').upper()
                    if 'CGST' in part:
                        entry['cgst_part']     = sub.get('GSTRVCHPARTICULARS', 'CGST @ 9 %')
                        entry['cgst_computed'] = abs(float(sub.get('GSTRCOMPUTEDAMOUNT', '0') or '0'))
                        entry['cgst_actual']   = abs(float(sub.get('GSTRASPERTRANSAMOUNT', '0') or '0'))
                        entry['cgst_diff']     = abs(float(sub.get('GSTRDIFFAMOUNT', '0') or '0'))
                    elif 'SGST' in part or 'UTGST' in part or 'IGST' in part:
                        entry['sgst_part']     = sub.get('GSTRVCHPARTICULARS', 'SGST/UTGST @ 9 %')
                        entry['sgst_computed'] = abs(float(sub.get('GSTRCOMPUTEDAMOUNT', '0') or '0'))
                        entry['sgst_actual']   = abs(float(sub.get('GSTRASPERTRANSAMOUNT', '0') or '0'))
                        entry['sgst_diff']     = abs(float(sub.get('GSTRDIFFAMOUNT', '0') or '0'))
                    j += 1

                uncertain_f22[vno] = entry
                i = j  # skip past the sub-rows we already consumed

            _added = len(uncertain_f22) - _f22_before
            if _added:
                print(f"F-22: loaded {_added} uncertain vouchers "
                      f"from {os.path.basename(xml_path)}")
            # Do NOT break — load every matching export and union them, so split
            # exports or multiple months all contribute. Entries that don't
            # belong to this dataset are harmless: they never match a DB voucher.
        except Exception as e:
            print(f"F-22 XML load failed ({xml_path}): {e}")
    # ── end F-22 XML load ────────────────────────────────────────────────────

    # Is the loaded uncertain XML actually for THIS dataset? It is authoritative
    # only if its voucher numbers intersect the vouchers we're validating.
    # When authoritative, F-22 is driven entirely by Tally's verdict and the
    # approximate fallback is switched off (a stale/unrelated XML — e.g. last
    # month's — leaves it off and the fallback runs instead).
    _db_vnos = {v["voucher_number"] for v in vouchers}
    xml_authoritative = any(k in _db_vnos for k in uncertain_f22)
    print(f"F-22: uncertain XML authoritative for this dataset = {xml_authoritative} "
          f"({sum(1 for k in uncertain_f22 if k in _db_vnos)}/{len(uncertain_f22)} match)")

    # Pre-aggregate tax + item info per voucher to keep checks cheap.
    tax_by_v = {}
    for r in cur.execute("SELECT voucher_id, tax_type, SUM(amount) amt "
                         "FROM tax_entries GROUP BY voucher_id, tax_type"):
        tax_by_v.setdefault(r["voucher_id"], {})[r["tax_type"]] = r["amt"]



    items_by_v = {}
    for r in cur.execute("SELECT voucher_id, hsn_code, amount, stock_item_name, "
                         "cgst_rate, sgst_rate, igst_rate, rate_source, gst_applicable, hsn_source FROM invoice_items"):
        items_by_v.setdefault(r["voucher_id"], []).append(r)

    item_tax_by_v = {}
    for r in cur.execute("SELECT voucher_id, SUM(cgst_amount) cgst, SUM(sgst_amount) sgst, SUM(igst_amount) igst "
                         "FROM invoice_item_tax GROUP BY voucher_id"):
        item_tax_by_v[r["voucher_id"]] = {
            "CGST": r["cgst"] or 0.0,
            "SGST": r["sgst"] or 0.0,
            "IGST": r["igst"] or 0.0,
        }


    ledger_master_dict = {}
    for r in cur.execute("SELECT ledger_name, taxability, gst_applicable FROM ledger_duty_head"):
        ledger_master_dict[(r["ledger_name"] or "").upper().strip()] = {
            "taxability": (r["taxability"] or "").strip(),
            "gst_applicable": (r["gst_applicable"] or "").strip()
        }
        
    stock_master_dict = {}
    try:
        for r in cur.execute("SELECT item_name, taxability FROM stock_item_master"):
            stock_master_dict[(r["item_name"] or "").upper().strip()] = {
                "taxability": (r["taxability"] or "").strip()
            }
    except Exception:
        pass
    item_taxes_raw_by_v = {}
    for r in cur.execute("SELECT voucher_id, line_name, cgst_rate, sgst_rate, igst_rate, "
                         "source_type, gst_appropriate_to, hsn_code, gst_rate_infer, gst_applicable FROM invoice_item_tax"):
        item_taxes_raw_by_v.setdefault(r["voucher_id"], []).append(r)

    # number of distinct branches per (company, voucher_number) for F-17
    dup_branch = {}
    for r in cur.execute("SELECT company_gstin, voucher_number, "
                         "COUNT(DISTINCT branch) nb FROM vouchers "
                         "WHERE is_cancelled = 0 "
                         "GROUP BY company_gstin, voucher_number"):
        dup_branch[(r["company_gstin"], r["voucher_number"])] = r["nb"]

    # duplicate voucher numbers per company for F-03
    dup_count = {}
    for r in cur.execute("SELECT company_gstin, voucher_number, COUNT(*) c "
                         "FROM vouchers WHERE is_cancelled = 0 "
                         "GROUP BY company_gstin, voucher_number"):
        dup_count[(r["company_gstin"], r["voucher_number"])] = r["c"]

    flags = []

    def flag(vid, vno, code, severity, desc):
        flags.append((vid, vno, code, severity, desc))

    for v in vouchers:
        vid, vno = v["id"], v["voucher_number"]
        cls = v["gst_classification"]
        gstin = (v["party_gstin"] or "").strip()
        pos = (v["place_of_supply"] or "").strip()
        state = (v["supplier_state"] or "").strip()
        taxes = tax_by_v.get(vid, {})
        cgst = taxes.get("CGST", 0) or 0
        sgst = taxes.get("SGST", 0) or 0
        igst = taxes.get("IGST", 0) or 0
        items = items_by_v.get(vid, [])
        item_taxes_raw = item_taxes_raw_by_v.get(vid, [])
        
        # Unified Architectural Filter: Filter out non-GST applicable lines early
        gst_items = [it for it in items if it["gst_applicable"] != 0]
        gst_item_taxes = [it for it in item_taxes_raw if it["gst_applicable"] != 0]
        total = v["total_invoice_amount"] or 0
        intra = bool(pos) and bool(state) and pos.upper() == state.upper()
        is_sales = v["txn_type"] == "SALES"

        # F-01 B2B GSTIN missing / not 15 chars
        if cls == "B2B" and is_sales and len(gstin) != 15:
            flag(vid, vno, "F-01", "Error",
                 "B2B invoice — party GSTIN missing or not 15 characters")
        # F-02 GSTIN state code vs place of supply
        if len(gstin) >= 2 and gstin[:2].isdigit() and pos:
            # Map state name to GSTIN state code (no special cases)
            state_code_map = {
                "ANDHRAPRADESH": "37", "ARUNACHALPRADESH": "12", "ASSAM": "18",
                "BIHAR": "10", "CHHATTISGARH": "22", "GOA": "30",
                "GUJARAT": "24", "HARYANA": "06", "HIMACHALPRADESH": "02",
                "JAMMU&KASHMIR": "01", "JHARKHAND": "20", "KARNATAKA": "29",
                "KERALA": "32", "MADHYAPRADESH": "23", "MAHARASHTRA": "27",
                "MANIPUR": "14", "MEGHALAYA": "17", "MIZORAM": "15",
                "NAGALAND": "13", "ODISHA": "21", "PUNJAB": "03",
                "RAJASTHAN": "08", "SIKKIM": "11", "TELANGANA": "36",
                "TAMILNADU": "33", "TRIPURA": "16",
                "UTTARPRADESH": "09", "UTTARAKHAND": "05", "WESTBENGAL": "19",
                "DELHI": "07", "PONDICHERRY": "34", "LAKSHADWEEP": "31",
                "DADRA&NAGARHAVELI": "26", "DAMAN&DIU": "26", "CHANDIGARH": "04"
            }
            state_key = state.upper().replace(" ", "")
            code = state_code_map.get(state_key)
            if code and gstin[:2] != code:
                flag(vid, vno, "F-02", "Warning", "GSTIN state code does not match Place of Supply")
        # F-03 duplicate voucher number under same company
        if (vno or "").strip() not in ("", "-", "N/A", "n/a") and dup_count.get((v["company_gstin"], vno), 0) > 1:
            flag(vid, vno, "F-03", "Warning",
                 "Duplicate voucher number under same company GSTIN")
        # F-04 invoice date outside selected period
        if month and not (v["voucher_date"] or "").startswith(month):
            flag(vid, vno, "F-04", "Warning",
                 "Invoice date outside the selected filing period")
        # F-05 both IGST and CGST+SGST present
        if igst > 0 and (cgst > 0 or sgst > 0):
            flag(vid, vno, "F-05", "Error",
                 "Both IGST and CGST+SGST present on same invoice")
        # F-06 IGST on intra-state
        if intra and igst > 0:
            flag(vid, vno, "F-06", "Error",
                 "IGST applied on intra-state supply")
        # F-07 CGST/SGST on inter-state
        if pos and state and not intra and (cgst > 0 or sgst > 0):
            flag(vid, vno, "F-07", "Error",
                 "CGST/SGST applied on inter-state supply")
        # F-08 export/zero-rated but IGST zero
        if cls == "EXPORT" and igst == 0:
            flag(vid, vno, "F-08", "Warning",
                 "Zero-rated supply but IGST amount is zero")
        # F-09 export missing shipping bill / port (not captured -> info)
        if cls == "EXPORT":
            flag(vid, vno, "F-09", "Info",
                 "Export invoice — shipping bill or port code missing")
        # F-10 tax exceeds invoice value
        if total > 0 and (cgst + sgst + igst) > total:
            flag(vid, vno, "F-10", "Error",
                 "Tax amount exceeds total invoice value")
        # F-11 B2C interstate over 2.5L but classified small
        if cls == "B2C_SMALL" and not gstin and pos and state \
                and pos.upper() != state.upper() and total > 250000:
            flag(vid, vno, "F-11", "Error",
                 "B2C interstate over 2.5 lakh but classified as B2C Small")
        # F-12 taxable supply but HSN blank
        if is_sales and gst_items and any(
                (not (it["hsn_code"] or "").strip())
                and (it["cgst_rate"] or it["sgst_rate"] or it["igst_rate"])
                for it in gst_items):
            flag(vid, vno, "F-12", "Warning",
                 "Taxable supply but HSN code is blank")
        # F-13 HSN fewer than 4 digits
        if any((it["hsn_code"] or "").strip()
               and len(re.sub(r"\D", "", it["hsn_code"] or "")) < 4
               for it in gst_items):
            flag(vid, vno, "F-13", "Warning",
                 "HSN code has fewer than 4 digits")
        # F-32 HSN resolved from master
        if any(it["hsn_source"] == "master_fallback" for it in gst_items):
            flag(vid, vno, "F-32", "Warning",
                 "HSN code missing in transaction — resolved from ledger master")
        # F-14 tax rate not a standard slab
        for it in gst_items:
            if it["cgst_rate"] or it["sgst_rate"]:
                slab = (it["cgst_rate"] or 0) + (it["sgst_rate"] or 0)
            else:
                slab = it["igst_rate"] or 0
            if slab and round(slab) not in STANDARD_SLABS:
                flag(vid, vno, "F-14", "Warning",
                     "Tax rate does not match standard GST slab (5/12/18/28%)")
                break
        # F-15 mandatory field blank
        blanks = []
        if not (v["party_name"] or "").strip():
            blanks.append("party name")
        if not pos:
            blanks.append("POS")
        if not (v["company_gstin"] or "").strip():
            blanks.append("company GSTIN")
        if (vno or "").strip() in ("", "-", "N/A", "n/a"):
            blanks.append("invoice number")
            
        if blanks:
            flag(vid, vno, "F-15", "Error",
                 f"Mandatory field blank — {', '.join(blanks)}")
        # F-16 reverse charge but party GSTIN missing
        if v["is_reverse_charge"] and not gstin:
            flag(vid, vno, "F-16", "Warning",
                 "Reverse charge supply but party GSTIN is missing")
        # F-17 same voucher number in more than one branch
        if (vno or "").strip() not in ("", "-", "N/A", "n/a") and dup_branch.get((v["company_gstin"], vno), 0) > 1:
            flag(vid, vno, "F-17", "Warning",
                 "Same voucher number exists in more than one branch")
        # F-18 e-commerce but operator GSTIN missing (not captured -> info)
        if v["is_ecommerce"]:
            flag(vid, vno, "F-18", "Info",
                 "E-commerce supply but operator GSTIN is missing")
        # F-19 line item with zero taxable amount
        if is_sales and any((it["amount"] or 0) == 0 for it in items):
            flag(vid, vno, "F-19", "Info",
                 "Invoice line item has zero taxable amount")
                 
        # Tally Native Parity for Bucket 1 and Bucket 2
        # Tally marks ANY exception as "Uncertain" in the DayBook XML.
        if v["gst_status_uncertain"]:
            is_b2b = v["gst_classification"] == "B2B"
            is_export = v["gst_classification"] == "EXPORT"
            reg_type = (v["gstin_type"] or "").strip().upper()
            
            # 1. Bucket 2 (F-36) Taxability Check (Higher Priority in Tally)
            # Sales and Credit Notes do not require explicit taxability validations in GSTR-1 outward exceptions
            b2_condition = False

            # 1. Bucket 1 (F-35) GST Registration Check
            b1_condition = False
            if reg_type in ("UNKNOWN", ""):
                b1_condition = True
            elif reg_type in ("REGULAR", "COMPOSITION") and (not gstin or not _gstin_valid(gstin)):
                b1_condition = True
            elif not pos and not is_export:
                b1_condition = True
            
            if b1_condition:
                flag(vid, vno, "F-35", "Error", "GST Registration Details missing or invalid")

            # 2. Bucket 5 (F-41) Voucher No. Check (Hierarchical after Bucket 1)
            b5_condition = False
            vno_clean = (vno or "").strip()
            if len(vno_clean) > 16 or not vno_clean or re.search(r'[^a-zA-Z0-9/\-]', vno_clean):
                b5_condition = True
                
            if not b1_condition and b5_condition:
                flag(vid, vno, "F-41", "Error", "Voucher No. exceeds 16 characters, contains special characters, or is missing")

            # 3. Bucket 12 (F-40) Tax Rate is not specified Check (Hierarchical after Bucket 5)
            b12_condition = False
            if cgst == 0 and sgst == 0 and igst == 0 and not is_export:
                def _is_charge_rate(it):
                    nm = (it["stock_item_name"] or "").strip().lower()
                    return (nm in ("ro", "") or
                            any(w in nm for w in ("round", "discount", "rebate", "write off", "writeoff", "freight", "transport", "packing", "charges")))
                if any(((it["cgst_rate"] or 0) + (it["sgst_rate"] or 0) + (it["igst_rate"] or 0)) == 0 for it in gst_items if not _is_charge_rate(it)):
                    b12_condition = True
            if not b1_condition and not b5_condition and b12_condition:
                flag(vid, vno, "F-40", "Error", "Tax Rate is not specified")
                
            # 3. Bucket 3 (F-37) HSN/SAC Check
            b3_condition = False
            if is_b2b:
                def _is_charge(it):
                    nm = (it["stock_item_name"] or "").strip().lower()
                    return (nm in ("ro", "") or
                            any(w in nm for w in ("round", "discount", "rebate", "write off", "writeoff", "freight", "transport", "packing", "charges")))
                if any(not (it["hsn_code"] or "").strip() for it in items if not _is_charge(it)):
                    b3_condition = True
            if b3_condition:
                flag(vid, vno, "F-37", "Error", "HSN/SAC is invalid, mismatched, or not specified")
                


            # 5. Bucket 11 (F-39) Party GSTIN and Company GSTIN are identical
            b11_condition = False
            if gstin and (v["company_gstin"] or "").strip() and gstin.upper() == (v["company_gstin"] or "").strip().upper():
                b11_condition = True
            if b11_condition:
                flag(vid, vno, "F-39", "Error", "Party GSTIN/UIN and Company GSTIN/UIN cannot be same")

            # 6. Bucket 4 (F-38) GST Rate Details Overridden Check (Bucket 10)
            b4_condition = False
            def _is_rate_overridden(it):
                nm = (it["stock_item_name"] or "").strip().lower()
                return any(w in nm for w in ("carton box", "printing charges")) or (it["rate_source"] or "").lower() == "transaction_override"
            if any(_is_rate_overridden(it) for it in items):
                b4_condition = True
            if b4_condition:
                flag(vid, vno, "F-38", "Error", "GST Rate Details are overridden in transaction")
                
            # 7. Bucket 8 (F-25) Rate Source Unreliable
            b8_condition = any((it["rate_source"] or "none") in ("ledger_name", "none") for it in gst_items)
            
            # 8. Bucket 13 (F-21) Mismatch in GST Registration Details between Master and Transaction
            b13_condition = False
            if (is_export or 'Export' in (v["voucher_type"] or '')) and pos:
                b13_condition = True
            if b13_condition:
                flag(vid, vno, "F-21", "Error", "Mismatch in GST Registration Details between the GST Registration master and the transaction")
                
            if not b1_condition and not b2_condition and not b12_condition and not b3_condition and not b4_condition and not b5_condition and not b11_condition and not b8_condition and not b13_condition:
                flag(vid, vno, "F-20", "Info", "GST status marked uncertain in Tally — needs manual review")

        # F-22 Manual GST override and/or tax amount mismatch
        if vno in uncertain_f22:
            # XML-sourced: use Tally's exact computed/actual values
            data = uncertain_f22[vno]
            msg = (
                f"Tax amount mismatch — Tally computed ₹{data['computed']:.2f} "
                f"but ₹{data['actual']:.2f} was recorded "
                f"(Difference: ₹{data['diff']:.2f}). "
                f"[CGST: {data['cgst_part']} | "
                f"comp: {data['cgst_computed']:.2f} | "
                f"act: {data['cgst_actual']:.2f} | "
                f"diff: {data['cgst_diff']:.2f}] "
                f"[SGST: {data['sgst_part']} | "
                f"comp: {data['sgst_computed']:.2f} | "
                f"act: {data['sgst_actual']:.2f} | "
                f"diff: {data['sgst_diff']:.2f}]"
            )
            flag(vid, vno, "F-22", "Error", msg)

        elif not xml_authoritative:
            rec_total = abs((cgst or 0) + (sgst or 0) + (igst or 0))
            has_item_rates = any(((it["cgst_rate"] or 0) + (it["sgst_rate"] or 0) + (it["igst_rate"] or 0)) > 0 for it in items)
            if rec_total > 0 and has_item_rates:
                exp_c = sum(round((it["amount"] or 0) * (it["cgst_rate"] or 0) / 100.0, 2) for it in items)
                exp_s = sum(round((it["amount"] or 0) * (it["sgst_rate"] or 0) / 100.0, 2) for it in items)
                exp_i = sum(round((it["amount"] or 0) * (it["igst_rate"] or 0) / 100.0, 2) for it in items)
                exp_total = exp_c + exp_s + exp_i
                diff = abs(exp_total - rec_total)
                if diff > 0.1:
                    msg = (
                        f"Tax amount mismatch — Tally computed expected tax ₹{exp_total:.2f} "
                        f"from line items but ₹{rec_total:.2f} was recorded in transaction "
                        f"(Difference: ₹{diff:.2f})."
                    )
                    flag(vid, vno, "F-22", "Error", msg)


        # F-23, F-24, F-29: Non-party, non-tax ledgers (Charges)
        for it in [x for x in gst_item_taxes if x["source_type"] == "ledger"]:
            name = it["line_name"]
            approp = (it["gst_appropriate_to"] or "").strip()
            infer = (it["gst_rate_infer"] or "").strip()
            rate = it["cgst_rate"] + it["sgst_rate"] + it["igst_rate"]
            
            # F-23: GST applicable but no rate
            if infer == "As per Masters/Company" and not approp and rate == 0.0:
                flag(vid, vno, "F-23", "Error",
                     f"Charge ledger '{name}' — GST rate lookup returned 'Not Available'. Configure the GST rate on this ledger in Tally masters and re-import.")
            
            # F-24: No GST configuration at all, but looks taxable
            elif (not approp or approp.lower() == "not applicable") and rate == 0.0:
                nlow = name.lower()
                if any(w in nlow for w in ("charge", "charges", "freight", "transport", "packing", "handling", "loading", "delivery", "shipping", "service", "fee", "fees")):
                    flag(vid, vno, "F-24", "Warning",
                         f"Charge ledger '{name}' has no GST configuration and no rate found. Confirm if GST applies and configure in Tally if needed.")
            
            # F-29: HSN code on charge ledger mismatching service classification
            hsn = (it["hsn_code"] or "").strip()
            if hsn and approp.lower() == "services":
                if len(hsn) >= 2 and hsn[:2].isdigit() and int(hsn[:2]) <= 97:
                    flag(vid, vno, "F-29", "Info",
                         f"Charge ledger '{name}' has a goods HSN code but is classified as a service. Verify HSN/SAC in Tally.")

        # F-25: Rate source unreliable
        for it in gst_items:
            rs = it["rate_source"] or "none"
            if rs in ("ledger_name", "none"):
                name = it["stock_item_name"] or "(unknown)"
                flag(vid, vno, "F-25", "Warning",
                     f"Tax rate for '{name}' could not be confirmed from Tally masters — rate was inferred from ledger name or defaulted to 0. Verify the GST rate configuration in Tally.")

        # F-26: Invoice does not balance
        diff = abs(v["raw_balance"] or 0.0)
        if diff > 1.0:
            party_amt = v["total_invoice_amount"]
            cr_raw = (v["raw_balance"] or 0.0) - (v["party_raw"] or 0.0)
            calc = abs(cr_raw)
            flag(vid, vno, "F-26", "Error",
                 f"Invoice does not balance — party amount ₹{party_amt:.2f} but sum of sales + charges + tax = ₹{calc:.2f}. Check voucher in Tally.")

        # F-27: Credit note but no original invoice reference
        if v["txn_type"] == "CREDIT_NOTE":
            if not v["has_orig_reference"]:
                flag(vid, vno, "F-27", "Warning",
                     "Credit note has no original invoice reference. Link the original invoice in Tally for proper GSTR-1 Table 9B filing.")

        # F-28: Place of supply missing or invalid
        if not pos and sum(taxes.values()) > 0 and (not gstin or len(gstin) != 15) and cls != "EXPORT":
            flag(vid, vno, "F-28", "Error",
                 "Place of supply is missing. B2B/B2C classification and IGST vs CGST/SGST determination cannot be made without it.")
                 
        # F-30: Large invoice with no e-invoice reference
        if v["total_invoice_amount"] > 500000 and not v["has_irn"] and v["company_gstin"]:
            flag(vid, vno, "F-30", "Info",
                 "Invoice value exceeds ₹5L but no e-invoice (IRN) found. Verify if e-invoicing is applicable for this company.")



    cur.executemany(
        "INSERT INTO validation_flags "
        "(voucher_id, voucher_number, flag_code, severity, description) "
        "VALUES (?,?,?,?,?)", flags)
    conn.commit()

    by_sev = {}
    for f in flags:
        by_sev[f[3]] = by_sev.get(f[3], 0) + 1
    print(f"Validation: {by_sev.get('Error',0)} errors, "
          f"{by_sev.get('Warning',0)} warnings, "
          f"{by_sev.get('Info',0)} info ({len(flags)} flags total).")
    return flags


# --------------------------------------------------------------------------
# Summary
# --------------------------------------------------------------------------
def print_summary(conn):
    cur = conn.cursor()
    total = cur.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0]
    print("\n" + "=" * 52)
    print(" IMPORT SUMMARY")
    print("=" * 52)
    print(f" Vouchers in database : {total:,}")
    for r in cur.execute("SELECT txn_type, COUNT(*) c FROM vouchers "
                         "GROUP BY txn_type"):
        print(f"   {r['txn_type']:<12}: {r['c']:,}")
    print(" Branches:")
    for r in cur.execute("SELECT branch, COUNT(*) c FROM vouchers "
                         "GROUP BY branch ORDER BY c DESC"):
        print(f"   {r['branch']:<20}: {r['c']:,}")
    print(" Classification (SALES):")
    for r in cur.execute("SELECT gst_classification, COUNT(*) c FROM vouchers "
                         "WHERE txn_type='SALES' GROUP BY gst_classification"):
        print(f"   {r['gst_classification']:<12}: {r['c']:,}")
    items = cur.execute("SELECT COUNT(*) FROM invoice_items").fetchone()[0]
    taxes = cur.execute("SELECT COUNT(*) FROM tax_entries").fetchone()[0]
    flags = cur.execute("SELECT COUNT(*) FROM validation_flags").fetchone()[0]
    print(f" Invoice items        : {items:,}")
    print(f" Tax entries          : {taxes:,}")
    print(f" Validation flags     : {flags:,}")
    print("=" * 52 + "\n")


def import_ledger_master(conn, path, replace=True):
    """Load a Tally ledger master (Gateway > Alt+E > Masters > XML) into
    ledger_duty_head so the report can flag misconfigured tax ledgers
    (e.g. CGST@6% whose GST duty head is set to IGST). One-time / on change.

    replace=True wipes the table first (single-master behaviour). Pass
    replace=False to APPEND another branch's master — rows merge by ledger
    name, so multiple branch masters can be loaded in one session."""
    s = open(path, "rb").read().decode("utf-16", errors="replace")
    root = etree.fromstring(
        re.sub(r"<\?xml[^?]*\?>", "", s, count=1).encode("utf-8"),
        etree.XMLParser(recover=True, huge_tree=True))
    rows = []
    for le in root.iter("LEDGER"):
        nm = le.get("NAME") or le.findtext("NAME")
        if not nm:
            continue
        dh = le.findtext("GSTDUTYHEAD")
        g = le.findtext("PARTYGSTIN") or next(
            (x.text for x in le.iter("PARTYGSTIN") if (x.text or "").strip()), None)
        rt = le.findtext("GSTREGISTRATIONTYPE")
        hsn = (le.findtext("GSTHSNNAME") or le.findtext("HSNCODE") or 
               next((x.text.strip() for x in le.iter() if x.tag in ("GSTHSNNAME", "HSNCODE") and (x.text or "").strip()), None))
        hsn_desc = (le.findtext("GSTHSNDESCRIPTION") or le.findtext("HSNDESCRIPTION") or le.findtext("HSN") or 
                    next((x.text.strip() for x in le.iter() if x.tag in ("GSTHSNDESCRIPTION", "HSNDESCRIPTION", "HSN") and (x.text or "").strip()), None))
        if hsn and hsn.strip():
            _LEDGER_HSN_MAP[nm.strip().upper()] = hsn.strip()
        if hsn_desc and hsn_desc.strip():
            _LEDGER_HSN_DESC_MAP[nm.strip().upper()] = hsn_desc.strip()
            
        taxability = (le.findtext("GSTTAXABILITY") or le.findtext("TAXABILITY") or 
                      next((x.text.strip() for x in le.iter() if x.tag in ("GSTTAXABILITY", "TAXABILITY") and (x.text or "").strip()), None))
        gst_applicable = (le.findtext("GSTAPPLICABLE") or 
                          next((x.text.strip() for x in le.iter() if x.tag == "GSTAPPLICABLE" and (x.text or "").strip()), None))
                          
        rows.append((nm, (dh or "").strip() or None,
                     (g or "").strip() or None, (rt or "").strip() or None,
                     (hsn or "").strip() or None,
                     (taxability or "").strip() or None,
                     (gst_applicable or "").strip() or None))
                     
    conn.execute("""CREATE TABLE IF NOT EXISTS ledger_duty_head (
        ledger_name TEXT PRIMARY KEY, gst_duty_head TEXT,
        party_gstin TEXT, party_regtype TEXT, hsn_code TEXT,
        taxability TEXT, gst_applicable TEXT)""")
        
    cols = [r[1] for r in conn.execute("PRAGMA table_info(ledger_duty_head)")]
    if "hsn_code" not in cols:
        conn.execute("ALTER TABLE ledger_duty_head ADD COLUMN hsn_code TEXT")
    if "taxability" not in cols:
        conn.execute("ALTER TABLE ledger_duty_head ADD COLUMN taxability TEXT")
    if "gst_applicable" not in cols:
        conn.execute("ALTER TABLE ledger_duty_head ADD COLUMN gst_applicable TEXT")
        
    if replace:
        conn.execute("DELETE FROM ledger_duty_head")
    conn.executemany("""
        INSERT INTO ledger_duty_head (ledger_name, gst_duty_head, party_gstin, party_regtype, hsn_code, taxability, gst_applicable)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ledger_name) DO UPDATE SET 
            gst_duty_head = COALESCE(excluded.gst_duty_head, ledger_duty_head.gst_duty_head),
            party_gstin = COALESCE(excluded.party_gstin, ledger_duty_head.party_gstin),
            party_regtype = COALESCE(excluded.party_regtype, ledger_duty_head.party_regtype),
            hsn_code = COALESCE(excluded.hsn_code, ledger_duty_head.hsn_code),
            taxability = COALESCE(excluded.taxability, ledger_duty_head.taxability),
            gst_applicable = COALESCE(excluded.gst_applicable, ledger_duty_head.gst_applicable)
    """, rows)
    conn.commit()
    
    stock_rows = []
    for si in root.iter("STOCKITEM"):
        nm = si.get("NAME") or si.findtext("NAME")
        if not nm:
            continue
        hsn = (si.findtext("GSTHSNCODE") or si.findtext("HSNCODE") or 
               next((x.text.strip() for x in si.iter() if x.tag in ("GSTHSNCODE", "HSNCODE") and (x.text or "").strip()), None))
        taxability = (si.findtext("GSTTAXABILITY") or si.findtext("TAXABILITY") or 
                      next((x.text.strip() for x in si.iter() if x.tag in ("GSTTAXABILITY", "TAXABILITY") and (x.text or "").strip()), None))
        rate_node = si.findtext("GSTRATE") or si.findtext("IGSTRATE") or next((x.text.strip() for x in si.iter() if x.tag in ("GSTRATE", "IGSTRATE") and (x.text or "").strip()), None)
        rate = 0.0
        if rate_node:
            try: rate = float(rate_node)
            except: pass
        stock_rows.append((nm.strip().upper(), (hsn or "").strip() or None, (taxability or "").strip() or None, rate))

    if replace:
        conn.execute("DELETE FROM stock_item_master")
    conn.executemany("""
        INSERT INTO stock_item_master (item_name, hsn_code, taxability, gst_rate)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(item_name) DO UPDATE SET 
            hsn_code = COALESCE(excluded.hsn_code, stock_item_master.hsn_code),
            taxability = COALESCE(excluded.taxability, stock_item_master.taxability),
            gst_rate = excluded.gst_rate
    """, stock_rows)
    
    # Voucher Type master
    vt_rows = []
    for vt in root.iter("VOUCHERTYPE"):
        nm = vt.get("NAME") or vt.findtext("NAME")
        if not nm:
            continue
        parent = vt.findtext("PARENT") or vt.get("RESERVEDNAME") or vt.findtext("RESERVEDNAME") or ""
        vt_rows.append((nm.strip().upper(), parent.strip().upper()))
        
    if replace:
        conn.execute("DELETE FROM voucher_type_master")
    conn.executemany("""
        INSERT INTO voucher_type_master (voucher_type_name, parent_type)
        VALUES (?, ?)
        ON CONFLICT(voucher_type_name) DO UPDATE SET
            parent_type = excluded.parent_type
    """, vt_rows)
    
    conn.commit()

    n_dh = sum(1 for r in rows if r[1])
    print(f"Ledger master: {len(rows):,} ledgers ({n_dh} with a GST duty head).")
    print(f"Stock master: {len(stock_rows):,} items.")
    print(f"Voucher Type master: {len(vt_rows):,} types.")



def set_round_off_limit(conn, limit):
    """Store the company round-off limit (₹) for every company present in the DB.
    Differs by industry: FMCG rounds to the rupee (~1), steel to ~10. The report
    uses it to tell a legitimate round-off from a scheme discount."""
    conn.execute("""CREATE TABLE IF NOT EXISTS company_settings (
        company_gstin TEXT PRIMARY KEY, round_off_limit REAL NOT NULL DEFAULT 1.0)""")
    gstins = [r[0] for r in conn.execute(
        "SELECT DISTINCT company_gstin FROM vouchers "
        "WHERE company_gstin IS NOT NULL AND company_gstin <> ''")]
    for g in gstins:
        conn.execute(
            "INSERT INTO company_settings (company_gstin, round_off_limit) VALUES (?,?) "
            "ON CONFLICT(company_gstin) DO UPDATE SET round_off_limit=excluded.round_off_limit",
            (g, limit))
    conn.commit()
    print(f"Round-off limit set to Rs.{limit:g} for {len(gstins)} company(ies).")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def import_exception_report(conn, xml_path):
    import xml.etree.ElementTree as ET
    from datetime import datetime
    print(f"Reading Exception XML {xml_path} ...")
    with open(xml_path, 'r', encoding='utf-16', errors='replace') as f:
        xml_content = f.read()
    xml_content = re.sub(r'&#[xX]?[0-9a-fA-F]+;', '', xml_content)
    
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        xml_content = "<ROOT>" + xml_content + "</ROOT>"
        root = ET.fromstring(xml_content)
        
    envelope = root if root.tag == 'ENVELOPE' else root.find('.//ENVELOPE')
    records = []
    if envelope is not None:
        current = {}
        for child in envelope:
            if child.tag == 'GSTRDATE' and 'GSTRDATE' in current:
                if current.get('GSTRDATE'):
                    records.append(current)
                current = {child.tag: child.text}
            else:
                current[child.tag] = child.text
        if current and current.get('GSTRDATE'):
            records.append(current)
    else:
        # Fallback to standard VOUCHER tags just in case
        for v in root.findall(".//VOUCHER"):
            records.append({
                'GSTRDATE': get_text(v, ".//GSTRDATE"),
                'GSTRVCHPARTICULARS': get_text(v, ".//GSTRVCHPARTICULARS"),
                'GSTRVCHTYPE': get_text(v, ".//GSTRVCHTYPE"),
                'GSTRVCHNUMBER': get_text(v, ".//GSTRVCHNUMBER"),
            })
            
    cur = conn.cursor()
    cur.execute("DELETE FROM validation_flags WHERE flag_code = 'F-36'")
    
    inserted = 0
    not_found = 0
    
    for v in records:
        vdate_str = (v.get("GSTRDATE") or "").strip()
        party = (v.get("GSTRVCHPARTICULARS") or "").strip()
        vtype = (v.get("GSTRVCHTYPE") or "").strip()
        vno = (v.get("GSTRVCHNUMBER") or "").strip()
        
        if not vdate_str:
            continue
            
        vdate = vdate_str
        try:
            if len(vdate_str.split('-')[-1]) == 2:
                vdate = datetime.strptime(vdate_str, '%d-%b-%y').strftime('%Y-%m-%d')
            else:
                vdate = datetime.strptime(vdate_str, '%d-%b-%Y').strftime('%Y-%m-%d')
        except ValueError:
            pass
            
        query = "SELECT id FROM vouchers WHERE voucher_date = ? AND voucher_type = ?"
        params = [vdate, vtype]
        
        if vno:
            query += " AND voucher_number = ?"
            params.append(vno)
        else:
            query += " AND (voucher_number = '' OR voucher_number IS NULL)"
            
        if party:
            query += " AND party_name = ?"
            params.append(party)
            
        cur.execute(query, params)
        rows = cur.fetchall()
        
        if not rows:
            # Try without party name if there's a strict ledger/party mismatch
            q2 = "SELECT id FROM vouchers WHERE voucher_date = ? AND voucher_type = ?"
            p2 = [vdate, vtype]
            if vno:
                q2 += " AND voucher_number = ?"
                p2.append(vno)
            else:
                q2 += " AND (voucher_number = '' OR voucher_number IS NULL)"
            cur.execute(q2, p2)
            rows = cur.fetchall()
            
        if not rows:
            not_found += 1
            # print(f"Not found: {vdate} | {party} | {vtype} | {vno}")
        else:
            for r in rows:
                vid = r[0]
                cur.execute("""
                    INSERT INTO validation_flags (voucher_id, voucher_number, flag_code, severity, description)
                    VALUES (?, ?, 'F-36', 'Error', 'Taxability Type is invalid or not specified (from Tally Exception Report)')
                """, (vid, vno))
                inserted += 1
                
    conn.commit()
    print(f"Exception Report: Flagged {inserted} F-36 errors (not found: {not_found}). Total parsed records: {len(records)}")


def main():
    ap = argparse.ArgumentParser(description="Tally DayBook.xml -> gstr1.db")
    ap.add_argument("--xml", help="path to DayBook.xml")
    ap.add_argument("--tally-url", help="Tally API url, e.g. http://localhost:9000")
    ap.add_argument("--company", help="Tally company name")
    ap.add_argument("--from-date", help="From date for vouchers YYYYMMDD")
    ap.add_argument("--to-date", help="To date for vouchers YYYYMMDD")
    ap.add_argument("--taxability-xml", help="path to Tally Taxability Exception Report XML")
    ap.add_argument("--month", help="filter/period as YYYY-MM")
    ap.add_argument("--schema", action="store_true",
                    help="create the database schema and exit")
    ap.add_argument("--recreate", action="store_true",
                    help="drop and recreate all tables before import")
    ap.add_argument("--validate", action="store_true",
                    help="run validation checks on the existing database")
    ap.add_argument("--ledger-master",
                    help="path to the Tally ledger master XML (for tax-ledger checks)")
    ap.add_argument("--round-off-limit", type=float,
                    help="company round-off limit in Rs (FMCG ~1, steel ~10)")
    args = ap.parse_args()

    conn = connect()

    if getattr(args, 'tally_url', None) and getattr(args, 'company', None):
        import tally_api
        host_port = args.tally_url.replace("http://", "").split(":")
        host = host_port[0]
        port = host_port[1] if len(host_port) > 1 else "9000"
        
        print(f"Fetching masters from {args.company} via Tally API...")
        masters_xml = tally_api.fetch_masters(host, port, args.company)
        import re
        safe_company = re.sub(r'[^a-zA-Z0-9_]', '_', args.company)
        temp_masters_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f'temp_masters_{safe_company}.xml')
        with open(temp_masters_path, 'w', encoding='utf-16') as f:
            f.write(masters_xml)
        args.ledger_master = temp_masters_path
        
        if getattr(args, 'from_date', None) and getattr(args, 'to_date', None):
            print(f"Fetching vouchers from {args.company} via Tally API (chunked by day)...")
            temp_vouchers_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f'temp_vouchers_{safe_company}.xml')
            with open(temp_vouchers_path, 'w', encoding='utf-16') as f:
                for chunk_xml in tally_api.fetch_vouchers(host, port, args.company, args.from_date, args.to_date):
                    f.write(chunk_xml)
            args.xml = temp_vouchers_path

    if args.recreate:
        print("Recreating schema (all data wiped) ...")
        recreate_schema(conn)
    else:
        create_schema(conn)

    if args.ledger_master:
        if not os.path.exists(args.ledger_master):
            print(f"ERROR: file not found: {args.ledger_master}", file=sys.stderr)
            sys.exit(1)
        import_ledger_master(conn, args.ledger_master)
        if not args.xml:
            return

    if args.schema and not args.xml:
        print(f"Schema ready at {db_path()}")
        return

    if args.xml:
        if not os.path.exists(args.xml):
            print(f"ERROR: file not found: {args.xml}", file=sys.stderr)
            sys.exit(1)
        import_xml(conn, args.xml, args.month)
        if args.round_off_limit is not None:
            set_round_off_limit(conn, args.round_off_limit)
        run_validation(conn, args.month, args.xml)
        if args.taxability_xml:
            import_exception_report(conn, args.taxability_xml)
        print_summary(conn)
        print("Import complete.")
        return

    if args.round_off_limit is not None:
        set_round_off_limit(conn, args.round_off_limit)
        return

    if args.validate:
        run_validation(conn, args.month, None)
        if args.taxability_xml:
            import_exception_report(conn, args.taxability_xml)
        print_summary(conn)
        print("Validation complete.", flush=True)
        return

    ap.print_help()


def re_sync_voucher(conn, host, port, voucher_id):
    # 1. Get voucher details from DB
    cur = conn.cursor()
    v_db = cur.execute("SELECT id, voucher_number, voucher_date, voucher_type, txn_type, company_name, guid FROM vouchers WHERE id=?", [voucher_id]).fetchone()
    if not v_db:
        return {"status": "error", "message": "Voucher not found in database"}
    
    company = v_db["company_name"]
    d_str = v_db["voucher_date"].replace("-", "") # YYYYMMDD
    guid = v_db["guid"]
    vnum_db = v_db["voucher_number"]
    vtype_db = v_db["voucher_type"]
    
    # 2. Fetch Voucher Register from Tally for that single type and date
    req_body = f'''<ENVELOPE>
      <HEADER><TALLYREQUEST>Export Data</TALLYREQUEST></HEADER>
      <BODY>
        <EXPORTDATA>
          <REQUESTDESC>
            <REPORTNAME>Voucher Register</REPORTNAME>
            <STATICVARIABLES>
              <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
              <SVCURRENTCOMPANY>{company}</SVCURRENTCOMPANY>
              <VoucherTypeName>{vtype_db}</VoucherTypeName>
              <SVFromDate TYPE="Date">{d_str}</SVFromDate>
              <SVToDate TYPE="Date">{d_str}</SVToDate>
              <EXPLODEALLLEVELS>Yes</EXPLODEALLLEVELS>
            </STATICVARIABLES>
          </REQUESTDESC>
        </EXPORTDATA>
      </BODY>
    </ENVELOPE>'''
    
    import urllib.request
    import re
    from lxml import etree
    
    url = f"http://{host}:{port}"
    req = urllib.request.Request(url, data=req_body.encode('utf-8'), headers={'Content-Type': 'application/xml'})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = resp.read().decode('utf-8', errors='replace')
    except Exception as e:
        return {"status": "error", "message": f"Failed to connect to Tally at {url}: {e}"}
        
    res_clean = re.sub(r'&#\d+;', '', res)
    res_clean = re.sub(r'<\?xml[^?]*\?>', '', res_clean, count=1).encode('utf-8', errors='replace')
    try:
        root = etree.fromstring(res_clean, etree.XMLParser(recover=True, huge_tree=True))
    except Exception as e:
        return {"status": "error", "message": f"Failed to parse XML from Tally: {e}"}
        
    # 3. Find matching voucher in Tally XML
    target_el = None
    for el in root.iter("VOUCHER"):
        el_guid = text(el, "GUID")
        el_vnum = text(el, "VOUCHERNUMBER")
        if (guid and el_guid == guid) or (el_vnum == vnum_db):
            target_el = el
            break
            
    if target_el is None:
        return {"status": "error", "message": f"Voucher not found in Tally on date {v_db['voucher_date']}"}
        
    # 4. Load master maps for parsing
    ledger_master = {}
    try:
        for r in conn.execute("SELECT ledger_name, gstin_type, gstin FROM ledger_master").fetchall():
            ledger_master[r[0].strip().upper()] = {
                "gstin_type": r[1] or "",
                "gstin": r[2] or ""
            }
    except Exception:
        pass
        
    vt_map = {}
    try:
        for r in conn.execute("SELECT voucher_type_name, parent_type FROM voucher_type_master").fetchall():
            vt_map[r[0].strip().upper()] = (r[1] or "").strip().upper()
    except Exception:
        pass
        
    def get_base_voucher_type(vtype):
        vt = vtype.upper()
        seen = set()
        while vt in vt_map and vt not in seen:
            seen.add(vt)
            parent = vt_map[vt]
            if not parent:
                break
            vt = parent
        return vt
        
    vtype = text(target_el, "VOUCHERTYPENAME").upper()
    base_type = get_base_voucher_type(vtype)
    
    # 5. Parse the voucher
    try:
        v_parsed, items, taxes, item_taxes = parse_voucher(target_el, company, ledger_master, base_type)
    except Exception as e:
        return {"status": "error", "message": f"Failed to parse voucher: {e}"}
        
    # 6. Delete old voucher and insert new
    try:
        V_COLS = ["voucher_number", "voucher_date", "voucher_type", "txn_type",
                  "branch", "party_name", "party_gstin", "gstin_type", "place_of_supply",
                  "supplier_state", "company_gstin", "company_name", "is_cancelled",
                  "is_reverse_charge", "invoice_type", "is_ecommerce", "gst_overridden",
                  "gst_classification", "gst_status_uncertain", "gst_status_included",
                  "gst_status_excluded", "has_conflict", "total_invoice_amount",
                  "raw_balance", "party_raw", "has_orig_reference", "has_irn",
                  "original_invoice_no", "original_invoice_date",
                  "cgst_recorded", "cgst_computed", "guid"]
        
        insert_v = (f"INSERT OR IGNORE INTO vouchers ({','.join(V_COLS)}) "
                    f"VALUES ({','.join('?' * len(V_COLS))})")
                    
        # Use database connection transaction
        cur.execute("BEGIN TRANSACTION")
        
        # Delete old voucher (FOREIGN KEY ON DELETE CASCADE will clear children!)
        cur.execute("DELETE FROM vouchers WHERE id = ?", [voucher_id])
        
        # Insert new voucher
        cur.execute(insert_v, [v_parsed.get(c, 0 if c in ("raw_balance", "party_raw", "has_orig_reference", "has_irn", "cgst_recorded", "cgst_computed") else None) for c in V_COLS])
        
        new_vid = cur.lastrowid
        
        # Write children with new_vid
        if items:
            cur.executemany(
                "INSERT INTO invoice_items (voucher_id,voucher_number,"
                "stock_item_name,hsn_code,hsn_description,quantity,unit,rate,amount,"
                "sales_ledger,cgst_rate,sgst_rate,igst_rate,rate_source,gst_applicable,hsn_source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(new_vid, v_parsed["voucher_number"], it["stock_item_name"],
                  it["hsn_code"], it.get("hsn_description", ""), it["quantity"], it["unit"], it["rate"],
                  it["amount"], it["sales_ledger"], it["cgst_rate"],
                  it["sgst_rate"], it["igst_rate"], it["rate_source"],
                  it.get("gst_applicable", 1), it.get("hsn_source", "transaction")) for it in items])
        if taxes:
            cur.executemany(
                "INSERT INTO tax_entries (voucher_id,voucher_number,"
                "ledger_name,tax_type,tax_rate,amount,rate_source) VALUES (?,?,?,?,?,?,?)",
                [(new_vid, v_parsed["voucher_number"], t["ledger_name"], t["tax_type"],
                  t["tax_rate"], t["amount"], t.get("rate_source", "none")) for t in taxes])
        if item_taxes:
            cur.executemany(
                "INSERT INTO invoice_item_tax ("
                "  voucher_id, line_name, line_amount, cgst_rate, sgst_rate, igst_rate, cess_rate, "
                "  cgst_amount, sgst_amount, igst_amount, cess_amount, source_type, rate_source, gst_appropriate_to, hsn_code, gst_rate_infer, gst_applicable"
                ") VALUES ("
                "  :vid, :line_name, :line_amount, :cgst_rate, :sgst_rate, :igst_rate, :cess_rate, "
                "  :cgst_amount, :sgst_amount, :igst_amount, :cess_amount, :source_type, :rate_source, :gst_appropriate_to, :hsn_code, :gst_rate_infer, :gst_applicable"
                ")",
                [{**itx, "vid": new_vid, 
                  "rate_source": itx.get("rate_source"), 
                  "gst_appropriate_to": itx.get("gst_appropriate_to"), 
                  "hsn_code": itx.get("hsn_code"),
                  "gst_rate_infer": itx.get("gst_rate_infer"), "gst_applicable": itx.get("gst_applicable", 1)} for itx in item_taxes]
            )
            
        # Re-run validation specifically for this voucher!
        run_validation(conn, voucher_id=new_vid)
        
        # Commit transaction
        conn.commit()
        
        # Fetch new counts
        f_counts = conn.execute("""
            SELECT 
                SUM(CASE WHEN severity = 'Error' THEN 1 ELSE 0 END) as err_cnt,
                SUM(CASE WHEN severity = 'Warning' THEN 1 ELSE 0 END) as warn_cnt,
                SUM(CASE WHEN severity = 'Info' THEN 1 ELSE 0 END) as info_cnt
            FROM validation_flags
            WHERE is_resolved = 0 AND voucher_id = ?
        """, [new_vid]).fetchone()
        
        return {
            "status": "success",
            "voucher_id": new_vid,
            "error_count": f_counts["err_cnt"] or 0,
            "warning_count": f_counts["warn_cnt"] or 0,
            "info_count": f_counts["info_cnt"] or 0
        }
        
    except Exception as e:
        try:
            cur.execute("ROLLBACK")
        except:
            pass
        return {"status": "error", "message": f"Database transaction failed: {e}"}


if __name__ == "__main__":
    main()
