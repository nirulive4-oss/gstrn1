# GSTR-1 Dashboard — Three Changes to Apply

Give this whole file to Claude Code (or paste it). Apply all three changes
to the existing app. Do Change 1 first (it re-imports data), then Changes 2
and 3 (display-only), then refresh the dashboard.

---

## Change 1 — Merge credit notes into their branch (no separate branch lines)

Right now the Branch dropdown lists "Credit Note - Ferrero" and
"Credit Note - Haleon" as their own branches. They must fold into the
"Ferrero" and "Haleon" branches.

- A branch is the text AFTER the first `" - "` in the Tally voucher type name:
  - `Sales - Ferrero` → **Ferrero**
  - `Credit Note - Ferrero` → **Ferrero**
  - `Sales - Haleon` → **Haleon**
  - `Credit Note - Haleon` → **Haleon**
- Credit notes are NEVER a separate branch. They stay separated only by
  `txn_type` (SALES vs CREDIT_NOTE), not by branch.
- Parser branch logic:
  ```python
  if voucher_type in BRANCH_MAP:
      branch = BRANCH_MAP[voucher_type]
  elif " - " in voucher_type:
      branch = voucher_type.split(" - ", 1)[1].strip()
  else:
      branch = voucher_type
  ```
- **Re-import needed: YES.** The branch is already saved in the database, so
  update the parser AND re-import. `INSERT OR IGNORE` skips existing rows, so
  clear the voucher / invoice_items / tax_entries / validation_flags tables
  first, then re-import.
- After this: the Branch dropdown shows only **All Branches**, **Ferrero**
  (1,135 vouchers), **Haleon** (1,045 vouchers). Total stays 2,180.

---

## Change 2 — Break the total tax down by rate

In the drill-through panel (the tax breakup reached by clicking an amount
card), the rate-wise (% slab) table must also show the tax total per slab.

- Add a **"Total tax"** column to the rate-wise table.
- Total tax for a slab = CGST + SGST + IGST + CESS for that slab.
- The "Total tax" column must sum to the **"Total GST"** tile shown above the
  table.
- Purpose: see how much tax came from each rate (e.g. ₹X from 18%, ₹Y from 12%).
- **Re-import needed: NO** (display only).

---

## Change 3 — Hide the zero rows and tiles in the breakup

In the same drill-through panel:

- Hide any rate-wise slab row where all of its values are zero
  (e.g. drop the 0%, 5%, and 28% rows when they are ₹0).
- Hide any tax tile that is zero
  (e.g. hide the IGST tile and the CESS tile when they read ₹0).
- Keep showing every slab / tile that has a real value.
- **Re-import needed: NO** (display only).

---

### Suggested order
1. Change 1 — update branch logic + re-import.
2. Change 2 — add the Total tax column.
3. Change 3 — hide zero rows and tiles.
4. Refresh the dashboard (Refresh button or reload the page) and check:
   - Branch dropdown shows only Ferrero and Haleon.
   - Drill-through shows a Total tax column that adds up to Total GST.
   - No all-zero slab rows or zero tiles remain.
