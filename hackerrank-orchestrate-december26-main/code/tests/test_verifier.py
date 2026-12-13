import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from verifier import verify_and_repair_plan  # noqa: E402


def _mock_evidence():
    return {
        "case_id": "case_test",
        "as_of": "2026-06-05",
        "budget_usd": 100.0,
        "secondary_operator": "<=",
        "campaign_pairs": [
            {
                "ad_id": "ad_1",
                "scope_id": "scope_1",
                "ad_source": "campaign",
                "eligible": True,
                "effective_spend_cap_usd": 60.0,
                "spend_usd": 50.0,
                "qualifying_outcomes": 10,
                "primary": {"name": "cost_per_outcome", "value": 5.0, "unit": "USD", "status": "confirmed"},
                "secondary": {
                    "name": "uninstall_rate",
                    "value": 4.0,
                    "unit": "percent",
                    "status": "confirmed",
                    "operator": "<=",
                    "limit": 10.0,
                    "meets_limit": True,
                },
            },
            {
                "ad_id": "ad_2",
                "scope_id": "scope_2",
                "ad_source": "campaign",
                "eligible": False,
                "effective_spend_cap_usd": 0.0,
                "spend_usd": 40.0,
                "qualifying_outcomes": 8,
                "primary": {"name": "cost_per_outcome", "value": 5.0, "unit": "USD", "status": "confirmed"},
                "secondary": {
                    "name": "uninstall_rate",
                    "value": 3.0,
                    "unit": "percent",
                    "status": "confirmed",
                    "operator": "<=",
                    "limit": 10.0,
                    "meets_limit": True,
                },
            },
        ],
    }


def test_verifier_drops_ineligible_peer_and_clamps_cap():
    ev = _mock_evidence()
    raw = {
        "allocations_json": [
            {"ad_variant_id": "ad_1", "scope": {"scope_id": "scope_1"}, "allocation_usd": 80},
            {"ad_variant_id": "ad_2", "scope": {"scope_id": "scope_2"}, "allocation_usd": 20},
            {"ad_variant_id": "ad_peer", "scope": {"scope_id": "scope_1"}, "allocation_usd": 10},
        ],
        "unallocated_budget_usd": 0,
        "decision_metrics_json": [
            {
                "ad_variant_id": "ad_1",
                "scope": {"scope_id": "scope_1"},
                "primary": {"name": "cost_per_outcome", "value": 5.0, "unit": "USD", "status": "confirmed"},
                "secondary": {
                    "name": "uninstall_rate",
                    "value": 4.0,
                    "unit": "percent",
                    "status": "confirmed",
                    "operator": "<=",
                    "limit": 10.0,
                    "meets_limit": "true",
                },
            }
        ],
        "creative_recommendations_json": "[]",
        "comparisons_json": [
            {"status": "proposed", "comparison_id": "bad_id", "arms": ["a", "b"], "varied": ["x"], "held_fixed": ["y"]}
        ],
        "evidence_refs_json": [{"source_id": "case_test", "detail": "test"}],
        "rationale": "Test rationale.",
    }

    plan, report = verify_and_repair_plan(raw, ev)
    assert len(plan["allocations_json"]) == 1
    assert plan["allocations_json"][0]["allocation_usd"] == 60
    assert plan["unallocated_budget_usd"] == 40
    assert plan["decision_metrics_json"][0]["secondary"]["meets_limit"] is True
    assert plan["creative_recommendations_json"] == []
    assert plan["comparisons_json"][0]["comparison_id"] is None
    assert "decision_rule" in plan["comparisons_json"][0]
    assert report["valid"] is False
    assert len(report["errors"]) >= 2
    assert len(report["repairs"]) >= 2


def test_verifier_passes_clean_plan_and_reconciles_budget():
    ev = _mock_evidence()
    raw = {
        "allocations_json": [
            {"ad_variant_id": "ad_1", "scope": {"scope_id": "scope_1"}, "allocation_usd": 60},
        ],
        "unallocated_budget_usd": 40,
        "decision_metrics_json": [],
        "creative_recommendations_json": [],
        "comparisons_json": [],
        "evidence_refs_json": [{"source_id": "case_test", "detail": "Budget $100"}],
        "rationale": "Allocated $60 to ad_1 in scope_1 up to cap; left $40 unallocated.",
    }
    plan, report = verify_and_repair_plan(raw, ev)
    assert report["valid"] is True
    assert plan["unallocated_budget_usd"] == 40
    assert len(plan["decision_metrics_json"]) == 2


def test_verifier_drops_fabricated_analyzed_comparison_id():
    ev = _mock_evidence()
    ev["ab_tests"] = [{"comparison_id": "ab-test_01"}]
    raw = {
        "allocations_json": [{"ad_variant_id": "ad_1", "scope": {"scope_id": "scope_1"}, "allocation_usd": 60}],
        "unallocated_budget_usd": 40,
        "decision_metrics_json": [],
        "creative_recommendations_json": [],
        "comparisons_json": [
            {
                "status": "analyzed",
                "comparison_id": "fabricated_comp_id",
                "arms": ["a", "b"],
                "varied": ["x"],
                "held_fixed": ["y"],
                "finding": "Fabricated finding.",
            },
            {
                "status": "analyzed",
                "comparison_id": "ab-test_01",
                "arms": ["arm_01", "arm_02"],
                "varied": ["x"],
                "held_fixed": ["y"],
                "finding": "Valid finding.",
            },
        ],
        "evidence_refs_json": [{"source_id": "case_test", "detail": "Budget $100"}],
        "rationale": "Allocated $60 to ad_1.",
    }
    plan, report = verify_and_repair_plan(raw, ev)
    assert len(plan["comparisons_json"]) == 1
    assert plan["comparisons_json"][0]["comparison_id"] == "ab-test_01"
    assert any("fabricated_comp_id" in r for r in report["repairs"])
