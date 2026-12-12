"""A/B Comparison Analysis Tool: pools arms, detects confounding, and checks future test feasibility."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from utils.database import DatasetRepository


def _detect_varied_and_confounders(
    ab_rows: List[dict],
    ads_by_id: Dict[str, dict],
    deliveries_by_id: Dict[str, dict],
    scopes_by_id: Dict[str, dict],
    creatives_by_ad: Dict[str, dict],
) -> Dict[str, Any]:
    """Identify what varied across arms and whether multiple elements changed simultaneously."""
    arm_ids = sorted({r["arm_id"] for r in ab_rows})
    arms_detail: Dict[str, List[dict]] = {a: [] for a in arm_ids}
    for r in ab_rows:
        arms_detail[r["arm_id"]].append(r)

    ad_ids_per_arm = {
        a: sorted({deliveries_by_id[r["delivery_id"]]["ad_id"] for r in rows if r["delivery_id"] in deliveries_by_id})
        for a, rows in arms_detail.items()
    }
    scope_ids_per_arm = {
        a: sorted({deliveries_by_id[r["delivery_id"]]["scope_id"] for r in rows if r["delivery_id"] in deliveries_by_id})
        for a, rows in arms_detail.items()
    }

    varied: List[str] = []
    held_fixed: List[str] = []
    confounded_factors: List[str] = []

    if len(arm_ids) >= 2:
        a1, a2 = arm_ids[0], arm_ids[1]
        ad1 = ads_by_id.get(ad_ids_per_arm[a1][0], {}) if ad_ids_per_arm[a1] else {}
        ad2 = ads_by_id.get(ad_ids_per_arm[a2][0], {}) if ad_ids_per_arm[a2] else {}

        copy1 = (ad1.get("ad_copy") or "") if isinstance(ad1.get("ad_copy"), str) else ""
        copy2 = (ad2.get("ad_copy") or "") if isinstance(ad2.get("ad_copy"), str) else ""
        cta1 = (ad1.get("cta") or "") if isinstance(ad1.get("cta"), str) else ""
        cta2 = (ad2.get("cta") or "") if isinstance(ad2.get("cta"), str) else ""
        mp1 = (ad1.get("media_path") or "") if isinstance(ad1.get("media_path"), str) else ""
        mp2 = (ad2.get("media_path") or "") if isinstance(ad2.get("media_path"), str) else ""

        c1 = creatives_by_ad.get(ad1.get("ad_id", ""), {})
        c2 = creatives_by_ad.get(ad2.get("ad_id", ""), {})

        if copy1 != copy2:
            if c1.get("copy_language") != c2.get("copy_language"):
                varied.append(f"ad copy language ({c1.get('copy_language')} vs {c2.get('copy_language')})")
            else:
                varied.append("ad copy")
        else:
            held_fixed.append("copy")

        if cta1 != cta2:
            varied.append(f"CTA ({cta1 or 'none'} vs {cta2 or 'none'})")
        else:
            held_fixed.append("CTA")

        if bool(mp1) != bool(mp2):
            varied.append("video attached versus text only" if (mp1.endswith(".mp4") or mp2.endswith(".mp4")) else "media attached versus text only")
        elif mp1 != mp2:
            varied.append("creative asset / visual presentation")
        else:
            # Check if played video window differed despite same master mp4
            pw1 = c1.get("played_window")
            pw2 = c2.get("played_window")
            if pw1 and pw2 and (pw1["min_start_ms"] != pw2["min_start_ms"] or pw1["max_end_ms"] != pw2["max_end_ms"]):
                varied.append(
                    f"served video playback window ({pw1['min_start_ms']/1000:.1f}s-{pw1['max_end_ms']/1000:.1f}s vs {pw2['min_start_ms']/1000:.1f}s-{pw2['max_end_ms']/1000:.1f}s)"
                )
            else:
                held_fixed.append("media")

        if scope_ids_per_arm[a1] != scope_ids_per_arm[a2]:
            varied.append("scope / audience / placement")
        else:
            held_fixed.extend(["audience", "placement"])

    # Also parse text descriptions in changed_element & held_fixed
    combined_changed = " ".join(r.get("changed_element", "") for r in ab_rows).lower()
    combined_fixed = " ".join(r.get("held_fixed", "") for r in ab_rows).lower()
    if "flavor" in combined_changed or ("cup" in combined_changed and "composition" in combined_changed):
        confounded_factors.extend(["flavor", "composition"])
    if "cta difference" in combined_changed:
        confounded_factors.append("CTA")
    if "different advertised pdf edition and destination" in combined_changed:
        confounded_factors.extend(["PDF edition", "destination"])
    if "both" in combined_changed and ("changed" in combined_changed or "differ" in combined_changed):
        confounded_factors.append("multiple creative changes")
    if "spend" in combined_fixed and "spend" not in held_fixed:
        held_fixed.append("spend")
    if "offer" in combined_fixed and "offer" not in held_fixed:
        held_fixed.append("offer")

    is_confounded = len(varied) > 1 or len(set(confounded_factors)) > 1
    return {
        "varied": varied or ["ad variant"],
        "held_fixed": held_fixed,
        "is_confounded": is_confounded,
        "confounded_factors": sorted(set(confounded_factors)),
        "changed_element_notes": [r["changed_element"] for r in ab_rows],
        "held_fixed_notes": [r["held_fixed"] for r in ab_rows],
        "assignment_notes": [r["assignment_method"] for r in ab_rows],
    }


class ComparisonAnalysisTool:
    """Retrieves completed A/B comparisons and evaluates proposed experiment feasibility."""

    def __init__(self, repo: DatasetRepository) -> None:
        self.repo = repo

    def analyze_completed_comparisons(
        self,
        delivery_ids: List[str],
        as_of: str,
        secondary_metric: str,
        secondary_operator: str,
        secondary_limit_pct: float,
        creatives_by_ad: Dict[str, dict],
        perf_deliveries_by_id: Dict[str, dict],
    ) -> List[dict]:
        """Analyze all ab_tests linked to case deliveries and visible by as_of."""
        comp_ids = sorted(
            {
                r["comparison_id"]
                for did in delivery_ids
                for r in self.repo.ab_by_delivery.get(did, [])
                if r["reported_on"] <= as_of
            }
        )
        results: List[dict] = []
        for cid in comp_ids:
            rows = [r for r in self.repo.ab_by_comparison.get(cid, []) if r["reported_on"] <= as_of]
            if not rows:
                continue

            arm_ids = sorted({r["arm_id"] for r in rows})
            arms_summary: Dict[str, dict] = {}
            for aid in arm_ids:
                a_rows = [r for r in rows if r["arm_id"] == aid]
                dids = [r["delivery_id"] for r in a_rows]
                d_objs = [perf_deliveries_by_id[d] for d in dids if d in perf_deliveries_by_id]
                ad_ids = sorted({d["ad_id"] for d in d_objs})
                spend = round(sum(d["spend_usd"] for d in d_objs), 2)
                clicks = sum(d["clicks"] for d in d_objs)
                impr = sum(d["impressions"] for d in d_objs)

                out_ready = all(d["outcome"]["status"] == "confirmed" for d in d_objs) and len(d_objs) > 0
                outcomes = sum(int(d["outcome"]["count"]) for d in d_objs) if out_ready else None
                out_pending = any(d["outcome"]["status"] == "pending" for d in d_objs)
                out_settles = max((d["outcome"]["settles_on"] for d in d_objs if d["outcome"].get("settles_on")), default=None)

                sec_snaps = [d["secondary_by_metric"].get(secondary_metric) for d in d_objs]
                sec_snaps = [s for s in sec_snaps if s is not None]
                if len(sec_snaps) == len(d_objs) and len(sec_snaps) > 0 and all(s["status"] == "confirmed" for s in sec_snaps):
                    num = sum(int(s["numerator"]) for s in sec_snaps)
                    den = sum(int(s["denominator"]) for s in sec_snaps)
                    sec_val = round(100.0 * num / den, 2) if den > 0 else None
                    sec_status = "confirmed" if den > 0 else "unavailable"
                    meets = (
                        (sec_val <= secondary_limit_pct if secondary_operator == "<=" else sec_val >= secondary_limit_pct)
                        if sec_val is not None
                        else None
                    )
                elif any(s["status"] == "pending" for s in sec_snaps):
                    num = None
                    dens = [s["denominator"] for s in sec_snaps if s.get("denominator") is not None]
                    den = sum(int(x) for x in dens) if len(dens) == len(sec_snaps) else None
                    sec_val = None
                    sec_status = "pending"
                    meets = None
                else:
                    num, den, sec_val, sec_status, meets = None, None, None, "unavailable", None

                cpo = round(spend / outcomes, 2) if (outcomes is not None and outcomes > 0) else None
                arms_summary[aid] = {
                    "arm_id": aid,
                    "ad_ids": ad_ids,
                    "delivery_ids": dids,
                    "spend_usd": spend,
                    "impressions": impr,
                    "clicks": clicks,
                    "qualifying_outcomes": outcomes,
                    "outcome_status": "confirmed" if out_ready else ("pending" if out_pending else "unavailable"),
                    "outcome_settles_on": out_settles,
                    "cost_per_outcome_usd": cpo,
                    "secondary_metric": secondary_metric,
                    "secondary_numerator": num,
                    "secondary_denominator": den,
                    "secondary_value_pct": sec_val,
                    "secondary_status": sec_status,
                    "meets_limit": meets,
                    "per_delivery": [
                        {
                            "delivery_id": d["delivery_id"],
                            "ad_id": d["ad_id"],
                            "spend_usd": d["spend_usd"],
                            "outcomes": d["outcome"]["count"],
                            "outcome_status": d["outcome"]["status"],
                            "sec_num": (d["secondary_by_metric"].get(secondary_metric) or {}).get("numerator"),
                            "sec_den": (d["secondary_by_metric"].get(secondary_metric) or {}).get("denominator"),
                        }
                        for d in d_objs
                    ],
                }

            struct = _detect_varied_and_confounders(
                rows, self.repo.ads_by_id, self.repo.deliveries_by_id, self.repo.scopes_by_id, creatives_by_ad
            )
            results.append(
                {
                    "comparison_id": cid,
                    "reported_on": max(r["reported_on"] for r in rows),
                    "arms": arm_ids,
                    "arms_detail": arms_summary,
                    "varied": struct["varied"],
                    "held_fixed": struct["held_fixed"],
                    "is_confounded": struct["is_confounded"],
                    "confounded_factors": struct["confounded_factors"],
                    "changed_element_notes": struct["changed_element_notes"],
                    "held_fixed_notes": struct["held_fixed_notes"],
                    "assignment_notes": struct["assignment_notes"],
                }
            )
        return results

    def evaluate_test_slot_feasibility(
        self,
        slot_spec: dict,
        available_budget_usd: float,
        as_of: str,
        default_deadline: Optional[str] = None,
    ) -> dict:
        """Compute exact cost, sample, daily delivery, and settlement timeline feasibility for a test slot."""
        per_arm_media = float(slot_spec.get("per_arm_media_usd") or 0.0)
        setup_fee = float(slot_spec.get("setup_fee_usd") or 0.0)
        total_cost = round(slot_spec.get("fixed_total_cost_usd") or (2.0 * per_arm_media + setup_fee), 2)

        fits_budget = available_budget_usd >= total_cost - 1e-6
        shortfall_usd = round(max(0.0, total_cost - available_budget_usd), 2)
        surplus_usd = round(max(0.0, available_budget_usd - total_cost), 2)

        needed = slot_spec.get("needed_per_arm")
        avail_pool = slot_spec.get("available_per_arm")
        daily_cap = slot_spec.get("daily_per_arm")
        review_days = slot_spec.get("review_days")
        start_date_s = slot_spec.get("start_date") or as_of
        deadline_s = slot_spec.get("result_deadline") or default_deadline

        fits_capacity = True
        if needed is not None and avail_pool is not None:
            fits_capacity = int(avail_pool) >= int(needed)

        delivery_days = None
        result_date = None
        fits_deadline = None
        if needed is not None and daily_cap is not None and int(daily_cap) > 0 and review_days is not None:
            delivery_days = math.ceil(int(needed) / int(daily_cap))
            start_dt = datetime.strptime(start_date_s, "%Y-%m-%d").date()
            res_dt = start_dt + timedelta(days=delivery_days + int(review_days))
            result_date = res_dt.isoformat()
            if deadline_s:
                fits_deadline = result_date <= deadline_s

        return {
            "slot_name": slot_spec.get("name", "proposed_test"),
            "estimated_cost_usd": total_cost,
            "per_arm_media_usd": per_arm_media,
            "setup_fee_usd": setup_fee,
            "available_for_test_usd": round(available_budget_usd, 2),
            "fits_budget": fits_budget,
            "shortfall_usd": shortfall_usd,
            "surplus_usd": surplus_usd,
            "needed_per_arm": needed,
            "available_per_arm": avail_pool,
            "daily_per_arm": daily_cap,
            "delivery_days": delivery_days,
            "review_days": review_days,
            "start_date": start_date_s,
            "expected_result_date": result_date,
            "result_deadline": deadline_s,
            "fits_capacity": fits_capacity,
            "fits_deadline": fits_deadline,
        }
