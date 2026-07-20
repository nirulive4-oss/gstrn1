# Change — Show companies even without a GSTIN, and flag missing GSTIN or missing company state as major errors

Right now a company with no GSTIN gets a blank key, so it can't be told
apart from other blank-GSTIN data and never appears in the CLIENT
dropdown. Change this so the company STILL shows on the dashboard, but a
missing GSTIN is surfaced as a prominent top-level error.

---

## 1. Capture the company name (so no-GSTIN companies can be identified)

- During import, read the **company name** from the Tally XML (check the
  usual Tally tags — e.g. SVCURRENTCOMPANY, or the company / report name in
  the export header). Store it in a new `company_name` column on the
  `vouchers` table.
- If no company name can be found in the XML, fall back to the source
  file name (without extension) as the company name.

## 2. Identify companies by GSTIN, falling back to name

- Define one "company identifier" used for the dropdown and for grouping:
  `company_id = GSTIN if present and non-blank, else company_name`.
- The voucher **unique key must use this fallback too**, so two different
  no-GSTIN companies never collide. Replace the current
  `(company_gstin, voucher_number, voucher_date)` with:
  `(COALESCE(NULLIF(company_gstin,''), company_name), voucher_number, voucher_date)`.
- `/api/companies` must return **every** company, including ones with a
  blank GSTIN. Do not filter out blank-GSTIN companies anywhere.

## 3. CLIENT dropdown label

- Show the company **name**, plus its GSTIN if present or "No GSTIN" if
  blank. Examples:
  - `Swastika Enterprise — 33AFBFS6656Q1ZB — 2,180 vouchers`
  - `Clothing Test Co — No GSTIN — 2 vouchers`
- Selecting a no-GSTIN company must load its dashboard normally — Sales
  Summary cards, return view, tax breakup, everything — the same as any
  other company.

## 4. Major error banner at the top

- When the selected company has **no GSTIN**, show a prominent **error
  banner pinned at the very top** of the dashboard (above the Sales
  Summary), in the same red error style as the existing conflict flags.
- Text, e.g.: **"No GSTIN on file for this company. GSTR-1 cannot be filed
  until a GSTIN is added in Tally and the data is re-imported."**
- It must be a top-level, unmissable banner — NOT hidden inside the flags
  panel. Also count it as an Error in the Errors card.
- When the company has a GSTIN, the banner does not appear.

## 5. Major error banner — missing company state

This checks the **state of the company the dashboard is built for** (the
supplier's own state), not the customer's.

- Determine the company's state: take it from the **first two digits of
  the company GSTIN** (e.g. 33 = Tamil Nadu) if a GSTIN is present;
  otherwise from any company state field captured from the Tally XML.
- If the company's state cannot be determined (blank), show a second
  prominent **error banner pinned at the top**, red, same style:
  **"No state on file for this company. Place of supply can't be
  determined, so B2B/B2C and IGST vs CGST/SGST classification may be
  wrong until a state is set in Tally and the data is re-imported."**
- Count it as an Error in the Errors card too.
- Put both checks in one "company setup errors" banner area at the top so
  they **stack** if both are missing, rather than overlapping.
- When the company state is known, this banner does not appear.

---

## Note

The company's state normally comes from the first two digits of its own
GSTIN, so a company with no GSTIN usually has no state either — meaning a
blank-GSTIN test company will likely show BOTH banners at once. That is
correct, not a bug. If a company has a valid GSTIN but the state still
can't be resolved, the state banner catches that as a separate problem.

## Re-import needed

**YES** — this adds a `company_name` column and changes the unique key, so
the parser and schema both change. For your test, tick **Recreate schema
(wipe & reload)** and then Import XML.
