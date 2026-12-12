"""16-dimension deterministic + optional LLM-assisted evaluator for marketing campaign plans."""

from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Optional

from analysis.constraints import ConstraintValidator
from analysis.metrics import check_secondary_limit
from analysis.request_parser import parse_request_rules
from config import PROMPTS_DIR, get_runtime_config
from llm_client import LLMClient
from tools.brief_retrieval import CampaignBriefTool
from tools.performance_retrieval import PerformanceRetrievalTool
from tools.scope_retrieval import ScopeRetrievalTool
from utils.database import DatasetRepository
from utils.json_validator import validate_output_record_schema


DIMENSIONS = [
    "1_evidence_retrieval",
    "2_brief_retrieval",
    "3_scope_retrieval",
    "4_database_joins",
    "5_as_of_cutoff",
    "6_metric_accuracy",
    "7_primary_objective",
    "8_secondary_compliance",
    "9_ab_comparison_validity",
    "10_creative_evidence",
    "11_budget_allocation",
    "12_eligibility_compliance",
    "13_json_schema",
    "14_evidence_refs",
    "15_rationale_quality",
    "16_uncertainty_handling",
]


class CampaignEvaluator:
    """Evaluates generated campaign plans and agent traces across all 16 rubric dimensions."""

    def __init__(self, repo: Optional[DatasetRepository] = None) -> None:
        self.repo = repo or DatasetRepository()
        self.brief_tool = CampaignBriefTool()
        self.scope_tool = ScopeRetrievalTool(self.repo)
        self.perf_tool = PerformanceRetrievalTool(self.repo)
        self.validator = ConstraintValidator(self.repo)
        self.llm_client = LLMClient(get_runtime_config())

    def evaluate_case(
        self,
        request: dict,
        pred_row: Dict[str, Any],
        trace: Optional[dict] = None,
        ground_truth_row: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Evaluate one case across 16 dimensions and return PASS / PARTIAL / FAIL verdict."""
        cid = request["case_id"]
        as_of = str(request["as_of"])
        budget = float(request["budget_usd"])
        sec_name = request["secondary_metric"]
        sec_op = request["secondary_operator"]
        sec_lim = float(request["secondary_limit_pct"])

        dim_status: Dict[str, str] = {d: "PASS" for d in DIMENSIONS}
        issues: List[str] = []
        partial_notes: List[str] = []

        # Parse JSON fields safely
        def parse_j(col: str) -> Any:
            val = pred_row.get(col)
            if isinstance(val, str):
                return json.loads(val)
            return val

        schema_ok, schema_errs = validate_output_record_schema(pred_row)
        if not schema_ok:
            dim_status["13_json_schema"] = "FAIL"
            issues.extend(schema_errs)

        try:
            allocs = parse_j("allocations_json")
            dmetrics = parse_j("decision_metrics_json")
            crecs = parse_j("creative_recommendations_json")
            cmps = parse_j("comparisons_json")
            erefs = parse_j("evidence_refs_json")
            unalloc = float(pred_row.get("unallocated_budget_usd", 0.0))
            rationale = str(pred_row.get("rationale") or "").strip()
        except Exception as exc:
            return {
                "case_id": cid,
                "verdict": "FAIL",
                "dimensions": {d: ("FAIL" if d == "13_json_schema" else "PARTIAL") for d in DIMENSIONS},
                "reason": f"JSON parse failure: {exc}",
            }

        # Ground-truth independent retrieval
        brief = self.brief_tool.retrieve(request["campaign_id"])
        scope_bundle = self.scope_tool.retrieve(cid)
        all_scope_ids = [s["scope_id"] for s in scope_bundle["all_scopes"]]
        perf_bundle = self.perf_tool.retrieve_for_case(
            case_id=cid,
            scope_ids=all_scope_ids,
            success_event=request["success_event"],
            primary_secondary_metric=request["secondary_metric"],
            as_of=as_of,
        )
        parsed_rules = parse_request_rules(request, perf_bundle, scope_bundle)

        # 1 & 2 & 3. Evidence, brief, scope retrieval checks
        if trace:
            if trace.get("brief_source") != brief["source_file"]:
                dim_status["2_brief_retrieval"] = "FAIL"
                issues.append("Wrong campaign brief retrieved")
            expected_elig = sorted(s["scope_id"] for s in scope_bundle["eligible_bookable"])
            if sorted(trace.get("eligible_scopes", [])) != expected_elig:
                dim_status["3_scope_retrieval"] = "FAIL"
                issues.append("Eligible scopes mismatch")
        if not erefs:
            dim_status["1_evidence_refs"] = "FAIL"
            dim_status["14_evidence_refs"] = "FAIL"
            issues.append("No evidence references cited")

        # 4 & 5. Joins and as_of cutoff compliance
        valid_ids = self.validator._valid_source_ids | {cid}
        cited_ids = {r.get("source_id") for r in erefs if isinstance(r, dict)}
        unknown_refs = [x for x in cited_ids if x not in valid_ids]
        if unknown_refs:
            dim_status["14_evidence_refs"] = "FAIL"
            issues.append(f"Invalid source_ids cited: {unknown_refs}")

        # Verify no future outcome/secondary/ad_limit report was cited or relied on
        future_report_ids = set()
        for c in perf_bundle["candidates"]:
            for d in c["deliveries"]:
                future_report_ids.update(d["outcome"].get("filtered_future_reports", []))
                for sm in d["secondary_by_metric"].values():
                    future_report_ids.update(sm.get("filtered_future_reports", []))
            for fl in (c.get("ad_limit") or {}).get("filtered_future", []):
                future_report_ids.add(fl["limit_id"])
        if cited_ids & future_report_ids:
            dim_status["5_as_of_cutoff"] = "FAIL"
            issues.append(f"Post-as_of evidence cited: {sorted(cited_ids & future_report_ids)}")

        # 6. Metric calculation accuracy (verify decision_metrics_json against independent DB calculation)
        cand_map = perf_bundle["candidates_by_key"]
        if not parsed_rules.get("discrete_options"):
            for dm in dmetrics:
                aid = dm.get("ad_variant_id")
                sid = (dm.get("scope") or {}).get("scope_id")
                cand = cand_map.get((sid, aid))
                if not cand:
                    dim_status["4_database_joins"] = "FAIL"
                    issues.append(f"decision_metrics references nonexistent ({aid}, {sid})")
                    continue
                p_obj = dm.get("primary") or {}
                s_obj = dm.get("secondary") or {}
                exp_sec = cand["primary_secondary"]
                if s_obj.get("status") != exp_sec["status"]:
                    dim_status["6_metric_accuracy"] = "FAIL"
                    issues.append(f"Secondary status mismatch for ({aid}, {sid}): {s_obj.get('status')} vs {exp_sec['status']}")
                elif exp_sec["status"] == "confirmed":
                    if s_obj.get("value") is not None and abs(float(s_obj["value"]) - float(exp_sec["value_pct"])) > 0.05:
                        dim_status["6_metric_accuracy"] = "FAIL"
                        issues.append(f"Secondary value mismatch for ({aid}, {sid})")
                    exp_meets = check_secondary_limit(exp_sec["value_pct"], sec_op, sec_lim)
                    if s_obj.get("meets_limit") != exp_meets:
                        dim_status["8_secondary_compliance"] = "FAIL"
                        issues.append(f"meets_limit mismatch for ({aid}, {sid})")
                if p_obj.get("status") == "confirmed" and cand["outcome_status"] == "confirmed":
                    if request["objective"] == "cost_per_outcome" and cand["qualifying_outcomes"]:
                        exp_cpo = round(cand["spend_usd"] / cand["qualifying_outcomes"], 2)
                        if p_obj.get("value") is not None and abs(float(p_obj["value"]) - exp_cpo) > 0.05:
                            dim_status["6_metric_accuracy"] = "FAIL"
                            issues.append(f"CPO mismatch for ({aid}, {sid}): {p_obj.get('value')} vs {exp_cpo}")

        # 7, 8, 11, 12. Budget, Eligibility, Secondary compliance, Objective alignment
        tot_alloc = round(sum(float(a.get("allocation_usd", 0.0)) for a in allocs), 4)
        if abs((tot_alloc + unalloc) - budget) > 1e-2 or unalloc < -1e-6:
            dim_status["11_budget_allocation"] = "FAIL"
            issues.append(f"Budget does not reconcile: {tot_alloc} + {unalloc} != {budget}")

        scope_totals: Dict[str, float] = {}
        ad_totals: Dict[str, float] = {}
        seen_pairs = set()
        for a in allocs:
            aid = a.get("ad_variant_id")
            sid = (a.get("scope") or {}).get("scope_id")
            amt = float(a.get("allocation_usd", 0.0))
            if amt <= 0 or (aid, sid) in seen_pairs:
                dim_status["11_budget_allocation"] = "FAIL"
                issues.append(f"Invalid or duplicate allocation ({aid}, {sid}): {amt}")
            seen_pairs.add((aid, sid))
            scope_totals[sid] = scope_totals.get(sid, 0.0) + amt
            ad_totals[aid] = ad_totals.get(aid, 0.0) + amt

            sc = scope_bundle["by_id"].get(sid)
            if not sc or not sc["eligible"] or (sc["max_spend_usd"] is not None and sc["max_spend_usd"] <= 0):
                dim_status["12_eligibility_compliance"] = "FAIL"
                issues.append(f"Allocated ineligible/zero-cap scope {sid}")

            cand = cand_map.get((sid, aid))
            if not cand:
                dim_status["12_eligibility_compliance"] = "FAIL"
                issues.append(f"Allocated ({aid}, {sid}) missing delivery record")
            else:
                act_lim = (cand.get("ad_limit") or {}).get("active")
                if act_lim:
                    if act_lim.get("max_spend_usd") is not None and amt > act_lim["max_spend_usd"] + 1e-4:
                        dim_status["11_budget_allocation"] = "FAIL"
                        issues.append(f"Ad limit exceeded for ({aid}, {sid}): {amt} > {act_lim['max_spend_usd']}")
                    if act_lim.get("remaining_capacity") is not None and act_lim["remaining_capacity"] <= 0:
                        dim_status["12_eligibility_compliance"] = "FAIL"
                        issues.append(f"Zero remaining_capacity ad allocated: ({aid}, {sid})")
                if not parsed_rules.get("discrete_options"):
                    sec = cand["primary_secondary"]
                    wc = parsed_rules.get("worst_case_rule")
                    is_wc_target = bool(
                        wc
                        and trace
                        and aid in ((trace.get("creative_checks") or {}).get(f"{sid}::{aid}", {}).get("worst_case_target_ads") or [])
                    )
                    if sec["status"] != "confirmed":
                        if is_wc_target and wc["passes_worst_case"]:
                            pass
                        else:
                            dim_status["16_uncertainty_handling"] = "FAIL"
                            issues.append(f"Funded unconfirmed/pending secondary status ({sec['status']}) for ({aid}, {sid})")
                    elif not check_secondary_limit(sec["value_pct"], sec_op, sec_lim):
                        dim_status["8_secondary_compliance"] = "FAIL"
                        issues.append(f"Funded placement violating secondary limit: ({aid}, {sid})={sec['value_pct']}%")
                    if cand["outcome_status"] != "confirmed" or (cand["qualifying_outcomes"] or 0) < parsed_rules.get("min_confirmed_outcomes", 1):
                        dim_status["7_primary_objective"] = "FAIL"
                        issues.append(f"Funded placement below min outcomes or unconfirmed: ({aid}, {sid})")

        for sid, s_amt in scope_totals.items():
            sc = scope_bundle["by_id"].get(sid)
            if sc and sc["max_spend_usd"] is not None and s_amt > sc["max_spend_usd"] + 1e-4:
                dim_status["11_budget_allocation"] = "FAIL"
                issues.append(f"Scope cap exceeded for {sid}: {s_amt} > {sc['max_spend_usd']}")

        for sh in parsed_rules.get("shared_caps", []):
            sh_sum = sum(ad_totals.get(x, 0.0) for x in sh["ad_ids"])
            if sh_sum > sh["cap_usd"] + 1e-4:
                dim_status["11_budget_allocation"] = "FAIL"
                issues.append(f"Shared cap exceeded: {sh_sum} > {sh['cap_usd']}")

        # 9. A/B comparison validity
        expected_ab_ids = {
            r["comparison_id"]
            for did in perf_bundle["deliveries_by_id"].keys()
            for r in self.repo.ab_by_delivery.get(did, [])
            if r["reported_on"] <= as_of
        }
        reported_ab_ids = {c.get("comparison_id") for c in cmps if c.get("status") == "analyzed"}
        if expected_ab_ids - reported_ab_ids:
            dim_status["9_ab_comparison_validity"] = "FAIL"
            issues.append(f"Missing analyzed A/B comparisons: {sorted(expected_ab_ids - reported_ab_ids)}")
        if parsed_rules.get("wants_test_proposal") and not parsed_rules.get("conditional_zero_test_ad"):
            if not any(c.get("status") == "proposed" for c in cmps):
                dim_status["9_ab_comparison_validity"] = "PARTIAL"
                partial_notes.append("Question requested a test proposal, none generated")
        for c in cmps:
            if c.get("status") == "proposed" and parsed_rules.get("test_slots"):
                if "fits_budget" not in c:
                    dim_status["9_ab_comparison_validity"] = "PARTIAL"
                    partial_notes.append("Proposed test missing fits_budget check despite pricing")

        # 10 & 16. Creative evidence & uncertainty / VLM limitation checks
        if trace:
            vlm_unverified = [
                k for k, v in (trace.get("creative_checks") or {}).items()
                if isinstance(v, dict) and v.get("visual_unverified")
            ]
            if vlm_unverified:
                dim_status["10_creative_evidence"] = "PARTIAL"
                dim_status["16_uncertainty_handling"] = "PARTIAL"
                partial_notes.append(
                    f"Visual semantic check ({', '.join(vlm_unverified)}) unverified without VLM; spend withheld honestly"
                )

        # 15. Rationale quality check
        if len(rationale) < 20:
            dim_status["15_rationale_quality"] = "PARTIAL"
            partial_notes.append("Rationale too short")

        # Ground-truth sample comparison if supplied
        sample_match = None
        if ground_truth_row is not None:
            gt_allocs = json.loads(ground_truth_row["allocations_json"])
            gt_unalloc = float(ground_truth_row["unallocated_budget_usd"])
            pred_set = {(a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2)) for a in allocs}
            gt_set = {(a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2)) for a in gt_allocs}
            alloc_exact = (pred_set == gt_set) and (abs(unalloc - gt_unalloc) < 1e-2)
            sample_match = {
                "alloc_exact": alloc_exact,
                "pred_allocs": sorted(pred_set),
                "gt_allocs": sorted(gt_set),
                "pred_unalloc": unalloc,
                "gt_unalloc": gt_unalloc,
            }
            if not alloc_exact:
                dim_status["7_primary_objective"] = "PARTIAL"
                partial_notes.append(
                    f"Sample allocation differs from worked plan: pred={sorted(pred_set)} unalloc={unalloc} vs gt={sorted(gt_set)} unalloc={gt_unalloc}"
                )

        # Optional LLM-assisted qualitative check when configured
        if self.llm_client.is_llm_enabled:
            prompt_tmpl = (PROMPTS_DIR / "evaluator_prompt.md").read_text(encoding="utf-8") if (PROMPTS_DIR / "evaluator_prompt.md").is_file() else ""
            llm_eval = self.llm_client.generate_json(
                case_id=cid,
                purpose="evaluator_qualitative_review",
                system_prompt="You are a strict marketing analytics evaluator.",
                user_prompt=f"{prompt_tmpl}\nQuestion: {request['question']}\nAllocations: {allocs}\nRationale: {rationale}\nReturn JSON: {{\"qualitative_ok\": true/false, \"note\": \"short note\"}}",
            )
            if llm_eval and llm_eval.get("qualitative_ok") is False:
                dim_status["15_rationale_quality"] = "PARTIAL"
                partial_notes.append(f"LLM review: {llm_eval.get('note', '')}")

        # Final Verdict (never blindly mark PASS if any FAIL or PARTIAL exists)
        if any(v == "FAIL" for v in dim_status.values()):
            verdict = "FAIL"
            reason = "; ".join(issues[:4])
        elif any(v == "PARTIAL" for v in dim_status.values()):
            verdict = "PARTIAL"
            reason = "; ".join(partial_notes[:4])
        else:
            verdict = "PASS"
            reason = (
                f"All 16 checks passed: allocated ${tot_alloc:.0f} (${unalloc:.0f} unallocated) within cutoff {as_of}, "
                f"scope/ad limits, and {sec_name} {sec_op} {sec_lim}%."
            )

        return {
            "case_id": cid,
            "verdict": verdict,
            "dimensions": dim_status,
            "reason": reason,
            "sample_match": sample_match,
        }
