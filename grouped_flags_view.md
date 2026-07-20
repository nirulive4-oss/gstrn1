# Change — Grouped Validation Flags View (Tally Uncertain Transactions style)

## Background

The current Validation Flags panel shows a flat list of all flags one by
one. This change adds a **grouped view** that mirrors Tally's
"GSTR-1 - Uncertain Transactions" screen — flags are grouped by issue
type with a count, and clicking a group expands to show the individual
vouchers behind it.

---

## What to do in `dashboard.html`

### 1. Add a view toggle in the flags panel header

Next to the existing `All / Errors / Warnings / Info / Resolved` filter
buttons, add two view toggle buttons:

- **List View** (current default) — flat list of all flags as-is
- **Group by Issue** — new grouped view like Tally's screen

### 2. Grouped view layout

When "Group by Issue" is selected, replace the flat table with a
grouped summary:

```
VALIDATION FLAGS — GROUPED BY ISSUE          Total: 7 flags

Issue                                        Errors  Warnings  Info  Vouchers
─────────────────────────────────────────────────────────────────────────────
▶ Duplicate voucher number                     0        2        0       2
▶ GST rate not configured on charge ledger     1        0        0       1
▶ Tax rate source unreliable                   0        1        0       1
▶ Credit note — no original invoice ref        0        1        0       1
▶ GST status uncertain in Tally                0        0        2       2
─────────────────────────────────────────────────────────────────────────────
  TOTAL                                        1        4        2       7
```

- Each row represents one **issue type** (group by flag code)
- Show counts of Errors / Warnings / Info for that issue
- Show total unique vouchers affected
- Clicking a row **expands inline** to show the individual vouchers:

```
▼ Duplicate voucher number                     0        2        0       2
  ┌─────────────────────────────────────────────────────────────────────┐
  │ Voucher  Date        Party              Branch      Invoice ₹       │
  │ 1        2026-04-01  ABC Stores         Niranjana   ₹45,805         │
  │ 1        2026-04-01  The Chennai Silks  Niranjana   ₹29,650         │
  └─────────────────────────────────────────────────────────────────────┘
```

- Clicking again collapses
- The expanded rows use the same styling as B2B drill-down rows

### 3. Issue type labels

Map each flag code to a human-readable issue label (same as Tally uses):

| Flag | Issue Label |
|------|-------------|
| F-01 | B2B party GSTIN missing or invalid |
| F-02 | GSTIN state mismatch with place of supply |
| F-03 | Duplicate voucher number |
| F-04 | Invoice date outside filing period |
| F-05 | Both IGST and CGST/SGST present |
| F-06 | IGST on intra-state supply |
| F-07 | CGST/SGST on inter-state supply |
| F-08 | Export supply with zero IGST |
| F-09 | Export — shipping bill/port missing |
| F-10 | Tax amount exceeds invoice value |
| F-11 | B2C interstate over ₹2.5L classified as small |
| F-12 | HSN/SAC is blank on taxable supply |
| F-13 | HSN/SAC is fewer than 4 digits |
| F-14 | Tax rate not a standard GST slab |
| F-15 | Mandatory field blank |
| F-16 | Reverse charge — party GSTIN missing |
| F-17 | Same voucher number in more than one branch |
| F-18 | E-commerce — operator GSTIN missing |
| F-19 | Line item with zero taxable amount |
| F-20 | GST status uncertain in Tally |
| F-22 | Tax amount mismatch or manual GST override |
| F-23 | Charge ledger — GST applicable but no rate configured |
| F-24 | Charge ledger — no GST configuration found |
| F-25 | Tax rate source unreliable — inferred or defaulted |
| F-26 | Invoice total does not balance |
| F-27 | Credit note — no original invoice reference |
| F-28 | Place of supply missing |
| F-29 | HSN/SAC type mismatch (goods vs service) |
| F-30 | Large invoice — no e-invoice (IRN) found |

### 4. Severity filter still applies

The existing `All / Errors / Warnings / Info / Resolved` filter buttons
should also work in grouped view — filtering which issue groups are shown
based on their dominant severity.

### 5. Resolve button

In the expanded voucher rows inside grouped view, show the same
**Resolve / Undo** button as in the flat list view.

---

## What to do in `app.py`

- No new endpoint needed — reuse `/api/flags` which already returns all
  flags with code, severity, message, voucher_id, party, branch,
  invoice amount.
- Grouping is done entirely on the frontend by grouping on `flag_code`.

---

## Re-import needed

**NO** — display change only. No schema or parser changes.
