# Multiple ledger masters + branch tracking

## What changed
The launcher now accepts **several ledger masters — one per branch** — and can
**track which master belongs to which branch** by matching them to the month's
Sales / Credit files.

## Why matching by GST number does not work directly
One company can run several GST branches: same PAN, different registration (the
**13th character of the GSTIN** is the branch number, e.g. `…R1Z7` vs `…R2Z6`).

A ledger-master export lists **customers**, not the company's own seller GSTIN,
so a master cannot be tied to a branch by matching GST numbers. Tracking uses the
reliable chain instead:

```
master  --(shared customers)-->  transactions  --(<CMPGSTIN>)-->  branch
```

* Every Sales / Credit voucher carries `<CMPGSTIN>` — the **seller** GSTIN = the
  branch that raised it. 100% reliable.
* A voucher's party (customer) **must** exist in its own company's master, so the
  **customer set** links a transaction file to its master.

## How to use
1. **Browse masters…** — pick one XML per branch (they queue up; ✕ to remove).
2. Choose the month's **Sales + Credit** XML as usual.
3. **🔎 Track branches** — the Activity Log shows, per branch GSTIN: the matched
   master, the transaction files, the voucher count, and any warnings
   (weak match, a file mixing two branches, or a master with no transactions).
4. **⬆ Import Masters** — records all masters; they merge into the tax-ledger
   table when you Calculate the month.

## Files
* `branch_tracker.py` — pure-stdlib tracker. Also runnable standalone:
  `python branch_tracker.py --masters A.xml,B.xml --txns sales.xml,credit.xml`
* `launcher.py` — multi-master queue + **Track branches** button.
* `app.py` / `tally_xml_to_db.py` — load every master (`ledger_masters`); the
  first replaces the tax-ledger table, the rest append. The single
  `ledger_master` key still works for older configs.
