# GSTR-1 Multi-Branch Consolidation System
## Project Brief for Claude Code
## Client: Trofeo Solution (Auditor Firm) — Tamil Nadu

---

## READ THIS FIRST

This is a complete project brief. Read every section before writing
any code. Do not skip sections. Build everything listed here in order.

---

## WHAT THIS APP IS

A web application for an auditor firm (Trofeo Solution) based in
Tamil Nadu that handles GSTR-1 return filing for multiple clients.

Each client is a different company with different branches.
The auditor imports each client's Tally XML data and generates
their consolidated GSTR-1 return.

---

## HOW IT WILL BE USED

- One main office PC runs the Flask server (the database is a single
  local SQLite file — there is NO database server to install or run)
- Multiple auditors in the same office connect via browser
- No internet required — works 100% on local office WiFi
- Other laptops just open browser and type the server PC's IP
- Example: http://192.168.1.10:5000 (whatever the server PC's IP is)
- No installation needed on other laptops

### Auditor Daily Workflow
```
1. Open launcher on server PC (or it auto-starts)
2. Get DayBook.xml from client (via WhatsApp/email/pen drive)
3. Click Browse → select DayBook.xml
4. Click Import → data loads into the local SQLite database automatically
5. Open dashboard in browser
6. Select client GSTIN from dropdown
7. Select month from dropdown
8. Select branch (or All Branches for consolidated view)
9. Review GSTR-1 tables, check validation flags
10. Export tables to CSV for filing
```

---

## CRITICAL REQUIREMENTS

### 1. Companies and Branches Are Dynamic — Never Hardcode Them
- Different clients have different company names and branch structures
- When a new XML is imported, the system auto-detects all branches
- Branch dropdown always populated from database, never hardcoded
- New client = import their XML = their branches appear automatically
- No configuration file needed per client

### 2. Multi-Client Separation
- Each client identified by their company GSTIN
- All data separated by company_gstin column
- Auditor selects client GSTIN first
- Then sees only that client's branches and data
- No data mixing between clients

### 3. Offline First
- Must work with zero internet connection
- All data stored in a local SQLite file (gstr1.db)
- No external API calls
- No CDN dependencies in HTML (embed all CSS/JS inline or local)
- Dashboard must work even if browser has no internet

### 4. Local Network Access
- Flask must bind to 0.0.0.0 not just localhost
- So other laptops on same WiFi can access it
- Default port 5000
- Show the server's local IP address in the launcher

### 5. Tamil Nadu Context
- Company is based in Tamil Nadu
- Default supplier state = Tamil Nadu
- State code = 33
- Intra-state = Tamil Nadu to Tamil Nadu (CGST + SGST applies)
- Inter-state = Tamil Nadu to any other state (IGST applies)

### 6. Database — Use SQLite, NOT MySQL
- The database is a single local file: gstr1.db
- There is no database server, no DB host, no DB username, and no DB
  password — nothing to install, because sqlite3 is built into Python
- Use Python's built-in sqlite3 module everywhere (do NOT use
  mysql-connector or any external DB driver)
- The schema in FILE 2 below is written in SQLite syntax — use it as-is
- On every connection run: PRAGMA foreign_keys = ON;
- Set connection.row_factory = sqlite3.Row so query rows behave like dicts
- This keeps the whole app inside one folder the auditor can copy,
  back up, or move with a pen drive

---

## FILES TO BUILD

```
GSTR1App/
├── tally_xml_to_db.py   ← Tally XML parser
├── app.py                  ← Flask API server
├── launcher.py             ← Desktop launcher (Tkinter)
├── dashboard.html          ← Web dashboard (single file)
├── .env                    ← DB config
├── requirements.txt        ← Python dependencies
└── setup.bat               ← One-click Windows setup
```

---

## FILE 1: tally_xml_to_db.py

### Purpose
Parse Tally DayBook.xml and insert data into a local SQLite database
(a single file named gstr1.db, created automatically on first run).

### Tally XML Facts
- Encoding: UTF-16 LE with BOM (must decode as utf-16)
- Has control characters like &#4; that break XML — strip them
- All vouchers are inside VOUCHER elements
- Process vouchers where VOUCHERTYPENAME contains "sales" OR
  "credit note" (case-insensitive). Sales invoices AND credit notes
  must both be imported — credit notes are needed for the Net Sales
  cards and for GSTR-1 tables 9B/9C.
- Derive txn_type from the voucher type name:
  if it contains "credit note" → 'CREDIT_NOTE', otherwise → 'SALES'
- Store every amount as a POSITIVE magnitude (abs()) for both sales
  and credit notes. The dashboard/API does the subtraction itself
  (Net Sales = Sales total − Credit Note total). Do not store credit
  notes as negative numbers.

### Fields to Extract from Each Voucher
```
DATE                          → voucher_date (convert YYYYMMDD → date)
VOUCHERNUMBER                 → voucher_number
VOUCHERTYPENAME               → voucher_type
PARTYNAME                     → party_name
GSTREGISTRATIONTYPE           → gstin_type
PARTYGSTIN                    → party_gstin
PLACEOFSUPPLY                 → place_of_supply
STATENAME                     → supplier_state
CMPGSTIN                      → company_gstin
ISCANCELLED                   → is_cancelled (YES=1)
ISREVERSECHARGEAPPLICABLE     → is_reverse_charge (YES=1)
ISECOMMERCESUPPLY             → is_ecommerce (YES=1)
VCHGSTSTATUSISUNCERTAIN       → gst_status_uncertain (YES=1)
VCHGSTSTATUSISINCLUDED        → gst_status_included (YES=1)
VCHGSTSTATUSISEXCLUDED        → gst_status_excluded (YES=1)
IGNOREGSTCONFLICTINMIG        → has_conflict (YES=1)
(derived from VOUCHERTYPENAME) → txn_type  ('SALES' or 'CREDIT_NOTE')
```

### Invoice Total
From LEDGERENTRIES.LIST where ISPARTYLEDGER = YES → take AMOUNT
(Tally stores it as negative — use abs() to make positive)

### Invoice Items
From ALLINVENTORYENTRIES.LIST:
```
STOCKITEMNAME → stock_item_name
GSTHSNNAME    → hsn_code
AMOUNT        → amount
RATE          → rate (extract number from "103.17/Pcs")
BILLEDQTY     → quantity (extract number from "2 Pcs")
              → unit (extract text part from "2 Pcs" → "Pcs")
From ACCOUNTINGALLOCATIONS.LIST → LEDGERNAME → sales_ledger
From RATEDETAILS.LIST:
  GSTRATEDUTYHEAD contains CGST → cgst_rate = GSTRATE value
  GSTRATEDUTYHEAD contains SGST or UTGST → sgst_rate = GSTRATE value
  GSTRATEDUTYHEAD contains IGST → igst_rate = GSTRATE value
```

### Tax Entries
From LEDGERENTRIES.LIST where ledger name contains
CGST/SGST/IGST/UTGST/CESS:
```
LEDGERNAME → ledger_name
           → tax_type (CGST/SGST/IGST/CESS — map UTGST to SGST)
           → tax_rate (extract from "CGST@9%" → 9.0)
AMOUNT     → amount (use abs())
```

### Branch Detection (Dynamic — No Hardcoding)
```python
# Read BRANCH_MAP from a config section at top of file
# Auditor can add their own mappings here
BRANCH_MAP = {
    # "Tally Voucher Type Name": "Display Branch Name"
    # Add your client's branch mappings here
    # Example:
    # "Sales - Haleon": "Haleon",
    # "Sales - Ferrero": "Ferrero",
}
# If voucher type not in BRANCH_MAP, use voucher type name as branch
branch = BRANCH_MAP.get(voucher_type, voucher_type)
```

### GSTR-1 Classification Rules

**Credit notes:** a voucher with txn_type = 'CREDIT_NOTE' is NOT given a
B2B/B2C class. It routes to the GSTR-1 CDN tables — 9B if the party is
registered (has a GSTIN), 9C if unregistered. The rules below apply only
to SALES vouchers (txn_type = 'SALES').
```
1. If gstin_type NOT IN ('UNREGISTERED', 'CONSUMER',
   'UNREGISTERED/CONSUMER', '') → B2B

2. If no GSTIN AND place_of_supply != supplier_state
   AND total_invoice_amount > 250000 → B2C_LARGE

3. If voucher_type contains "export" (case insensitive) → EXPORT

4. If supply is nil/exempt → EXEMPT

5. Everything else → B2C_SMALL
```

### Batch Insert
- Insert 500 rows at a time
- Use INSERT OR IGNORE to skip duplicates (SQLite syntax)
- Unique key: (company_gstin, voucher_number, voucher_date)
- Insert with executemany() for speed (wrap each batch in one transaction)
- After insert: run all 20 validation checks
- Print summary at end

### Command Line Usage
```
python tally_xml_to_db.py --xml DayBook.xml
python tally_xml_to_db.py --xml DayBook.xml --month 2025-04
python tally_xml_to_db.py --xml DayBook.xml --schema
python tally_xml_to_db.py --xml DayBook.xml --validate
```

---

## FILE 2: SQLite Schema (auto-created by parser)

```sql
-- SQLite schema. The parser creates this file (gstr1.db) automatically.
-- IMPORTANT: run "PRAGMA foreign_keys = ON;" on every connection,
-- otherwise the ON DELETE CASCADE rules below are ignored by SQLite.

CREATE TABLE IF NOT EXISTS vouchers (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    voucher_number        TEXT     NOT NULL,
    voucher_date          TEXT     NOT NULL,          -- store as 'YYYY-MM-DD'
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
    is_cancelled          INTEGER  NOT NULL DEFAULT 0,
    is_reverse_charge     INTEGER  NOT NULL DEFAULT 0,
    is_ecommerce          INTEGER  NOT NULL DEFAULT 0,
    gst_classification    TEXT     NOT NULL DEFAULT 'B2C_SMALL'
                          CHECK (gst_classification IN
                              ('B2B','B2C_LARGE','B2C_SMALL','EXEMPT','EXPORT')),
    gst_status_uncertain  INTEGER  NOT NULL DEFAULT 0,
    gst_status_included   INTEGER  NOT NULL DEFAULT 0,
    gst_status_excluded   INTEGER  NOT NULL DEFAULT 0,
    has_conflict          INTEGER  NOT NULL DEFAULT 0,
    total_invoice_amount  NUMERIC  NOT NULL DEFAULT 0,
    imported_at           TEXT     DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (company_gstin, voucher_number, voucher_date)
);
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
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_tax_voucher_id ON tax_entries(voucher_id);
CREATE INDEX IF NOT EXISTS idx_tax_type       ON tax_entries(tax_type);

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
```

---

## FILE 3: app.py (Flask API)

### Server Config
- Bind to 0.0.0.0 (not localhost) so office network can access
- Load all config from .env file
- CORS enabled for all origins
- Port from .env (default 5000)

### Standard Response Format
```json
{"status": "ok", "data": ..., "meta": ...}
{"status": "error", "message": "..."}
```

### All Endpoints

```
GET  /api/health
GET  /api/companies
GET  /api/branches?gstin=
GET  /api/periods?gstin=
GET  /api/summary?gstin=&month=&branch=
GET  /api/sales-summary?gstin=&month=&branch=  ← NEW: feeds the Sales Summary cards + tax drill-through
GET  /api/return-view?gstin=&month=&branch=
GET  /api/flags?gstin=&month=&branch=&severity=&flag_code=&resolved=&page=&per_page=
POST /api/flags/<id>/resolve
POST /api/flags/<id>/unresolve
GET  /api/vouchers?gstin=&month=&branch=&classification=&search=&has_flags=&page=&per_page=
GET  /api/vouchers/<id>
GET  /api/network-info  ← NEW: returns server local IP address for other laptops
```

### /api/network-info (New — important for multi-user)
Returns the server machine's local IP so auditors know
what address to type on other laptops:
```json
{
  "local_ip": "192.168.1.10",
  "port": 5000,
  "url": "http://192.168.1.10:5000",
  "message": "Other laptops on same WiFi can access this URL"
}
```

### Query Building Rules
- Use Python's built-in sqlite3 module (import sqlite3)
- Open the database from DB_FILE in .env (default gstr1.db)
- On each connection: set conn.row_factory = sqlite3.Row and run
  conn.execute("PRAGMA foreign_keys = ON")
- Always use parameterized queries with ? placeholders (SQLite style,
  NOT %s) — never use string formatting in SQL
- Build WHERE conditions as a list, join with AND
- Never use lstrip() to remove AND — use list joining instead
- Always filter is_cancelled = 0
- Convert any non-JSON types (dates, etc.) to string before returning JSON

### /api/summary Response
```json
{
  "kpi": {
    "total_invoices": 0,
    "total_invoice_value": 0.0,
    "b2b_count": 0,
    "b2c_large_count": 0,
    "b2c_small_count": 0,
    "export_count": 0,
    "exempt_count": 0,
    "uncertain_count": 0,
    "conflict_count": 0
  },
  "tax": {
    "cgst_total": 0.0,
    "sgst_total": 0.0,
    "igst_total": 0.0,
    "cess_total": 0.0,
    "total_tax": 0.0
  },
  "flags": {
    "error_count": 0,
    "warning_count": 0,
    "unresolved_count": 0
  },
  "branches": [...],
  "monthly_trend": [...]
}
```

### /api/sales-summary Response (New — powers the Sales Summary cards)
Splits every figure into Sales vs Credit Note using txn_type, and
includes the tax breakup that the cards drill into.
```json
{
  "counts": {
    "sales_invoices": 0,
    "credit_notes": 0
  },
  "net_amount": {
    "sales": 0.0,
    "credit_note": 0.0,
    "net_sales": 0.0
  },
  "tax_breakup": {
    "sales":       {"taxable":0.0,"cgst":0.0,"sgst":0.0,"igst":0.0,"cess":0.0,"total_gst":0.0,"net":0.0},
    "credit_note": {"taxable":0.0,"cgst":0.0,"sgst":0.0,"igst":0.0,"cess":0.0,"total_gst":0.0,"net":0.0},
    "net_sales":   {"taxable":0.0,"cgst":0.0,"sgst":0.0,"igst":0.0,"cess":0.0,"total_gst":0.0,"net":0.0}
  },
  "rate_wise": {
    "sales":       [{"slab":5,"taxable":0.0,"cgst":0.0,"sgst":0.0,"igst":0.0,"cess":0.0}, ...],
    "credit_note": [...],
    "net_sales":   [...]
  }
}
```
- net_sales values = sales − credit_note in every field
- rate_wise groups by GST slab (0/5/12/18/28). Each slab row links to
  the underlying vouchers via /api/vouchers (filtered by slab + txn_type)


```json
{
  "b2b":        {"table":"4A", "count":0, "totals":{}, "records":[...]},
  "b2c_large":  {"table":"5A", "count":0, "totals":{}, "records":[...]},
  "b2c_small":  {"table":"7",  "count":0, "totals":{}, "records":[...]},
  "exports":    {"table":"6A", "count":0, "totals":{}, "records":[...]},
  "exempt":     {"table":"8",  "count":0, "totals":{}, "records":[...]},
  "hsn_summary":{"table":"12", "count":0, "totals":{}, "records":[...]}
}
```

---

## FILE 4: dashboard.html

### Critical Rules
- Single HTML file — no separate CSS or JS files
- All CSS inside `<style>` tags
- All JavaScript inside `<script>` tags
- No CDN links — embed Chart.js inline if needed
- Must work offline (no internet dependency)
- If I share an existing HTML template, use that as the
  base and add all features into it keeping existing design

### Top Filter Bar (Most Important Feature)
Three dropdowns at the very top, always visible:

```
[Client GSTIN ▼]  [Branch ▼]  [Month ▼]  [🔄 Refresh]
```

**Client GSTIN Dropdown:**
- Populated from GET /api/companies
- When changed: reload branches, reload periods, reload all data
- Label shows: "33XXXXX... — Trofeo Client Name"

**Branch Dropdown:**
- First option: "🏢 All Branches — Consolidated"
- Then each branch from GET /api/branches?gstin=selected_gstin
- When "All Branches": API called without ?branch= param
- When specific branch: all API calls add ?branch=BranchName
- Auto-populated — never hardcoded

**Month Dropdown:**
- Populated from GET /api/periods?gstin=selected_gstin
- Format displayed: "April 2025", "March 2025" etc
- Auto-selects latest month on load

**When any filter changes:**
- All KPI cards refresh
- All tables refresh
- All charts refresh
- Page header updates to show current selection
- Show loading spinner during refresh

### Page Header
Shows current context:
```
GSTR-1 Return — [Client GSTIN] | [Branch Name or "All Branches"] | [Month Year]
```

### Dashboard Sections (in order)

**TOP. Sales Summary — cards with tax drill-through (NEW — render this FIRST, above the KPI row)**

Data from GET /api/sales-summary. Refreshes whenever the client, branch,
or month filter changes.

Cards (five), laid out as two count cards then three amount cards:
```
[ Sales invoices ]  [ Credit notes ]
[ Net — sales ]  [ Net — credit note ]  [ Net sales (sales − CN) ]
```
- Count cards show voucher counts (sales_invoices, credit_notes)
- Amount cards show net_amount values (incl. GST)
- "Net sales (sales − CN)" is the headline card — accent its border
- The three amount cards are clickable (drill-through)

Drill-through behavior (IMPORTANT — no page scroll):
- Clicking an amount card does NOT scroll the page. It swaps the whole
  dashboard body to a drill-through panel for that figure, with a
  "← Back to dashboard" button that returns to the normal view.
  (Same view-swap pattern the warning card uses — see Validation Flags.)
- The drill panel shows, for the clicked figure:
  1. Tax breakup tiles: Taxable (gross), CGST, SGST, IGST, Total GST,
     Net (incl. GST) — from tax_breakup in the API response
  2. Rate-wise (% slab) table: columns Slab | Taxable | CGST | SGST |
     IGST | CESS, one row per slab (0/5/12/18/28) — from rate_wise
- Each slab row is itself clickable → drills one level deeper to the
  list of invoices/credit notes behind that slab (reuse the Vouchers
  table, filtered by slab + txn_type)
- Export CSV button on the drill panel

**1. KPI Cards Row**
```
Total Invoices | Total Value (₹) | Total Tax (₹) |
B2B | B2C | Exports | ⚠ Errors | ⚠ Warnings
```
Click on Errors card → opens the flags-only panel (view-swap, no scroll)
Click on B2B card → jumps to return view B2B tab

**2. Tax Breakdown Row**
```
CGST: ₹X  |  SGST: ₹X  |  IGST: ₹X  |  CESS: ₹X
```

**3. Branch Comparison Table**
- Visible ONLY when "All Branches" is selected
- Hidden when a specific branch is selected
- Columns: Branch | Invoices | Total Value | Total Tax
- Each branch name is clickable → selects that branch in dropdown

**4. Monthly Trend Chart**
- Bar chart showing last 12 months
- Two bars per month: Invoice Count + Total Value
- Uses canvas element (Chart.js embedded inline)

**5. GSTR-1 Return View**
Six tabs:
```
[B2B — Table 4A] [B2C Large — 5A] [B2C Small — 7]
[Exports — 6A] [Exempt — 8] [HSN — 12]
```

Tab: B2B (Table 4A)
- Columns: #, Voucher No, Date, Party Name, GSTIN,
  Place of Supply, Branch, Taxable Value, IGST, CGST, SGST, CESS, Total
- Footer row: totals for all amount columns
- Export CSV button

Tab: B2C Large (Table 5A)
- Columns: #, Voucher No, Date, Place of Supply,
  Branch, Invoice Value, IGST, CESS
- Footer: totals
- Export CSV button

Tab: B2C Small (Table 7)
- Columns: #, Place of Supply, Invoice Count,
  Total Value, IGST, CGST, SGST, CESS
- Footer: totals
- Export CSV button

Tab: Exports (Table 6A)
- Columns: #, Voucher No, Date, Party Name,
  Branch, Taxable Value, IGST, CESS, Total
- Footer: totals
- Export CSV button

Tab: Exempt (Table 8)
- Columns: #, Place of Supply, Invoice Count, Total Value
- Export CSV button

Tab: HSN Summary (Table 12)
- Columns: #, HSN Code, Description, Unit, Qty,
  Taxable Value, CGST%, SGST%, IGST%,
  CGST Amt, SGST Amt, IGST Amt, CESS Amt
- Footer: totals
- Export CSV button

**6. Validation Flags Section**

View-swap behavior (IMPORTANT — no page scroll):
- The KPI/alert cards for Errors and Warnings are clickable. Clicking
  one does NOT scroll the page down to a flags section. Instead it
  swaps the whole dashboard body to a flags-only panel and shows ONLY
  that severity (click Warnings → only warnings; click Errors → only
  errors), with a "← Back to dashboard" button to return.
- Inside that flags panel the filter buttons below let the user switch
  what is shown without leaving the panel. Back returns to the dashboard.
- This is the same view-swap pattern used by the Sales Summary cards
  and by the existing prototype's conflicts panel — reuse it.

Filter buttons: [All] [Errors] [Warnings] [Info] [Resolved]

Table columns:
- Flag Code (e.g. F-01)
- Severity badge (red=Error, amber=Warning, blue=Info)
- Description
- Voucher No
- Party Name
- Branch
- Invoice Amount
- Resolve button → calls POST /api/flags/<id>/resolve
  → row turns green and moves to resolved
  → no page reload needed

**7. Vouchers Table**
Search bar: searches party name, voucher number, GSTIN

Filter row:
```
[Classification ▼] [Has Flags ▼] [Search box] [🔍]
```

Table columns:
- Voucher No
- Date
- Party Name
- GSTIN
- Branch
- Classification badge (B2B=blue, B2C=green, Export=purple)
- Invoice Value
- Total Tax
- Flags (count badge, red if >0)
- ▶ expand button

Clicking ▶ expands row to show:
- Line items table (item name, HSN, qty, rate, amount)
- Tax entries (CGST/SGST/IGST amounts)
- Flags for this voucher

Pagination:
```
[← Previous]  Page 1 of 12 (580 records)  [Next →]
```

### Loading and Error States
- Each section shows spinner while loading
- Empty state: "No records found for selected filters"
- API error banner at top:
  "⚠ Cannot connect to server at [IP]:5000.
   Make sure the server PC is on and Flask is running."

### CSV Export Function
```javascript
function exportCSV(tableId, filename) {
  // reads visible table, converts to CSV, downloads file
  // filename format: GSTR1_B2B_April2025_HaleonBranch.csv
}
```

---

## FILE 5: launcher.py (Tkinter Desktop App)

### Purpose
One-click control panel for the server PC operator.
The person who manages imports and starts the server.

### Window Layout
```
┌─────────────────────────────────────────────────┐
│  GSTR-1 Launcher — Trofeo Solution              │
├─────────────────────────────────────────────────┤
│ Database: ● Ready     API: ● Running :5000       │
│ Network: http://192.168.1.10:5000  [Copy URL]   │
├───────────────────┬─────────────────────────────┤
│ ① IMPORT          │ ② SERVER                    │
│                   │                             │
│ [Browse XML]      │ Port: [5000]                │
│ path/to/file.xml  │                             │
│                   │ [▶ Start Server]            │
│ Month: [2025-04]  │ [■ Stop Server ]            │
│                   │                             │
│ ☐ Recreate schema │ [🌐 Open Dashboard]         │
│                   │ [♥ Health Check]            │
│ [▶ Import XML]    │                             │
│ [✔ Validate Only] │ Quick links:                │
│                   │ /api/summary                │
│ ████░░░░ 60%      │ /api/vouchers               │
│                   │ /api/flags                  │
│                   │ [⚙ Edit .env]              │
├───────────────────┴─────────────────────────────┤
│ Activity Log                          [Clear]   │
│ [08:32:01] Import started → DayBook.xml         │
│ [08:32:03] Parsed 1,240 vouchers                │
│ [08:32:04] Inserted 1,240 rows                  │
│ [08:32:05] Validation: 3 errors, 7 warnings     │
│ [08:32:05] Import complete ✓                    │
└─────────────────────────────────────────────────┘
```

### Network Info Display
- Show server machine's local IP in status bar
- Show full URL other laptops should use
- [Copy URL] button copies to clipboard
- This is the most important thing for multi-user setup

### Features
- Database status dot: green=gstr1.db found, red=not created yet
- Server status dot: green=running, red=stopped
- Browse button opens file picker
- Import runs parser in background thread
- Live log streams parser output line by line
- Color coded log: green=success, red=error, amber=warning
- Progress bar animates during import
- Start/Stop toggles server process
- Server logs also stream to activity log
- Remember last XML path, month, port in launcher_config.json
- On close: confirm stop server if running

---

## FILE 6: .env

```
# SQLite needs no host, port, user, or password — just the file name.
DB_FILE=gstr1.db
PORT=5000
FLASK_DEBUG=false
```

---

## FILE 7: requirements.txt

```
flask
flask-cors
python-dotenv
lxml
# The database driver (sqlite3) is part of Python's standard library —
# there is nothing to pip install for SQLite.
```

---

## FILE 8: setup.bat (Windows)

```batch
@echo off
echo ========================================
echo  GSTR-1 App Setup — Trofeo Solution
echo ========================================
echo.
echo Installing Python packages...
pip install -r requirements.txt
echo.
echo Creating database schema...
python tally_xml_to_db.py --schema
echo.
echo ========================================
echo  Setup complete!
echo  Double-click launcher.py to start.
echo ========================================
pause
```

---

## 20 VALIDATION FLAG CODES

```
F-01: B2B invoice — party GSTIN missing or not 15 characters
F-02: GSTIN state code does not match Place of Supply
F-03: Duplicate voucher number under same company GSTIN
F-04: Invoice date outside the selected filing period
F-05: Both IGST and CGST+SGST present on same invoice
F-06: IGST applied on intra-state supply
F-07: CGST/SGST applied on inter-state supply
F-08: Zero-rated supply but IGST amount is zero
F-09: Export invoice — shipping bill or port code missing
F-10: Tax amount exceeds total invoice value
F-11: B2C interstate over 2.5 lakh but classified as B2C Small
F-12: Taxable supply but HSN code is blank
F-13: HSN code has fewer than 4 digits
F-14: Tax rate does not match standard GST slab (5/12/18/28%)
F-15: Mandatory field blank — party name or POS or company GSTIN
F-16: Reverse charge supply but party GSTIN is missing
F-17: Same voucher number exists in more than one branch
F-18: E-commerce supply but operator GSTIN is missing
F-19: Invoice line item has zero taxable amount
F-20: GST status marked uncertain in Tally — needs manual review
```

---

## BUILD ORDER

Build and test in this exact order:

```
1. Create .env file
2. Create requirements.txt
3. Build tally_xml_to_db.py
   → Test: python tally_xml_to_db.py --schema
   → Test: python tally_xml_to_db.py --xml DayBook.xml
4. Build app.py
   → Test: python app.py
   → Test: curl http://localhost:5000/api/health
5. Build dashboard.html
   → Test: open in browser, check all dropdowns populate
   → Test: switch branch dropdown, verify data changes
6. Build launcher.py
   → Test: double-click, check Database dot goes green
   → Test: start server from launcher, open dashboard
7. Build setup.bat
8. Final test: full workflow from XML import to dashboard
```

---

## AFTER BUILDING EVERYTHING

1. Run setup.bat first
2. Ask me for the DayBook.xml file path
3. Run the parser on my XML file
4. Start Flask server
5. Open dashboard in browser
6. Confirm branch dropdown shows real branches from my data
7. Confirm switching branch updates all numbers
8. Confirm "All Branches" shows consolidated totals
9. If anything is wrong, fix it before finishing

Do not consider the project done until the dashboard
shows real data with working branch and month filters.
```
