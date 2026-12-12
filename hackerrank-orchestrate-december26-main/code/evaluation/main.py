"""Deterministic evaluator and token usage reporter for campaign plans."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
CODE_DIR = EVAL_DIR.parent
REPO_ROOT = CODE_DIR.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from evidence import DEFAULT_DATASET_DIR, retrieve_case_evidence  # noqa: E402


def evaluate_case(
    request_row: dict[str, Any],
    output_row: dict[str, Any],
    evidence: dict[str, Any],
    trace_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a single case across Evidence, Reasoning, and Decision dimensions."""
    case_id = str(request_row["case_id"])
    as_of = str(request_row["as_of"])
    budget_usd = float(request_row["budget_usd"])

    ev_issues: list[str] = []
    rs_issues: list[str] = []
    dc_issues: list[str] = []
    ev_warns: list[str] = []
    rs_warns: list[str] = []
    dc_warns: list[str] = []

    # --- 1. Evidence ---
    if evidence.get("campaign_brief") is None:
        ev_issues.append("Missing campaign brief")
    for ab in evidence.get("ab_tests", []):
        if ab.get("reported_on", "") > as_of:
            ev_issues.append(f"AB test {ab.get('comparison_id')} reported after as_of")
    for vid in evidence.get("video_segment_metrics", []):
        if vid.get("reported_on", "") > as_of:
            ev_issues.append(f"Video segment {vid.get('segment_report_id')} reported after as_of")
    if trace_data is None:
        ev_warns.append("Missing per-case trace JSON")

    # --- Parse output JSON fields ---
    try:
        allocations = json.loads(output_row["allocations_json"])
        decision_metrics = json.loads(output_row["decision_metrics_json"])
        creative_recs = json.loads(output_row["creative_recommendations_json"])
        comparisons = json.loads(output_row["comparisons_json"])
        evidence_refs = json.loads(output_row["evidence_refs_json"])
        unallocated = float(output_row["unallocated_budget_usd"])
    except Exception as exc:
        return {
            "case_id": case_id,
            "verdict": "FAIL",
            "evidence": "FAIL",
            "reasoning": "FAIL",
            "decision": "FAIL",
            "reason": f"Invalid output JSON/numeric format: {exc}",
        }

    pair_map = {(p["ad_id"], p["scope_id"]): p for p in evidence.get("campaign_pairs", [])}
    all_pair_map = {(p["ad_id"], p["scope_id"]): p for p in evidence.get("campaign_pairs", []) + evidence.get("peer_pairs", [])}

    # --- 2. Reasoning ---
    for m in decision_metrics:
        ad_id = m.get("ad_variant_id")
        scope_id = (m.get("scope") or {}).get("scope_id")
        ref = all_pair_map.get((ad_id, scope_id))
        if ref is None:
            rs_warns.append(f"Metric pair {(ad_id, scope_id)} not in evidence")
            continue
        if m.get("primary", {}).get("status") != ref["primary"]["status"]:
            rs_issues.append(f"Primary status mismatch for {(ad_id, scope_id)}")
        if m.get("secondary", {}).get("status") != ref["secondary"]["status"]:
            rs_issues.append(f"Secondary status mismatch for {(ad_id, scope_id)}")
        if m.get("secondary", {}).get("meets_limit") != ref["secondary"]["meets_limit"]:
            rs_issues.append(f"Secondary meets_limit mismatch for {(ad_id, scope_id)}")

    valid_ab_ids = {ab["comparison_id"] for ab in evidence.get("ab_tests", [])}
    for comp in comparisons:
        if comp.get("status") == "analyzed":
            if comp.get("comparison_id") not in valid_ab_ids:
                rs_issues.append(f"Analyzed comparison {comp.get('comparison_id')} not in as_of evidence")
        elif comp.get("status") == "proposed":
            if comp.get("comparison_id") is not None or not comp.get("decision_rule"):
                rs_issues.append("Proposed comparison missing null comparison_id or decision_rule")

    if not evidence_refs:
        rs_warns.append("Empty evidence_refs_json")
    if not str(output_row.get("rationale", "")).strip():
        rs_issues.append("Empty rationale")

    # --- 3. Decision ---
    total_alloc = 0.0
    for alloc in allocations:
        ad_id = alloc.get("ad_variant_id")
        scope_id = (alloc.get("scope") or {}).get("scope_id")
        amt = float(alloc.get("allocation_usd", 0.0))
        total_alloc += amt

        pair = pair_map.get((ad_id, scope_id))
        if pair is None:
            dc_issues.append(f"Funded {ad_id}/{scope_id} not an eligible campaign pair")
            continue
        if not pair.get("eligible") or pair.get("ad_source") != "campaign":
            dc_issues.append(f"Funded ineligible or peer ad {ad_id}/{scope_id}")
        cap = pair.get("effective_spend_cap_usd")
        if cap is not None and amt > cap + 1e-6:
            dc_issues.append(f"Allocation ${amt} exceeds cap ${cap} for {ad_id}/{scope_id}")
        sec = pair.get("secondary", {})
        if sec.get("meets_limit") is False:
            dc_issues.append(f"Funded {ad_id}/{scope_id} despite failing secondary limit")
        elif sec.get("status") == "pending" and sec.get("meets_limit") is None:
            dc_issues.append(f"Funded {ad_id}/{scope_id} with pending/unconfirmed secondary limit")

    if unallocated < -1e-6 or abs((total_alloc + unallocated) - budget_usd) > 1e-4:
        dc_issues.append(f"Budget mismatch: alloc={total_alloc} + unalloc={unallocated} != {budget_usd}")

    ev_status = "FAIL" if ev_issues else ("WARN" if ev_warns else "PASS")
    rs_status = "FAIL" if rs_issues else ("WARN" if rs_warns else "PASS")
    dc_status = "FAIL" if dc_issues else ("WARN" if dc_warns else "PASS")

    if "FAIL" in (ev_status, rs_status, dc_status):
        verdict = "FAIL"
    elif "WARN" in (ev_status, rs_status, dc_status):
        verdict = "WARN"
    else:
        verdict = "PASS"

    all_notes = ev_issues + rs_issues + dc_issues + ev_warns + rs_warns + dc_warns
    reason = "; ".join(all_notes) if all_notes else "All evidence, reasoning, and decision checks passed."

    return {
        "case_id": case_id,
        "verdict": verdict,
        "evidence": ev_status,
        "reasoning": rs_status,
        "decision": dc_status,
        "reason": reason,
    }


def generate_usage_report(token_log_path: Path, num_requests: int, usage_md_path: Path) -> str:
    """Aggregate token_usage.jsonl into evaluation/usage_report.md."""
    by_model: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "cache_hits": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
    )

    if token_log_path.exists():
        for line in token_log_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            key = (str(rec.get("provider", "google")), str(rec.get("model", "unknown")))
            bucket = by_model[key]
            bucket["calls"] += 1
            if rec.get("cache_hit"):
                bucket["cache_hits"] += 1
            bucket["input_tokens"] += int(rec.get("input_tokens", 0))
            bucket["output_tokens"] += int(rec.get("output_tokens", 0))
            bucket["cost_usd"] += float(rec.get("estimated_cost_usd", 0.0))

    denom = max(1, num_requests)
    tot_calls = sum(b["calls"] for b in by_model.values())
    tot_in = sum(b["input_tokens"] for b in by_model.values())
    tot_out = sum(b["output_tokens"] for b in by_model.values())
    tot_tokens = tot_in + tot_out
    tot_cost = sum(b["cost_usd"] for b in by_model.values())

    lines = [
        "# Token Usage and Cost Report",
        "",
        f"- **Requests Evaluated:** {num_requests}",
        f"- **Total Model Calls:** {tot_calls}",
        f"- **Total Tokens:** {tot_tokens:,} (Input: {tot_in:,}, Output: {tot_out:,})",
        f"- **Average Tokens / Request:** {tot_tokens / denom:,.1f}",
        f"- **Estimated Total Cost (USD):** ${tot_cost:.6f}",
        f"- **Estimated Cost / Request (USD):** ${tot_cost / denom:.6f}",
        "",
        "## Per-Model Breakdown",
        "",
        "| Provider | Model | Calls | Cache Hits | Input Tokens | Output Tokens | Total Tokens | Avg Tokens/Req | Est. Cost (USD) | Est. Cost/Req (USD) |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for (provider, model), b in sorted(by_model.items()):
        m_tot = b["input_tokens"] + b["output_tokens"]
        lines.append(
            f"| {provider} | `{model}` | {b['calls']} | {b['cache_hits']} | "
            f"{b['input_tokens']:,} | {b['output_tokens']:,} | {m_tot:,} | "
            f"{m_tot / denom:,.1f} | ${b['cost_usd']:.6f} | ${b['cost_usd'] / denom:.6f} |"
        )

    lines.extend(
        [
            f"| **Total** | — | **{tot_calls}** | **{sum(b['cache_hits'] for b in by_model.values())}** | "
            f"**{tot_in:,}** | **{tot_out:,}** | **{tot_tokens:,}** | "
            f"**{tot_tokens / denom:,.1f}** | **${tot_cost:.6f}** | **${tot_cost / denom:.6f}** |",
            "",
        ]
    )

    content = "\n".join(lines)
    usage_md_path.parent.mkdir(parents=True, exist_ok=True)
    usage_md_path.write_text(content, encoding="utf-8")
    return content


def run_evaluation(
    *,
    requests_csv: Path,
    output_csv: Path,
    traces_dir: Path,
    eval_md_path: Path,
    usage_md_path: Path,
    dataset_dir: Path = DEFAULT_DATASET_DIR,
) -> list[dict[str, Any]]:
    with open(requests_csv, encoding="utf-8", newline="") as f:
        req_map = {r["case_id"]: r for r in csv.DictReader(f)}
    with open(output_csv, encoding="utf-8", newline="") as f:
        out_rows = list(csv.DictReader(f))

    results: list[dict[str, Any]] = []
    for out_row in out_rows:
        cid = out_row["case_id"]
        req_row = req_map[cid]
        evidence = retrieve_case_evidence(req_row, dataset_dir=dataset_dir)
        trace_file = traces_dir / "cases" / f"{cid}.json"
        trace_data = json.loads(trace_file.read_text(encoding="utf-8")) if trace_file.exists() else None
        results.append(evaluate_case(req_row, out_row, evidence, trace_data))

    counts = {v: sum(1 for r in results if r["verdict"] == v) for v in ("PASS", "WARN", "FAIL")}
    md_lines = [
        "# Evaluation Report",
        "",
        "## Summary",
        "",
        "| Total Cases | PASS | WARN | FAIL |",
        "| ---: | ---: | ---: | ---: |",
        f"| {len(results)} | {counts['PASS']} | {counts['WARN']} | {counts['FAIL']} |",
        "",
        "## Per-Case Verdicts",
        "",
        "| Case ID | Verdict | Evidence | Reasoning | Decision | Notes |",
        "| :--- | :---: | :---: | :---: | :---: | :--- |",
    ]
    for r in results:
        notes = r["reason"].replace("|", "\\|")
        md_lines.append(
            f"| `{r['case_id']}` | **{r['verdict']}** | {r['evidence']} | {r['reasoning']} | {r['decision']} | {notes} |"
        )
    md_lines.append("")

    eval_md_path.parent.mkdir(parents=True, exist_ok=True)
    eval_md_path.write_text("\n".join(md_lines), encoding="utf-8")

    generate_usage_report(traces_dir / "token_usage.jsonl", len(out_rows), usage_md_path)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate generated campaign plans and report token usage.")
    parser.add_argument("--requests", type=Path, default=REPO_ROOT / "dataset" / "marketing_requests.csv")
    parser.add_argument("--output-csv", type=Path, default=REPO_ROOT / "output.csv")
    parser.add_argument("--traces-dir", type=Path, default=CODE_DIR / "traces")
    parser.add_argument("--eval-md", type=Path, default=EVAL_DIR / "evaluation.md")
    parser.add_argument("--usage-md", type=Path, default=EVAL_DIR / "usage_report.md")
    args = parser.parse_args()

    results = run_evaluation(
        requests_csv=args.requests,
        output_csv=args.output_csv,
        traces_dir=args.traces_dir,
        eval_md_path=args.eval_md,
        usage_md_path=args.usage_md,
    )
    passed = sum(1 for r in results if r["verdict"] == "PASS")
    warned = sum(1 for r in results if r["verdict"] == "WARN")
    failed = sum(1 for r in results if r["verdict"] == "FAIL")
    print(f"Evaluated {len(results)} cases: PASS={passed}, WARN={warned}, FAIL={failed}")


if __name__ == "__main__":
    main()
