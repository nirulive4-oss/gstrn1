# Change — Launcher Improvements + Resolve Button Placeholder

---

## Change 1 — Resolve button visible but disabled (placeholder)

### What to do in `dashboard.html`

- Keep the "Mark as Noted" button visible in all flag views
- Set it as **disabled** (greyed out, non-clickable)
- Add a tooltip on hover:
  > "Coming soon — resolve workflow will be integrated in a future update"
- Style: same button shape but with reduced opacity (0.5) and
  `cursor: not-allowed`
- Remove the existing resolve/unresolve click handler for now
- The "Resolved" filter tab can remain but show 0 records

### Re-import needed
**NO** — display change only.

---

## Change 2 — Drag and drop XML files in launcher

### What to do in `launcher.py` (launcher UI)

- Make the entire Import section (the area with Browse XML button and
  file path display) a **drag and drop zone**
- When user drags an XML file over the zone:
  - Show a highlighted border (gold/blue glow) around the drop zone
  - Show text: "Drop XML file(s) here"
- When file is dropped:
  - Set the file path in the file path display field
  - If multiple files dropped, queue them all (see Change 3)
- Drop zone should accept `.xml` files only
- If non-XML file is dropped, show error: "Only XML files are supported"

### Re-import needed
**NO** — launcher UI change only.

---

## Change 3 — Multiple file selection and sequential import

### What to do in `launcher.py`

- Update the Browse XML button to allow **multi-file selection**
  (use `filedialog.askopenfilenames` instead of `askopenfilename`)
- When multiple files are selected:
  - Show a **file queue list** below the Browse button:
    ```
    Files to import:
    1. sales.xml          [First — Recreate schema]
    2. credit.xml         [Append]
    3. returns.xml        [Append]
    ```
  - First file always uses the Recreate schema setting
  - All subsequent files always append (no recreate)
  - User can remove files from the queue by clicking ✕ next to each
  - User can reorder files by drag-and-drop within the queue
- When Import XML is clicked:
  - Import files sequentially in queue order
  - Show which file is currently being imported:
    `"Importing file 2 of 3: credit.xml..."`
  - After all files done, show final combined summary:
    ```
    Import complete ✓
    Files imported: 3
    Total vouchers in database: 2,180
        SALES       : 2,043
        CREDIT_NOTE : 137
    ```

### Re-import needed
**NO** — launcher UI change only.

---

## Change 4 — Import progress percentage

### Problem
The progress bar just animates indefinitely during import. The user
has no idea how long to wait, especially for large files (2000+ vouchers).

### What to do in `tally_xml_to_db.py`

- Count total vouchers in the XML before importing:
  - Do a quick pre-scan to count `<VOUCHER>` tags
  - Store as `total_vouchers`
- During import, after each voucher is processed, emit a progress line
  to stdout in a parseable format:
  ```
  PROGRESS:450/2043:21%
  ```
- Emit every 50 vouchers (not every single one — too noisy)

### What to do in `launcher.py`

- Parse stdout lines from the import process
- When a `PROGRESS:X/Y:Z%` line is received:
  - Update the progress bar to Z% width
  - Show progress text next to the bar:
    `"Importing... 450 / 2,043 vouchers (21%)"`
- When import starts: show progress bar, set to 0%
- When "Import complete" is received: set to 100%, show briefly,
  then hide after 2 seconds
- When "Validation complete" is received: hide the bar completely
- Progress bar color:
  - Green during import
  - Brief gold flash at 100% complete
  - Red if error occurs

### Progress display format in launcher
```
[████████████░░░░░░░░] 21%   Importing... 450 / 2,043 vouchers
```

---

## Summary

| Change | Files | Re-import |
|--------|-------|-----------|
| 1. Resolve button disabled | `dashboard.html` | No |
| 2. Drag and drop | `launcher.py` | No |
| 3. Multiple file selection + queue | `launcher.py` | No |
| 4. Progress percentage | `tally_xml_to_db.py` + `launcher.py` | No |
