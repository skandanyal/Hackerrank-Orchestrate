"""CLI entrypoint to generate and verify campaign plans into output.csv."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from agent import generate_plan  # noqa: E402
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
    limit: int | None = None,
    dry_run: bool = False,
    resume: bool = False,
    rpm: float = 10.0,
    dataset_dir: Path = DEFAULT_DATASET_DIR,
    cache_path: Path = DEFAULT_CACHE_PATH,
    traces_dir: Path = CODE_DIR / "traces" / "cases",
    inspect_missing_creatives: bool = True,
) -> list[dict[str, Any]]:
    with open(input_csv, encoding="utf-8", newline="") as f:
        requests = list(csv.DictReader(f))
    if limit is not None and limit > 0:
        requests = requests[:limit]

    llm_client = LLMClient(max_rpm=rpm)
    creatives_cache = load_cache(cache_path)
    traces_dir.mkdir(parents=True, exist_ok=True)
    output_csv.parent.mkdir(parents=True, exist_ok=True)

    verified_rows: list[dict[str, Any]] = []

    for req in requests:
        case_id = req["case_id"]
        trace_file = traces_dir / f"{case_id}.json"
        if resume and trace_file.exists():
            trace_data = json.loads(trace_file.read_text(encoding="utf-8"))
            if "verified_output" in trace_data:
                verified_rows.append(trace_data["verified_output"])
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

        raw_plan, usage = generate_plan(
            req,
            evidence,
            case_creatives,
            llm_client=llm_client,
            dry_run=dry_run,
        )
        verified_plan, verifier_report = verify_and_repair_plan(raw_plan, evidence)
        verified_rows.append(verified_plan)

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
            "usage": usage,
        }
        (traces_dir / f"{case_id}.json").write_text(
            json.dumps(trace_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    with open(output_csv, "w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for plan in verified_rows:
            row_out = {
                "case_id": plan["case_id"],
                "unallocated_budget_usd": plan["unallocated_budget_usd"],
                "rationale": plan["rationale"],
            }
            for col in JSON_COLUMNS:
                row_out[col] = _compact_json(plan[col])
            writer.writerow(row_out)

    return verified_rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate verified campaign plans.")
    parser.add_argument("--input", type=Path, default=REPO_ROOT / "dataset" / "marketing_requests.csv")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / "output.csv")
    parser.add_argument("--limit", type=int, default=None, help="Process only the first N requests.")
    parser.add_argument("--dry-run", action="store_true", help="Run without calling external model APIs.")
    parser.add_argument("--resume", action="store_true", help="Skip cases already saved in code/traces/cases/<case_id>.json.")
    parser.add_argument("--rpm", type=float, default=10.0, help="Max requests per minute for live API calls (default 10).")
    args = parser.parse_args()

    rows = run_pipeline(
        input_csv=args.input,
        output_csv=args.output,
        limit=args.limit,
        dry_run=args.dry_run,
        resume=args.resume,
        rpm=args.rpm,
    )
    print(f"Wrote {len(rows)} rows to {args.output}")


if __name__ == "__main__":
    main()
