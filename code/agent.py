"""Central Marketing Decision Agent orchestrating all tools, reasoning, optimization, and validation."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from analysis.budget_optimizer import optimize_budget
from analysis.constraints import ConstraintValidator
from analysis.marketing_reasoning import evaluate_creative_compliance, synthesize_case_plan
from analysis.request_parser import parse_request_rules
from config import RuntimeConfig, get_runtime_config
from llm_client import LLMClient
from tools.brief_retrieval import CampaignBriefTool
from tools.comparison_analysis import ComparisonAnalysisTool
from tools.creative_inspection import CreativeInspectionTool
from tools.performance_retrieval import PerformanceRetrievalTool
from tools.scope_retrieval import ScopeRetrievalTool
from utils.database import DatasetRepository


class MarketingDecisionAgent:
    """Modular AI & deterministic marketing decision engine."""

    def __init__(
        self,
        repo: Optional[DatasetRepository] = None,
        config: Optional[RuntimeConfig] = None,
    ) -> None:
        self.repo = repo or DatasetRepository()
        self.config = config or get_runtime_config()
        self.llm_client = LLMClient(self.config)
        self.brief_tool = CampaignBriefTool()
        self.scope_tool = ScopeRetrievalTool(self.repo)
        self.perf_tool = PerformanceRetrievalTool(self.repo)
        self.creative_tool = CreativeInspectionTool(self.repo, llm_client=self.llm_client)
        self.comparison_tool = ComparisonAnalysisTool(self.repo)
        self.validator = ConstraintValidator(self.repo)

    def _preload_case_media(self, requests: List[dict]) -> None:
        """Pre-index all media referenced by the request batch in a single fast WinRT OCR pass."""
        ad_ids = set()
        extra_ts: Dict[str, List[float]] = {}
        for req in requests:
            cid = req["case_id"]
            for sc in self.repo.scopes_by_case.get(cid, []):
                for d in self.repo.deliveries_by_scope.get(sc["scope_id"], []):
                    aid = d["ad_id"]
                    ad_ids.add(aid)
                    ad = self.repo.get_ad(aid) or {}
                    mp = ad.get("media_path") or ""
                    for vs in self.repo.vseg_by_delivery.get(d["delivery_id"], []):
                        mid_s = (vs["segment_start_ms"] + vs["segment_end_ms"]) / 2000.0
                        for f in mp.splitlines():
                            if f.strip():
                                extra_ts.setdefault(f.strip(), []).append(mid_s)

        # Also include campaign peer ads
        for aid, ad in self.repo.ads_by_id.items():
            if ad.get("ad_source") == "peer":
                ad_ids.add(aid)

        all_paths = []
        for aid in sorted(ad_ids):
            ad = self.repo.get_ad(aid) or {}
            mp = ad.get("media_path") or ""
            for f in mp.splitlines():
                if f.strip():
                    all_paths.append(f.strip())
        self.creative_tool.ensure_media_indexed(sorted(set(all_paths)), extra_ts)

    def process_case(self, request: dict) -> Dict[str, Any]:
        """Execute full retrieval -> inspection -> reasoning -> optimization -> validation pipeline."""
        cid = request["case_id"]
        camp_id = request["campaign_id"]
        as_of = str(request["as_of"])

        brief = self.brief_tool.retrieve(camp_id)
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

        # Inspect creatives for all ads in the case deliveries + campaign peer ads if peer/creative requested
        creatives_by_ad: Dict[str, dict] = {}
        ad_deliveries: Dict[str, List[str]] = {}
        ad_scope_langs: Dict[str, Optional[str]] = {}
        for d in perf_bundle["deliveries"]:
            ad_deliveries.setdefault(d["ad_id"], []).append(d["delivery_id"])
            sc = scope_bundle["by_id"].get(d["scope_id"], {})
            if sc.get("eligible"):
                ad_scope_langs.setdefault(d["ad_id"], sc.get("language"))

        for aid, dids in ad_deliveries.items():
            creatives_by_ad[aid] = self.creative_tool.inspect_ad(
                ad_id=aid,
                delivery_ids=dids,
                scope_language=ad_scope_langs.get(aid),
                as_of=as_of,
            )

        # Inspect peer reference delivery if named in question
        peer_ref_detail = None
        if parsed_rules.get("ref_delivery_id"):
            peer_ref_detail = self.perf_tool.retrieve_delivery_record(
                parsed_rules["ref_delivery_id"], request["success_event"], as_of
            )
            if peer_ref_detail and peer_ref_detail["ad_id"] not in creatives_by_ad:
                creatives_by_ad[peer_ref_detail["ad_id"]] = self.creative_tool.inspect_ad(
                    ad_id=peer_ref_detail["ad_id"],
                    delivery_ids=[peer_ref_detail["delivery_id"]],
                    as_of=as_of,
                )

        # Include campaign peer ads when question asks for a new creative brief or references peer creatives
        if (
            "new still-image ad" in request["question"].lower()
            or "new creative" in request["question"].lower()
            or parsed_rules.get("peer_mentioned")
        ):
            for ad in self.repo.ads_by_campaign.get(camp_id, []):
                if ad.get("ad_source") == "peer" and ad["ad_id"] not in creatives_by_ad:
                    creatives_by_ad[ad["ad_id"]] = self.creative_tool.inspect_ad(ad["ad_id"], as_of=as_of)

        # Evaluate creative & placement compliance per (scope_id, ad_id)
        creative_checks: Dict[tuple, dict] = {}
        cands_by_scope: Dict[str, List[dict]] = {}
        for cand in perf_bundle["candidates"]:
            cands_by_scope.setdefault(cand["scope_id"], []).append(creatives_by_ad.get(cand["ad_id"], {}))

        for cand in perf_bundle["candidates"]:
            sid, aid = cand["scope_id"], cand["ad_id"]
            sc = scope_bundle["by_id"].get(sid, {})
            cr = creatives_by_ad.get(aid, {})
            creative_checks[(sid, aid)] = evaluate_creative_compliance(
                request=request,
                cand=cand,
                scope=sc,
                creative=cr,
                parsed_rules=parsed_rules,
                all_scope_creatives=cands_by_scope.get(sid, []),
                llm_client=self.llm_client,
            )

        # Analyze completed A/B comparisons visible by as_of
        ab_analyzed = self.comparison_tool.analyze_completed_comparisons(
            delivery_ids=list(perf_bundle["deliveries_by_id"].keys()),
            as_of=as_of,
            secondary_metric=request["secondary_metric"],
            secondary_operator=request["secondary_operator"],
            secondary_limit_pct=float(request["secondary_limit_pct"]),
            creatives_by_ad=creatives_by_ad,
            perf_deliveries_by_id=perf_bundle["deliveries_by_id"],
        )

        # Optimize budget deterministically
        opt_result = optimize_budget(
            request=request,
            scope_bundle=scope_bundle,
            perf_bundle=perf_bundle,
            parsed_rules=parsed_rules,
            creative_checks=creative_checks,
        )

        # Synthesize output fields
        synth = synthesize_case_plan(
            request=request,
            brief=brief,
            scope_bundle=scope_bundle,
            perf_bundle=perf_bundle,
            creatives_by_ad=creatives_by_ad,
            creative_checks=creative_checks,
            ab_analyzed=ab_analyzed,
            parsed_rules=parsed_rules,
            opt_result=opt_result,
            comparison_tool=self.comparison_tool,
            peer_ref_detail=peer_ref_detail,
            llm_client=self.llm_client,
        )

        output_record = {
            "case_id": cid,
            "allocations_json": opt_result["allocations"],
            "unallocated_budget_usd": opt_result["unallocated_budget_usd"],
            "decision_metrics_json": synth["decision_metrics_json"],
            "creative_recommendations_json": synth["creative_recommendations_json"],
            "comparisons_json": synth["comparisons_json"],
            "evidence_refs_json": synth["evidence_refs_json"],
            "rationale": synth["rationale"],
        }

        if self.llm_client.is_llm_enabled:
            self.llm_client.usage.llm_cases += 1
        else:
            self.llm_client.usage.fallback_cases += 1

        validation = self.validator.validate(
            request=request,
            scope_bundle=scope_bundle,
            perf_bundle=perf_bundle,
            parsed_rules=parsed_rules,
            creative_checks=creative_checks,
            output_record=output_record,
        )

        trace = {
            "case_id": cid,
            "campaign_id": camp_id,
            "as_of": as_of,
            "decision_deadline": request["decision_deadline"],
            "budget_usd": request["budget_usd"],
            "objective": request["objective"],
            "model_provider": self.config.provider,
            "model_name": self.config.model_name,
            "llm_enabled": self.llm_client.is_llm_enabled,
            "vlm_enabled": self.llm_client.is_vlm_enabled,
            "brief_source": brief["source_file"],
            "eligible_scopes": [s["scope_id"] for s in scope_bundle["eligible_bookable"]],
            "zero_cap_scopes": [s["scope_id"] for s in scope_bundle["eligible_zero_cap"]],
            "ineligible_scopes": [s["scope_id"] for s in scope_bundle["ineligible_scopes"]],
            "parsed_rules": {
                k: v for k, v in parsed_rules.items() if k != "analytical_flags"
            },
            "creative_checks": {
                f"{sid}::{aid}": {k: (list(v) if isinstance(v, set) else v) for k, v in chk.items()}
                for (sid, aid), chk in creative_checks.items()
            },
            "ab_comparisons_analyzed": [c["comparison_id"] for c in ab_analyzed],
            "disqualified_candidates": {
                f"{sid}::{aid}": reasons for (sid, aid), reasons in opt_result["disqualified"].items()
            },
            "validation": validation,
            "output_summary": {
                "allocations_json": output_record["allocations_json"],
                "unallocated_budget_usd": output_record["unallocated_budget_usd"],
                "comparisons_count": len(output_record["comparisons_json"]),
                "creative_recs_count": len(output_record["creative_recommendations_json"]),
                "evidence_refs_count": len(output_record["evidence_refs_json"]),
            },
        }
        return {"output": output_record, "trace": trace}

    def run_batch(self, requests: List[dict]) -> tuple[List[dict], List[dict], dict]:
        """Run agent across a batch of marketing requests and return outputs, traces, and usage summary."""
        self._preload_case_media(requests)
        outputs: List[dict] = []
        traces: List[dict] = []
        for req in requests:
            res = self.process_case(req)
            outputs.append(res["output"])
            traces.append(res["trace"])
        usage_summary = self.llm_client.usage.summarize(len(requests))
        usage_summary["provider"] = self.config.provider
        usage_summary["model_name"] = self.config.model_name
        usage_summary["llm_enabled"] = self.config.use_llm
        usage_summary["vlm_enabled"] = self.config.use_vlm
        return outputs, traces, usage_summary
