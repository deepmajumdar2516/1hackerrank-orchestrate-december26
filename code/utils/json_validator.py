"""Schema validation for all JSON columns against dataset/output_json.md."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

from utils.csv_handler import JSON_COLUMNS


VALID_METRIC_STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}


def validate_output_record_schema(row: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Validate structural compliance of one output CSV record."""
    errors: List[str] = []

    if not row.get("case_id"):
        errors.append("Missing case_id")

    # Validate JSON columns
    parsed: Dict[str, Any] = {}
    for col in JSON_COLUMNS:
        raw = row.get(col)
        try:
            obj = json.loads(raw) if isinstance(raw, str) else raw
        except Exception as exc:
            errors.append(f"{col}: invalid JSON ({exc})")
            continue
        if not isinstance(obj, list):
            errors.append(f"{col}: must be a JSON array, got {type(obj).__name__}")
            continue
        for i, item in enumerate(obj):
            if not isinstance(item, dict):
                errors.append(f"{col}[{i}]: element must be object")
        parsed[col] = obj

    # Validate unallocated_budget_usd
    try:
        unalloc = float(row.get("unallocated_budget_usd"))
        if unalloc < -1e-6:
            errors.append(f"unallocated_budget_usd is negative: {unalloc}")
    except Exception:
        errors.append(f"unallocated_budget_usd not numeric: {row.get('unallocated_budget_usd')}")

    # Validate allocations_json structure
    for i, a in enumerate(parsed.get("allocations_json", [])):
        if "ad_variant_id" not in a or not isinstance(a.get("scope"), dict) or "scope_id" not in a["scope"]:
            errors.append(f"allocations_json[{i}]: missing ad_variant_id or scope.scope_id")
        amt = a.get("allocation_usd")
        if not isinstance(amt, (int, float)) or amt <= 0:
            errors.append(f"allocations_json[{i}]: allocation_usd must be > 0, got {amt}")

    # Validate decision_metrics_json structure
    for i, dm in enumerate(parsed.get("decision_metrics_json", [])):
        if "ad_variant_id" not in dm or not isinstance(dm.get("scope"), dict) or "scope_id" not in dm["scope"]:
            errors.append(f"decision_metrics_json[{i}]: missing ad_variant_id or scope.scope_id")
        for key in ("primary", "secondary"):
            block = dm.get(key)
            if not isinstance(block, dict):
                errors.append(f"decision_metrics_json[{i}].{key}: missing object")
                continue
            for req_k in ("name", "value", "unit", "status"):
                if req_k not in block:
                    errors.append(f"decision_metrics_json[{i}].{key}: missing '{req_k}'")
            if block.get("status") not in VALID_METRIC_STATUSES:
                errors.append(f"decision_metrics_json[{i}].{key}: invalid status '{block.get('status')}'")
        sec = dm.get("secondary")
        if isinstance(sec, dict):
            for req_s in ("operator", "limit", "meets_limit"):
                if req_s not in sec:
                    errors.append(f"decision_metrics_json[{i}].secondary: missing '{req_s}'")
            if sec.get("meets_limit") not in (True, False, None):
                errors.append(f"decision_metrics_json[{i}].secondary.meets_limit invalid")

    # Validate creative_recommendations_json
    for i, cr in enumerate(parsed.get("creative_recommendations_json", [])):
        for req_k in ("ad_variant_id", "element", "proposed_change"):
            if req_k not in cr:
                errors.append(f"creative_recommendations_json[{i}]: missing '{req_k}'")

    # Validate comparisons_json
    for i, cmp_item in enumerate(parsed.get("comparisons_json", [])):
        status = cmp_item.get("status")
        if status not in ("analyzed", "proposed"):
            errors.append(f"comparisons_json[{i}]: invalid status '{status}'")
        for list_k in ("arms", "varied", "held_fixed"):
            v = cmp_item.get(list_k)
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                errors.append(f"comparisons_json[{i}].{list_k}: must be list of strings")
        if status == "analyzed" and "finding" not in cmp_item:
            errors.append(f"comparisons_json[{i}]: analyzed comparison missing 'finding'")
        if status == "proposed" and "decision_rule" not in cmp_item:
            errors.append(f"comparisons_json[{i}]: proposed comparison missing 'decision_rule'")

    # Validate evidence_refs_json
    for i, er in enumerate(parsed.get("evidence_refs_json", [])):
        if not er.get("source_id") or not er.get("detail"):
            errors.append(f"evidence_refs_json[{i}]: missing source_id or detail")

    # Rationale check
    rationale = str(row.get("rationale") or "").strip()
    if not rationale:
        errors.append("Empty rationale")

    return len(errors) == 0, errors
