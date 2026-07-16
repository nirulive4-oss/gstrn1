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
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET

from lxml import etree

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
    cgst_recorded         REAL     NOT NULL DEFAULT 0,
    cgst_computed         REAL     NOT NULL DEFAULT 0,
    imported_at           TEXT     DEFAULT CURRENT_TIMESTAMP
);
-- Company identity = GSTIN if present, else the company name. A no-GSTIN
-- company is keyed by name, so two different no-GSTIN companies never collide.
CREATE UNIQUE INDEX IF NOT EXISTS idx_voucher_uniq ON vouchers(
    COALESCE(NULLIF(company_gstin,''), company_name),
    voucher_number, voucher_date, txn_type);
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
    quantity         NUMERIC NOT NULL DEFAULT 0,
    unit             TEXT,
    rate             NUMERIC NOT NULL DEFAULT 0,
    amount           NUMERIC NOT NULL DEFAULT 0,
    sales_ledger     TEXT,
    cgst_rate        NUMERIC NOT NULL DEFAULT 0,
    sgst_rate        NUMERIC NOT NULL DEFAULT 0,
    igst_rate        NUMERIC NOT NULL DEFAULT 0,
    rate_source      TEXT,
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
    gst_rate_infer TEXT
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
             supplier_state, voucher_type, total, total_gst, item_rates):
    """Return a gst_classification value valid for the schema CHECK."""
    registered = (gstin_type or "").upper() not in UNREGISTERED and bool(party_gstin)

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
    # 3. Export voucher type
    if "EXPORT" in (voucher_type or "").upper():
        return "EXPORT"
    # 4. Nil / exempt supply (no GST anywhere)
    if total_gst == 0 and item_rates and all(r == 0 for r in item_rates):
        return "EXEMPT"
    # 5. Everything else
    return "B2C_SMALL"


def parse_voucher(el, company_name=""):
    """Turn one <VOUCHER> element into dicts: (voucher, items, taxes)."""
    raw_date = text(el, "DATE")
    if len(raw_date) == 8 and raw_date.isdigit():
        vdate = f"{raw_date[0:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
    else:
        vdate = raw_date

    voucher_type = text(el, "VOUCHERTYPENAME")
    txn_type = "CREDIT_NOTE" if "CREDIT NOTE" in voucher_type.upper() else "SALES"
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
    intra = bool(place_of_supply) and bool(supplier_state) \
        and place_of_supply.upper() == supplier_state.upper()

    # ---- global voucher elements for F-26, F-27, F-30 ----
    raw_balance = 0.0
    for le in el.findall("LEDGERENTRIES.LIST"):
        raw_balance += to_num(text(le, "AMOUNT"))
    for inv in el.findall("ALLINVENTORYENTRIES.LIST") + el.findall("INVENTORYENTRIES.LIST"):
        for alloc in inv.findall("ACCOUNTINGALLOCATIONS.LIST"):
            raw_balance += to_num(text(alloc, "AMOUNT"))
            
    orig_invoice = text(el, "ORIGINALINVOICENO")
    if not orig_invoice:
        for orig in el.findall(".//ORIGINVOICEDETAILS.LIST"):
            if text(orig, "ORIGINALINVOICENO"):
                orig_invoice = text(orig, "ORIGINALINVOICENO")
                break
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
            "source_type": "inventory"
        })
        
        items.append({
            "stock_item_name": stock_item_name,
            "hsn_code": text(inv, "GSTHSNNAME"),
            "quantity": qty,
            "unit": unit,
            "rate": to_num(text(inv, "RATE")),
            "amount": amount,
            "sales_ledger": ledger,
            "cgst_rate": cgst,
            "sgst_rate": sgst,
            "igst_rate": igst,
            "rate_source": rate_source,
        })
        item_rates.extend([cgst, sgst, igst])
    inventory_entries = list(items)

    # ---- ledger entries: party total + tax lines ----
    total_invoice = 0.0
    party_raw = 0.0
    taxes = []
    for le in el.findall("LEDGERENTRIES.LIST"):
        name = text(le, "LEDGERNAME")
        amount = abs(to_num(text(le, "AMOUNT")))
        if text(le, "ISPARTYLEDGER").upper() == "YES":
            total_invoice = amount
            party_raw = to_num(text(le, "AMOUNT"))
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
                hsn = text(le, "GSTHSNNAME")
                if not hsn:
                    for g in le.findall(".//GSTHSNNAME"):
                        if g.text:
                            hsn = g.text
                            break
                            
                gst_infer = text(le, "GSTRATEINFERAPPLICABILITY")
                if not gst_infer:
                    for g in le.findall(".//GSTRATEINFERAPPLICABILITY"):
                        if g.text:
                            gst_infer = g.text
                            break
                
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
                    "gst_rate_infer": gst_infer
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
                })
    total_gst = sum(t["amount"] for t in taxes)

    gstin_type = text(el, "GSTREGISTRATIONTYPE")

    voucher = {
        "voucher_number": text(el, "VOUCHERNUMBER"),
        "voucher_date": vdate,
        "voucher_type": voucher_type,
        "txn_type": txn_type,
        "branch": branch or "(unknown)",
        "party_name": text(el, "PARTYNAME") or "(unknown)",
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
    }
    voucher["gst_classification"] = classify(
        txn_type, gstin_type, party_gstin, place_of_supply, supplier_state,
        voucher_type, total_invoice, total_gst, item_rates)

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
          "is_cancelled", "is_reverse_charge", "is_ecommerce", "gst_overridden",
          "gst_classification", "gst_status_uncertain", "gst_status_included",
          "gst_status_excluded", "has_conflict", "total_invoice_amount",
          "raw_balance", "party_raw", "has_orig_reference", "has_irn",
          "cgst_recorded", "cgst_computed"]


def import_xml(conn, path, month=None):
    company_name = find_company_name(path)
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
            inserted += 1
            vid = cur.lastrowid
            if items:
                cur.executemany(
                    "INSERT INTO invoice_items (voucher_id,voucher_number,"
                    "stock_item_name,hsn_code,quantity,unit,rate,amount,"
                    "sales_ledger,cgst_rate,sgst_rate,igst_rate,rate_source) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(vid, v["voucher_number"], it["stock_item_name"],
                      it["hsn_code"], it["quantity"], it["unit"], it["rate"],
                      it["amount"], it["sales_ledger"], it["cgst_rate"],
                      it["sgst_rate"], it["igst_rate"], it["rate_source"]) for it in items])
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
                    "  cgst_amount, sgst_amount, igst_amount, cess_amount, source_type, rate_source, gst_appropriate_to, hsn_code, gst_rate_infer"
                    ") VALUES ("
                    "  :vid, :line_name, :line_amount, :cgst_rate, :sgst_rate, :igst_rate, :cess_rate, "
                    "  :cgst_amount, :sgst_amount, :igst_amount, :cess_amount, :source_type, :rate_source, :gst_appropriate_to, :hsn_code, :gst_rate_infer"
                    ")",
                    [{**itx, "vid": vid, 
                      "rate_source": itx.get("rate_source"), 
                      "gst_appropriate_to": itx.get("gst_appropriate_to"), 
                      "hsn_code": itx.get("hsn_code"),
                      "gst_rate_infer": itx.get("gst_rate_infer")} for itx in item_taxes]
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
        if "SALES" not in vtype and "CREDIT NOTE" not in vtype:
            continue
        v, items, taxes, item_taxes = parse_voucher(el, company_name)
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
# Validation — 20 checks (F-01 .. F-20)
# --------------------------------------------------------------------------
def run_validation(conn, month=None, xml_path=None):
    cur = conn.cursor()
    cur.execute("DELETE FROM validation_flags")

    where = "WHERE is_cancelled = 0"
    params = []
    if month:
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
    for xml_path in _f22_candidates:
        if not os.path.exists(xml_path):
            continue
        try:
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

            print(f"F-22: loaded {len(uncertain_f22)} uncertain vouchers "
                  f"from {os.path.basename(xml_path)}")
            break  # stop at first found file
        except Exception as e:
            print(f"F-22 XML load failed ({xml_path}): {e}")
    # ── end F-22 XML load ────────────────────────────────────────────────────

    # Pre-aggregate tax + item info per voucher to keep checks cheap.
    tax_by_v = {}
    for r in cur.execute("SELECT voucher_id, tax_type, SUM(amount) amt "
                         "FROM tax_entries GROUP BY voucher_id, tax_type"):
        tax_by_v.setdefault(r["voucher_id"], {})[r["tax_type"]] = r["amt"]



    items_by_v = {}
    for r in cur.execute("SELECT voucher_id, hsn_code, amount, stock_item_name, "
                         "cgst_rate, sgst_rate, igst_rate, rate_source FROM invoice_items"):
        items_by_v.setdefault(r["voucher_id"], []).append(r)

    item_tax_by_v = {}
    for r in cur.execute("SELECT voucher_id, SUM(cgst_amount) cgst, SUM(sgst_amount) sgst, SUM(igst_amount) igst "
                         "FROM invoice_item_tax GROUP BY voucher_id"):
        item_tax_by_v[r["voucher_id"]] = {
            "CGST": r["cgst"] or 0.0,
            "SGST": r["sgst"] or 0.0,
            "IGST": r["igst"] or 0.0,
        }

    item_taxes_raw_by_v = {}
    for r in cur.execute("SELECT voucher_id, line_name, cgst_rate, sgst_rate, igst_rate, "
                         "source_type, gst_appropriate_to, hsn_code, gst_rate_infer FROM invoice_item_tax"):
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
        total = v["total_invoice_amount"] or 0
        intra = bool(pos) and bool(state) and pos.upper() == state.upper()
        is_sales = v["txn_type"] == "SALES"

        # F-01 B2B GSTIN missing / not 15 chars
        if cls == "B2B" and is_sales and len(gstin) != 15:
            flag(vid, vno, "F-01", "Error",
                 "B2B invoice — party GSTIN missing or not 15 characters")
        # F-02 GSTIN state code vs place of supply
        if len(gstin) >= 2 and gstin[:2].isdigit() and pos:
            if state and state.upper() == "TAMILNADU" \
                    and pos.upper() == "TAMILNADU" and gstin[:2] != "33":
                flag(vid, vno, "F-02", "Warning",
                     "GSTIN state code does not match Place of Supply")
        # F-03 duplicate voucher number under same company
        if dup_count.get((v["company_gstin"], vno), 0) > 1:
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
        if is_sales and items and any(
                (not (it["hsn_code"] or "").strip())
                and (it["cgst_rate"] or it["sgst_rate"] or it["igst_rate"])
                for it in items):
            flag(vid, vno, "F-12", "Warning",
                 "Taxable supply but HSN code is blank")
        # F-13 HSN fewer than 4 digits
        if any((it["hsn_code"] or "").strip()
               and len(re.sub(r"\D", "", it["hsn_code"] or "")) < 4
               for it in items):
            flag(vid, vno, "F-13", "Warning",
                 "HSN code has fewer than 4 digits")
        # F-14 tax rate not a standard slab
        for it in items:
            if it["cgst_rate"] or it["sgst_rate"]:
                slab = (it["cgst_rate"] or 0) + (it["sgst_rate"] or 0)
            else:
                slab = it["igst_rate"] or 0
            if slab and round(slab) not in STANDARD_SLABS:
                flag(vid, vno, "F-14", "Warning",
                     "Tax rate does not match standard GST slab (5/12/18/28%)")
                break
        # F-15 mandatory field blank
        if not (v["party_name"] or "").strip() or not pos \
                or not (v["company_gstin"] or "").strip():
            flag(vid, vno, "F-15", "Error",
                 "Mandatory field blank — party name or POS or company GSTIN")
        # F-16 reverse charge but party GSTIN missing
        if v["is_reverse_charge"] and not gstin:
            flag(vid, vno, "F-16", "Warning",
                 "Reverse charge supply but party GSTIN is missing")
        # F-17 same voucher number in more than one branch
        if dup_branch.get((v["company_gstin"], vno), 0) > 1:
            flag(vid, vno, "F-17", "Warning",
                 "Same voucher number exists in more than one branch")
        # F-18 e-commerce but operator GSTIN missing (not captured -> info)
        if v["is_ecommerce"]:
            flag(vid, vno, "F-18", "Info",
                 "E-commerce supply but operator GSTIN is missing")
        # F-19 line item with zero taxable amount
        if any((it["amount"] or 0) == 0 for it in items):
            flag(vid, vno, "F-19", "Info",
                 "Invoice line item has zero taxable amount")
        # F-20 GST status uncertain in Tally
        if v["gst_status_uncertain"]:
            flag(vid, vno, "F-20", "Info",
                 "GST status marked uncertain in Tally — needs manual review")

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

        else:
            # Fallback for months with no uncertain XML:
            # compare cgst_recorded vs cgst_computed stored on the voucher
            c_rec = abs(v["cgst_recorded"] or 0.0)
            c_cmp = abs(v["cgst_computed"] or 0.0)
            is_credit_note = (
                v["txn_type"] == "CREDIT_NOTE"
                or "credit" in (v["voucher_type"] or "").lower()
            )
            if c_rec > 0 and c_cmp > 0 and abs(c_rec - c_cmp) > 0.45 and is_credit_note:
                diff_amt = abs(c_rec - c_cmp)
                msg = (
                    f"Tax amount mismatch — computed CGST ₹{c_cmp:.2f} "
                    f"from line items but ₹{c_rec:.2f} recorded in ledger "
                    f"(Difference: ₹{diff_amt:.2f}). "
                    f"Manual tax override likely. Verify in Tally."
                )
                flag(vid, vno, "F-22", "Error", msg)


        # F-23, F-24, F-29: Non-party, non-tax ledgers (Charges)
        for it in [x for x in item_taxes_raw if x["source_type"] == "ledger"]:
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
        for it in items:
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
        if not pos and sum(exp_tax.values()) > 0:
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


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Tally DayBook.xml -> gstr1.db")
    ap.add_argument("--xml", help="path to DayBook.xml")
    ap.add_argument("--month", help="filter/period as YYYY-MM")
    ap.add_argument("--schema", action="store_true",
                    help="create the database schema and exit")
    ap.add_argument("--recreate", action="store_true",
                    help="drop and recreate all tables before import")
    ap.add_argument("--validate", action="store_true",
                    help="run validation checks on the existing database")
    args = ap.parse_args()

    conn = connect()

    if args.recreate:
        print("Recreating schema (all data wiped) ...")
        recreate_schema(conn)
    else:
        create_schema(conn)

    if args.schema and not args.xml:
        print(f"Schema ready at {db_path()}")
        return

    if args.xml:
        if not os.path.exists(args.xml):
            print(f"ERROR: file not found: {args.xml}", file=sys.stderr)
            sys.exit(1)
        import_xml(conn, args.xml, args.month)
        run_validation(conn, args.month, args.xml)
        print_summary(conn)
        print("Import complete.")
        return

    if args.validate:
        run_validation(conn, args.month, None)
        print_summary(conn)
        print("Validation complete.", flush=True)
        return

    ap.print_help()


if __name__ == "__main__":
    main()
