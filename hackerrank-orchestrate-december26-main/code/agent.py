"""LLM planning agent that turns deterministic evidence and creative notes into a campaign plan."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from llm_client import LLMClient


class ScopeRefSchema(BaseModel):
    scope_id: str


class AllocationSchema(BaseModel):
    ad_variant_id: str
    scope: ScopeRefSchema
    allocation_usd: float


class PrimaryMetricSchema(BaseModel):
    name: str
    value: float | None = None
    unit: str
    status: str


class SecondaryMetricSchema(BaseModel):
    name: str
    value: float | None = None
    unit: str
    status: str
    operator: str
    limit: float | None = None
    meets_limit: bool | None = None


class DecisionMetricSchema(BaseModel):
    ad_variant_id: str
    scope: ScopeRefSchema
    spend_usd: float | None = None
    qualifying_outcomes: int | None = None
    primary: PrimaryMetricSchema
    secondary: SecondaryMetricSchema


class CreativeRecSchema(BaseModel):
    ad_variant_id: str | None = None
    element: str
    reference: str | None = None
    proposed_change: str
    reason: str
    source_id: str


class ComparisonSchema(BaseModel):
    status: str
    comparison_id: str | None = None
    arms: list[str]
    varied: list[str]
    held_fixed: list[str]
    finding: str | None = None
    decision_rule: str | None = None
    estimated_cost_usd: float | None = None
    available_for_test_usd: float | None = None
    fits_budget: bool | None = None
    fits_deadline: bool | None = None


class EvidenceRefSchema(BaseModel):
    source_id: str
    detail: str


class CampaignPlanSchema(BaseModel):
    allocations_json: list[AllocationSchema]
    unallocated_budget_usd: float
    decision_metrics_json: list[DecisionMetricSchema]
    creative_recommendations_json: list[CreativeRecSchema]
    comparisons_json: list[ComparisonSchema]
    evidence_refs_json: list[EvidenceRefSchema]
    rationale: str


def _ms_to_mmss(ms: int) -> str:
    sec = round(ms / 1000)
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _format_video_segments(video_segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    formatted = []
    for seg in video_segments:
        formatted.append(
            {
                "segment_report_id": seg["segment_report_id"],
                "delivery_id": seg["delivery_id"],
                "interval": f"{_ms_to_mmss(seg['segment_start_ms'])}–{_ms_to_mmss(seg['segment_end_ms'])}",
                "playbacks_at_start": seg["playbacks_at_start"],
                "playbacks_at_end": seg["playbacks_at_end"],
                "cta_clicks": seg["cta_clicks"],
                "reported_on": seg["reported_on"],
            }
        )
    return formatted


def _compact_pair(pair: dict[str, Any]) -> dict[str, Any]:
    s = pair["scope"]
    return {
        "scope_id": pair["scope_id"],
        "ad_id": pair["ad_id"],
        "ad_source": pair["ad_source"],
        "eligible": pair["eligible"],
        "effective_spend_cap_usd": pair["effective_spend_cap_usd"],
        "ad_limit_reason": pair["ad_limit"]["reason"] if pair.get("ad_limit") else None,
        "ad_limit_id": pair["ad_limit"]["limit_id"] if pair.get("ad_limit") else None,
        "location": f"{s.get('country', '')}/{s.get('region') or ''}".strip("/"),
        "audience": s.get("audience"),
        "platform": s.get("platform"),
        "channel": s.get("channel"),
        "language": s.get("language"),
        "spend_usd": pair["spend_usd"],
        "qualifying_outcomes": pair["qualifying_outcomes"],
        "primary": pair["primary"],
        "secondary": pair["secondary"],
        "delivery_ids": pair["delivery_ids"],
        "outcome_report_ids": pair["outcome_report_ids"],
        "secondary_report_ids": pair["secondary_report_ids"],
    }


def _compute_recommended_allocations(evidence: dict[str, Any]) -> tuple[list[dict[str, Any]], float]:
    """Deterministically compute best-per-scope allocations sized to effective_spend_cap_usd."""
    budget = float(evidence.get("budget_usd") or 0.0)
    objective = evidence["objective"]
    candidates = [
        p
        for p in evidence.get("campaign_pairs", [])
        if p.get("eligible")
        and p.get("ad_source") == "campaign"
        and p["primary"]["status"] == "confirmed"
        and p["primary"]["value"] is not None
        and p["secondary"]["status"] == "confirmed"
        and p["secondary"]["meets_limit"] is True
        and (p["effective_spend_cap_usd"] is None or p["effective_spend_cap_usd"] > 0)
    ]

    def _sort_key(p: dict[str, Any]) -> tuple[float, str, str]:
        val = float(p["primary"]["value"])
        return (val if objective == "cost_per_outcome" else -val, p["scope_id"], p["ad_id"])

    # Pick the single best confirmed, limit-passing ad per eligible scope
    best_by_scope: dict[str, dict[str, Any]] = {}
    for p in sorted(candidates, key=_sort_key):
        if p["scope_id"] not in best_by_scope:
            best_by_scope[p["scope_id"]] = p

    winners = sorted(best_by_scope.values(), key=_sort_key)
    allocs: list[dict[str, Any]] = []
    remaining = budget
    for p in winners:
        if remaining <= 0:
            break
        cap = p["effective_spend_cap_usd"]
        amt = remaining if cap is None else min(remaining, float(cap))
        if amt > 0:
            rounded_amt = round(amt, 2)
            allocs.append(
                {
                    "ad_variant_id": p["ad_id"],
                    "scope": {"scope_id": p["scope_id"]},
                    "allocation_usd": int(rounded_amt) if rounded_amt.is_integer() else rounded_amt,
                }
            )
            remaining = round(remaining - amt, 2)

    return allocs, round(remaining, 2)


def _build_dry_run_plan(request_row: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    """Deterministic fallback plan used only in --dry-run mode."""
    budget = float(evidence.get("budget_usd") or 0.0)
    objective = evidence["objective"]
    allocs, remaining = _compute_recommended_allocations(evidence)

    decision_metrics = [
        {
            "ad_variant_id": p["ad_id"],
            "scope": {"scope_id": p["scope_id"]},
            "spend_usd": p["spend_usd"],
            "qualifying_outcomes": p["qualifying_outcomes"],
            "primary": p["primary"],
            "secondary": p["secondary"],
        }
        for p in evidence.get("campaign_pairs", [])
    ]

    return {
        "allocations_json": allocs,
        "unallocated_budget_usd": round(remaining, 2),
        "decision_metrics_json": decision_metrics,
        "creative_recommendations_json": [],
        "comparisons_json": [],
        "evidence_refs_json": [
            {"source_id": evidence["case_id"], "detail": f"Budget ${budget}, cutoff {evidence['as_of']}."}
        ],
        "rationale": f"[dry-run] Allocated ${round(budget - remaining, 2)} of ${budget} based on {objective}.",
    }


def _build_agent_prompt(
    request_row: dict[str, Any],
    evidence: dict[str, Any],
    creative_notes: dict[str, dict[str, Any]],
) -> str:
    compact_evidence = {
        "case_id": evidence["case_id"],
        "campaign_id": evidence["campaign_id"],
        "as_of": evidence["as_of"],
        "decision_deadline": evidence["decision_deadline"],
        "budget_usd": evidence["budget_usd"],
        "objective": evidence["objective"],
        "success_event": evidence["success_event"],
        "outcome_value_usd": request_row.get("outcome_value_usd") or None,
        "incentive_cost_usd": request_row.get("incentive_cost_usd") or None,
        "secondary_metric": evidence["secondary_metric"],
        "secondary_operator": evidence["secondary_operator"],
        "secondary_limit_pct": evidence["secondary_limit_pct"],
        "question": request_row.get("question", ""),
        "campaign_brief": evidence["campaign_brief"]["content"] if evidence.get("campaign_brief") else "",
        "campaign_pairs": [_compact_pair(p) for p in evidence.get("campaign_pairs", [])],
        "recommended_allocations": _compute_recommended_allocations(evidence)[0],
        "peer_pairs": [_compact_pair(p) for p in evidence.get("peer_pairs", [])],
        "ab_tests": evidence.get("ab_tests", []),
        "video_segment_metrics": _format_video_segments(evidence.get("video_segment_metrics", [])),
        "creative_notes": creative_notes,
    }

    return f"""You are a senior marketing budget and creative strategist. Produce a verified campaign plan JSON object for this request.

CRITICAL RULES:
1. Return ONLY a single valid JSON object with exact keys:
   - "allocations_json": list of {{"ad_variant_id": str, "scope": {{"scope_id": str}}, "allocation_usd": number}}
   - "unallocated_budget_usd": number (must equal budget_usd - sum(allocation_usd))
   - "decision_metrics_json": list of {{"ad_variant_id": str, "scope": {{"scope_id": str}}, "spend_usd": number, "qualifying_outcomes": int|null, "primary": {{"name": str, "value": number|null, "unit": str, "status": str}}, "secondary": {{"name": str, "value": number|null, "unit": str, "status": str, "operator": str, "limit": number, "meets_limit": true|false|null}}}}
   - "creative_recommendations_json": list of {{"ad_variant_id": str|null, "element": str, "reference": str, "proposed_change": str, "reason": str, "source_id": str}} (empty list [] if no creative change is requested/needed)
   - "comparisons_json": list of analyzed or proposed A/B comparisons (empty list [] if none).
     * Analyzed: ONLY emit status="analyzed" when ab_tests in the evidence bundle is non-empty, using an exact recorded comparison_id from ab_tests. Never invent synthetic comparison_ids for ad-hoc scope or video-segment comparisons: {{"status": "analyzed", "comparison_id": str, "arms": [str], "varied": [str], "held_fixed": [str], "finding": str}}
     * Proposed: {{"status": "proposed", "comparison_id": null, "arms": [str], "varied": [str], "held_fixed": [str], "decision_rule": str}} (and if the question gives test prices/fees or a test result deadline, include "estimated_cost_usd", "available_for_test_usd", "fits_budget", and "fits_deadline" if applicable).
   - "evidence_refs_json": list of {{"source_id": str, "detail": str}} citing concrete IDs (case_id, scope_id, ad_id, limit_id, outcome_report_ids, secondary_report_ids, comparison_id, segment_report_id).
   - "rationale": concise 1-3 sentence explanation of the plan, secondary limit checks, and any pending/unallocated funds.

2. STRICT INVARIANTS:
   - NEVER confuse historical `spend_usd` with `allocation_usd`. `spend_usd` is past spend; size new allocations up to `min(remaining_budget, effective_spend_cap_usd)` (use `recommended_allocations` as the baseline unless the question explicitly requires a different split).
   - Only select eligible campaign placements that are `confirmed` and pass the secondary metric limit (`meets_limit == true`). Do NOT dump leftover budget onto inferior, pending, or unsupported ads just to reach $0 unallocated.
   - If one ad in an eligible scope is `confirmed` and passes the secondary limit while another variant is `pending`, fund the confirmed winner up to its cap.
   - NEVER fund peer ads (ad_source == "peer") or ineligible scopes (eligible == false) or exceed effective_spend_cap_usd.
   - NEVER subtract proposed A/B test costs from unallocated_budget_usd; unallocated_budget_usd is computed from rollout allocations alone.
   - Handle objectives properly:
     * cost_per_outcome: minimize USD per outcome.
     * max_confirmed_outcomes: maximize confirmed qualifying outcomes within budget/caps.
     * net_value: maximize net USD value (check question text for any per-ad contribution or fee overrides).
   - Anchor video timestamp citations in creative_recommendations_json to video_segment_metrics intervals (MM:SS–MM:SS) when present, citing the segment_report_id.
   - Keep secondary meets_limit strictly boolean true, false, or null (never strings). Keep primary/secondary values as numbers rounded to 2 decimals or null when pending/unavailable.

EVIDENCE BUNDLE:
{json.dumps(compact_evidence, ensure_ascii=False, indent=2)}
"""


def build_fallback_plan(request_row: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    """Deterministic fallback plan used for --dry-run or when LLM generation fails."""
    plan = _build_dry_run_plan(request_row, evidence)
    plan["rationale"] = plan["rationale"].replace("[dry-run]", "[fallback]")
    return plan


def generate_plan(
    request_row: dict[str, Any],
    evidence: dict[str, Any],
    creative_notes: dict[str, dict[str, Any]],
    *,
    llm_client: LLMClient,
    dry_run: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Generate raw campaign plan JSON via LLMClient (or deterministic stub in dry_run mode)."""
    prompt = _build_agent_prompt(request_row, evidence, creative_notes)
    dry_payload = _build_dry_run_plan(request_row, evidence) if dry_run else None
    raw_plan, usage = llm_client.generate_json(
        prompt,
        response_schema=CampaignPlanSchema,
        dry_run=dry_run,
        dry_run_payload=dry_payload,
        case_id=evidence["case_id"],
    )
    return raw_plan, usage
