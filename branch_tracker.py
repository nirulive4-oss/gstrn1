#!/usr/bin/env python3
"""
branch_tracker.py — Map Tally masters <-> branches <-> transaction files.

Why this exists
---------------
One company can run several GST branches: same PAN, different registrations
(the 13th character of the GSTIN is the branch number, e.g. ...R1Z7 vs ...R2Z6).

A Tally *ledger-master* export does NOT store its own branch's seller GSTIN — it
only lists customers — so a master cannot be tied to a branch by matching GST
numbers directly. This module tracks the link the reliable way:

  * Every SALES / CREDIT voucher carries <CMPGSTIN> = the SELLER's GSTIN = the
    branch that raised it. 100% reliable branch key.
  * A voucher's party (customer) MUST exist in its own company's master, so the
    CUSTOMER set is a natural foreign key linking a transaction file to a master.

        master  --(shared customers)-->  transactions  --(CMPGSTIN)-->  branch

Pure standard library. Handles UTF-16 Tally exports (BOM auto-detected).
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter, defaultdict

# --- Tally exports are usually UTF-16LE with a BOM ------------------------------
def _read(path: str) -> str:
    with open(path, "rb") as fh:
        raw = fh.read()
    enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
    return raw.decode(enc, "ignore")


_LEDGER_NAME = re.compile(r'<LEDGER NAME="([^"]*)"')
_GSTIN_TAG = re.compile(r"<GSTIN>\s*([0-9A-Z]{15})\s*</GSTIN>")
_PARTYGSTIN = re.compile(r"<PARTYGSTIN>\s*([0-9A-Z]{15})")
_CMPGSTIN = re.compile(r"<CMPGSTIN>\s*([0-9A-Z]{15})")
_PARTYLEDGER = re.compile(r"<PARTYLEDGERNAME>([^<]+)</PARTYLEDGERNAME>")
_PARTYNAME = re.compile(r"<PARTYNAME>([^<]+)</PARTYNAME>")
_VOUCHER = re.compile(r"<VOUCHER ")


def _company(s: str) -> str:
    m = re.search(r"<SVCURRENTCOMPANY>(.*?)</SVCURRENTCOMPANY>", s, re.I | re.S)
    return m.group(1).strip() if m else ""


def profile_master(path: str) -> dict:
    """A master file = a customer list + a company name."""
    s = _read(path)
    return {
        "path": path,
        "file": os.path.basename(path),
        "company": _company(s),
        "customer_gstins": set(_GSTIN_TAG.findall(s)),
        "customer_names": set(_LEDGER_NAME.findall(s)),
        "ledger_count": len(_LEDGER_NAME.findall(s)),
    }


def profile_txn(path: str) -> dict:
    """A transaction file = vouchers with a seller GSTIN (branch) + customers."""
    s = _read(path)
    cmp_gstins = Counter(_CMPGSTIN.findall(s))
    branch = cmp_gstins.most_common(1)[0][0] if cmp_gstins else ""
    return {
        "path": path,
        "file": os.path.basename(path),
        "company": _company(s),
        "branch_gstin": branch,                 # seller GSTIN = branch
        "branch_gstins": dict(cmp_gstins),       # >1 means the file mixes branches
        "party_names": set(_PARTYLEDGER.findall(s)) | set(_PARTYNAME.findall(s)),
        "buyer_gstins": set(_PARTYGSTIN.findall(s)),
        "voucher_count": len(_VOUCHER.findall(s)),
    }


def _overlap(a: set, b: set) -> float:
    return len(a & b) / max(len(a), 1)


def branch_no(gstin: str) -> str:
    """The 13th GSTIN character is the entity/branch number under one PAN."""
    return gstin[12] if len(gstin) == 15 else "?"


def track(master_paths, txn_paths, match_threshold: float = 0.9) -> dict:
    """Return {branches, masters, warnings} linking masters<->branches<->files."""
    masters = [profile_master(p) for p in master_paths if p and os.path.exists(p)]
    txns = [profile_txn(p) for p in txn_paths if p and os.path.exists(p)]
    warnings: list[str] = []

    # 1. Link each transaction file to its master by customer overlap.
    for t in txns:
        best, best_score = None, 0.0
        for m in masters:
            score = max(_overlap(t["party_names"], m["customer_names"]),
                        _overlap(t["buyer_gstins"], m["customer_gstins"]))
            if score > best_score:
                best, best_score = m, score
        t["master"] = best["file"] if best else None
        t["match_pct"] = round(best_score * 100)
        if masters and best_score < match_threshold:
            warnings.append(
                f"{t['file']}: weak master match ({t['match_pct']}%) — "
                f"the correct branch master may be missing.")
        if len(t["branch_gstins"]) > 1:
            warnings.append(
                f"{t['file']}: mixes {len(t['branch_gstins'])} branch GSTINs "
                f"{list(t['branch_gstins'])} — split before filing.")

    # 2. Group by branch (the seller CMPGSTIN).
    branches: dict = defaultdict(
        lambda: {"transaction_files": [], "masters": set(),
                 "companies": set(), "vouchers": 0})
    for t in txns:
        key = t["branch_gstin"] or "(no CMPGSTIN)"
        b = branches[key]
        b["transaction_files"].append(t["file"])
        if t["master"]:
            b["masters"].add(t["master"])
        if t["company"]:
            b["companies"].add(t["company"])
        b["vouchers"] += t["voucher_count"]

    # 3. Masters that never matched any uploaded transactions.
    used = {t["master"] for t in txns if t["master"]}
    for m in masters:
        if m["file"] not in used:
            warnings.append(
                f"master '{m['file']}' ({m['company'] or 'unknown company'}) "
                f"is not matched to any uploaded transactions.")

    result = {
        "branches": {
            key: {
                "branch_gstin": key,
                "branch_no": branch_no(key),
                "companies": sorted(b["companies"]),
                "master": sorted(b["masters"]),
                "transaction_files": b["transaction_files"],
                "vouchers": b["vouchers"],
            }
            for key, b in branches.items()
        },
        "masters": [
            {"file": m["file"], "company": m["company"],
             "ledgers": m["ledger_count"]}
            for m in masters
        ],
        "warnings": warnings,
    }
    return result


def format_report(result: dict) -> str:
    """Human-readable summary for the launcher log / console."""
    lines = ["Branch tracking", "=" * 52]
    lines.append(f"Masters uploaded: {len(result['masters'])}")
    for m in result["masters"]:
        lines.append(f"   • {m['file']}  [{m['company'] or '?'}]  "
                     f"({m['ledgers']} ledgers)")
    lines.append(f"Branches detected: {len(result['branches'])}")
    for key, b in result["branches"].items():
        master = ", ".join(b["master"]) or "(no matching master)"
        lines.append(f"   ▸ Branch {b['branch_no']}  {key}")
        lines.append(f"       master : {master}")
        lines.append(f"       files  : {', '.join(b['transaction_files'])}")
        lines.append(f"       vouchers: {b['vouchers']}")
    if result["warnings"]:
        lines.append("Warnings:")
        for w in result["warnings"]:
            lines.append(f"   ! {w}")
    else:
        lines.append("No warnings — every branch has a matching master.")
    return "\n".join(lines)


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    if not argv:
        print("usage: branch_tracker.py --masters M.xml[,M2.xml] "
              "--txns S.xml[,C.xml]  [--json]")
        return 2
    masters, txns, want_json = [], [], False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--masters":
            i += 1
            masters = [p for p in argv[i].split(",") if p]
        elif a == "--txns":
            i += 1
            txns = [p for p in argv[i].split(",") if p]
        elif a == "--json":
            want_json = True
        i += 1
    result = track(masters, txns)
    if want_json:
        # sets are already converted to lists in track(); safe to dump
        print(json.dumps(result, indent=2))
    else:
        print(format_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
