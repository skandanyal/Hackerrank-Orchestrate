"""CLI entrypoint to generate and verify campaign plans into output.csv."""

from __future__ import annotations

import argparse
import csv
import json
import sys
import traceback
from pathlib import Path
from typing import Any

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from agent import build_fallback_plan, generate_plan  # noqa: E402
from creative_inspector import DEFAULT_CACHE_PATH, inspect_ads, load_cache  # noqa: E402
from evidence import DEFAULT_DATASET_DIR, retrieve_case_evidence  # noqa: E402
from llm_client import LLMClient  # noqa: E402
from verifier import verify_and_repair_plan  # noqa: E402

OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

JSON_COLUMNS = (
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
)


def _compact_json(val: Any) -> str:
    return json.dumps(val, separators=(",", ":"), ensure_ascii=False)


def run_pipeline(
    *,
    input_csv: Path,
    output_csv: Path,
    start: int = 0,
    end: int | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    resume: bool = False,
    rpm: float = 10.0,
    dataset_dir: Path = DEFAULT_DATASET_DIR,
    cache_path: Path | None = None,
    traces_dir: Path | None = None,
    failed_dir: Path = CODE_DIR / "traces" / "failed",
    inspect_missing_creatives: bool = True,
) -> list[dict[str, Any]]:
    if cache_path is None:
        cache_path = CODE_DIR / "cache" / ("creatives_dry_run.json" if dry_run else "creatives.json")
    if traces_dir is None:
        traces_dir = CODE_DIR / "traces" / ("dry_run_cases" if dry_run else "cases")

    with open(input_csv, encoding="utf-8", newline="") as f:
        all_requests = list(csv.DictReader(f))
    requests = all_requests[start:end]
    if limit is not None and limit > 0:
        requests = requests[:limit]

    llm_client = LLMClient(max_rpm=rpm)
    creatives_cache = load_cache(cache_path)
    traces_dir.mkdir(parents=True, exist_ok=True)
    failed_dir.mkdir(parents=True, exist_ok=True)
    output_csv.parent.mkdir(parents=True, exist_ok=True)

    verified_rows: list[dict[str, Any]] = []
    resumed_count = 0
    processed_count = 0
    fallback_cases: list[str] = []

    for req in requests:
        case_id = req["case_id"]
        trace_file = traces_dir / f"{case_id}.json"
        if resume and trace_file.exists():
            trace_data = json.loads(trace_file.read_text(encoding="utf-8"))
            if "verified_output" in trace_data:
                verified_rows.append(trace_data["verified_output"])
                resumed_count += 1
                continue

        evidence = retrieve_case_evidence(req, dataset_dir=dataset_dir)

        ad_ids = sorted(
            {p["ad_id"] for p in evidence.get("campaign_pairs", []) + evidence.get("peer_pairs", [])}
        )
        missing_ads = [aid for aid in ad_ids if aid not in creatives_cache]
        if missing_ads and inspect_missing_creatives:
            newly_inspected = inspect_ads(
                ad_ids=missing_ads,
                dataset_dir=dataset_dir,
                cache_path=cache_path,
                llm_client=llm_client,
                dry_run=dry_run,
            )
            creatives_cache.update(newly_inspected)

        case_creatives = {aid: creatives_cache[aid] for aid in ad_ids if aid in creatives_cache}

        used_fallback = False
        try:
            raw_plan, usage = generate_plan(
                req,
                evidence,
                case_creatives,
                llm_client=llm_client,
                dry_run=dry_run,
            )
        except Exception as exc:
            used_fallback = True
            fallback_cases.append(case_id)
            (failed_dir / f"{case_id}.txt").write_text(
                f"{type(exc).__name__}: {exc}\n\n{traceback.format_exc()}",
                encoding="utf-8",
            )
            print(f"WARNING: {case_id} fell back to deterministic plan ({type(exc).__name__}: {exc})", file=sys.stderr)
            raw_plan = build_fallback_plan(req, evidence)
            usage = {"model": "fallback", "input_tokens": 0, "output_tokens": 0, "cache_hit": False, "estimated_cost_usd": 0.0}

        verified_plan, verifier_report = verify_and_repair_plan(raw_plan, evidence)
        verified_rows.append(verified_plan)
        processed_count += 1

        trace_payload = {
            "case_id": case_id,
            "request": req,
            "evidence_summary": {
                "campaign_id": evidence["campaign_id"],
                "as_of": evidence["as_of"],
                "budget_usd": evidence["budget_usd"],
                "objective": evidence["objective"],
                "num_campaign_pairs": len(evidence["campaign_pairs"]),
                "num_peer_pairs": len(evidence["peer_pairs"]),
                "num_ab_tests": len(evidence["ab_tests"]),
                "num_video_segments": len(evidence["video_segment_metrics"]),
            },
            "creative_notes": case_creatives,
            "raw_output": raw_plan,
            "verified_output": verified_plan,
            "verifier_result": verifier_report,
            "used_fallback": used_fallback,
            "usage": usage,
        }
        trace_file.write_text(
            json.dumps(trace_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    print(
        f"Batch summary: total={len(verified_rows)}, processed={processed_count}, "
        f"resumed_skipped={resumed_count}, fallbacks={len(fallback_cases)} {fallback_cases}"
    )

    existing_by_id: dict[str, dict[str, Any]] = {}
    if output_csv.exists() and (start > 0 or end is not None):
        with open(output_csv, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                existing_by_id[r["case_id"]] = r

    new_by_id: dict[str, dict[str, Any]] = {}
    for plan in verified_rows:
        row_out = {
            "case_id": plan["case_id"],
            "unallocated_budget_usd": plan["unallocated_budget_usd"],
            "rationale": plan["rationale"],
        }
        for col in JSON_COLUMNS:
            row_out[col] = _compact_json(plan[col])
        new_by_id[plan["case_id"]] = row_out

    merged_rows: list[dict[str, Any]] = []
    for req in all_requests:
        cid = req["case_id"]
        if cid in new_by_id:
            merged_rows.append(new_by_id[cid])
        elif cid in existing_by_id:
            merged_rows.append(existing_by_id[cid])

    with open(output_csv, "w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(merged_rows)

    return verified_rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate verified campaign plans.")
    parser.add_argument("--input", type=Path, default=REPO_ROOT / "dataset" / "marketing_requests.csv")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / "output.csv")
    parser.add_argument("--start", type=int, default=0, help="0-based inclusive start row index (default 0).")
    parser.add_argument("--end", type=int, default=None, help="0-based exclusive end row index (default None = end of CSV).")
    parser.add_argument("--limit", type=int, default=None, help="Process only the first N requests after slicing.")
    parser.add_argument("--dry-run", action="store_true", help="Run without calling external model APIs.")
    parser.add_argument("--resume", action="store_true", help="Skip cases already saved in code/traces/cases/<case_id>.json.")
    parser.add_argument("--rpm", type=float, default=10.0, help="Max requests per minute for live API calls (default 10).")
    args = parser.parse_args()

    rows = run_pipeline(
        input_csv=args.input,
        output_csv=args.output,
        start=args.start,
        end=args.end,
        limit=args.limit,
        dry_run=args.dry_run,
        resume=args.resume,
        rpm=args.rpm,
    )
    print(f"Wrote {len(rows)} rows to {args.output}")


if __name__ == "__main__":
    main()
