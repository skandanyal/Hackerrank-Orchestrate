"""Deterministic evidence retrieval and metric calculation module (no LLM/VLM calls)."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

DEFAULT_DATASET_DIR = Path(__file__).resolve().parent.parent / "dataset"


def _connect_ro(dataset_dir: Path, db_name: str) -> sqlite3.Connection:
    db_path = (dataset_dir / db_name).resolve()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    return float(val)


def load_campaign_brief(campaign_id: str, dataset_dir: Path = DEFAULT_DATASET_DIR) -> dict[str, Any] | None:
    """Load the markdown campaign brief matching campaign_id from dataset/campaign_briefs/."""
    briefs_dir = dataset_dir / "campaign_briefs"
    if not briefs_dir.exists():
        return None
    pattern = re.compile(rf"\b{re.escape(campaign_id)}\b")
    for md_path in sorted(briefs_dir.glob("*.md")):
        content = md_path.read_text(encoding="utf-8")
        if pattern.search(content):
            return {
                "campaign_id": campaign_id,
                "brief_path": str(md_path.relative_to(dataset_dir.parent)),
                "content": content,
            }
    return None


def check_secondary_limit(value: float | None, operator: str, limit: float | None) -> bool | None:
    if value is None or limit is None:
        return None
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    raise ValueError(f"Unsupported secondary operator: {operator}")


def compute_effective_spend_cap(
    eligible: int | None,
    ad_source: str,
    scope_max_spend: float | None,
    ad_limit_max_spend: float | None,
    remaining_capacity: int | None,
) -> float | None:
    """Return effective USD spend cap; 0.0 if ineligible/peer/exhausted, None if uncapped."""
    if eligible != 1 or ad_source != "campaign":
        return 0.0
    if remaining_capacity is not None and remaining_capacity <= 0:
        return 0.0
    caps = [c for c in (scope_max_spend, ad_limit_max_spend) if c is not None]
    return min(caps) if caps else None


def _compute_primary_metric(
    objective: str,
    spend_usd: float,
    qualifying_outcomes: int | None,
    primary_status: str,
    outcome_value_usd: float | None = None,
    incentive_cost_usd: float | None = None,
) -> dict[str, Any]:
    if objective == "cost_per_outcome":
        unit = "USD"
        if primary_status != "confirmed" or qualifying_outcomes is None:
            return {"name": objective, "value": None, "unit": unit, "status": primary_status}
        if qualifying_outcomes == 0:
            return {"name": objective, "value": None, "unit": unit, "status": "unavailable"}
        return {
            "name": objective,
            "value": round(spend_usd / qualifying_outcomes, 2),
            "unit": unit,
            "status": "confirmed",
        }
    if objective == "max_confirmed_outcomes":
        unit = "count"
        if primary_status != "confirmed" or qualifying_outcomes is None:
            return {"name": objective, "value": None, "unit": unit, "status": primary_status}
        return {
            "name": objective,
            "value": int(qualifying_outcomes),
            "unit": unit,
            "status": "confirmed",
        }
    if objective == "net_value":
        unit = "USD"
        if primary_status != "confirmed" or qualifying_outcomes is None:
            return {"name": objective, "value": None, "unit": unit, "status": primary_status}
        if outcome_value_usd is None:
            return {"name": objective, "value": None, "unit": unit, "status": "unavailable"}
        inc = incentive_cost_usd or 0.0
        net_val = (qualifying_outcomes * outcome_value_usd) - spend_usd - (qualifying_outcomes * inc)
        return {
            "name": objective,
            "value": round(net_val, 2),
            "unit": unit,
            "status": "confirmed",
        }
    return {"name": objective, "value": None, "unit": "unknown", "status": "unavailable"}


def _aggregate_pair_metrics(
    delivery_rows: list[dict[str, Any]],
    outcome_by_del: dict[str, dict[str, Any]],
    secondary_by_del: dict[str, dict[str, Any]],
    as_of: str,
    objective: str,
    secondary_metric: str,
    secondary_operator: str,
    secondary_limit_pct: float | None,
    outcome_value_usd: float | None,
    incentive_cost_usd: float | None,
) -> dict[str, Any]:
    spend_usd = round(sum(float(d["spend_usd"]) for d in delivery_rows), 2)
    impressions = sum(int(d["impressions"]) for d in delivery_rows)
    clicks = sum(int(d["clicks"]) for d in delivery_rows)
    interactions = sum(int(d["interactions"]) for d in delivery_rows if d["interactions"] is not None)
    video_starts = sum(int(d["video_starts"]) for d in delivery_rows if d["video_starts"] is not None)

    outcome_reports = [outcome_by_del[d["delivery_id"]] for d in delivery_rows if d["delivery_id"] in outcome_by_del]
    if not outcome_reports:
        primary_status = "unavailable"
        qualifying_outcomes: int | None = None
    elif any(r["settles_on"] is not None and r["settles_on"] > as_of for r in outcome_reports):
        primary_status = "pending"
        qualifying_outcomes = None
    elif any(r["count"] is None for r in outcome_reports):
        primary_status = "unavailable"
        qualifying_outcomes = None
    else:
        primary_status = "confirmed"
        qualifying_outcomes = sum(int(r["count"]) for r in outcome_reports)

    primary = _compute_primary_metric(
        objective=objective,
        spend_usd=spend_usd,
        qualifying_outcomes=qualifying_outcomes,
        primary_status=primary_status,
        outcome_value_usd=outcome_value_usd,
        incentive_cost_usd=incentive_cost_usd,
    )

    sec_reports = [secondary_by_del[d["delivery_id"]] for d in delivery_rows if d["delivery_id"] in secondary_by_del]
    if not sec_reports:
        sec_status = "unavailable"
        sec_val: float | None = None
    elif any(r["settles_on"] is not None and r["settles_on"] > as_of for r in sec_reports):
        sec_status = "pending"
        sec_val = None
    elif any(r["numerator"] is None or r["denominator"] is None for r in sec_reports):
        sec_status = "unavailable"
        sec_val = None
    else:
        total_num = sum(int(r["numerator"]) for r in sec_reports)
        total_den = sum(int(r["denominator"]) for r in sec_reports)
        if total_den == 0:
            sec_status = "unavailable"
            sec_val = None
        else:
            sec_status = "confirmed"
            sec_val = round((total_num / total_den) * 100.0, 2)

    secondary = {
        "name": secondary_metric,
        "value": sec_val,
        "unit": "percent",
        "status": sec_status,
        "operator": secondary_operator,
        "limit": secondary_limit_pct,
        "meets_limit": check_secondary_limit(sec_val, secondary_operator, secondary_limit_pct),
    }

    return {
        "spend_usd": spend_usd,
        "impressions": impressions,
        "clicks": clicks,
        "interactions": interactions,
        "video_starts": video_starts,
        "qualifying_outcomes": qualifying_outcomes,
        "primary": primary,
        "secondary": secondary,
        "delivery_ids": [d["delivery_id"] for d in delivery_rows],
        "outcome_report_ids": [r["report_id"] for r in outcome_reports],
        "secondary_report_ids": [r["report_id"] for r in sec_reports],
    }


def retrieve_case_evidence(
    request_row: dict[str, Any],
    dataset_dir: Path = DEFAULT_DATASET_DIR,
) -> dict[str, Any]:
    """Retrieve all cutoff-compliant, read-only SQLite and brief evidence for a single request row."""
    case_id = str(request_row["case_id"])
    campaign_id = str(request_row["campaign_id"])
    as_of = str(request_row["as_of"])
    objective = str(request_row["objective"])
    success_event = str(request_row["success_event"])
    secondary_metric = str(request_row["secondary_metric"])
    secondary_operator = str(request_row["secondary_operator"])
    secondary_limit_pct = _to_float(request_row.get("secondary_limit_pct"))
    outcome_value_usd = _to_float(request_row.get("outcome_value_usd"))
    incentive_cost_usd = _to_float(request_row.get("incentive_cost_usd"))
    budget_usd = _to_float(request_row.get("budget_usd"))

    brief = load_campaign_brief(campaign_id, dataset_dir)

    with (
        _connect_ro(dataset_dir, "case_scopes.sqlite") as conn_scopes,
        _connect_ro(dataset_dir, "ads.sqlite") as conn_ads,
        _connect_ro(dataset_dir, "ad_limits.sqlite") as conn_limits,
        _connect_ro(dataset_dir, "delivery_report.sqlite") as conn_del,
        _connect_ro(dataset_dir, "outcome_reports.sqlite") as conn_out,
        _connect_ro(dataset_dir, "secondary_reports.sqlite") as conn_sec,
        _connect_ro(dataset_dir, "ab_tests.sqlite") as conn_ab,
        _connect_ro(dataset_dir, "video_segment_metrics.sqlite") as conn_vid,
    ):
        scope_rows = [
            dict(r)
            for r in conn_scopes.execute(
                "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
                (case_id,),
            ).fetchall()
        ]
        scopes_by_id = {s["scope_id"]: s for s in scope_rows}
        scope_ids = list(scopes_by_id.keys())

        deliveries: list[dict[str, Any]] = []
        if scope_ids:
            placeholders = ",".join("?" for _ in scope_ids)
            deliveries = [
                dict(r)
                for r in conn_del.execute(
                    f"SELECT * FROM delivery_report WHERE scope_id IN ({placeholders}) AND delivery_date <= ? ORDER BY delivery_id",
                    (*scope_ids, as_of),
                ).fetchall()
            ]

        # Collect ad_limits for this case's scopes up to as_of (latest effective/reported per scope_id, ad_id)
        limits_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
        if scope_ids:
            placeholders = ",".join("?" for _ in scope_ids)
            limit_rows = conn_limits.execute(
                f"""
                SELECT * FROM ad_limits
                WHERE scope_id IN ({placeholders}) AND effective_on <= ? AND reported_on <= ?
                ORDER BY effective_on ASC, reported_on ASC, limit_id ASC
                """,
                (*scope_ids, as_of, as_of),
            ).fetchall()
            for r in limit_rows:
                d = dict(r)
                limits_by_pair[(d["scope_id"], d["ad_id"])] = d

        # Collect all relevant ads (from campaign_id, deliveries, and ad_limits)
        ad_ids_needed = {d["ad_id"] for d in deliveries} | {k[1] for k in limits_by_pair}
        ads_by_id: dict[str, dict[str, Any]] = {}
        for r in conn_ads.execute("SELECT * FROM ads WHERE campaign_id = ?", (campaign_id,)).fetchall():
            d = dict(r)
            ads_by_id[d["ad_id"]] = d
        missing_ad_ids = sorted(ad_ids_needed - set(ads_by_id.keys()))
        if missing_ad_ids:
            placeholders = ",".join("?" for _ in missing_ad_ids)
            for r in conn_ads.execute(f"SELECT * FROM ads WHERE ad_id IN ({placeholders})", missing_ad_ids).fetchall():
                d = dict(r)
                ads_by_id[d["ad_id"]] = d

        delivery_ids = [d["delivery_id"] for d in deliveries]

        # Check AB tests referencing these deliveries (and pull all deliveries in those comparisons)
        ab_rows: list[dict[str, Any]] = []
        if delivery_ids:
            placeholders = ",".join("?" for _ in delivery_ids)
            comp_ids = [
                r["comparison_id"]
                for r in conn_ab.execute(
                    f"SELECT DISTINCT comparison_id FROM ab_tests WHERE delivery_id IN ({placeholders}) AND reported_on <= ?",
                    (*delivery_ids, as_of),
                ).fetchall()
            ]
            if comp_ids:
                c_ph = ",".join("?" for _ in comp_ids)
                ab_rows = [
                    dict(r)
                    for r in conn_ab.execute(
                        f"SELECT * FROM ab_tests WHERE comparison_id IN ({c_ph}) AND reported_on <= ? ORDER BY comparison_id, arm_id, delivery_id",
                        (*comp_ids, as_of),
                    ).fetchall()
                ]

        all_ab_delivery_ids = {r["delivery_id"] for r in ab_rows}
        extra_del_ids = sorted(all_ab_delivery_ids - set(delivery_ids))
        extra_deliveries: dict[str, dict[str, Any]] = {}
        if extra_del_ids:
            placeholders = ",".join("?" for _ in extra_del_ids)
            for r in conn_del.execute(
                f"SELECT * FROM delivery_report WHERE delivery_id IN ({placeholders}) AND delivery_date <= ?",
                (*extra_del_ids, as_of),
            ).fetchall():
                d = dict(r)
                extra_deliveries[d["delivery_id"]] = d

        all_del_by_id = {d["delivery_id"]: d for d in deliveries}
        all_del_by_id.update(extra_deliveries)
        all_del_ids = sorted(all_del_by_id.keys())

        # Latest outcome_reports for success_event up to as_of
        outcome_by_del: dict[str, dict[str, Any]] = {}
        if all_del_ids:
            placeholders = ",".join("?" for _ in all_del_ids)
            out_rows = conn_out.execute(
                f"""
                SELECT * FROM outcome_reports
                WHERE delivery_id IN ({placeholders}) AND event = ? AND reported_on <= ?
                ORDER BY reported_on ASC, report_id ASC
                """,
                (*all_del_ids, success_event, as_of),
            ).fetchall()
            for r in out_rows:
                d = dict(r)
                outcome_by_del[d["delivery_id"]] = d

        # Latest secondary_reports for secondary_metric up to as_of
        secondary_by_del: dict[str, dict[str, Any]] = {}
        if all_del_ids:
            placeholders = ",".join("?" for _ in all_del_ids)
            sec_rows = conn_sec.execute(
                f"""
                SELECT * FROM secondary_reports
                WHERE delivery_id IN ({placeholders}) AND metric = ? AND reported_on <= ?
                ORDER BY reported_on ASC, report_id ASC
                """,
                (*all_del_ids, secondary_metric, as_of),
            ).fetchall()
            for r in sec_rows:
                d = dict(r)
                secondary_by_del[d["delivery_id"]] = d

        # Video segment metrics up to as_of
        video_segments: list[dict[str, Any]] = []
        if delivery_ids:
            placeholders = ",".join("?" for _ in delivery_ids)
            video_segments = [
                dict(r)
                for r in conn_vid.execute(
                    f"""
                    SELECT * FROM video_segment_metrics
                    WHERE delivery_id IN ({placeholders}) AND reported_on <= ?
                    ORDER BY delivery_id, segment_start_ms
                    """,
                    (*delivery_ids, as_of),
                ).fetchall()
            ]

    # Build scope/ad pairs
    deliveries_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for d in deliveries:
        deliveries_by_pair.setdefault((d["scope_id"], d["ad_id"]), []).append(d)

    all_pairs = sorted(set(deliveries_by_pair.keys()) | set(limits_by_pair.keys()))
    campaign_pairs: list[dict[str, Any]] = []
    peer_pairs: list[dict[str, Any]] = []

    for scope_id, ad_id in all_pairs:
        scope = scopes_by_id[scope_id]
        ad = ads_by_id.get(ad_id, {"ad_id": ad_id, "ad_source": "unknown"})
        ad_source = ad.get("ad_source", "unknown")
        ad_limit = limits_by_pair.get((scope_id, ad_id))
        pair_deliveries = deliveries_by_pair.get((scope_id, ad_id), [])

        effective_cap = compute_effective_spend_cap(
            eligible=scope.get("eligible"),
            ad_source=ad_source,
            scope_max_spend=scope.get("max_spend_usd"),
            ad_limit_max_spend=ad_limit.get("max_spend_usd") if ad_limit else None,
            remaining_capacity=ad_limit.get("remaining_capacity") if ad_limit else None,
        )

        metrics = _aggregate_pair_metrics(
            delivery_rows=pair_deliveries,
            outcome_by_del=outcome_by_del,
            secondary_by_del=secondary_by_del,
            as_of=as_of,
            objective=objective,
            secondary_metric=secondary_metric,
            secondary_operator=secondary_operator,
            secondary_limit_pct=secondary_limit_pct,
            outcome_value_usd=outcome_value_usd,
            incentive_cost_usd=incentive_cost_usd,
        )

        entry = {
            "scope_id": scope_id,
            "ad_id": ad_id,
            "ad_source": ad_source,
            "eligible": bool(scope.get("eligible") == 1),
            "scope_max_spend_usd": scope.get("max_spend_usd"),
            "ad_limit": ad_limit,
            "effective_spend_cap_usd": effective_cap,
            "scope": scope,
            "ad": ad,
            **metrics,
        }
        if ad_source == "peer":
            peer_pairs.append(entry)
        else:
            campaign_pairs.append(entry)

    # Build AB test summaries
    ab_grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for row in ab_rows:
        ab_grouped.setdefault(row["comparison_id"], {}).setdefault(row["arm_id"], []).append(row)

    ab_tests_summary: list[dict[str, Any]] = []
    for comp_id, arms_map in sorted(ab_grouped.items()):
        arms_out: list[dict[str, Any]] = []
        sample_row = next(iter(next(iter(arms_map.values()))))
        for arm_id, arm_rows in sorted(arms_map.items()):
            arm_dels = [all_del_by_id[r["delivery_id"]] for r in arm_rows if r["delivery_id"] in all_del_by_id]
            arm_metrics = _aggregate_pair_metrics(
                delivery_rows=arm_dels,
                outcome_by_del=outcome_by_del,
                secondary_by_del=secondary_by_del,
                as_of=as_of,
                objective=objective,
                secondary_metric=secondary_metric,
                secondary_operator=secondary_operator,
                secondary_limit_pct=secondary_limit_pct,
                outcome_value_usd=outcome_value_usd,
                incentive_cost_usd=incentive_cost_usd,
            )
            arms_out.append(
                {
                    "arm_id": arm_id,
                    "ad_ids": sorted({d["ad_id"] for d in arm_dels}),
                    "scope_ids": sorted({d["scope_id"] for d in arm_dels}),
                    **arm_metrics,
                }
            )
        ab_tests_summary.append(
            {
                "comparison_id": comp_id,
                "assignment_method": sample_row["assignment_method"],
                "changed_element": sample_row["changed_element"],
                "held_fixed": sample_row["held_fixed"],
                "reported_on": sample_row["reported_on"],
                "arms": arms_out,
            }
        )

    result = {
        "case_id": case_id,
        "campaign_id": campaign_id,
        "as_of": as_of,
        "decision_deadline": request_row.get("decision_deadline"),
        "budget_usd": budget_usd,
        "objective": objective,
        "success_event": success_event,
        "secondary_metric": secondary_metric,
        "secondary_operator": secondary_operator,
        "secondary_limit_pct": secondary_limit_pct,
        "campaign_brief": brief,
        "scopes": scope_rows,
        "campaign_pairs": campaign_pairs,
        "peer_pairs": peer_pairs,
        "ab_tests": ab_tests_summary,
        "video_segment_metrics": video_segments,
    }
    # Guarantee JSON-serializability
    json.dumps(result)
    return result
