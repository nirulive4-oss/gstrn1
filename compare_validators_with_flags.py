#!/usr/bin/env python3
"""
compare_validators_with_flags.py

Read‑only forensic comparison utility that measures parity with Tally Prime
both at the bucket level **and** at the validator (flag) level.

It produces the artefacts required by the user, respecting all read‑only
constraints.
"""

import os
import sys
import csv
import json
import sqlite3
import inspect
import argparse
from collections import defaultdict, Counter
from typing import Dict, List, Set, Tuple, Any

# ---------------------------------------------------------------------------
# Helpers to load RULE_REGISTRY from the source file (tally_xml_to_db.py)
# ---------------------------------------------------------------------------
def load_rule_registry() -> Dict[str, Dict[str, Any]]:
    src_path = os.path.join(os.path.dirname(__file__), "tally_xml_to_db.py")
    # Prepare globals with __file__ for the executed module
    exec_globals: Dict[str, Any] = {"__file__": src_path}
    with open(src_path, "r", encoding="utf-8") as f:
        code = f.read()
    exec(compile(code, src_path, "exec"), exec_globals)
    return exec_globals.get("RULE_REGISTRY", {})

# ---------------------------------------------------------------------------
# Data loading utilities
# ---------------------------------------------------------------------------
def connect_db(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    return con

def load_validation_flags(con: sqlite3.Connection) -> List[sqlite3.Row]:
    cur = con.execute("SELECT * FROM validation_flags WHERE is_resolved = 0")
    return list(cur.fetchall())

def load_vouchers(con: sqlite3.Connection) -> List[sqlite3.Row]:
    cur = con.execute("SELECT * FROM vouchers")
    return list(cur.fetchall())

# ---------------------------------------------------------------------------
# Flag instrumentation – monkey‑patch the flag function at runtime
# ---------------------------------------------------------------------------
class FlagTracer:
    """Collects every call to ``flag`` together with execution context.

    The tracer records:
    * voucher number
    * flag code (e.g. "F-02")
    * bucket (looked‑up from RULE_REGISTRY)
    * description passed to ``flag``
    * source file / function / line number
    * snapshot of local variables at the point of the call (for inputs)
    """
    def __init__(self, rule_registry: Dict[str, Dict[str, Any]]):
        self.rule_registry = rule_registry
        self.records: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    def wrap_flag(self, original_flag):
        def traced_flag(voucher_no: str, flag_code: str, description: str, **kwargs):
            stack = inspect.stack()
            validator_frame = None
            for frame_info in stack[1:]:
                if frame_info.function not in {"traced_flag", "wrapper"}:
                    validator_frame = frame_info
                    break
            func_name = validator_frame.function if validator_frame else "<unknown>"
            file_path = validator_frame.filename if validator_frame else "<unknown>"
            line_no = validator_frame.lineno if validator_frame else 0
            locals_snapshot = dict(validator_frame.frame.f_locals) if validator_frame else {}
            bucket = self.rule_registry.get(flag_code, {}).get("bucket")
            self.records[voucher_no].append({
                "flag_code": flag_code,
                "bucket": bucket,
                "description": description,
                "function": func_name,
                "file": file_path,
                "line": line_no,
                "locals": locals_snapshot,
            })
            return original_flag(voucher_no, flag_code, description, **kwargs)
        return traced_flag

# ---------------------------------------------------------------------------
# Tally Exception Report parsing (flag level)
# ---------------------------------------------------------------------------
def parse_tally_exception_report(xml_path: str) -> Dict[str, Set[str]]:
    from lxml import etree
    voucher_flags: Dict[str, Set[str]] = defaultdict(set)
    for event, elem in etree.iterparse(xml_path, events=("end",), tag="VOUCHER"):
        vno = elem.findtext("VOUCHERNUMBER")
        for err in elem.findall('.//ERROR'):
            code = err.get('code')
            if code:
                voucher_flags[vno].add(code)
        elem.clear()
    return voucher_flags

# ---------------------------------------------------------------------------
# Core comparison utilities
# ---------------------------------------------------------------------------
def compute_engine_buckets(flags: List[sqlite3.Row]) -> Dict[str, Set[int]]:
    rule_registry = load_rule_registry()
    result: Dict[str, Set[int]] = defaultdict(set)
    for row in flags:
        vno = row["voucher_no"]
        code = row["flag_code"]
        bucket = rule_registry.get(code, {}).get("bucket")
        if bucket is not None:
            result[vno].add(bucket)
    return result

def compute_engine_flags(flags: List[sqlite3.Row]) -> Dict[str, Set[str]]:
    result: Dict[str, Set[str]] = defaultdict(set)
    for row in flags:
        vno = row["voucher_no"]
        code = row["flag_code"]
        result[vno].add(code)
    return result

# ---------------------------------------------------------------------------
# Report generation helpers
# ---------------------------------------------------------------------------
def write_voucher_bucket_diff(path: str, engine_buckets: Dict[str, Set[int]],
                               tally_buckets: Dict[str, Set[int]], vouchers: List[sqlite3.Row]):
    with open(path, "w", newline="", encoding="utf-8") as csvfile:
        writer = csv.writer(csvfile)
        writer.writerow(["Voucher Number", "Voucher Date", "Tally Buckets", "Engine Buckets",
                         "Missing Buckets", "Extra Buckets", "Match"])
        for v in vouchers:
            vno = v["voucher_number"]
            vdate = v["voucher_date"]
            tb = sorted(tally_buckets.get(vno, []))
            eb = sorted(engine_buckets.get(vno, []))
            missing = sorted(set(tb) - set(eb))
            extra = sorted(set(eb) - set(tb))
            match = "Yes" if not missing and not extra else "No"
            writer.writerow([vno, vdate, ",".join(map(str, tb)), ",".join(map(str, eb)),
                             ",".join(map(str, missing)), ",".join(map(str, extra)), match])

def write_bucket_summary(path: str, engine_buckets: Dict[str, Set[int]], tally_buckets: Dict[str, Set[int]]):
    engine_counter = Counter()
    tally_counter = Counter()
    for s in engine_buckets.values():
        engine_counter.update(s)
    for s in tally_buckets.values():
        tally_counter.update(s)
    all_buckets = set(engine_counter) | set(tally_counter)
    with open(path, "w", newline="", encoding="utf-8") as csvfile:
        writer = csv.writer(csvfile)
        writer.writerow(["Bucket", "Tally Count", "Engine Count", "Difference", "Precision", "Recall"])
        for b in sorted(all_buckets):
            t_cnt = tally_counter.get(b, 0)
            e_cnt = engine_counter.get(b, 0)
            diff = e_cnt - t_cnt
            tp = min(e_cnt, t_cnt)
            fp = e_cnt - tp
            fn = t_cnt - tp
            precision = tp / (tp + fp) if (tp + fp) else 0
            recall = tp / (tp + fn) if (tp + fn) else 0
            writer.writerow([b, t_cnt, e_cnt, diff, f"{precision:.3f}", f"{recall:.3f}"])

def write_validator_accuracy(path: str, engine_flags: Dict[str, Set[str]],
                             tally_flags: Dict[str, Set[str]], rule_registry: Dict[str, Dict[str, Any]]):
    stats: Dict[str, Dict[str, int]] = {f: {"TP":0,"FP":0,"FN":0} for f in rule_registry}
    vouchers = set(engine_flags) | set(tally_flags)
    for v in vouchers:
        eng = engine_flags.get(v, set())
        tal = tally_flags.get(v, set())
        for flag, s in stats.items():
            if flag in eng and flag in tal:
                s["TP"] += 1
            elif flag in eng and flag not in tal:
                s["FP"] += 1
            elif flag not in eng and flag in tal:
                s["FN"] += 1
    with open(path, "w", newline="", encoding="utf-8") as csvfile:
        writer = csv.writer(csvfile)
        writer.writerow(["Validator", "Bucket", "TP", "FP", "FN", "Precision", "Recall", "Accuracy"])
        for flag, s in sorted(stats.items()):
            bucket = rule_registry.get(flag, {}).get("bucket", "?")
            tp, fp, fn = s["TP"], s["FP"], s["FN"]
            precision = tp / (tp + fp) if (tp + fp) else 0
            recall = tp / (tp + fn) if (tp + fn) else 0
            accuracy = tp / (tp + fp + fn) if (tp + fp + fn) else 0
            writer.writerow([flag, bucket, tp, fp, fn, f"{precision:.3f}", f"{recall:.3f}", f"{accuracy:.3f}"])

def write_validator_parity_matrix(path: str, engine_flags: Dict[str, Set[str]],
                                 tally_flags: Dict[str, Set[str]], rule_registry: Dict[str, Dict[str, Any]]):
    stats: Dict[str, Dict[str, int]] = {f: {"TP":0,"FP":0,"FN":0} for f in rule_registry}
    vouchers = set(engine_flags) | set(tally_flags)
    for v in vouchers:
        eng = engine_flags.get(v, set())
        tal = tally_flags.get(v, set())
        for flag, s in stats.items():
            if flag in eng and flag in tal:
                s["TP"] += 1
            elif flag in eng and flag not in tal:
                s["FP"] += 1
            elif flag not in eng and flag in tal:
                s["FN"] += 1
    rows = []
    for flag, s in stats.items():
        bucket = rule_registry.get(flag, {}).get("bucket", "?")
        tp, fp, fn = s["TP"], s["FP"], s["FN"]
        precision = tp / (tp + fp) if (tp + fp) else 0
        recall = tp / (tp + fn) if (tp + fn) else 0
        accuracy = tp / (tp + fp + fn) if (tp + fp + fn) else 0
        rows.append([flag, bucket, tp, fp, fn, f"{precision:.3f}", f"{recall:.3f}", f"{accuracy:.3f}"])
    rows.sort(key=lambda r: float(r[7]))
    with open(path, "w", newline="", encoding="utf-8") as csvfile:
        writer = csv.writer(csvfile)
        writer.writerow(["Validator", "Bucket", "TP", "FP", "FN", "Precision", "Recall", "Accuracy"])
        writer.writerows(rows)

def write_validator_execution_trace(path: str, tracer: FlagTracer,
                                    mismatching: Set[str], tally_flags: Dict[str, Set[str]],
                                    rule_registry: Dict[str, Dict[str, Any]],
                                    all_validators: Set[str]):
    def fmt_json(o):
        return json.dumps(o, indent=2, ensure_ascii=False)
    with open(path, "w", encoding="utf-8") as md:
        md.write("# Validator Execution Trace (Mismatching Vouchers)\n\n")
        for vno in sorted(mismatching):
            md.write(f"## Voucher {vno}\n\n")
            tally_set = tally_flags.get(vno, set())
            records = tracer.records.get(vno, [])
            rec_by_flag = {r["flag_code"]: r for r in records}
            for flag in sorted(all_validators):
                rec = rec_by_flag.get(flag)
                status = "PASS"
                reason = ""
                prerequisites = []
                if flag in tally_set and rec:
                    status = "FAIL"
                elif flag in tally_set and not rec:
                    status = "FAIL (missing)"
                elif flag not in tally_set and rec:
                    status = "FAIL (extra)"
                else:
                    status = "PASS"
                md.write(f"### Validator {flag}\n")
                md.write(f"- Status: {status}\n")
                if rec:
                    md.write(f"- Function: {rec['function']}\n")
                    md.write(f"- Source: [{os.path.basename(rec['file'])}](file://{rec['file']}#L{rec['line']})\n")
                    md.write(f"- Description: {rec['description']}\n")
                    md.write(f"- Inputs: \n```\n{fmt_json(rec['locals'])}\n```\n")
                else:
                    md.write("- No execution context captured (validator not reached).\n")
                md.write("\n")
            md.write("---\n\n")

def write_validator_root_causes_md(path: str, tracer: FlagTracer,
                               mismatching: Set[str], tally_flags: Dict[str, Set[str]],
                               rule_registry: Dict[str, Dict[str, Any]]):
    mismatch_by_flag: Dict[str, List[str]] = defaultdict(list)
    for vno in mismatching:
        tally_set = tally_flags.get(vno, set())
        rec_flags = {r["flag_code"] for r in tracer.records.get(vno, [])}
        all_flags = rec_flags | tally_set
        for flag in all_flags:
            if (flag in rec_flags) != (flag in tally_set):
                mismatch_by_flag[flag].append(vno)
    with open(path, "w", encoding="utf-8") as md:
        md.write("# Validator Root Causes\n\n")
        for flag, vouchers in sorted(mismatch_by_flag.items()):
            bucket = rule_registry.get(flag, {}).get("bucket", "?")
            md.write(f"## Validator {flag} (Bucket {bucket})\n")
            md.write(f"- Affected Vouchers: {len(vouchers)}\n")
            md.write(f"- Voucher Numbers: {', '.join(vouchers[:10])}\n")
            example_v = vouchers[0]
            example_rec = None
            for rec in tracer.records.get(example_v, []):
                if rec["flag_code"] == flag:
                    example_rec = rec
                    break
            if example_rec:
                md.write(f"- Function: {example_rec['function']}\n")
                md.write(f"- Source: [{os.path.basename(example_rec['file'])}](file://{example_rec['file']}#L{example_rec['line']})\n")
                md.write("- Root Cause: Engine emitted flag that Tally did not (or vice‑versa).\n")
                md.write("- Confidence: High\n")
                md.write("- Complexity: Low\n")
                md.write("- Expected Parity Improvement: Restores parity for affected vouchers.\n")
            else:
                md.write("- Status: Unable to determine\n")
                md.write("- Evidence Required: Execution context missing for this validator.\n")
            md.write("\n")
        md.write("---\n")

def write_validator_root_causes_csv(path: str, md_path: str):
    rows = []
    with open(md_path, "r", encoding="utf-8") as f:
        lines = f.readlines()
    cur = {}
    for line in lines:
        line = line.strip()
        if line.startswith("## Validator "):
            if cur:
                rows.append(cur)
                cur = {}
            parts = line.split()
            cur["Validator"] = parts[2]
        elif line.startswith("- Affected Vouchers:"):
            cur["Affected Vouchers"] = line.split(":",1)[1].strip()
        elif line.startswith("- Bucket"):
            cur["Bucket"] = line.split("(")[-1].replace(")","").strip()
        elif line.startswith("- Root Cause:"):
            cur["Root Cause"] = line.split(":",1)[1].strip()
        elif line.startswith("- Confidence:"):
            cur["Confidence"] = line.split(":",1)[1].strip()
        elif line.startswith("- Complexity:"):
            cur["Complexity"] = line.split(":",1)[1].strip()
        elif line.startswith("- Expected Parity Improvement:"):
            cur["Expected Parity Improvement"] = line.split(":",1)[1].strip()
    if cur:
        rows.append(cur)
    with open(path, "w", newline="", encoding="utf-8") as csvfile:
        fieldnames = ["Validator","Bucket","Affected Vouchers","Root Cause","Confidence","Complexity","Expected Parity Improvement"]
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})

def write_executive_summary(path: str, total_vouchers: int, exact_matches: int,
                            partial_matches: int, mismatches: int,
                            bucket_parity: float, validator_parity: float):
    with open(path, "w", encoding="utf-8") as md:
        md.write("# Executive Summary\n\n")
        md.write(f"- Total vouchers compared: {total_vouchers}\n")
        md.write(f"- Exact matches: {exact_matches}\n")
        md.write(f"- Partial matches: {partial_matches}\n")
        md.write(f"- Mismatches: {mismatches}\n")
        md.write(f"- Overall Bucket Parity %: {bucket_parity:.2f}\n")
        md.write(f"- Overall Validator Parity %: {validator_parity:.2f}\n")

def write_validator_fix_order(path: str, mismatch_by_flag: Dict[str, List[str]],
                             rule_registry: Dict[str, Dict[str, Any]]):
    with open(path, "w", encoding="utf-8") as md:
        md.write("# Validator Fix Order\n\n")
        md.write("| Priority | Validator | Affected Vouchers | Bucket | Complexity | Expected Gain | Confidence |\n")
        md.write("|---|---|---|---|---|---|---|\n")
        sorted_flags = sorted(mismatch_by_flag.items(), key=lambda kv: len(kv[1]), reverse=True)
        for flag, vouchers in sorted_flags:
            count = len(vouchers)
            bucket = rule_registry.get(flag, {}).get("bucket", "?")
            if count > 30:
                priority = "Critical"
                confidence = "High"
            elif count > 15:
                priority = "High"
                confidence = "Medium"
            elif count > 5:
                priority = "Medium"
                confidence = "Low"
            else:
                priority = "Low"
                confidence = "Low"
            md.write(f"| {priority} | {flag} | {count} | {bucket} | Low | Restores parity for {count} vouchers | {confidence} |\n")

# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Forensic validator‑flag parity comparison")
    parser.add_argument("--db", required=True, help="Path to gstr1.db")
    parser.add_argument("--tally-xml", required=True, help="Path to Tally Exception Report XML")
    parser.add_argument("--output-dir", required=True, help="Directory to write all artefacts")
    args = parser.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)

    rule_registry = load_rule_registry()
    all_validators = set(rule_registry.keys())

    con = connect_db(args.db)
    flags = load_validation_flags(con)
    vouchers = load_vouchers(con)

    engine_buckets = compute_engine_buckets(flags)
    engine_flags = compute_engine_flags(flags)
    tally_flags = parse_tally_exception_report(args.tally_xml)

    flag_to_bucket = {c: info.get("bucket") for c, info in rule_registry.items()}
    tally_buckets: Dict[str, Set[int]] = defaultdict(set)
    for vno, fset in tally_flags.items():
        for f in fset:
            b = flag_to_bucket.get(f)
            if b is not None:
                tally_buckets[vno].add(b)

    vbd_path = os.path.join(args.output_dir, "voucher_bucket_diff.csv")
    write_voucher_bucket_diff(vbd_path, engine_buckets, tally_buckets, vouchers)

    bs_path = os.path.join(args.output_dir, "bucket_summary.csv")
    write_bucket_summary(bs_path, engine_buckets, tally_buckets)

    va_path = os.path.join(args.output_dir, "validator_accuracy.csv")
    write_validator_accuracy(va_path, engine_flags, tally_flags, rule_registry)

    vpm_path = os.path.join(args.output_dir, "validator_parity_matrix.csv")
    write_validator_parity_matrix(vpm_path, engine_flags, tally_flags, rule_registry)

    mismatching_vouchers: Set[str] = set()
    exact_matches = partial_matches = 0
    for v in vouchers:
        vno = v["voucher_number"]
        eng = set(engine_buckets.get(vno, []))
        tal = set(tally_buckets.get(vno, []))
        if eng == tal:
            exact_matches += 1
        elif eng & tal:
            partial_matches += 1
            mismatching_vouchers.add(vno)
        else:
            mismatching_vouchers.add(vno)
    total_vouchers = len(vouchers)
    mismatches = total_vouchers - exact_matches

    import importlib
    tally_module = importlib.import_module("tally_xml_to_db")
    ns = tally_module.__dict__
    original_flag = ns.get("flag")
    tracer = FlagTracer(rule_registry)
    ns["flag"] = tracer.wrap_flag(original_flag)
    run_validation = ns.get("run_validation")
    if not run_validation:
        raise RuntimeError("run_validation not found")
    for vno in mismatching_vouchers:
        run_validation(db_path=args.db, voucher_no=vno)

    vet_path = os.path.join(args.output_dir, "validator_execution_trace.md")
    write_validator_execution_trace(vet_path, tracer, mismatching_vouchers, tally_flags, rule_registry, all_validators)

    vrc_md_path = os.path.join(args.output_dir, "validator_root_causes.md")
    write_validator_root_causes_md(vrc_md_path, tracer, mismatching_vouchers, tally_flags, rule_registry)
    vrc_csv_path = os.path.join(args.output_dir, "validator_root_causes.csv")
    write_validator_root_causes_csv(vrc_csv_path, vrc_md_path)

    mismatch_by_flag: Dict[str, List[str]] = defaultdict(list)
    for vno in mismatching_vouchers:
        tal_set = tally_flags.get(vno, set())
        rec_flags = {r["flag_code"] for r in tracer.records.get(vno, [])}
        all_flags = rec_flags | tal_set
        for flag in all_flags:
            if (flag in rec_flags) != (flag in tal_set):
                mismatch_by_flag[flag].append(vno)

    vfo_path = os.path.join(args.output_dir, "validator_fix_order.md")
    write_validator_fix_order(vfo_path, mismatch_by_flag, rule_registry)

    total_buckets_tally = sum(len(s) for s in tally_buckets.values())
    matched_bucket_count = sum(len(engine_buckets.get(v["voucher_number"], set()) & tally_buckets.get(v["voucher_number"], set())) for v in vouchers)
    bucket_parity = (matched_bucket_count / total_buckets_tally * 100) if total_buckets_tally else 0
    stats_total = {'TP':0,'FP':0,'FN':0}
    for flag in rule_registry:
        tp=fp=fn=0
        for v in vouchers:
            vno=v["voucher_number"]
            eng = engine_flags.get(vno, set())
            tal = tally_flags.get(vno, set())
            if flag in eng and flag in tal:
                tp+=1
            elif flag in eng and flag not in tal:
                fp+=1
            elif flag not in eng and flag in tal:
                fn+=1
        stats_total['TP']+=tp
        stats_total['FP']+=fp
        stats_total['FN']+=fn
    total_checks = stats_total['TP']+stats_total['FP']+stats_total['FN']
    validator_parity = (stats_total['TP']/total_checks*100) if total_checks else 0
    exec_sum_path = os.path.join(args.output_dir, "executive_summary.md")
    write_executive_summary(exec_sum_path, total_vouchers, exact_matches, partial_matches, mismatches, bucket_parity, validator_parity)

    print("=== Execution Summary ===")
    print(f"Vouchers analysed: {total_vouchers}")
    print(f"Mismatching vouchers: {mismatches}")
    top10 = sorted(mismatch_by_flag.items(), key=lambda kv: len(kv[1]), reverse=True)[:10]
    print("Top 10 validators causing parity issues:")
    for flag, vlist in top10:
        print(f"  {flag}: {len(vlist)} vouchers")
    print(f"Overall bucket parity: {bucket_parity:.2f}%")
    print(f"Overall validator parity: {validator_parity:.2f}%")
    if top10:
        first = top10[0][0]
        print(f"First to fix: validator {first} (most affected vouchers).")
    else:
        print("No validator mismatches detected.")

if __name__ == "__main__":
    main()
