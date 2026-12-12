"""Deterministic constraint and validation engine for campaign plans."""

from __future__ import annotations

from typing import Any, Dict, List, Set

from utils.database import DatasetRepository
from utils.json_validator import validate_output_record_schema


class ConstraintValidator:
    """Verifies budget reconciliation, eligibility, limits, secondary thresholds, and evidence citations."""

    def __init__(self, repo: DatasetRepository) -> None:
        self.repo = repo
        self._valid_source_ids: Set[str] = self._build_valid_source_ids()

    def _build_valid_source_ids(self) -> Set[str]:
        s: Set[str] = set()
        s.update(self.repo.scopes_by_id.keys())
        s.update(self.repo.ads_by_id.keys())
        s.update(self.repo.deliveries_by_id.keys())
        s.update(self.repo.ab_by_comparison.keys())
        for cid in self.repo.scopes_by_case.keys():
            s.add(cid)
        for rows in self.repo.outcomes_by_delivery.values():
            for r in rows:
                s.add(r["report_id"])
        for rows in self.repo.secondary_by_delivery.values():
            for r in rows:
                s.add(r["report_id"])
        for rows in self.repo.limits_by_scope.values():
            for r in rows:
                s.add(r["limit_id"])
        for rows in self.repo.vseg_by_delivery.values():
            for r in rows:
                s.add(r["segment_report_id"])
        return s

    def validate(
        self,
        request: dict,
        scope_bundle: dict,
        perf_bundle: dict,
        parsed_rules: dict,
        creative_checks: Dict[tuple, dict],
        output_record: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Run all deterministic integrity checks and return structured verification report."""
        errors: List[str] = []
        warnings: List[str] = []

        # 1. Schema check
        schema_ok, schema_errs = validate_output_record_schema(output_record)
        errors.extend(schema_errs)

        allocs = output_record["allocations_json"]
        unalloc = float(output_record["unallocated_budget_usd"])
        budget = float(request["budget_usd"])

        # 2. Budget reconciliation & non-negativity
        total_alloc = round(sum(float(a["allocation_usd"]) for a in allocs), 4)
        if abs((total_alloc + unalloc) - budget) > 1e-2:
            errors.append(
                f"Budget mismatch: allocated {total_alloc} + unallocated {unalloc} != budget {budget}"
            )
        if unalloc < -1e-6:
            errors.append(f"Negative unallocated_budget_usd: {unalloc}")

        # 3. Duplicate (ad_variant_id, scope_id) checks
        seen_pairs: Set[tuple] = set()
        scope_totals: Dict[str, float] = {}
        ad_totals: Dict[str, float] = {}
        for a in allocs:
            aid = a["ad_variant_id"]
            sid = a["scope"]["scope_id"]
            amt = float(a["allocation_usd"])
            if amt <= 0:
                errors.append(f"Non-positive allocation {amt} for ({aid}, {sid})")
            pair = (aid, sid)
            if pair in seen_pairs:
                errors.append(f"Duplicate allocation for ({aid}, {sid})")
            seen_pairs.add(pair)
            scope_totals[sid] = scope_totals.get(sid, 0.0) + amt
            ad_totals[aid] = ad_totals.get(aid, 0.0) + amt

        # 4. Scope eligibility & scope cap enforcement
        scopes_by_id = scope_bundle["by_id"]
        for sid, s_amt in scope_totals.items():
            sc = scopes_by_id.get(sid)
            if sc is None:
                errors.append(f"Allocated scope {sid} does not belong to {request['case_id']}")
                continue
            if not sc["eligible"]:
                errors.append(f"Allocated ineligible scope {sid}")
            if sc["max_spend_usd"] is not None and s_amt > sc["max_spend_usd"] + 1e-4:
                errors.append(f"Scope {sid} allocation {s_amt} exceeds cap {sc['max_spend_usd']}")

        # 5. Ad-level limit, secondary threshold, outcome status, creative rule checks
        cand_map = perf_bundle["candidates_by_key"]
        for a in allocs:
            aid = a["ad_variant_id"]
            sid = a["scope"]["scope_id"]
            amt = float(a["allocation_usd"])
            cand = cand_map.get((sid, aid))
            if cand is None:
                errors.append(f"Allocated ({aid}, {sid}) has no delivery performance record")
                continue

            active_lim = (cand.get("ad_limit") or {}).get("active")
            if active_lim:
                if active_lim.get("max_spend_usd") is not None and amt > active_lim["max_spend_usd"] + 1e-4:
                    errors.append(f"Ad {aid} in {sid} allocation {amt} exceeds active ad_limit {active_lim['max_spend_usd']}")
                if active_lim.get("remaining_capacity") is not None and active_lim["remaining_capacity"] <= 0:
                    errors.append(f"Ad {aid} in {sid} has zero remaining_capacity")

            sec = cand["primary_secondary"]
            ccheck = creative_checks.get((sid, aid))
            wc = parsed_rules.get("worst_case_rule")
            wc_applies = bool(wc and ccheck and aid in ccheck.get("worst_case_target_ads", set()))
            if sec["status"] != "confirmed":
                if wc_applies:
                    if not wc["passes_worst_case"]:
                        errors.append(f"Allocated ({aid}, {sid}) fails worst-case secondary limit: {wc['worst_case_pct']}%")
                else:
                    errors.append(f"Allocated ({aid}, {sid}) has non-confirmed secondary status: {sec['status']}")
            else:
                op = request["secondary_operator"]
                lim = float(request["secondary_limit_pct"])
                val = sec["value_pct"]
                ok = (val <= lim + 1e-9) if op == "<=" else (val >= lim - 1e-9)
                if not ok:
                    errors.append(f"Allocated ({aid}, {sid}) secondary {val}% fails {op} {lim}%")

            # Check separate extra secondary audit requirement if any
            for ex_metric, ex_rule in parsed_rules.get("extra_secondary_rules", {}).items():
                ex_snap = cand["secondary_by_metric"].get(ex_metric)
                if not ex_snap or ex_snap["status"] != "confirmed":
                    errors.append(f"Allocated ({aid}, {sid}) missing confirmed required audit {ex_metric}")
                else:
                    ex_val = ex_snap["value_pct"]
                    ex_ok = (ex_val <= ex_rule["limit"] + 1e-9) if ex_rule["operator"] == "<=" else (ex_val >= ex_rule["limit"] - 1e-9)
                    if not ex_ok:
                        errors.append(f"Allocated ({aid}, {sid}) fails extra audit {ex_metric}: {ex_val}%")

            if ccheck and ccheck.get("blocked"):
                errors.append(f"Allocated ({aid}, {sid}) failed creative compliance: {ccheck.get('reason')}")

        # 6. Shared ad caps (if specified in request)
        for sh in parsed_rules.get("shared_caps", []):
            sh_sum = sum(ad_totals.get(ad_id, 0.0) for ad_id in sh["ad_ids"])
            if sh_sum > sh["cap_usd"] + 1e-4:
                errors.append(f"Shared cap {sh['cap_usd']} for {sh['ad_ids']} exceeded: {sh_sum}")

        # 7. Evidence reference ID validity
        valid_ids = self._valid_source_ids | {request["case_id"]}
        for er in output_record["evidence_refs_json"]:
            src = er.get("source_id")
            if src not in valid_ids:
                warnings.append(f"Unrecognized evidence source_id: {src}")

        return {
            "passed": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "allocated_usd": round(total_alloc, 2),
            "unallocated_usd": round(unalloc, 2),
        }
