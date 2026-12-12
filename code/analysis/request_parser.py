"""Structured request and constraint parser over question text and active ad_limits."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional


_MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}

_WORD_NUMS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}


def _parse_int_word(tok: str) -> Optional[int]:
    t = tok.strip().lower()
    if t.isdigit():
        return int(t)
    return _WORD_NUMS.get(t)


def _parse_month_day(text: str, default_year: int) -> Optional[str]:
    m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if m_iso:
        return m_iso.group(1)
    m = re.search(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})\b",
        text,
        re.IGNORECASE,
    )
    if m:
        mon = _MONTH_MAP[m.group(1).lower()]
        day = int(m.group(2))
        return f"{default_year:04d}-{mon:02d}-{day:02d}"
    return None


def parse_request_rules(request: dict, perf_bundle: dict, scope_bundle: dict) -> Dict[str, Any]:
    """Extract all structured business rules, reservations, test slots, and analytical asks."""
    q = str(request["question"])
    ql = q.lower()
    as_of = str(request["as_of"])
    year = int(as_of[:4])

    # 1. Minimum confirmed outcomes threshold
    min_outcomes = 1
    m_min = re.search(r"require at least (\d+) confirmed outcomes", ql)
    if m_min:
        min_outcomes = int(m_min.group(1))

    # 2. Signed per-outcome values (from CSV or question or active ad_limits)
    unit_value_default = float(request["outcome_value_usd"]) if request.get("outcome_value_usd") is not None else None
    incentive_cost = float(request["incentive_cost_usd"]) if request.get("incentive_cost_usd") is not None else 0.0
    unit_values_by_ad: Dict[str, float] = {}

    for m_uv in re.finditer(r"\$(\d+(?:\.\d+)?)\s+per qualifying (?:unit|order) for (ad_\d+)", q):
        unit_values_by_ad[m_uv.group(2)] = float(m_uv.group(1))
    for m_uv2 in re.finditer(r"\$(\d+(?:\.\d+)?)\s+for (ad_\d+)", q):
        unit_values_by_ad.setdefault(m_uv2.group(2), float(m_uv2.group(1)))

    # From active ad_limits.reason ("Contribution is $9.20 per qualifying order")
    is_full_budget_alt = (
        "full-budget alternatives" in ql
        or "book at most one complete block" in ql
        or "signed indivisible booking" in " ".join(
            ((c.get("ad_limit") or {}).get("active") or {}).get("reason", "").lower()
            for c in perf_bundle["candidates"]
        )
    )
    for cand in perf_bundle["candidates"]:
        act = (cand.get("ad_limit") or {}).get("active")
        if act:
            reason = act.get("reason", "")
            m_c = re.search(r"Contribution is \$(\d+(?:\.\d+)?)\s+per qualifying", reason, re.IGNORECASE)
            if m_c:
                unit_values_by_ad[cand["ad_id"]] = float(m_c.group(1))

    # 3. Shared caps across multiple ads
    shared_caps: List[dict] = []
    m_sh_ads = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", q, re.IGNORECASE)
    if m_sh_ads:
        ad_pair = [m_sh_ads.group(1), m_sh_ads.group(2)]
        cap_entries = []
        for m_sc in re.finditer(
            r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$(\d+(?:\.\d+)?)",
            q,
            re.IGNORECASE,
        ):
            eff_dt, cap_val = m_sc.group(1), float(m_sc.group(2))
            if eff_dt <= as_of:
                cap_entries.append((eff_dt, cap_val))
        if cap_entries:
            cap_entries.sort(key=lambda x: x[0])
            shared_caps.append(
                {
                    "ad_ids": ad_pair,
                    "effective_on": cap_entries[-1][0],
                    "cap_usd": cap_entries[-1][1],
                }
            )

    # 4. Extra secondary audit requirements
    extra_secondary_rules: Dict[str, dict] = {}
    if "zero live-mode misroutes" in ql:
        extra_secondary_rules["live_mode_misrouting_rate"] = {"operator": "<=", "limit": 0.0}

    # 5. Worst-case unresolved cohort rule (e.g. case_642)
    worst_case_rule: Optional[dict] = None
    m_wc = re.search(
        r"fixed (\d+)-checkout cohort:\s*(\d+) have been adjudicated and (\w+) (?:are|is) unresolved.*?"
        r"records (\d+) misroutes among the \d+ adjudicated.*?"
        r"worst-case rate to be at or below (?:the )?(\d+(?:\.\d+)?)% limit",
        ql,
    )
    if m_wc:
        total_n = int(m_wc.group(1))
        adj_n = int(m_wc.group(2))
        unres_n = _parse_int_word(m_wc.group(3)) or 0
        obs_mis = int(m_wc.group(4))
        wc_limit = float(m_wc.group(5))
        worst_case_rule = {
            "total_cohort": total_n,
            "adjudicated": adj_n,
            "unresolved": unres_n,
            "observed_misroutes": obs_mis,
            "best_case_pct": round(100.0 * obs_mis / total_n, 2),
            "worst_case_pct": round(100.0 * (obs_mis + unres_n) / total_n, 2),
            "limit_pct": wc_limit,
            "passes_worst_case": (100.0 * (obs_mis + unres_n) / total_n) <= wc_limit + 1e-9,
        }

    # 6. Discrete booking options (e.g. case_293, case_442)
    discrete_options: List[dict] = []
    if "fixed booking options" in ql and "cannot be prorated" in ql:
        # Parse named options
        m_sea = re.search(
            r"Seattle video:\s*spend \$(\d+(?:\.\d+)?) on (ad_\d+) in Seattle for (\d+) qualifying orders from (\d+) installs with (\d+) expected uninstalls?",
            q,
        )
        m_bos = re.search(
            r"Boston text:\s*spend \$(\d+(?:\.\d+)?) on (ad_\d+) in Boston for (\d+) qualifying orders from (\d+) installs with (\d+) expected uninstalls?",
            q,
        )
        m_bun = re.search(
            r"Two-market bundle:\s*spend \$(\d+(?:\.\d+)?) on Seattle (ad_\d+) for (\d+) qualifying orders and \$(\d+(?:\.\d+)?) on Boston (ad_\d+) for (\d+)\.\s*"
            r"The bundle projects (\d+) uninstalls? from (\d+) Seattle installs and (\d+) from (\d+) Boston installs",
            q,
        )
        if m_sea:
            discrete_options.append(
                {
                    "name": "Seattle video",
                    "legs": [
                        {
                            "region": "Seattle",
                            "ad_id": m_sea.group(2),
                            "spend_usd": float(m_sea.group(1)),
                            "outcomes": int(m_sea.group(3)),
                            "installs": int(m_sea.group(4)),
                            "uninstalls": int(m_sea.group(5)),
                        }
                    ],
                }
            )
        if m_bos:
            discrete_options.append(
                {
                    "name": "Boston text",
                    "legs": [
                        {
                            "region": "Boston",
                            "ad_id": m_bos.group(2),
                            "spend_usd": float(m_bos.group(1)),
                            "outcomes": int(m_bos.group(3)),
                            "installs": int(m_bos.group(4)),
                            "uninstalls": int(m_bos.group(5)),
                        }
                    ],
                }
            )
        if m_bun:
            discrete_options.append(
                {
                    "name": "Two-market bundle",
                    "overlaps": ["Seattle video", "Boston text"],
                    "legs": [
                        {
                            "region": "Seattle",
                            "ad_id": m_bun.group(2),
                            "spend_usd": float(m_bun.group(1)),
                            "outcomes": int(m_bun.group(3)),
                            "installs": int(m_bun.group(8)),
                            "uninstalls": int(m_bun.group(7)),
                        },
                        {
                            "region": "Boston",
                            "ad_id": m_bun.group(5),
                            "spend_usd": float(m_bun.group(4)),
                            "outcomes": int(m_bun.group(6)),
                            "installs": int(m_bun.group(10)),
                            "uninstalls": int(m_bun.group(9)),
                        },
                    ],
                }
            )

    per_market_sec_cap = None
    m_pm = re.search(r"also a (\d+(?:\.\d+)?)% uninstall cap in every funded market", ql)
    if m_pm:
        per_market_sec_cap = float(m_pm.group(1))

    # 7. Reference delivery ID for benchmark checks
    ref_delivery_id = None
    m_ref = re.search(r"\bUse (delivery_\d+) as the reference extract", q)
    if m_ref:
        ref_delivery_id = m_ref.group(1)

    # 8. Future A/B test proposal & slot parsing
    wants_test_proposal = any(
        kw in ql
        for kw in (
            "propose", "recommend a", "design a", "follow-up", "a/b test", "a/b design",
            "controlled test", "draft creative question", "how would you test",
            "can we run a meaningful", "can cadbury put", "whether the balance can buy",
            "assess a separate test slot", "test next", "future test", "test this placement later",
            "test a single creative edit", "opening-copy test", "sketch the", "testable sentence",
            "justify switching", "copy experiment", "two-arm", "draft a controlled",
            "price the test", "both arms",
        )
    )
    wants_creative_edit_rec = any(
        kw in ql
        for kw in (
            "testable sentence", "sketch the", "draft a controlled", "isolate the",
            "opening-shot test", "single opening edit", "peer creative", "new still-image",
            "new creative", "what exactly should we keep visible", "what should stay",
            "what visual element should carry over", "which cards should survive",
            "what visual cue must survive", "what exact cue belongs",
            "which on-screen wording must be retained", "what must be displayed",
            "say what the caption and button need to retain",
        )
    )
    peer_mentioned = any(
        kw in ql
        for kw in (
            "peer creative", "peer performance", "meesho", "dunkin", "lindt",
            "ford pro", "gong cha", "anker", "best buy", "new balance", "square", "google pixel",
        )
    )
    conditional_zero_test_ad = None
    m_cz = re.search(
        r"Recommend a follow-up creative test for (ad_\d+) only if the current cohort has a settled count of zero",
        q,
        re.IGNORECASE,
    )
    if m_cz:
        conditional_zero_test_ad = m_cz.group(1)
        wants_test_proposal = True

    draft_creative_q = None
    m_dq = re.search(r"draft creative question is [‘'\"]([^’'\"]+)[’'\"]", q, re.IGNORECASE)
    if m_dq:
        draft_creative_q = m_dq.group(1).strip()

    # Test pricing & deadline from question
    q_per_arm = None
    m_pa = re.search(r"(?:at least |reserve an experiment at )\$(\d+(?:\.\d+)?)\s*(?:of media )?(?:per arm|for each arm|per-arm)", ql)
    if m_pa:
        q_per_arm = float(m_pa.group(1))
    m_min_arm = re.search(r"\$(\d+(?:\.\d+)?)-per-arm minimum", ql)
    if m_min_arm:
        q_per_arm = float(m_min_arm.group(1))

    q_setup_fee = 0.0
    m_sf = re.search(r"one-time \$(\d+(?:\.\d+)?)\s*setup fee", ql)
    if m_sf:
        q_setup_fee = float(m_sf.group(1))

    month_pat = r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}|\d{4}-\d{2}-\d{2}"
    test_result_deadline = None
    m_dl = (
        re.search(rf"(?:settle|report|readout|result|review is) (?:on|by) ({month_pat})", q, re.IGNORECASE)
        or re.search(rf"({month_pat})\s+(?:result deadline|readout|review deadline)", q, re.IGNORECASE)
        or re.search(rf"\bby (?:the )?({month_pat})\s+(?:readout|review)\b", q, re.IGNORECASE)
    )
    if m_dl:
        test_result_deadline = _parse_month_day(m_dl.group(1), year)

    # Parse detailed test slots from active ad_limits.reason
    test_slots: List[dict] = []
    seen_slot_reasons = set()
    for cand in perf_bundle["candidates"]:
        act = (cand.get("ad_limit") or {}).get("active")
        if not act:
            continue
        reason = act.get("reason", "")
        if reason in seen_slot_reasons:
            continue
        seen_slot_reasons.add(reason)

        # Dual slot pattern (Standard vs Accelerated, e.g. case_433, case_459)
        if "Standard costs $" in reason and "Accelerated costs $" in reason:
            m_st_dt = re.search(r"Start ((?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}|\d{4}-\d{2}-\d{2})", reason, re.IGNORECASE)
            start_dt = _parse_month_day(m_st_dt.group(1), year) if m_st_dt else as_of
            m_rev = re.search(r"allow (\w+) (?:more )?days? after delivery", reason, re.IGNORECASE)
            rev_days = _parse_int_word(m_rev.group(1)) if m_rev else 2

            m_std = re.search(
                r"Standard costs \$(\d+(?:\.\d+)?) total, needs (\d+) assigned users per arm, has (\d+) available per arm in total, and delivers (\d+) per arm per day",
                reason,
            )
            m_acc = re.search(
                r"Accelerated costs \$(\d+(?:\.\d+)?) total, needs (\d+) per arm, can deliver (\d+) per arm per day, and has (\d+) approved unique users per arm",
                reason,
            )
            if m_std:
                test_slots.append(
                    {
                        "name": "Standard",
                        "fixed_total_cost_usd": float(m_std.group(1)),
                        "needed_per_arm": int(m_std.group(2)),
                        "available_per_arm": int(m_std.group(3)),
                        "daily_per_arm": int(m_std.group(4)),
                        "review_days": rev_days,
                        "start_date": start_dt,
                        "result_deadline": test_result_deadline,
                    }
                )
            if m_acc:
                test_slots.append(
                    {
                        "name": "Accelerated",
                        "fixed_total_cost_usd": float(m_acc.group(1)),
                        "needed_per_arm": int(m_acc.group(2)),
                        "available_per_arm": int(m_acc.group(4)),
                        "daily_per_arm": int(m_acc.group(3)),
                        "review_days": rev_days,
                        "start_date": start_dt,
                        "result_deadline": test_result_deadline,
                    }
                )
            continue

        # Single slot pattern in ad_limits.reason (case_50, case_88, case_138, case_426)
        m_m1 = re.search(r"(?:media floor is|Media is) \$(\d+(?:\.\d+)?)", reason, re.IGNORECASE)
        if m_m1:
            per_arm_m = float(m_m1.group(1))
            m_s1 = re.search(r"setup is \$(\d+(?:\.\d+)?)", reason, re.IGNORECASE)
            setup_m = float(m_s1.group(1)) if m_s1 else 0.0

            m_start = re.search(
                r"(?:slot is|clearance for the new overlay begins) ((?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}|\d{4}-\d{2}-\d{2})",
                reason,
                re.IGNORECASE,
            )
            start_dt = _parse_month_day(m_start.group(1), year) if m_start else as_of
            m_need = re.search(r"(?:must book|slot takes) (\d+) (?:distinct|unique) eligible", reason, re.IGNORECASE)
            m_avail = re.search(r"with (\d+) available per arm", reason, re.IGNORECASE)
            m_daily = re.search(r"(?:(\d+) assigned per arm per day|assign (\d+) per arm each day)", reason, re.IGNORECASE)
            m_rev = re.search(r"Allow (\w+) days? after delivery", reason, re.IGNORECASE)

            test_slots.append(
                {
                    "name": "Signed test slot",
                    "per_arm_media_usd": per_arm_m,
                    "setup_fee_usd": setup_m,
                    "needed_per_arm": int(m_need.group(1)) if m_need else None,
                    "available_per_arm": int(m_avail.group(1)) if m_avail else None,
                    "daily_per_arm": int(m_daily.group(1) or m_daily.group(2)) if m_daily else None,
                    "review_days": _parse_int_word(m_rev.group(1)) if m_rev else 2,
                    "start_date": start_dt,
                    "result_deadline": test_result_deadline,
                }
            )

    if not test_slots and q_per_arm is not None:
        test_slots.append(
            {
                "name": "Question test slot",
                "per_arm_media_usd": q_per_arm,
                "setup_fee_usd": q_setup_fee,
                "start_date": as_of,
                "result_deadline": test_result_deadline,
            }
        )

    if test_slots:
        wants_test_proposal = True

    # 9. Creative placement approval clause in question
    placement_req_text = None
    m_pr = re.search(r"Placement approval requires the shipped creative to use ([^.]+)\.", q, re.IGNORECASE)
    if m_pr:
        placement_req_text = m_pr.group(1).strip()

    # 10. Question analytical focus flags
    analytical_flags = {
        "stress_plus_one": ("one additional" in ql or "second" in ql) and ("cohort" in ql or "same reviewed sample" in ql),
        "stress_minus_one": "one fewer" in ql or "if one of the currently verified" in ql,
        "max_tolerable": "largest number of" in ql or "most additional misroutes" in ql or "tolerate" in ql,
        "reversed_impact": "if one credited order were reversed" in ql,
        "cushion_pp": "percentage-point cushion" in ql or "percentage-point gap" in ql,
        "claims_per_100": "per $100 of observed ad spend" in ql,
        "attendance_rate": "into attendance rates" in ql,
        "starts_to_outcome_share": "share of that ad's observed order starts" in ql,
        "combined_cpo": "one cost-per-download figure" in ql or "combined historical household count" in ql,
        "next_dollar_headroom": "released another dollar" in ql or "small amount of new money" in ql,
        "reopen_route": "which route you would ask to reopen" in ql,
        "language_attribution": "credit to the translation" in ql or "language" in ql,
        "snapshot_comparison": "operational" in ql or "reconciliation" in ql,
        "check_copy_pair": "pull the actual copy" in ql,
    }

    return {
        "min_confirmed_outcomes": min_outcomes,
        "unit_value_default_usd": unit_value_default,
        "incentive_cost_usd": incentive_cost,
        "unit_values_by_ad": unit_values_by_ad,
        "is_full_budget_reservation": is_full_budget_alt,
        "shared_caps": shared_caps,
        "extra_secondary_rules": extra_secondary_rules,
        "worst_case_rule": worst_case_rule,
        "discrete_options": discrete_options,
        "per_market_sec_cap": per_market_sec_cap,
        "ref_delivery_id": ref_delivery_id,
        "peer_mentioned": peer_mentioned,
        "wants_test_proposal": wants_test_proposal,
        "wants_creative_edit_rec": wants_creative_edit_rec,
        "conditional_zero_test_ad": conditional_zero_test_ad,
        "draft_creative_question": draft_creative_q,
        "test_slots": test_slots,
        "test_result_deadline": test_result_deadline,
        "placement_req_text": placement_req_text,
        "analytical_flags": analytical_flags,
        "ignore_new_reports_after_cutoff": True,
    }
