import csv
import json
import sys
from pathlib import Path

import pytest

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CODE_DIR.parent
DATASET_DIR = REPO_ROOT / "dataset"

if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from evidence import retrieve_case_evidence  # noqa: E402


def _load_sample_data():
    with open(DATASET_DIR / "sample_marketing_requests.csv", encoding="utf-8") as f:
        reqs = {r["case_id"]: r for r in csv.DictReader(f)}
    with open(DATASET_DIR / "sample_output.csv", encoding="utf-8") as f:
        outs = {r["case_id"]: r for r in csv.DictReader(f)}
    return reqs, outs


@pytest.mark.parametrize("case_id", ["case_01", "case_02", "case_03", "case_04", "case_05"])
def test_evidence_matches_sample_output_cases_01_to_05(case_id: str):
    reqs, outs = _load_sample_data()
    req = reqs[case_id]
    expected_metrics = json.loads(outs[case_id]["decision_metrics_json"])

    ev = retrieve_case_evidence(req, dataset_dir=DATASET_DIR)

    # Verify JSON-serializability & brief loading
    json.dumps(ev)
    assert ev["case_id"] == case_id
    assert ev["campaign_id"] == req["campaign_id"]
    assert ev["campaign_brief"] is not None
    assert req["campaign_id"] in ev["campaign_brief"]["content"]

    # Index computed pairs by (ad_id, scope_id)
    all_pairs = ev["campaign_pairs"] + ev["peer_pairs"]
    pair_map = {(p["ad_id"], p["scope_id"]): p for p in all_pairs}

    # Verify every (ad_variant_id, scope_id) in sample_output decision_metrics_json
    for exp in expected_metrics:
        ad_id = exp["ad_variant_id"]
        scope_id = exp["scope"]["scope_id"]
        assert (ad_id, scope_id) in pair_map, f"{case_id}: missing pair {(ad_id, scope_id)}"
        got = pair_map[(ad_id, scope_id)]

        # Primary metric check
        exp_p = exp["primary"]
        got_p = got["primary"]
        assert got_p["name"] == exp_p["name"]
        assert got_p["status"] == exp_p["status"]
        if exp_p["value"] is None:
            assert got_p["value"] is None
        else:
            assert got_p["value"] == pytest.approx(exp_p["value"], abs=0.02)

        # Secondary metric check
        exp_s = exp["secondary"]
        got_s = got["secondary"]
        assert got_s["name"] == exp_s["name"]
        assert got_s["status"] == exp_s["status"]
        assert got_s["meets_limit"] == exp_s["meets_limit"]
        if exp_s["value"] is None:
            assert got_s["value"] is None
        else:
            assert got_s["value"] == pytest.approx(exp_s["value"], abs=0.02)

        # Source IDs preserved
        assert len(got["delivery_ids"]) >= 1

    # Verify cutoff compliance on all attached ab_tests & video_segment_metrics
    as_of = req["as_of"]
    for ab in ev["ab_tests"]:
        assert ab["reported_on"] <= as_of
    for vid in ev["video_segment_metrics"]:
        assert vid["reported_on"] <= as_of


def test_case_01_ab_tests_and_video_segments_and_caps():
    reqs, _ = _load_sample_data()
    ev = retrieve_case_evidence(reqs["case_01"], dataset_dir=DATASET_DIR)

    comp_ids = {ab["comparison_id"] for ab in ev["ab_tests"]}
    assert "ab-test_01" in comp_ids
    assert len(ev["video_segment_metrics"]) > 0

    pair_map = {(p["ad_id"], p["scope_id"]): p for p in ev["campaign_pairs"]}
    assert pair_map[("ad_12", "scope_110")]["effective_spend_cap_usd"] == 55.0
    assert pair_map[("ad_13", "scope_29")]["effective_spend_cap_usd"] == 110.0
