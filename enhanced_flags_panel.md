# Change — Enhanced Flags Panel: Customer/Voucher Drill, Clear Reasons, Resolve Clarification

---

## Change 1 — Customer-wise and Voucher-wise drill in Flags panel

### What to do in `dashboard.html`

Add a **third view** to the flags panel alongside existing
"List View" and "Group by Issue":

**"Customer View"** — groups flags by customer/party name:

```
VALIDATION FLAGS — BY CUSTOMER

Customer                    GSTIN              Errors  Warnings  Info  Total
────────────────────────────────────────────────────────────────────────────
▶ ABC Stores                —                    1        2        1      4
▶ The Chennai Silks         33BGTPK6775J1ZN       0        1        1      2
▶ (No party)                —                    0        0        1      1
────────────────────────────────────────────────────────────────────────────
  TOTAL                                           1        3        3      7
```

Clicking a customer row expands to show their vouchers:

```
▼ ABC Stores
  ┌──────────────────────────────────────────────────────────────────────┐
  │ Voucher   Date        Invoice ₹   Flags                              │
  │ 1         2026-04-01  ₹45,805     F-03 Warning, F-12 Warning, F-20   │
  └──────────────────────────────────────────────────────────────────────┘
```

Clicking a voucher row inside expands to show **all flags for that
voucher** with full reason text (see Change 2).

### View toggle buttons
Add **"By Customer"** to the existing toggle:
`List View | Group by Issue | By Customer`

---

## Change 2 — Clear, actionable reason per flag

### Problem
Current flag messages are generic. The auditor needs to know exactly
what is wrong and what to do in Tally to fix it.

### What to do in `dashboard.html` and `app.py`

#### In `app.py`
- Update `/api/flags` to include additional context fields per flag:
  - `item_name` — the specific stock item or ledger involved (if applicable)
  - `field_name` — which field is wrong (e.g. HSN, GSTIN, Rate)
  - `expected_value` — what the value should be (if calculable)
  - `actual_value` — what was found in the XML

#### In `dashboard.html`
Replace the current single-line flag message with a **structured
reason card** per flag:

```
F-12  ⚠ Warning
What's wrong:  HSN code is blank for item 'Kurthi Premium'
Impact:        This item will be excluded from HSN Summary (Table 12)
               and may cause GSTR-1 filing rejection
Fix in Tally:  Gateway of Tally → Inventory → Stock Items →
               Alter → 'Kurthi Premium' → set HSN/SAC code
```

```
F-23  ✖ Error
What's wrong:  Transport Charge ledger is marked GST-applicable
               but has no GST rate configured in Tally masters
Impact:        GST cannot be calculated on this charge —
               tax amount may be understated
Fix in Tally:  Gateway of Tally → Accounts Info → Ledgers →
               Alter → 'Transport Charge' → set GST rate (e.g. 18%)
               Then re-export and re-import the XML
```

#### Tally fix instructions per flag code

| Flag | Fix in Tally |
|------|-------------|
| F-01 | Accounts Info → Ledgers → Alter → {party} → set GSTIN |
| F-02 | Check party state vs place of supply in voucher |
| F-03 | Voucher Register → alter voucher → change voucher number |
| F-05 | Voucher → tax entries → remove duplicate tax type |
| F-06 | Voucher → check place of supply (should be same state) |
| F-07 | Voucher → check place of supply (should be different state) |
| F-12 | Inventory → Stock Items → Alter → {item} → set HSN/SAC |
| F-13 | Inventory → Stock Items → Alter → {item} → HSN must be 4+ digits |
| F-14 | Check tax rate — must be 0, 0.1, 0.25, 1, 1.5, 3, 5, 6, 7.5, 9, 12, 14, 18, 28% |
| F-20 | Voucher → GST details → resolve uncertain status |
| F-22 | Voucher → verify tax amounts match item rates → correct manually |
| F-23 | Accounts Info → Ledgers → Alter → {ledger} → set GST rate |
| F-24 | Accounts Info → Ledgers → Alter → {ledger} → configure GST applicability |
| F-25 | Accounts Info → Ledgers → Alter → {ledger} → configure GST rate in masters |
| F-27 | Credit Note voucher → add original invoice reference |
| F-28 | Voucher → set Place of Supply |

---

## Change 3 — Resolve button is acknowledgement only

### Problem
The current Resolve button implies the issue is fixed, which is
misleading. Issues can only truly be fixed in Tally → re-export →
re-import.

### What to do in `dashboard.html`

1. **Rename the button** from "Resolve" to **"Mark as Noted"**

2. **Change the resolved state label** from "Resolved" to
   **"Noted — fix in Tally"**

3. **Add a tooltip** on the button:
   > "Mark this flag as noted. To actually fix it, correct the issue
   > in Tally, re-export the XML, and re-import in the launcher.
   > If fixed correctly, this flag will not reappear after re-import."

4. **Add a notice banner** at the top of the flags panel:
   ```
   ℹ Flags can only be resolved by fixing the issue in Tally,
     re-exporting the XML, and re-importing in the launcher.
     Use "Mark as Noted" to track which flags you have reviewed.
   ```

5. **"Noted" flags reset on re-import** — since re-import recreates
   the validation flags from scratch, any flags that were "Noted"
   but not actually fixed in Tally will reappear. This is correct
   behavior and should NOT be changed.

### In `app.py`
- No change needed to the resolve/unresolve API endpoints —
  the toggle behavior stays the same, only the UI labels change.

---

## Re-import needed

**NO** — display and label changes only. No schema or parser changes.
