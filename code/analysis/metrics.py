"""Deterministic metric computations, projections, stress-tests, and status formatting."""

from __future__ import annotations

import math
from typing import Any, Dict, Optional


def check_secondary_limit(value_pct: Optional[float], operator: str, limit_pct: float) -> Optional[bool]:
    if value_pct is None:
        return None
    if operator == "<=":
        return value_pct <= limit_pct + 1e-9
    if operator == ">=":
        return value_pct >= limit_pct - 1e-9
    raise ValueError(f"Unsupported secondary operator: {operator}")


def compute_primary_metric(
    objective: str,
    spend_usd: float,
    qualifying_outcomes: Optional[int],
    outcome_status: str,
    unit_value_usd: Optional[float] = None,
    incentive_cost_usd: float = 0.0,
) -> Dict[str, Any]:
    """Compute primary metric object matching dataset/output_json.md."""
    if objective == "cost_per_outcome":
        if outcome_status == "confirmed" and qualifying_outcomes is not None:
            if qualifying_outcomes > 0:
                val = round(spend_usd / qualifying_outcomes, 2)
                status = "confirmed"
            else:
                val = None
                status = "unavailable"
        elif outcome_status == "pending":
            val = None
            status = "pending"
        else:
            val = None
            status = "unavailable"
        return {"name": "cost_per_outcome", "value": val, "unit": "USD", "status": status}

    if objective == "max_confirmed_outcomes":
        if outcome_status == "confirmed" and qualifying_outcomes is not None:
            return {"name": "max_confirmed_outcomes", "value": int(qualifying_outcomes), "unit": "count", "status": "confirmed"}
        if outcome_status == "pending":
            return {"name": "max_confirmed_outcomes", "value": None, "unit": "count", "status": "pending"}
        return {"name": "max_confirmed_outcomes", "value": None, "unit": "count", "status": "unavailable"}

    if objective == "net_value":
        if outcome_status == "confirmed" and qualifying_outcomes is not None and unit_value_usd is not None:
            net_val = round(qualifying_outcomes * (float(unit_value_usd) - float(incentive_cost_usd)) - spend_usd, 2)
            return {"name": "net_value", "value": net_val, "unit": "USD", "status": "confirmed"}
        if outcome_status == "pending":
            return {"name": "net_value", "value": None, "unit": "USD", "status": "pending"}
        return {"name": "net_value", "value": None, "unit": "USD", "status": "unavailable"}

    raise ValueError(f"Unsupported objective: {objective}")


def build_decision_metric_entry(
    ad_id: str,
    scope_id: str,
    spend_usd: float,
    qualifying_outcomes: Optional[int],
    outcome_status: str,
    objective: str,
    secondary_snap: dict,
    secondary_metric_name: str,
    secondary_operator: str,
    secondary_limit_pct: float,
    unit_value_usd: Optional[float] = None,
    incentive_cost_usd: float = 0.0,
    extra_fields: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build one entry in decision_metrics_json."""
    primary = compute_primary_metric(
        objective=objective,
        spend_usd=spend_usd,
        qualifying_outcomes=qualifying_outcomes,
        outcome_status=outcome_status,
        unit_value_usd=unit_value_usd,
        incentive_cost_usd=incentive_cost_usd,
    )
    sec_val = secondary_snap.get("value_pct")
    sec_status = secondary_snap.get("status", "unavailable")
    meets = check_secondary_limit(sec_val, secondary_operator, secondary_limit_pct) if sec_status == "confirmed" else None

    sec_obj: Dict[str, Any] = {
        "name": secondary_metric_name,
        "value": sec_val,
        "unit": "percent",
        "status": sec_status,
        "operator": secondary_operator,
        "limit": float(secondary_limit_pct),
        "meets_limit": meets,
    }
    if secondary_snap.get("numerator") is not None:
        sec_obj["numerator"] = int(secondary_snap["numerator"])
    if secondary_snap.get("denominator") is not None:
        sec_obj["denominator"] = int(secondary_snap["denominator"])

    entry: Dict[str, Any] = {
        "ad_variant_id": ad_id,
        "scope": {"scope_id": scope_id},
        "spend_usd": round(float(spend_usd), 2),
        "qualifying_outcomes": int(qualifying_outcomes) if qualifying_outcomes is not None else None,
        "primary": primary,
        "secondary": sec_obj,
    }
    if extra_fields:
        entry.update(extra_fields)
    return entry


def project_block_outcomes(
    block_budget_usd: float,
    historical_spend_usd: float,
    historical_outcomes: int,
) -> int:
    """Project whole qualifying outcomes: floor(block_budget * outcomes / spend)."""
    if historical_spend_usd <= 0 or historical_outcomes <= 0 or block_budget_usd <= 0:
        return 0
    return math.floor((float(block_budget_usd) * float(historical_outcomes)) / float(historical_spend_usd) + 1e-12)


def compute_secondary_stress_info(
    numerator: Optional[int],
    denominator: Optional[int],
    operator: str,
    limit_pct: float,
) -> Dict[str, Any]:
    """Compute cushion, max tolerable failures, +1 failure rate, and -1 verified rate."""
    if numerator is None or denominator is None or denominator <= 0:
        return {}
    val = 100.0 * numerator / denominator
    plus_one = round(100.0 * min(numerator + 1, denominator) / denominator, 2)
    minus_one = round(100.0 * max(numerator - 1, 0) / denominator, 2)
    if operator == "<=":
        max_tol = math.floor((limit_pct / 100.0) * denominator + 1e-9)
        cushion = round(limit_pct - val, 2)
        plus_one_passes = plus_one <= limit_pct + 1e-9
        minus_one_passes = True
    else:
        max_tol = math.ceil((limit_pct / 100.0) * denominator - 1e-9)
        cushion = round(val - limit_pct, 2)
        plus_one_passes = True
        minus_one_passes = minus_one >= limit_pct - 1e-9
    return {
        "rate_pct": round(val, 2),
        "cushion_pp": cushion,
        "plus_one_pct": plus_one,
        "plus_one_passes": plus_one_passes,
        "minus_one_pct": minus_one,
        "minus_one_passes": minus_one_passes,
        "max_tolerable_count": int(max_tol),
    }
