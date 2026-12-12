import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
EVAL_DIR = CODE_DIR / "evaluation"
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

from main import evaluate_case, generate_usage_report  # noqa: E402


def _base_request():
    return {
        "case_id": "case_x",
        "campaign_id": "campaign_03",
        "as_of": "2026-06-05",
        "budget_usd": "100.0",
    }


def _base_evidence(meets_limit, sec_status="confirmed"):
    return {
        "case_id": "case_x",
        "campaign_brief": {"campaign_id": "campaign_03", "content": "Brief"},
        "ab_tests": [],
        "video_segment_metrics": [],
        "campaign_pairs": [
            {
                "ad_id": "ad_1",
                "scope_id": "scope_1",
                "ad_source": "campaign",
                "eligible": True,
                "effective_spend_cap_usd": 100.0,
                "primary": {"name": "cost_per_outcome", "value": 5.0, "unit": "USD", "status": "confirmed"},
                "secondary": {
                    "name": "uninstall_rate",
                    "value": 12.0 if meets_limit is False else (None if sec_status == "pending" else 4.0),
                    "unit": "percent",
                    "status": sec_status,
                    "operator": "<=",
                    "limit": 10.0,
                    "meets_limit": meets_limit,
                },
            }
        ],
        "peer_pairs": [],
    }


def _base_output(alloc_usd: float, meets_limit, sec_status="confirmed"):
    return {
        "case_id": "case_x",
        "allocations_json": json.dumps([{"ad_variant_id": "ad_1", "scope": {"scope_id": "scope_1"}, "allocation_usd": alloc_usd}]),
        "unallocated_budget_usd": str(100.0 - alloc_usd),
        "decision_metrics_json": json.dumps(
            [
                {
                    "ad_variant_id": "ad_1",
                    "scope": {"scope_id": "scope_1"},
                    "primary": {"name": "cost_per_outcome", "value": 5.0, "unit": "USD", "status": "confirmed"},
                    "secondary": {
                        "name": "uninstall_rate",
                        "value": None if sec_status == "pending" else 4.0,
                        "unit": "percent",
                        "status": sec_status,
                        "operator": "<=",
                        "limit": 10.0,
                        "meets_limit": meets_limit,
                    },
                }
            ]
        ),
        "creative_recommendations_json": "[]",
        "comparisons_json": "[]",
        "evidence_refs_json": json.dumps([{"source_id": "case_x", "detail": "Budget $100"}]),
        "rationale": "Test rationale.",
    }


def test_evaluator_catches_failing_secondary_limit_allocation():
    res = evaluate_case(_base_request(), _base_output(50.0, False), _base_evidence(False), trace_data={"ok": True})
    assert res["verdict"] == "FAIL"
    assert res["decision"] == "FAIL"
    assert "failing secondary limit" in res["reason"]


def test_evaluator_catches_pending_secondary_limit_allocation():
    res = evaluate_case(
        _base_request(),
        _base_output(50.0, None, sec_status="pending"),
        _base_evidence(None, sec_status="pending"),
        trace_data={"ok": True},
    )
    assert res["verdict"] == "FAIL"
    assert res["decision"] == "FAIL"
    assert "pending/unconfirmed secondary limit" in res["reason"]


def test_evaluator_passes_valid_case_and_usage_report(tmp_path: Path):
    res = evaluate_case(_base_request(), _base_output(50.0, True), _base_evidence(True), trace_data={"ok": True})
    assert res["verdict"] == "PASS"

    log_path = tmp_path / "token_usage.jsonl"
    log_path.write_text(
        json.dumps({"provider": "google", "model": "gemini-3.5-flash-lite", "input_tokens": 100, "output_tokens": 50, "cache_hit": False, "estimated_cost_usd": 0.0001}) + "\n",
        encoding="utf-8",
    )
    md_path = tmp_path / "usage_report.md"
    content = generate_usage_report(log_path, 1, md_path)
    assert "gemini-3.5-flash-lite" in content
    assert "$0.000100" in content
