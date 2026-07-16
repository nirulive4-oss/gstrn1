# GSTR-1 Web Application & Tally XML Parser — Project Overview

This document provides a comprehensive overview of the **GSTR-1 Web Application & Tally XML Parser** codebase. It is designed to give Claude (or any AI/developer) full context on the architecture, data pipeline, validation engine, and frontend presentation layer.

---

## 1. High-Level Architecture & Purpose

The objective of this project is to take raw, highly unstandardized Tally `DayBook.xml` exports (containing sales invoices, credit notes, etc.), reliably parse and structure them into a normalized SQLite database (`gstr1.db`), perform advanced accounting & GST validation checks, and serve a rich, interactive web dashboard for GSTR-1 filing review and TallyPrime-styled exception management.

### Key Capabilities:
1. **Robust XML Ingestion**: Uses a streaming, custom XML scrubbing mechanism to parse multi-gigabyte Tally XML files without memory overflow or failure due to bad XML entities.
2. **Normalized DB Storage**: Structures complex Tally accounting vouchers into relational tables (`vouchers`, `invoice_items`, `tax_entries`, `invoice_item_tax`, `validation_flags`).
3. **Smart Validation Engine**: Executes ~30 distinct business logic and GST compliance validation rules (flags `F-01` to `F-31`) directly in Python/SQLite.
4. **TallyPrime Exception Report Style UI**: Presents validation errors not as raw parser codes, but categorized exactly like TallyPrime’s native GSTR-1 Exception Report (e.g., *"Mismatch between Expected Tax Amount and Modified Tax Amount in transaction"*).

---

## 2. Core File Structure

```
d:\projects\gstrn1_webapp\
│
├── tally_xml_to_db.py       # Core backend engine: XML parser, DB schema creator, and validation runner
├── app.py                   # Lightweight web server (Flask/Python) serving JSON APIs and UI views
├── dashboard.html           # Frontend single-page application (Vanilla JS + CSS) for interactive filtering/review
├── launcher.py              # Desktop UI window (Tkinter/PyQt wrapper) to launch the web app and manage imports
├── setup.bat                # Windows batch file to set up virtual env, install requirements, and initialize DB
├── requirements.txt         # Python dependencies (lxml, flask, etc.)
└── gstr1.db                 # SQLite database storing all parsed voucher data and validation flags
```

---

## 3. Data Flow & Execution Pipeline

```mermaid
flowchart TD
    A[Raw Tally DayBook.xml] -->|Streaming / Scrubbing| B[tally_xml_to_db.py]
    B -->|Schema Creation & Normalization| C[(gstr1.db SQLite Database)]
    C -->|Run Validation Rules F-01 to F-31| D[validation_flags Table]
    C -->|HTTP REST APIs| E[app.py Server]
    E -->|JSON Aggregation| F[dashboard.html UI]
    F -->|TallyPrime Styled Reports| G[End User / Accountant]
```

---

## 4. Database Schema (`gstr1.db`)

The database utilizes SQLite with `PRAGMA foreign_keys = ON` and contains five primary tables:

1. **`vouchers`**: Stores top-level invoice metadata (`voucher_number`, `voucher_date`, `voucher_type`, `txn_type`, `party_name`, `party_gstin`, `place_of_supply`, `gst_classification`, `total_invoice_amount`).
2. **`invoice_items`**: Stores inventory items (`stock_item_name`, `hsn_code`, `quantity`, `rate`, `amount`, `cgst_rate`, `sgst_rate`, `igst_rate`, `rate_source`).
3. **`tax_entries`**: Stores invoice-level tax ledgers (`ledger_name`, `tax_type`, `tax_rate`, `amount`).
4. **`invoice_item_tax`**: Stores granular, per-line item tax breakup information (`line_name`, `line_amount`, `cgst_amount`, `sgst_amount`, `igst_amount`, `source_type`).
5. **`validation_flags`**: Stores generated exceptions/warnings (`voucher_id`, `voucher_number`, `flag_code`, `severity`, `description`, `is_resolved`).

---

## 5. Validation Engine (`run_validation`)

The validation engine resides inside `tally_xml_to_db.py`. It executes after the XML import phase, clearing and repopulating the `validation_flags` table.

### Key Validation Rules & Design Decisions:
* **F-01 (B2B Party GSTIN Missing/Invalid)**: Only checks vouchers where `<GSTREGISTRATIONTYPE>` is `Regular` or `Composition`. Explicitly excludes `Unregistered/Consumer` (which are classified as B2C).
* **F-31 (GSTIN Checksum Validation)**: Mutually exclusive with F-01. Verifies the 15th checksum digit of a validly formatted GSTIN using a custom Modulo-36 algorithm.
* **F-22 (Tax Amount Mismatch / Manual Override)**: Compares actual tax recorded in Tally with calculated expected tax.
  * *Refined Logic*: Calculates expected tax using **per-item rounding** (`SUM(ROUND(line_amount * cgst_rate / 100.0, 2))`) rather than invoice-level totals, perfectly matching TallyPrime's calculation behavior. Uses a ₹5 tolerance threshold.
* **F-23 & F-24 (Charge Ledgers GST Rate Validation)**: Validates non-party, non-tax charge ledgers (e.g., `Freight Charges`, `Packing`) to ensure GST applicability and rate configuration exist in Tally masters.

---

## 6. Frontend Presentation Layer (`dashboard.html`)

The frontend is built for extreme efficiency and immediate familiarity for Tally accountants.

### Tally Exception Mapping:
Rather than exposing raw parser codes (`F-01`, `F-22`, etc.), `dashboard.html` features an aggregation and presentation layer that groups flags into exact TallyPrime GSTR-1 Exception Report categories:

* **Transactions with Incomplete/Mismatch in Information**
  * **Invalid or Missing Information**
    * *GST Registration Details of the Party are invalid or not specified* (F-01, F-02, F-16, F-18, F-31)
    * *Taxability Type is invalid or not specified* (F-03, F-04, F-11, F-15, etc.)
    * *HSN/SAC is invalid, mismatched, or not specified* (F-12, F-13, F-23, F-29)
    * *UOM is not mapped to Unit Quantity Code (UQC)* (F-24)
    * *Applicable Tax Ledger is not selected* (F-05, F-06, F-07, F-08, F-09, F-14, F-25)
  * **Mismatch in Information Between Masters and Transactions**
    * *Mismatch between Expected Tax Amount and Modified Tax Amount in transaction* (F-10, F-22, F32)

### UI Features:
- Collapsible Tally exception sections and expandable category rows displaying specific affected vouchers, granular descriptions, and exact navigation steps to fix the error in TallyPrime.
- Backwards compatibility tabs to view flat exception lists, group summaries, customer summaries, and individual voucher drill-downs.

---

## 7. Operational Guidelines for Future Development

1. **Strict Separation of Concerns**: Do NOT modify parser/XML ingestion logic or database table structures to fix UI presentation requests. Maintain the strict boundary between data storage and visual aggregation.
2. **Running Imports/Validations**:
   - To re-import and wipe existing data: `python tally_xml_to_db.py --recreate --xml DayBook.xml`
   - To re-run validations without re-importing: `python tally_xml_to_db.py --validate`
3. **Adhering to Tally Conventions**: Any new validation flag added in the backend must be properly mapped in `dashboard.html` (`categoryMapping`) to maintain the pristine Tally GSTR-1 Exception Report UI styling.
