"""Deterministic Budget Optimization Engine across standard, reservation, discrete, and shared-cap modes."""

from __future__ import annotations

import itertools
from typing import Any, Dict, List, Optional, Tuple

from analysis.metrics import check_secondary_limit, project_block_outcomes


def _round_amt(x: float) -> float:
    r = round(float(x), 2)
    return int(round(r)) if abs(r - round(r)) < 1e-9 else r


def _evaluate_candidate_eligibility(
    request: dict,
    cand: dict,
    scope: dict,
    parsed_rules: dict,
    creative_check: dict,
) -> Tuple[bool, List[str]]:
    """Determine if (ad, scope) can receive rollout funding at as_of."""
    reasons: List[str] = []
    if not scope["eligible"]:
        reasons.append("ineligible_scope")
    if scope["max_spend_usd"] is not None and scope["max_spend_usd"] <= 0.0:
        reasons.append("scope_zero_cap")

    # Ad limit checks
    act_lim = (cand.get("ad_limit") or {}).get("active")
    if act_lim:
        if act_lim.get("max_spend_usd") is not None and act_lim["max_spend_usd"] <= 0.0:
            reasons.append("ad_limit_zero_cap")
        if act_lim.get("remaining_capacity") is not None and act_lim["remaining_capacity"] <= 0:
            reasons.append("ad_limit_zero_capacity")

    # Creative placement compliance
    if creative_check.get("blocked"):
        reasons.append(f"creative_blocked:{creative_check.get('reason', 'rule_failed')}")

    # Outcome & minimum confirmed outcome checks
    if cand["outcome_status"] != "confirmed":
        reasons.append(f"outcome_{cand['outcome_status']}")
    else:
        q_out = cand.get("qualifying_outcomes") or 0
        min_req = parsed_rules.get("min_confirmed_outcomes", 1)
        if q_out <= 0:
            reasons.append("zero_outcomes")
        elif q_out < min_req:
            reasons.append(f"below_min_outcomes({q_out}<{min_req})")

    # Secondary limit check (with optional worst-case unresolved override)
    sec = cand["primary_secondary"]
    wc = parsed_rules.get("worst_case_rule")
    if sec["status"] != "confirmed":
        if wc and cand["ad_id"] in creative_check.get("worst_case_target_ads", set()):
            if not wc["passes_worst_case"]:
                reasons.append(f"worst_case_rate_exceeds_limit({wc['worst_case_pct']}%>{wc['limit_pct']}%)")
        else:
            reasons.append(f"secondary_{sec['status']}")
    else:
        ok = check_secondary_limit(sec["value_pct"], request["secondary_operator"], float(request["secondary_limit_pct"]))
        if not ok:
            reasons.append(f"secondary_limit_failed({sec['value_pct']}%)")

    # Extra required secondary audits (e.g., zero live-mode misroutes)
    for ex_m, ex_rule in parsed_rules.get("extra_secondary_rules", {}).items():
        ex_s = cand["secondary_by_metric"].get(ex_m)
        if not ex_s or ex_s["status"] != "confirmed":
            reasons.append(f"extra_audit_{ex_m}_unconfirmed")
        else:
            if not check_secondary_limit(ex_s["value_pct"], ex_rule["operator"], ex_rule["limit"]):
                reasons.append(f"extra_audit_{ex_m}_failed({ex_s['value_pct']}%)")

    return len(reasons) == 0, reasons


def optimize_budget(
    request: dict,
    scope_bundle: dict,
    perf_bundle: dict,
    parsed_rules: dict,
    creative_checks: Dict[tuple, dict],
) -> Dict[str, Any]:
    """Produce optimal compliant allocations and unallocated_budget_usd."""
    budget = float(request["budget_usd"])
    objective = request["objective"]
    scopes_by_id = scope_bundle["by_id"]

    # Mode 1: Discrete multi-market options (case_293, case_442)
    if parsed_rules.get("discrete_options"):
        return _optimize_discrete_options(
            request=request,
            budget=budget,
            scope_bundle=scope_bundle,
            perf_bundle=perf_bundle,
            parsed_rules=parsed_rules,
        )

    # Mode 2: Full-budget / single indivisible block alternatives
    if parsed_rules.get("is_full_budget_reservation"):
        return _optimize_single_reservation_block(
            request=request,
            budget=budget,
            scope_bundle=scope_bundle,
            perf_bundle=perf_bundle,
            parsed_rules=parsed_rules,
            creative_checks=creative_checks,
        )

    # Mode 3: Standard multi-placement continuous allocation
    eligible_pool: List[dict] = []
    disqualified: Dict[tuple, List[str]] = {}

    for cand in perf_bundle["candidates"]:
        sid, aid = cand["scope_id"], cand["ad_id"]
        sc = scopes_by_id.get(sid)
        if not sc:
            continue
        ccheck = creative_checks.get((sid, aid), {})
        ok, reasons = _evaluate_candidate_eligibility(request, cand, sc, parsed_rules, ccheck)
        if not ok:
            disqualified[(sid, aid)] = reasons
            continue

        spend = float(cand["spend_usd"])
        outcomes = int(cand["qualifying_outcomes"])
        uv = parsed_rules["unit_values_by_ad"].get(aid, parsed_rules["unit_value_default_usd"])
        inc = parsed_rules["incentive_cost_usd"]

        if objective == "cost_per_outcome":
            # Lower CPO is better -> higher outcomes/spend is better
            score = outcomes / spend if spend > 0 else 0.0
            sort_key = (round(spend / outcomes, 6), -outcomes, sid, aid)
        elif objective == "max_confirmed_outcomes":
            # Higher expected outcomes per dollar (and raw outcomes) is better
            score = outcomes / spend if spend > 0 else 0.0
            sort_key = (-score, -outcomes, sid, aid)
        elif objective == "net_value":
            if uv is None:
                disqualified[(sid, aid)] = ["missing_unit_value"]
                continue
            net_v = outcomes * (float(uv) - inc) - spend
            if net_v <= 0:
                disqualified[(sid, aid)] = [f"non_positive_net_value({net_v:.2f})"]
                continue
            net_per_dollar = net_v / spend if spend > 0 else 0.0
            score = net_per_dollar
            sort_key = (-net_per_dollar, -net_v, sid, aid)
        else:
            score = 0.0
            sort_key = (sid, aid)

        act_lim = (cand.get("ad_limit") or {}).get("active")
        ad_cap = float(act_lim["max_spend_usd"]) if (act_lim and act_lim.get("max_spend_usd") is not None) else None
        scope_cap = float(sc["max_spend_usd"]) if sc["max_spend_usd"] is not None else budget

        eligible_pool.append(
            {
                "scope_id": sid,
                "ad_id": aid,
                "cand": cand,
                "scope": sc,
                "scope_cap": scope_cap,
                "ad_cap": ad_cap,
                "score": score,
                "sort_key": sort_key,
            }
        )

    eligible_pool.sort(key=lambda x: x["sort_key"])

    remaining_budget = budget
    scope_remaining: Dict[str, float] = {
        sid: (float(sc["max_spend_usd"]) if sc["max_spend_usd"] is not None else budget)
        for sid, sc in scopes_by_id.items()
    }

    # Track shared ad caps
    shared_caps = parsed_rules.get("shared_caps", [])
    shared_remaining: List[float] = [float(s["cap_usd"]) for s in shared_caps]

    # Allocate greedily by best marginal efficiency; allow a second ad in a scope ONLY if
    # the prior ad in that scope was constrained by an explicit ad_limit < scope_cap.
    allocations: List[dict] = []
    allocated_scopes_uncapped: set[str] = set()

    for item in eligible_pool:
        if remaining_budget <= 1e-6:
            break
        sid = item["scope_id"]
        aid = item["ad_id"]
        if sid in allocated_scopes_uncapped:
            continue
        sc_rem = scope_remaining.get(sid, 0.0)
        if sc_rem <= 1e-6:
            continue

        cap_limit = sc_rem
        if item["ad_cap"] is not None:
            cap_limit = min(cap_limit, item["ad_cap"])

        for idx_sh, sh in enumerate(shared_caps):
            if aid in sh["ad_ids"]:
                cap_limit = min(cap_limit, shared_remaining[idx_sh])

        alloc = min(remaining_budget, cap_limit)
        if alloc <= 1e-6:
            continue

        alloc_r = _round_amt(alloc)
        allocations.append(
            {
                "ad_variant_id": aid,
                "scope": {"scope_id": sid},
                "allocation_usd": alloc_r,
            }
        )
        remaining_budget = round(remaining_budget - alloc_r, 4)
        scope_remaining[sid] = round(sc_rem - alloc_r, 4)
        for idx_sh, sh in enumerate(shared_caps):
            if aid in sh["ad_ids"]:
                shared_remaining[idx_sh] = round(shared_remaining[idx_sh] - alloc_r, 4)

        # If this ad was NOT capped by a strict ad_limit below scope_cap, close scope to single winner
        if item["ad_cap"] is None or item["ad_cap"] >= item["scope_cap"] - 1e-6:
            allocated_scopes_uncapped.add(sid)

    total_alloc = round(sum(float(a["allocation_usd"]) for a in allocations), 4)
    unalloc = _round_amt(max(0.0, budget - total_alloc))
    return {
        "mode": "standard",
        "allocations": allocations,
        "unallocated_budget_usd": unalloc,
        "disqualified": disqualified,
        "eligible_ranked": eligible_pool,
        "projected_notes": [],
    }


def _optimize_single_reservation_block(
    request: dict,
    budget: float,
    scope_bundle: dict,
    perf_bundle: dict,
    parsed_rules: dict,
    creative_checks: Dict[tuple, dict],
) -> Dict[str, Any]:
    """Evaluate mutually exclusive full-budget reservation blocks (net_value or max_confirmed_outcomes)."""
    objective = request["objective"]
    scopes_by_id = scope_bundle["by_id"]
    disqualified: Dict[tuple, List[str]] = {}
    valid_blocks: List[dict] = []

    for cand in perf_bundle["candidates"]:
        sid, aid = cand["scope_id"], cand["ad_id"]
        sc = scopes_by_id.get(sid)
        if not sc:
            continue
        ccheck = creative_checks.get((sid, aid), {})
        ok, reasons = _evaluate_candidate_eligibility(request, cand, sc, parsed_rules, ccheck)
        if not ok:
            disqualified[(sid, aid)] = reasons
            continue

        act_lim = (cand.get("ad_limit") or {}).get("active")
        block_price = None
        if act_lim and act_lim.get("max_spend_usd") is not None:
            block_price = float(act_lim["max_spend_usd"])
        elif sc["max_spend_usd"] is not None:
            block_price = float(sc["max_spend_usd"])
        else:
            block_price = budget

        if block_price <= 0 or block_price > budget + 1e-6:
            disqualified[(sid, aid)] = [f"block_price_exceeds_budget({block_price}>{budget})"]
            continue
        if sc["max_spend_usd"] is not None and block_price > sc["max_spend_usd"] + 1e-6:
            disqualified[(sid, aid)] = [f"block_price_exceeds_scope_cap({block_price}>{sc['max_spend_usd']})"]
            continue

        proj_outcomes = project_block_outcomes(block_price, cand["spend_usd"], cand["qualifying_outcomes"])
        uv = parsed_rules["unit_values_by_ad"].get(aid, parsed_rules["unit_value_default_usd"])
        inc = parsed_rules["incentive_cost_usd"]

        if objective == "net_value":
            if uv is None:
                disqualified[(sid, aid)] = ["missing_signed_contribution"]
                continue
            net_contrib_per_order = float(uv) - inc
            proj_net_value = round(proj_outcomes * net_contrib_per_order - block_price, 2)
            if proj_net_value <= 0:
                disqualified[(sid, aid)] = [f"negative_projected_net_value({proj_net_value})"]
                continue
            sort_key = (-proj_net_value, -proj_outcomes, block_price, aid)
        else:
            proj_net_value = None
            sort_key = (-proj_outcomes, block_price, aid)

        valid_blocks.append(
            {
                "scope_id": sid,
                "ad_id": aid,
                "block_price": _round_amt(block_price),
                "projected_outcomes": proj_outcomes,
                "projected_net_value": proj_net_value,
                "unit_contribution": uv,
                "incentive_cost": inc,
                "sort_key": sort_key,
            }
        )

    valid_blocks.sort(key=lambda x: x["sort_key"])
    if not valid_blocks:
        return {
            "mode": "single_block_reservation",
            "allocations": [],
            "unallocated_budget_usd": _round_amt(budget),
            "disqualified": disqualified,
            "eligible_ranked": [],
            "projected_notes": [],
        }

    winner = valid_blocks[0]
    allocs = [
        {
            "ad_variant_id": winner["ad_id"],
            "scope": {"scope_id": winner["scope_id"]},
            "allocation_usd": winner["block_price"],
        }
    ]
    unalloc = _round_amt(max(0.0, budget - float(winner["block_price"])))
    return {
        "mode": "single_block_reservation",
        "allocations": allocs,
        "unallocated_budget_usd": unalloc,
        "disqualified": disqualified,
        "eligible_ranked": valid_blocks,
        "projected_notes": valid_blocks,
    }


def _optimize_discrete_options(
    request: dict,
    budget: float,
    scope_bundle: dict,
    perf_bundle: dict,
    parsed_rules: dict,
) -> Dict[str, Any]:
    """Optimize over mutually-overlapping discrete fixed booking options (e.g. case_293, case_442)."""
    options = parsed_rules["discrete_options"]
    scopes_by_region = {
        sc["region"]: sc for sc in scope_bundle["all_scopes"] if sc.get("region") and sc["eligible"]
    }
    overall_limit = float(request["secondary_limit_pct"])
    per_mkt_limit = parsed_rules.get("per_market_sec_cap")

    # Map active ad_limits by (scope_id, ad_id)
    lim_map: Dict[tuple, float] = {}
    for cand in perf_bundle["candidates"]:
        act = (cand.get("ad_limit") or {}).get("active")
        if act and act.get("max_spend_usd") is not None:
            lim_map[(cand["scope_id"], cand["ad_id"])] = float(act["max_spend_usd"])

    best_combo = None
    best_stats = None
    evaluated_combos = []

    for r_len in range(0, len(options) + 1):
        for subset in itertools.combinations(options, r_len):
            names = {o["name"] for o in subset}
            # Check overlaps
            overlap_bad = False
            for o in subset:
                if any(ov in names for ov in o.get("overlaps", [])):
                    overlap_bad = True
                    break
            if overlap_bad:
                continue

            legs = [leg for o in subset for leg in o["legs"]]
            tot_spend = sum(leg["spend_usd"] for leg in legs)
            if tot_spend > budget + 1e-6:
                continue

            # Check scope & ad_limits caps and duplicate (scope, ad)
            cap_ok = True
            seen_leg = set()
            alloc_legs = []
            for leg in legs:
                sc = scopes_by_region.get(leg["region"])
                if not sc:
                    cap_ok = False
                    break
                sid = sc["scope_id"]
                if (sid, leg["ad_id"]) in seen_leg:
                    cap_ok = False
                    break
                seen_leg.add((sid, leg["ad_id"]))
                if sc["max_spend_usd"] is not None and leg["spend_usd"] > sc["max_spend_usd"] + 1e-6:
                    cap_ok = False
                    break
                ad_cap = lim_map.get((sid, leg["ad_id"]))
                if ad_cap is not None and leg["spend_usd"] > ad_cap + 1e-6:
                    cap_ok = False
                    break
                if per_mkt_limit is not None and leg["installs"] > 0:
                    mkt_rate = 100.0 * leg["uninstalls"] / leg["installs"]
                    if mkt_rate > per_mkt_limit + 1e-9:
                        cap_ok = False
                        break
                alloc_legs.append((sid, leg))
            if not cap_ok:
                continue

            tot_out = sum(leg["outcomes"] for leg in legs)
            tot_inst = sum(leg["installs"] for leg in legs)
            tot_uninst = sum(leg["uninstalls"] for leg in legs)
            comb_rate = (100.0 * tot_uninst / tot_inst) if tot_inst > 0 else 0.0
            if tot_inst > 0 and comb_rate > overall_limit + 1e-9:
                continue

            stat = {
                "options": [o["name"] for o in subset],
                "total_spend": tot_spend,
                "total_outcomes": tot_out,
                "total_installs": tot_inst,
                "total_uninstalls": tot_uninst,
                "combined_rate_pct": round(comb_rate, 2),
                "alloc_legs": alloc_legs,
            }
            evaluated_combos.append(stat)
            if best_stats is None or (tot_out, -tot_spend) > (best_stats["total_outcomes"], -best_stats["total_spend"]):
                best_stats = stat
                best_combo = alloc_legs

    allocs = [
        {
            "ad_variant_id": leg["ad_id"],
            "scope": {"scope_id": sid},
            "allocation_usd": _round_amt(leg["spend_usd"]),
        }
        for sid, leg in (best_combo or [])
    ]
    total_alloc = sum(a["allocation_usd"] for a in allocs)
    return {
        "mode": "discrete_options",
        "allocations": allocs,
        "unallocated_budget_usd": _round_amt(max(0.0, budget - total_alloc)),
        "disqualified": {},
        "eligible_ranked": evaluated_combos,
        "projected_notes": [best_stats] if best_stats else [],
    }
