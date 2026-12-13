"""Deterministic output contract validator and repairer for campaign plans."""

from __future__ import annotations

import json
from typing import Any

VALID_METRIC_STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}
JSON_ARRAY_FIELDS = (
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
)


def _ensure_list(val: Any, field: str, repairs: list[str], errors: list[str]) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                repairs.append(f"Parsed JSON string to list for {field}")
                return parsed
        except json.JSONDecodeError:
            pass
    errors.append(f"{field} was not a JSON array; defaulted to []")
    return []


def _normalize_bool_or_none(val: Any) -> bool | None:
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
        if low in {"null", "none", ""}:
            return None
    return None


def _clean_num(val: float) -> int | float:
    rounded = round(float(val), 2)
    return int(rounded) if rounded.is_integer() else rounded


def verify_and_repair_plan(
    raw_plan: dict[str, Any],
    evidence: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate and deterministically repair a campaign plan against evidence and contract rules."""
    repairs: list[str] = []
    errors: list[str] = []

    if isinstance(raw_plan, list) and len(raw_plan) == 1 and isinstance(raw_plan[0], dict):
        raw_plan = raw_plan[0]
        repairs.append("Unwrapped 1-element list raw_plan to dict")
    elif not isinstance(raw_plan, dict):
        errors.append(f"raw_plan was {type(raw_plan).__name__}, expected dict")
        raw_plan = {}

    case_id = str(evidence["case_id"])
    budget_usd = float(evidence["budget_usd"] or 0.0)

    plan: dict[str, Any] = {"case_id": case_id}
    for field in JSON_ARRAY_FIELDS:
        plan[field] = _ensure_list(raw_plan.get(field, []), field, repairs, errors)

    # Index eligible campaign pairs from deterministic evidence
    pair_by_key: dict[tuple[str, str], dict[str, Any]] = {
        (p["ad_id"], p["scope_id"]): p for p in evidence.get("campaign_pairs", [])
    }
    has_confirmed_passing = any(
        p.get("eligible")
        and p.get("ad_source") == "campaign"
        and p.get("secondary", {}).get("meets_limit") is True
        and (p.get("effective_spend_cap_usd") is None or p.get("effective_spend_cap_usd") > 0)
        for p in evidence.get("campaign_pairs", [])
    )

    # 1. Validate & repair allocations_json
    valid_allocs: list[dict[str, Any]] = []
    remaining_budget = budget_usd
    seen_pairs: set[tuple[str, str]] = set()

    for alloc in plan["allocations_json"]:
        if not isinstance(alloc, dict):
            errors.append(f"Dropped non-dict allocation entry: {alloc!r}")
            continue
        ad_id = alloc.get("ad_variant_id") or alloc.get("ad_id")
        scope_obj = alloc.get("scope")
        scope_id = scope_obj.get("scope_id") if isinstance(scope_obj, dict) else alloc.get("scope_id")
        if not ad_id or not scope_id:
            errors.append(f"Dropped allocation missing ad_variant_id or scope_id: {alloc!r}")
            continue

        key = (str(ad_id), str(scope_id))
        if key in seen_pairs:
            repairs.append(f"Deduplicated repeated allocation for {key}")
            continue

        pair = pair_by_key.get(key)
        if pair is None:
            errors.append(f"Dropped allocation {key}: not an eligible campaign pair for {case_id}")
            continue
        if not pair.get("eligible") or pair.get("ad_source") != "campaign":
            errors.append(f"Dropped allocation {key}: ineligible scope or non-campaign ad_source")
            continue

        # Enforce secondary limit if confirmed failing, or pending when confirmed passing alternatives exist
        sec = pair.get("secondary", {})
        if sec.get("meets_limit") is False:
            errors.append(f"Dropped allocation {key}: secondary metric failed limit")
            continue
        if sec.get("meets_limit") is None and has_confirmed_passing:
            repairs.append(f"Dropped allocation {key}: secondary metric pending/unavailable while confirmed passing options exist")
            continue

        try:
            amt = float(alloc.get("allocation_usd", 0.0))
        except (TypeError, ValueError):
            errors.append(f"Dropped allocation {key}: invalid allocation_usd")
            continue

        if amt <= 0:
            repairs.append(f"Dropped zero/negative allocation for {key}")
            continue

        cap = pair.get("effective_spend_cap_usd")
        if cap is not None and amt > cap:
            repairs.append(f"Clamped allocation {key} from {amt} to effective cap {cap}")
            amt = float(cap)

        if amt > remaining_budget:
            if remaining_budget <= 0:
                repairs.append(f"Dropped allocation {key}: budget exhausted")
                continue
            repairs.append(f"Clamped allocation {key} from {amt} to remaining budget {remaining_budget}")
            amt = remaining_budget

        if amt <= 0:
            continue

        seen_pairs.add(key)
        remaining_budget = round(remaining_budget - amt, 6)
        valid_allocs.append(
            {
                "ad_variant_id": str(ad_id),
                "scope": {"scope_id": str(scope_id)},
                "allocation_usd": _clean_num(amt),
            }
        )

    plan["allocations_json"] = valid_allocs
    total_allocated = sum(float(a["allocation_usd"]) for a in valid_allocs)
    plan["unallocated_budget_usd"] = _clean_num(max(0.0, budget_usd - total_allocated))

    # 2. Validate & repair decision_metrics_json
    valid_metrics: list[dict[str, Any]] = []
    for m in plan["decision_metrics_json"]:
        if not isinstance(m, dict):
            errors.append("Dropped non-dict entry in decision_metrics_json")
            continue
        ad_id = m.get("ad_variant_id")
        scope_obj = m.get("scope")
        scope_id = scope_obj.get("scope_id") if isinstance(scope_obj, dict) else None
        primary = m.get("primary")
        secondary = m.get("secondary")
        if not ad_id or not scope_id or not isinstance(primary, dict) or not isinstance(secondary, dict):
            errors.append(f"Dropped malformed decision_metrics entry: {m!r}")
            continue

        if primary.get("status") not in VALID_METRIC_STATUSES:
            errors.append(f"Repaired invalid primary status {primary.get('status')!r} -> 'unavailable'")
            primary["status"] = "unavailable"
        if secondary.get("status") not in VALID_METRIC_STATUSES:
            errors.append(f"Repaired invalid secondary status {secondary.get('status')!r} -> 'unavailable'")
            secondary["status"] = "unavailable"
        if secondary.get("operator") not in {"<=", ">="}:
            secondary["operator"] = evidence.get("secondary_operator", "<=")
            repairs.append("Restored missing/invalid secondary operator from request")

        normalized_meets = _normalize_bool_or_none(secondary.get("meets_limit"))
        if normalized_meets is not secondary.get("meets_limit"):
            repairs.append("Normalized secondary meets_limit to bool/None")
        secondary["meets_limit"] = normalized_meets

        # Deterministically sync primary/secondary values and statuses against evidence
        ev_pair = pair_by_key.get((str(ad_id), str(scope_id)))
        if ev_pair is not None:
            if primary.get("status") != ev_pair["primary"]["status"] or primary.get("value") != ev_pair["primary"]["value"]:
                m["primary"] = dict(ev_pair["primary"])
                repairs.append(f"Synced primary metric for {(ad_id, scope_id)} to deterministic evidence")
            if (
                secondary.get("status") != ev_pair["secondary"]["status"]
                or secondary.get("value") != ev_pair["secondary"]["value"]
                or secondary.get("meets_limit") != ev_pair["secondary"]["meets_limit"]
            ):
                m["secondary"] = dict(ev_pair["secondary"])
                repairs.append(f"Synced secondary metric for {(ad_id, scope_id)} to deterministic evidence")

        valid_metrics.append(m)

    # Fallback: if LLM omitted decision_metrics_json, populate deterministically from campaign_pairs
    if not valid_metrics and evidence.get("campaign_pairs"):
        repairs.append("Populated empty decision_metrics_json from deterministic evidence")
        for p in evidence["campaign_pairs"]:
            valid_metrics.append(
                {
                    "ad_variant_id": p["ad_id"],
                    "scope": {"scope_id": p["scope_id"]},
                    "spend_usd": p["spend_usd"],
                    "qualifying_outcomes": p["qualifying_outcomes"],
                    "primary": p["primary"],
                    "secondary": p["secondary"],
                }
            )
    plan["decision_metrics_json"] = valid_metrics

    # 3. Validate comparisons_json
    valid_ab_ids = {ab["comparison_id"] for ab in evidence.get("ab_tests", [])}
    valid_comps: list[dict[str, Any]] = []
    for comp in plan["comparisons_json"]:
        if not isinstance(comp, dict):
            errors.append("Dropped non-dict entry in comparisons_json")
            continue
        status = comp.get("status")
        if status not in {"analyzed", "proposed"}:
            errors.append(f"Dropped comparison with invalid status: {status!r}")
            continue
        for list_key in ("arms", "varied", "held_fixed"):
            if not isinstance(comp.get(list_key), list):
                comp[list_key] = [str(comp[list_key])] if comp.get(list_key) else []
                repairs.append(f"Coerced comparison.{list_key} to list")
        if status == "analyzed":
            comp_id = comp.get("comparison_id")
            if comp_id is None or "finding" not in comp:
                errors.append("Dropped analyzed comparison missing comparison_id or finding")
                continue
            if comp_id not in valid_ab_ids:
                repairs.append(f"Dropped fabricated analyzed comparison {comp_id!r} not in as_of ab_tests")
                continue
        else:
            if comp.get("comparison_id") is not None:
                comp["comparison_id"] = None
                repairs.append("Forced proposed comparison_id to null")
            if "decision_rule" not in comp:
                comp["decision_rule"] = "Switch if primary improves and secondary limit is met."
                repairs.append("Added default decision_rule to proposed comparison")
        valid_comps.append(comp)
    plan["comparisons_json"] = valid_comps

    # 4. Validate evidence_refs_json & rationale
    valid_refs: list[dict[str, Any]] = []
    for ref in plan["evidence_refs_json"]:
        if isinstance(ref, dict) and "source_id" in ref and "detail" in ref:
            valid_refs.append({"source_id": str(ref["source_id"]), "detail": str(ref["detail"])})
        else:
            errors.append(f"Dropped malformed evidence_ref: {ref!r}")
    if not valid_refs:
        valid_refs.append({"source_id": case_id, "detail": f"Budget ${budget_usd}, cutoff {evidence['as_of']}."})
        repairs.append("Added baseline case_id evidence_ref")
    plan["evidence_refs_json"] = valid_refs

    rationale = str(raw_plan.get("rationale") or "").strip()
    if not rationale:
        rationale = f"Plan for {case_id} allocates ${_clean_num(total_allocated)} of ${budget_usd} within eligible caps and secondary limits."
        repairs.append("Generated fallback rationale")
    plan["rationale"] = rationale

    report = {
        "valid": len(errors) == 0,
        "repairs": repairs,
        "errors": errors,
    }
    return plan, report
