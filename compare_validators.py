# compare_validators.py
"""Validator‑by‑Validator Behavioural Parity Audit

This script analyses the validation flags produced by our engine (stored in
`validation_flags` of `gstr1.db`) against the official Tally Prime GSTR‑1
Exception Report XML. It produces four artefacts:

1. **voucher_bucket_diff.csv** – voucher‑level bucket comparison.
2. **validator_accuracy.csv** – per‑validator statistics (TP, FP, FN, etc.).
3. **validator_parity_report.md** – executive summary, detailed tables,
   root‑cause analysis placeholders and a ranked implementation plan.
4. **recommended_fixes.md** – concise list of suggested fixes.

The script is *read‑only* – it does not modify any production code, the
`RULE_REGISTRY`, the database schema or the Flask APIs.
"""

import argparse
import csv
import json
import sqlite3
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

# Import the single source of truth for flag metadata
try:
    from tally_xml_to_db import RULE_REGISTRY
except ImportError as e:
    sys.stderr.write(f"Failed to import RULE_REGISTRY: {e}\n")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def load_validation_flags(db_path: Path):
    """Load unresolved validation flags from the SQLite database.

    Returns a dict mapping voucher_no -> set of (flag_code, bucket_number).
    """
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    # Expected columns: voucher_no, flag_code, bucket (numeric). Adjust if needed.
    cur.execute(
        "SELECT voucher_no, flag_code, bucket FROM validation_flags WHERE resolved = 0"
    )
    data = defaultdict(set)
    for voucher_no, flag_code, bucket in cur.fetchall():
        data[voucher_no].add((flag_code, bucket))
    conn.close()
    return data


def build_our_buckets_map(flag_data):
    """Convert flag_data (voucher -> set(flag, bucket)) into voucher -> set(bucket)."""
    return {v: {b for _, b in flags} for v, flags in flag_data.items()}


def parse_tally_exception_xml(xml_path: Path):
    """Parse the Tally Exception Report XML.

    Expected simplified structure (may need adjustments for real files):
    <ExceptionReport>
        <Voucher number="INV001" type="Sales" ...>
            <Bucket id="1" />
            <Bucket id="3" />
            ...
        </Voucher>
        ...
    </ExceptionReport>

    Returns a dict mapping voucher_no -> set(bucket_id).
    """
    tree = ET.parse(str(xml_path))
    root = tree.getroot()
    voucher_map = defaultdict(set)
    for voucher in root.iter("Voucher"):
        v_no = voucher.get("number") or voucher.get("voucher_no")
        if not v_no:
            continue
        for bucket in voucher.iter("Bucket"):
            b_id = bucket.get("id") or bucket.get("bucket")
            if b_id:
                try:
                    b_int = int(b_id)
                except ValueError:
                    continue
                voucher_map[v_no].add(b_int)
    return voucher_map


def bucket_to_possible_flags():
    """Create a mapping: bucket_number -> list of flag codes using RULE_REGISTRY."""
    mapping = defaultdict(list)
    for flag, meta in RULE_REGISTRY.items():
        bucket = meta.get("bucket")
        if bucket is not None:
            mapping[bucket].append(flag)
    return dict(mapping)


def compute_voucher_differences(our_map, tally_map):
    """Compare our buckets vs Tally buckets per voucher.

    Returns a list of dicts with keys:
        voucher, tally_buckets, our_buckets, missing, extra, match
    """
    all_vouchers = set(our_map) | set(tally_map)
    diffs = []
    for v in sorted(all_vouchers):
        ours = our_map.get(v, set())
        tally = tally_map.get(v, set())
        missing = tally - ours
        extra = ours - tally
        match = not missing and not extra
        diffs.append(
            {
                "voucher": v,
                "tally_buckets": sorted(tally),
                "our_buckets": sorted(ours),
                "missing": sorted(missing),
                "extra": sorted(extra),
                "match": match,
            }
        )
    return diffs


def write_voucher_comparison_csv(diffs, out_path: Path):
    headers = [
        "Voucher",
        "Tally Buckets",
        "Our Buckets",
        "Missing",
        "Extra",
        "Match",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for d in diffs:
            writer.writerow(
                [
                    d["voucher"],
                    ",".join(map(str, d["tally_buckets"])),
                    ",".join(map(str, d["our_buckets"])),
                    ",".join(map(str, d["missing"])),
                    ",".join(map(str, d["extra"])),
                    "TRUE" if d["match"] else "FALSE",
                ]
            )


def compute_validator_stats(
    flag_data, tally_map, bucket_flag_map
):
    """Compute per‑validator statistics.

    flag_data: voucher -> set((flag_code, bucket)) from our DB.
    tally_map: voucher -> set(bucket) from Tally XML.
    bucket_flag_map: bucket -> list(flag_code).

    Returns a dict: flag_code -> stats dict.
    """
    stats = defaultdict(lambda: {
        "our_triggers": 0,
        "tally_triggers": 0,
        "false_positives": 0,
        "false_negatives": 0,
    })

    # Build reverse map: flag -> bucket
    flag_to_bucket = {f: meta.get("bucket") for f, meta in RULE_REGISTRY.items()}

    all_vouchers = set(flag_data) | set(tally_map)
    for v in all_vouchers:
        our_flags = {f for f, _ in flag_data.get(v, set())}
        tally_buckets = tally_map.get(v, set())
        # Convert Tally buckets to possible flags
        tally_flags = set()
        for b in tally_buckets:
            tally_flags.update(bucket_flag_map.get(b, []))
        # Update counters
        for flag in our_flags:
            stats[flag]["our_triggers"] += 1
            if flag in tally_flags:
                stats[flag]["tally_triggers"] += 1
            else:
                stats[flag]["false_positives"] += 1
        for flag in tally_flags:
            # Count Tally triggers that we missed
            if flag not in our_flags:
                stats[flag]["tally_triggers"] += 1
                stats[flag]["false_negatives"] += 1
    # Compute accuracy percentage
    for flag, s in stats.items():
        tp = s["tally_triggers"] - s["false_negatives"]
        total = s["our_triggers"] + s["false_negatives"]
        accuracy = (tp / total * 100) if total else 100.0
        s["accuracy"] = round(accuracy, 2)
    return stats


def write_validator_accuracy_csv(stats, out_path: Path):
    headers = [
        "Flag",
        "Our Triggers",
        "Tally Triggers",
        "False Positives",
        "False Negatives",
        "Accuracy %",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for flag in sorted(stats):
            s = stats[flag]
            writer.writerow(
                [
                    flag,
                    s["our_triggers"],
                    s["tally_triggers"],
                    s["false_positives"],
                    s["false_negatives"],
                    s["accuracy"],
                ]
            )


def generate_md_report(
    diffs, stats, out_path: Path, total_vouchers: int, match_counts: dict
):
    """Create a comprehensive markdown report.

    match_counts: {'exact': int, 'partial': int, 'mismatch': int}
    """
    def bucket_list(buckets):
        return ", ".join(map(str, buckets)) if buckets else "‑"

    with out_path.open("w", encoding="utf-8") as md:
        md.write("# Validator Parity Audit Report\n\n")
        md.write("## Executive Summary\n\n")
        md.write(f"- Total vouchers examined: **{total_vouchers}**\n")
        md.write(f"- Exact matches (no differences): **{match_counts['exact']}**\n")
        md.write(f"- Partial matches (some bucket differences): **{match_counts['partial']}**\n")
        md.write(f"- Complete mismatches (all buckets differ): **{match_counts['mismatch']}**\n")
        accuracy_overall = (
            match_counts["exact"] / total_vouchers * 100 if total_vouchers else 100
        )
        md.write(f"- Overall voucher‑level accuracy: **{accuracy_overall:.2f}%**\n\n")

        md.write("## Voucher‑Level Bucket Comparison (sample)\n\n")
        md.write("| Voucher | Tally Buckets | Our Buckets | Missing | Extra | Match |\n")
        md.write("|---|---|---|---|---|---|\n")
        for d in diffs[:20]:  # first 20 rows as sample
            md.write(
                f"| {d['voucher']} | {bucket_list(d['tally_buckets'])} | {bucket_list(d['our_buckets'])} | {bucket_list(d['missing'])} | {bucket_list(d['extra'])} | {'✅' if d['match'] else '❌'} |\n"
            )
        md.write("\n*... (full data in `voucher_bucket_diff.csv`)\n\n")

        md.write("## Validator Accuracy Table\n\n")
        md.write(
            "| Flag | Our Triggers | Tally Triggers | False Positives | False Negatives | Accuracy % |\n"
        )
        md.write("|---|---|---|---|---|---|\n")
        for flag in sorted(stats):
            s = stats[flag]
            md.write(
                f"| {flag} | {s['our_triggers']} | {s['tally_triggers']} | {s['false_positives']} | {s['false_negatives']} | {s['accuracy']}% |\n"
            )
        md.write("\n")

        md.write("## Root‑Cause Analysis (place‑holder)\n\n")
        md.write(
            "> **NOTE:** Detailed analysis of each mismatch requires domain expertise. Below is a template that can be filled manually after reviewing the data.\n\n"
        )
        md.write(
            "| Flag | Current Logic (summary) | Tally Behaviour (summary) | Difference | Source Code Location | Recommended Fix |\n"
        )
        md.write("|---|---|---|---|---|---|\n")
        for flag in sorted(stats):
            if stats[flag]["accuracy"] < 100:
                md.write(
                    f"| {flag} | *(review needed)* | *(review needed)* | *(review needed)* | tally_xml_to_db.py: line ? | *(review needed)* |\n"
                )
        md.write("\n")

        md.write("## Priority Ranking (template)\n\n")
        md.write(
            "| Priority | Flag | Affected Vouchers | Impact Description | Recommended Fix |\n"
        )
        md.write("|---|---|---|---|---|\n")
        # Simple heuristic: sort by false negatives + false positives descending
        ranked = sorted(
            stats.items(),
            key=lambda kv: kv[1]["false_positives"] + kv[1]["false_negatives"],
            reverse=True,
        )
        for flag, s in ranked:
            if s["accuracy"] == 100:
                continue
            impact = s["false_positives"] + s["false_negatives"]
            priority = "Critical" if impact > 20 else "High" if impact > 10 else "Medium" if impact > 5 else "Low"
            md.write(
                f"| {priority} | {flag} | {impact} | bucket/flag mismatches | *(review needed)* |\n"
            )
        md.write("\n")

        md.write("---\nGenerated by `compare_validators.py`.\n")


def main():
    parser = argparse.ArgumentParser(description="Validator parity audit against Tally.")
    parser.add_argument("--db", required=True, help="Path to gstr1 SQLite database.")
    parser.add_argument(
        "--tally_xml",
        required=True,
        help="Path to Tally GSTR‑1 Exception Report XML.",
    )
    parser.add_argument(
        "--output_dir",
        default=".",
        help="Directory where reports will be written.",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    tally_xml = Path(args.tally_xml)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Load data
    flag_data = load_validation_flags(db_path)
    our_buckets_map = build_our_buckets_map(flag_data)
    tally_buckets_map = parse_tally_exception_xml(tally_xml)
    bucket_flag_map = bucket_to_possible_flags()

    # Voucher level comparison
    diffs = compute_voucher_differences(our_buckets_map, tally_buckets_map)
    voucher_csv = out_dir / "voucher_bucket_diff.csv"
    write_voucher_comparison_csv(diffs, voucher_csv)

    # Summary statistics
    total_vouchers = len(diffs)
    exact = sum(1 for d in diffs if d["match"])
    partial = sum(1 for d in diffs if not d["match"] and (d["missing"] or d["extra"]))
    mismatch = total_vouchers - exact
    match_counts = {"exact": exact, "partial": partial, "mismatch": mismatch}

    # Validator statistics
    validator_stats = compute_validator_stats(flag_data, tally_buckets_map, bucket_flag_map)
    validator_csv = out_dir / "validator_accuracy.csv"
    write_validator_accuracy_csv(validator_stats, validator_csv)

    # Markdown report
    md_report = out_dir / "validator_parity_report.md"
    generate_md_report(diffs, validator_stats, md_report, total_vouchers, match_counts)

    # Placeholder for recommended fixes (can be generated from MD if needed)
    fixes_md = out_dir / "recommended_fixes.md"
    fixes_md.write_text(
        "# Recommended Fixes\n\n" +
        "This file should be populated after reviewing `validator_parity_report.md`.\n",
        encoding="utf-8",
    )

    print("Audit completed. Reports generated:")
    print(f"- {voucher_csv}")
    print(f"- {validator_csv}")
    print(f"- {md_report}")
    print(f"- {fixes_md}")

if __name__ == "__main__":
    main()
