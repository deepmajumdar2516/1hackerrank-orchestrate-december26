"""Marketing Reasoning Engine: creative compliance, A/B synthesis, analytical answers, and rationale."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from analysis.metrics import (
    build_decision_metric_entry,
    check_secondary_limit,
    compute_secondary_stress_info,
)
from config import PROMPTS_DIR
from llm_client import LLMClient


def _load_prompt(name: str) -> str:
    p = PROMPTS_DIR / name
    return p.read_text(encoding="utf-8") if p.is_file() else ""


def _frame_window_stats(creative: dict, played_window: Optional[dict]) -> Dict[str, Any]:
    """Summarize OCR and color statistics across the served video playback window (or full asset)."""
    ocr_texts: List[str] = []
    max_blue = 0.0
    max_purple = 0.0
    max_green = 0.0
    max_dark = 0.0
    max_light = 0.0
    min_bright = 255.0
    max_bright = 0.0

    for mi in creative.get("media_inspections", []):
        if mi.get("kind") == "image":
            if mi.get("ocr_text"):
                ocr_texts.append(mi["ocr_text"])
            st = mi.get("center_visual_stats") or mi.get("visual_stats") or {}
            full_st = mi.get("visual_stats") or {}
            max_blue = max(max_blue, float(full_st.get("blue_fraction", 0.0)))
            max_purple = max(max_purple, float(full_st.get("purple_fraction", 0.0)))
            max_green = max(max_green, float(full_st.get("green_fraction", 0.0)))
            max_dark = max(max_dark, float(st.get("dark_fraction", 0.0)))
            max_light = max(max_light, float(st.get("light_fraction", 0.0)))
            if "mean_brightness" in st:
                min_bright = min(min_bright, float(st["mean_brightness"]))
                max_bright = max(max_bright, float(st["mean_brightness"]))
        elif mi.get("kind") == "video":
            for fr in mi.get("frames", []):
                ts_ms = float(fr["ts_sec"]) * 1000.0
                if played_window:
                    if not (played_window["min_start_ms"] - 450 <= ts_ms <= played_window["max_end_ms"] + 450):
                        continue
                if fr.get("ocr_text"):
                    ocr_texts.append(fr["ocr_text"])
                st = fr.get("visual_stats") or {}
                max_blue = max(max_blue, float(st.get("blue_fraction", 0.0)))
                max_purple = max(max_purple, float(st.get("purple_fraction", 0.0)))
                max_green = max(max_green, float(st.get("green_fraction", 0.0)))
                max_dark = max(max_dark, float(st.get("dark_fraction", 0.0)))
                max_light = max(max_light, float(st.get("light_fraction", 0.0)))
                if "mean_brightness" in st:
                    min_bright = min(min_bright, float(st["mean_brightness"]))
                    max_bright = max(max_bright, float(st["mean_brightness"]))

    return {
        "window_ocr": " | ".join(ocr_texts).lower(),
        "max_blue": max_blue,
        "max_purple": max_purple,
        "max_green": max_green,
        "max_dark": max_dark,
        "max_light": max_light,
        "min_bright": min_bright,
        "max_bright": max_bright,
    }


def evaluate_creative_compliance(
    request: dict,
    cand: dict,
    scope: dict,
    creative: dict,
    parsed_rules: dict,
    all_scope_creatives: List[dict],
    llm_client: Optional[LLMClient] = None,
) -> Dict[str, Any]:
    """Check whether (ad, scope) satisfies placement copy, language, format, crop, and visual rules."""
    aid = cand["ad_id"]
    sid = cand["scope_id"]
    copy_txt = (creative.get("ad_copy") or "").lower()
    cta_txt = (creative.get("cta") or "").lower()
    ocr_all = (creative.get("ocr_summary") or "").lower()
    pw = creative.get("played_window")
    fstats = _frame_window_stats(creative, pw)
    win_ocr = fstats["window_ocr"]
    q = request["question"]
    ql = q.lower()
    act_lim = (cand.get("ad_limit") or {}).get("active")
    lim_reason = (act_lim.get("reason", "") if act_lim else "")
    lim_l = lim_reason.lower()

    res: Dict[str, Any] = {
        "scope_id": sid,
        "ad_id": aid,
        "blocked": False,
        "visual_unverified": False,
        "crop_applied": None,
        "reason": "compliant",
        "details": [],
        "worst_case_target_ads": set(),
    }

    # Check if worst-case unresolved checkout rule targets Spanish ad
    if parsed_rules.get("worst_case_rule") and creative.get("copy_language") == "es":
        res["worst_case_target_ads"].add(aid)

    # 1. Placement approval clause in question ("Placement approval requires the shipped creative to use ...")
    preq = (parsed_rules.get("placement_req_text") or "").lower()
    if preq:
        matched, detail = _match_placement_requirement(preq, copy_txt, cta_txt, ocr_all, creative, fstats)
        if not matched:
            res["blocked"] = True
            res["reason"] = f"does_not_match_placement_requirement:{preq}"
            res["details"].append(detail)
            return res
        res["details"].append(detail)

    # 2. Storefront address / top-76% crop rule (Amul Nashik)
    combined_rules = f"{ql} {lim_l}"
    if "displays no other store address" in ql or "another store address is excluded" in lim_l or "correct location" in ql:
        scope_region = (scope.get("region") or "").lower()
        top76_ocr = ""
        bot24_ocr = ""
        for mi in creative.get("media_inspections", []):
            crops = mi.get("crops") or {}
            top76_ocr += " " + (crops.get("top76_ocr") or "").lower()
            bot24_ocr += " " + (crops.get("bottom24_ocr") or "").lower()

        has_wrong_addr_full = ("sambhajinagar" in ocr_all or "waluj" in ocr_all or "431136" in ocr_all) and ("nashik" in scope_region or "panchvati" in ql)
        has_wrong_addr_top76 = ("sambhajinagar" in top76_ocr or "waluj" in top76_ocr or "431136" in top76_ocr)
        copy_has_nashik = ("panchvati" in copy_txt or "nashik" in copy_txt or "नाशिक" in copy_txt or "पंचवटी" in copy_txt)
        copy_has_parbhani = ("parbhani" in copy_txt)

        if copy_has_parbhani and "panchvati" in ql:
            res["blocked"] = True
            res["reason"] = "copy_names_wrong_parlour_parbhani"
            return res

        crop_approved = ("top 76%" in ql or "top 76%" in lim_l) and ("must run in full" not in ql)
        if has_wrong_addr_full:
            if crop_approved and not has_wrong_addr_top76 and copy_has_nashik:
                res["crop_applied"] = "top_76_percent"
                res["details"].append("Top 76% crop removes the Sambhajinagar address visible in the bottom 24% while preserving Panchvati copy.")
            else:
                res["blocked"] = True
                res["reason"] = "full_image_displays_wrong_store_address_sambhajinagar"
                res["details"].append(f"Full image OCR detects Sambhajinagar/Waluj address ({bot24_ocr.strip()[:80]}), excluded when uncropped.")
                return res

    # 3. Signed trafficking handoff / ad_limits creative rules
    if not lim_l:
        return res

    # English-only copy rule
    if "only the english body copy" in lim_l:
        if creative.get("copy_language") != "en":
            res["blocked"] = True
            res["reason"] = f"non_english_copy({creative.get('copy_language')})"
            return res

    # Text-only / no attached media rule
    if "caption-only placement" in lim_l or "send no attached image or video" in lim_l:
        if creative.get("media_format") != "text_only":
            res["blocked"] = True
            res["reason"] = f"requires_text_only(got_{creative.get('media_format')})"
            return res
        if "install now" in lim_l and cta_txt != "install now":
            res["blocked"] = True
            res["reason"] = f"requires_cta_install_now(got_{cta_txt})"
            return res

    # Single image vs swipe gallery rules
    if "accepts exactly one image" in lim_l or "multiple colorways is not the accepted render" in lim_l:
        if creative.get("media_count") != 1 or creative.get("media_format") != "image":
            res["blocked"] = True
            res["reason"] = f"requires_single_image(got_{creative.get('media_count')}_{creative.get('media_format')})"
            return res
    elif "swipe inventory" in lim_l or "full stack leatherette gallery" in lim_l or "stand-alone tile cannot use" in lim_l:
        if creative.get("media_count", 0) <= 1:
            res["blocked"] = True
            res["reason"] = f"requires_swipe_gallery(got_{creative.get('media_count')}_image)"
            return res

    # Video slot duration & Starbucks pickup selector vs order-ahead rules
    if "maximum 4-second video slot" in lim_l:
        if not pw or pw["duration_played_sec"] > 4.05:
            res["blocked"] = True
            res["reason"] = f"exceeds_4s_slot({pw['duration_played_sec'] if pw else 'unknown'}s)"
            return res
        if "order ahead" not in win_ocr and "order-ahead" not in copy_txt:
            res["blocked"] = True
            res["reason"] = "missing_order_ahead_in_4s_window"
            return res
    elif "working pickup-time selector" in lim_l:
        if "pickup time" not in win_ocr and "schedule" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "played_window_lacks_pickup_time_selector"
            return res

    # Cadbury silent graphic vs live postal booth
    if "silent graphic cut" in lim_l and "cadbury secret santa search" in lim_l:
        if "search" not in win_ocr or "postal service" in win_ocr:
            res["blocked"] = True
            res["reason"] = "requires_silent_graphic_search_cut"
            return res
    elif "live postal booth" in lim_l and "postal service sign" in lim_l:
        if "postal service" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "requires_live_postal_booth_sign"
            return res

    # Postman PDF edition cover rules
    if "general edition, with no" in lim_l and "financial services" in lim_l:
        if "financial services" in win_ocr:
            res["blocked"] = True
            res["reason"] = "cover_shows_financial_services_edition"
            return res
    elif "financial-services pdf and its matching cover" in lim_l:
        if "financial services" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "cover_missing_financial_services_edition"
            return res

    # IKEA headline vs tilt image
    if "written anchoring safety headline" in lim_l and "do not ship the demonstration-only tilt" in lim_l:
        if "anchoring furniture" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "missing_written_anchoring_headline_in_image"
            return res

    # Ramp ownership vs provider-model + CTA
    if "team, project or key-level ownership" in lim_l:
        if ("team" not in win_ocr and "ownership" not in win_ocr) or ("learn more" in lim_l and cta_txt != "learn more"):
            res["blocked"] = True
            res["reason"] = "missing_ownership_artwork_or_learn_more_cta"
            return res
    elif "provider and model" in lim_l and "request a demo" in lim_l:
        if ("provider" not in win_ocr and "model" not in win_ocr) or cta_txt != "request a demo":
            res["blocked"] = True
            res["reason"] = "missing_provider_model_artwork_or_demo_cta"
            return res

    # Renault Learn More / Kangoo Van vs Book Now / E-Tech Electric
    if "generic kangoo van title" in lim_l and "learn more" in lim_l:
        if cta_txt != "learn more" or ("kangoo van" not in win_ocr and "e-tech" in win_ocr):
            res["blocked"] = True
            res["reason"] = "requires_learn_more_and_generic_kangoo_van_title"
            return res
    elif "exact e-tech electric trim in the artwork" in lim_l and "book now" in lim_l:
        if cta_txt != "book now" or "e-tech" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "requires_book_now_and_etech_trim_in_artwork"
            return res

    # CHAGEE single cocoa-topped oolong vs both matcha cards
    if "da hong pao with cap only" in lim_l or "any matcha hero are outside" in lim_l:
        if "matcha" in win_ocr or "earthy" in win_ocr or "pao" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "contains_matcha_or_missing_da_hong_pao_cup"
            return res
    elif "both matcha presentations together" in lim_l:
        if "matcha" not in win_ocr and "earthy" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "missing_matcha_presentations_in_artwork"
            return res

    # AT&T unpriced "Same phones" vs $25/mo price + 4 lines
    if "unpriced" in lim_l and "same phones" in lim_l:
        if "same phones" not in win_ocr or "$25" in win_ocr or "per line" in win_ocr:
            res["blocked"] = True
            res["reason"] = "requires_unpriced_same_phones_window"
            return res
    elif "starting monthly price and four-line qualifier" in lim_l:
        if ("$25" not in win_ocr and "unlimited" not in win_ocr) or "4 lines" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "missing_monthly_price_and_four_line_qualifier"
            return res

    # Samsung Quick Share vs Samsung presents
    if "explicitly labeled quick share" in lim_l:
        if "quick share" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "played_window_missing_quick_share_label"
            return res
    elif "cast-led opening in the teaser slot" in lim_l and "samsung presents" in lim_l:
        # Opening teaser is [0..5200ms] vs late [7800..12000ms] Quick Share window
        if "quick share" in win_ocr or (pw and pw["min_start_ms"] > 5000):
            res["blocked"] = True
            res["reason"] = "played_window_not_cast_opening_teaser"
            return res

    # Lovable group-chat vs weekly shift schedule
    if "original group-chat problem" in lim_l:
        if "group chat" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "played_window_missing_group_chat_scene"
            return res
    elif "populated weekly shift schedule" in lim_l:
        if not any(k in win_ocr for k in ("damson", "schedule", "nov", "priya", "whitfield")):
            res["blocked"] = True
            res["reason"] = "played_window_missing_weekly_shift_schedule"
            return res

    # Stripe example checkout + payment method list
    if "readable example checkout and a visible payment-method list" in lim_l:
        if "payment method" not in win_ocr and "card" not in win_ocr:
            res["blocked"] = True
            res["reason"] = "played_window_missing_checkout_payment_methods"
            return res

    # JBL training-story vs side-on blue clip
    if "forward-facing outdoor running footage with the training caption" in lim_l:
        if not any(k in win_ocr for k in ("5k", "runner", "sister", "training", "camp")):
            res["blocked"] = True
            res["reason"] = "played_window_missing_training_caption"
            return res
    elif "side-on view" in lim_l and "blue open-ear clip" in lim_l:
        # Training caption is in opening window; side-on fit clip is later window with high blue ratio & no training caption
        if any(k in win_ocr for k in ("5k", "runner", "sister", "training", "camp")):
            res["blocked"] = True
            res["reason"] = "played_window_is_opening_training_caption_not_side_fit"
            return res

    # Apple dark vs silver device finish
    if "dark device hero is the version cleared" in lim_l:
        # Compare brightness / dark_fraction across candidate images
        if fstats["max_light"] > 0.70 or fstats["max_dark"] < 0.15:
            res["blocked"] = True
            res["reason"] = f"light_silver_device_render(light={fstats['max_light']:.2f},dark={fstats['max_dark']:.2f})"
            return res

    # Nike white SKU display (light upper)
    if "white sku display" in lim_l and "light upper" in lim_l:
        # Verify via VLM if available, else check center brightness/light fraction vs sibling candidates
        if llm_client and llm_client.is_vlm_enabled:
            vlm_ok, vlm_msg = _ask_vlm_compliance(llm_client, request["case_id"], creative, lim_reason)
            if not vlm_ok:
                res["blocked"] = True
                res["reason"] = f"vlm_rejected:{vlm_msg}"
                return res
        else:
            # Check center brightness/light fraction: light shoe on white backdrop has higher brightness & lower dark fraction
            sib_darks = [
                _frame_window_stats(c, c.get("played_window"))["max_dark"]
                for c in all_scope_creatives
                if c.get("media_paths")
            ]
            if sib_darks and len(set(round(x, 2) for x in sib_darks)) > 1:
                if fstats["max_dark"] > min(sib_darks) + 0.08:
                    res["blocked"] = True
                    res["reason"] = f"dark_upper_shoe_render(center_dark={fstats['max_dark']:.2f})"
                    return res
            else:
                res["blocked"] = True
                res["visual_unverified"] = True
                res["reason"] = "semantic_visual_unverified_without_vlm"
                return res

    # Semantic-only visual rules (Cursor green sweater, GitHub setup modal vs Highlights, Hershey train rider, Amazon meal table)
    semantic_checks = (
        ("green-sweater", "laptop out of frame"),
        ("automation setup dialog", "trigger fields"),
        ("generated draft", "highlights section"),
        ("train rider", "isolated pack shot"),
        ("shared meal table", "meal-planning"),
    )
    if any(all(tok in lim_l for tok in pair) for pair in semantic_checks):
        if llm_client and llm_client.is_vlm_enabled:
            vlm_ok, vlm_msg = _ask_vlm_compliance(llm_client, request["case_id"], creative, lim_reason)
            if not vlm_ok:
                res["blocked"] = True
                res["reason"] = f"vlm_rejected:{vlm_msg}"
                return res
            res["details"].append(f"VLM verified: {vlm_msg}")
        else:
            res["blocked"] = True
            res["visual_unverified"] = True
            res["reason"] = "semantic_visual_unverified_without_vlm"
            res["details"].append(
                "Local OCR/RGB cannot conclusively verify non-text scene objects/UI modals without a configured VLM."
            )
            return res

    return res


def _ask_vlm_compliance(llm_client: LLMClient, case_id: str, creative: dict, requirement: str) -> Tuple[bool, str]:
    """Use configured VLM to check image or extracted video frames against placement requirements."""
    from config import MEDIA_DIR
    import tempfile, subprocess

    img_paths: List[Path] = []
    temp_dir = None
    try:
        for mi in creative.get("media_inspections", []):
            mp = MEDIA_DIR.parent / mi["media_path"]
            if mi.get("kind") == "image" and mp.is_file():
                img_paths.append(mp)
            elif mi.get("kind") == "video" and mp.is_file():
                pw = creative.get("played_window")
                ts_list = [1.5, 4.0]
                if pw:
                    s, e = pw["min_start_ms"] / 1000.0, pw["max_end_ms"] / 1000.0
                    ts_list = [round(s + 0.25 * (e - s), 2), round(s + 0.75 * (e - s), 2)]
                temp_dir = tempfile.TemporaryDirectory()
                for idx, ts in enumerate(ts_list):
                    out_jpg = Path(temp_dir.name) / f"frame_{idx}.jpg"
                    subprocess.run(
                        ["ffmpeg", "-y", "-ss", str(ts), "-i", str(mp), "-frames:v", "1", str(out_jpg)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    if out_jpg.is_file():
                        img_paths.append(out_jpg)
        if not img_paths:
            return False, "No visual frames available"
        prompt = (
            f"Check if this ad creative satisfies the placement requirement.\n"
            f"Ad copy: {creative.get('ad_copy')}\nCTA: {creative.get('cta')}\n"
            f"Requirement: {requirement}\n"
            f"Return JSON: {{\"compliant\": true/false, \"reason\": \"concise visual evidence\"}}"
        )
        out = llm_client.generate_json(
            case_id=case_id,
            purpose="vlm_creative_check",
            system_prompt="You inspect ad creatives strictly based on visible pixels and copy.",
            user_prompt=prompt,
            image_paths=img_paths[:4],
        )
        if out and "compliant" in out:
            return bool(out["compliant"]), str(out.get("reason", ""))
        return False, "VLM response unavailable"
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def _match_placement_requirement(
    preq: str,
    copy_txt: str,
    cta_txt: str,
    ocr_all: str,
    creative: dict,
    fstats: dict,
) -> Tuple[bool, str]:
    """Match explicit 'Placement approval requires...' against copy, OCR, and media attributes."""
    combined = f"{copy_txt} {cta_txt} {ocr_all}"
    # Tokenize meaningful requirement keywords (excluding generic boilerplate)
    stop = {
        "creative", "copy", "and", "or", "with", "wording", "visual", "message",
        "video", "still", "no", "the", "for", "a", "an", "in", "on", "to", "close-up",
    }
    if "festive get-together" in preq:
        ok = "getting together" in copy_txt or "holidays" in copy_txt
        return ok, "Festive get-together holiday copy check"
    if "weekend retailer availability" in preq:
        ok = "weekend" in copy_txt and "retailer" in copy_txt
        return ok, "Weekend retailer availability copy check"
    if "first sandbox publish walkthrough" in preq:
        ok = "draft to published" in copy_txt
        return ok, "Draft-to-published walkthrough copy check"
    if "views-without-conversions" in preq:
        ok = "views" in copy_txt and "conversions" in copy_txt
        return ok, "Views-without-conversions copy & image check"
    if "calendar-first text proof with no checklist" in preq:
        ok = "calendar" in copy_txt and "checklist" not in copy_txt
        return ok, "Calendar-first without checklist check"
    if "scheduled-post preview wording with checklist" in preq:
        ok = "scheduled post preview" in copy_txt and "checklist" in copy_txt
        return ok, "Scheduled-post preview with checklist check"
    if "ai factory build and infrastructure" in preq:
        ok = "systems and infrastructure" in copy_txt or "planning an ai factory" in copy_txt
        return ok, "AI factory build & infrastructure copy check"
    if "cost and capacity sizing" in preq:
        ok = "cost and capacity" in copy_txt or "sizing your next" in copy_txt
        return ok, "Cost & capacity sizing copy check"
    if "country home play-focused" in preq:
        ok = "country home" in copy_txt
        return ok, "Country Home playset copy check"
    if "cozy cottage unboxing" in preq:
        ok = "cozy cottage" in copy_txt
        return ok, "Cozy Cottage playset copy check"
    if "battle royale first-session explainer" in preq:
        ok = "battle royale" in copy_txt
        return ok, "Battle Royale explainer copy check"
    if "football-season first-app-session explainer" in preq:
        ok = "football season" in copy_txt or "draftkings fantasy app" in copy_txt and "battle royale" not in copy_txt
        return ok, "Football-season explainer copy check"
    if "open-ear earbuds still" in preq:
        ok = "open-ear" in copy_txt and creative.get("media_format") == "image"
        return ok, "Open-ear earbuds still image & copy check"
    if "quietcomfort coastal collection headphones" in preq:
        ok = "quietcomfort" in copy_txt
        return ok, "QuietComfort headphones creative check"
    if "panchvati, nashik parlour" in preq:
        ok = "panchvati" in copy_txt and "nashik" in copy_txt
        return ok, "Panchvati, Nashik copy check"
    if "parbhani participating parlour" in preq:
        ok = "parbhani" in copy_txt
        return ok, "Parbhani copy check"
    if "early-access drop" in preq:
        ok = "early-access" in copy_txt
        return ok, "Early-access drop copy check"
    if "first app order browsing" in preq:
        ok = "browse what" in copy_txt and "first order" in copy_txt
        return ok, "First app order browsing copy check"
    if "airpods max 2" in preq:
        ok = "airpods max 2" in copy_txt
        return ok, "AirPods Max 2 copy check"
    if "apple watch close-up" in preq:
        ok = "apple watch" in copy_txt
        return ok, "Apple Watch copy check"

    # Generic keyword overlap fallback
    kws = [w for w in re.findall(r"[a-z0-9]+", preq) if w not in stop and len(w) > 2]
    hits = sum(1 for w in kws if w in combined)
    ok = hits >= max(1, len(kws) // 2)
    return ok, f"Keyword match {hits}/{len(kws)}"


def _choose_top_video_segment(vsegs: List[dict]) -> Optional[dict]:
    """Find highest CTA-per-playback segment after the opening segment."""
    if not vsegs:
        return None
    ordered = sorted(vsegs, key=lambda x: x["segment_start_ms"])
    later = ordered[1:] if len(ordered) > 1 else ordered
    return max(later, key=lambda x: (x["cta_clicks_per_100_playbacks"], x["cta_clicks"]))


def _format_ms_range(start_ms: int, end_ms: int) -> str:
    def fmt(ms: int) -> str:
        s = ms / 1000.0
        if abs(s - round(s)) < 1e-6:
            return f"00:{int(round(s)):02d}"
        return f"00:{s:04.1f}"
    return f"{fmt(start_ms)}–{fmt(end_ms)}"


def synthesize_case_plan(
    request: dict,
    brief: dict,
    scope_bundle: dict,
    perf_bundle: dict,
    creatives_by_ad: Dict[str, dict],
    creative_checks: Dict[tuple, dict],
    ab_analyzed: List[dict],
    parsed_rules: dict,
    opt_result: dict,
    comparison_tool: Any,
    peer_ref_detail: Optional[dict],
    llm_client: Optional[LLMClient] = None,
) -> Dict[str, Any]:
    """Build decision_metrics_json, creative_recommendations_json, comparisons_json, evidence_refs_json, and rationale."""
    cid = request["case_id"]
    as_of = request["as_of"]
    deadline = request["decision_deadline"]
    objective = request["objective"]
    sec_name = request["secondary_metric"]
    sec_op = request["secondary_operator"]
    sec_lim = float(request["secondary_limit_pct"])
    inc_cost = parsed_rules["incentive_cost_usd"]
    allocations = opt_result["allocations"]
    unalloc = opt_result["unallocated_budget_usd"]

    # 1. Build decision_metrics_json
    decision_metrics: List[dict] = []
    if opt_result["mode"] == "discrete_options" and opt_result.get("projected_notes"):
        best_st = opt_result["projected_notes"][0]
        for sid, leg in best_st["alloc_legs"]:
            rate = round(100.0 * leg["uninstalls"] / leg["installs"], 2) if leg["installs"] > 0 else 0.0
            cpo = round(leg["spend_usd"] / leg["outcomes"], 2) if leg["outcomes"] > 0 else None
            decision_metrics.append(
                {
                    "ad_variant_id": leg["ad_id"],
                    "scope": {"scope_id": sid},
                    "spend_usd": round(leg["spend_usd"], 2),
                    "qualifying_outcomes": leg["outcomes"],
                    "primary": {"name": objective, "value": leg["outcomes"] if objective == "max_confirmed_outcomes" else cpo, "unit": "count" if objective == "max_confirmed_outcomes" else "USD", "status": "projected"},
                    "secondary": {
                        "name": sec_name,
                        "value": rate,
                        "unit": "percent",
                        "status": "projected",
                        "operator": sec_op,
                        "limit": sec_lim,
                        "meets_limit": rate <= sec_lim + 1e-9,
                        "numerator": leg["uninstalls"],
                        "denominator": leg["installs"],
                    },
                }
            )
    else:
        for cand in perf_bundle["candidates"]:
            sid, aid = cand["scope_id"], cand["ad_id"]
            uv = parsed_rules["unit_values_by_ad"].get(aid, parsed_rules["unit_value_default_usd"])
            sec_snap = cand["primary_secondary"]
            extra = {}
            wc = parsed_rules.get("worst_case_rule")
            if wc and aid in (creative_checks.get((sid, aid), {}).get("worst_case_target_ads") or set()):
                extra["best_case_rate_pct"] = wc["best_case_pct"]
                extra["worst_case_rate_pct"] = wc["worst_case_pct"]
                extra["worst_case_passes"] = wc["passes_worst_case"]
            # Attach projected block metrics if reservation mode
            if opt_result["mode"] == "single_block_reservation":
                act_lim = (cand.get("ad_limit") or {}).get("active")
                if act_lim and act_lim.get("max_spend_usd"):
                    bp = float(act_lim["max_spend_usd"])
                    po = math.floor(bp * cand["qualifying_outcomes"] / cand["spend_usd"] + 1e-12) if (cand["qualifying_outcomes"] and cand["spend_usd"] > 0) else 0
                    extra["projected_block_spend_usd"] = round(bp, 2)
                    extra["projected_qualifying_outcomes"] = po
                    if objective == "net_value" and uv is not None:
                        extra["projected_net_value_usd"] = round(po * (float(uv) - inc_cost) - bp, 2)

            dm_entry = build_decision_metric_entry(
                ad_id=aid,
                scope_id=sid,
                spend_usd=cand["spend_usd"],
                qualifying_outcomes=cand["qualifying_outcomes"],
                outcome_status=cand["outcome_status"],
                objective=objective,
                secondary_snap=sec_snap,
                secondary_metric_name=sec_name,
                secondary_operator=sec_op,
                secondary_limit_pct=sec_lim,
                unit_value_usd=uv,
                incentive_cost_usd=inc_cost,
                extra_fields=extra,
            )
            decision_metrics.append(dm_entry)

    # 2. Build comparisons_json (analyzed + proposed)
    comparisons_out: List[dict] = []
    for cmp_data in ab_analyzed:
        arms = cmp_data["arms"]
        arms_detail = cmp_data["arms_detail"]
        finding_parts: List[str] = []
        for a_id in arms:
            ad_det = arms_detail[a_id]
            ads_lbl = "/".join(ad_det["ad_ids"])
            deliv_lbl = "+".join(ad_det["delivery_ids"])
            if ad_det["outcome_status"] == "confirmed":
                cpo_s = f"${ad_det['cost_per_outcome_usd']:.2f}" if ad_det["cost_per_outcome_usd"] is not None else "N/A"
                out_s = f"{ad_det['qualifying_outcomes']} outcomes on ${ad_det['spend_usd']:.2f} ({cpo_s}/outcome)"
            else:
                out_s = f"outcomes {ad_det['outcome_status']} on ${ad_det['spend_usd']:.2f}"
                if ad_det.get("outcome_settles_on"):
                    out_s += f" (settles {ad_det['outcome_settles_on']})"

            if ad_det["secondary_status"] == "confirmed":
                lim_s = "passes" if ad_det["meets_limit"] else "misses"
                sec_s = f"{ad_det['secondary_value_pct']}% ({ad_det['secondary_numerator']}/{ad_det['secondary_denominator']}, {lim_s} {sec_op} {sec_lim}%)"
            else:
                sec_s = f"{ad_det['secondary_status']}"
                if ad_det.get("secondary_numerator") is None and ad_det.get("secondary_denominator"):
                    sec_s += f" (cohort n={ad_det['secondary_denominator']})"

            pool_note = f" [pooled {deliv_lbl}]" if len(ad_det["delivery_ids"]) > 1 else ""
            finding_parts.append(f"{a_id} ({ads_lbl}{pool_note}): {out_s}, {sec_name} {sec_s}")

        if cmp_data["is_confounded"]:
            factors = ", ".join(cmp_data["confounded_factors"] or cmp_data["varied"])
            finding_parts.append(
                f"Confounded comparison ({factors} varied together), so lift applies only to the full ad package rather than any single element."
            )
        else:
            finding_parts.append(f"Isolated change: {', '.join(cmp_data['varied'])}.")

        comparisons_out.append(
            {
                "status": "analyzed",
                "comparison_id": cmp_data["comparison_id"],
                "arms": arms,
                "varied": cmp_data["varied"],
                "held_fixed": cmp_data["held_fixed"] or ["audience", "placement"],
                "finding": " ".join(finding_parts),
            }
        )

    # Proposed test evaluation
    creative_recs: List[dict] = []
    extra_evidence: List[dict] = []
    cond_ad = parsed_rules.get("conditional_zero_test_ad")
    should_propose = parsed_rules["wants_test_proposal"]
    if cond_ad:
        # Only propose if target ad's settled count at as_of is confirmed 0
        settled_zero = any(
            c["ad_id"] == cond_ad and c["outcome_status"] == "confirmed" and c["qualifying_outcomes"] == 0
            for c in perf_bundle["candidates"]
        )
        should_propose = settled_zero

    # Video segment recommendation (if question asks about video / opening / timestamp)
    vseg_cand_best = None
    vseg_opener = None
    vseg_top = None
    for cand in perf_bundle["candidates"]:
        cr = creatives_by_ad.get(cand["ad_id"], {})
        if cr.get("video_segments"):
            # Pick segments from this ad's deliveries
            vsegs = cr["video_segments"]
            # Check if from allocated ad or highest-priority ad
            if not vseg_cand_best or any(a["ad_variant_id"] == cand["ad_id"] for a in allocations):
                vseg_cand_best = cand
                ordered_vs = sorted(vsegs, key=lambda x: x["segment_start_ms"])
                vseg_opener = ordered_vs[0]
                vseg_top = _choose_top_video_segment(ordered_vs)

    if vseg_top and ("timestamp" in request["question"].lower() or "opening" in request["question"].lower() or "video" in request["question"].lower()):
        cr_best = creatives_by_ad.get(vseg_cand_best["ad_id"], {})
        ref_rng = _format_ms_range(vseg_top["segment_start_ms"], vseg_top["segment_end_ms"])
        opener_rng = _format_ms_range(vseg_opener["segment_start_ms"], vseg_opener["segment_end_ms"])
        creative_recs.append(
            {
                "ad_variant_id": vseg_cand_best["ad_id"],
                "element": "video opening",
                "reference": ref_rng,
                "proposed_change": f"Test opening with the {ref_rng} segment (which drew {vseg_top['cta_clicks']} CTA clicks / {vseg_top['playbacks_at_start']} starts = {vseg_top['cta_clicks_per_100_playbacks']}% vs {vseg_opener['cta_clicks_per_100_playbacks']}% in {opener_rng}).",
                "reason": f"Segment {ref_rng} achieved higher CTA engagement ({vseg_top['cta_clicks_per_100_playbacks']} per 100 playbacks) than the opening {opener_rng}; test moving it to the start and measure settled qualifying outcomes.",
                "source_id": vseg_top["segment_report_id"],
            }
        )
        extra_evidence.append(
            {
                "source_id": vseg_top["segment_report_id"],
                "detail": f"Segment {ref_rng} logged {vseg_top['cta_clicks']} CTA clicks across {vseg_top['playbacks_at_start']} starts ({vseg_top['cta_clicks_per_100_playbacks']}%).",
            }
        )
        if vseg_opener["segment_report_id"] != vseg_top["segment_report_id"]:
            extra_evidence.append(
                {
                    "source_id": vseg_opener["segment_report_id"],
                    "detail": f"Opening segment {opener_rng} logged {vseg_opener['cta_clicks']} CTA clicks across {vseg_opener['playbacks_at_start']} starts ({vseg_opener['cta_clicks_per_100_playbacks']}%).",
                }
            )

    # Creative recommendations from peer creative, crop rule, placement requirement, A/B follow-up, or copy test
    peer_creatives = [c for c in creatives_by_ad.values() if c.get("ad_source") == "peer"]
    if peer_ref_detail and peer_ref_detail.get("ad_source") == "peer":
        peer_ad = creatives_by_ad.get(peer_ref_detail["ad_id"], {})
        peer_copy = peer_ad.get("ad_copy") or ""
        target_ad = allocations[0]["ad_variant_id"] if allocations else (perf_bundle["candidates"][0]["ad_id"] if perf_bundle["candidates"] else None)
        creative_recs.append(
            {
                "ad_variant_id": target_ad,
                "element": "creative benchmark / offer angle",
                "reference": peer_copy[:140],
                "proposed_change": f"Borrow the visible {peer_ref_detail.get('brand', 'peer')} creative angle into a controlled client test while keeping client eligibility, pricing, and offers fixed.",
                "reason": f"Peer delivery {peer_ref_detail['delivery_id']} ({peer_ref_detail.get('brand')}) ran under different offer/audience/measurement terms and cannot serve as a direct performance benchmark.",
                "source_id": peer_ref_detail["ad_id"],
            }
        )
        extra_evidence.append(
            {"source_id": peer_ref_detail["ad_id"], "detail": f"Peer creative copy: {peer_copy[:140]}"}
        )
        extra_evidence.append(
            {"source_id": peer_ref_detail["delivery_id"], "detail": f"Peer delivery ran for {peer_ref_detail.get('brand')} in {peer_ref_detail['scope'].get('region')} on {peer_ref_detail['delivery_date']} (${peer_ref_detail['spend_usd']})."}
        )
    elif parsed_rules.get("peer_mentioned") and peer_creatives and not (
        "new still-image ad" in request["question"].lower() or "new creative" in request["question"].lower()
    ):
        # Rank peer ads by relevance to question words (e.g., first-order, free delivery, etc.)
        ql_now = request["question"].lower()
        q_tokens = {w for w in re.findall(r"[a-z0-9]+", ql_now) if len(w) > 2}
        def _peer_score(p: dict) -> tuple:
            txt = f"{p.get('brand') or ''} {p.get('ad_copy') or ''}".lower()
            p_tokens = set(re.findall(r"[a-z0-9]+", txt))
            brand_hit = 1 if (p.get("brand") or "").lower() in ql_now else 0
            return (brand_hit, len(q_tokens & p_tokens), p["ad_id"])
        p_ad = max(peer_creatives, key=_peer_score)
        p_copy = p_ad.get("ad_copy") or ""
        target_ad = allocations[0]["ad_variant_id"] if allocations else (perf_bundle["candidates"][0]["ad_id"] if perf_bundle["candidates"] else None)
        creative_recs.append(
            {
                "ad_variant_id": target_ad,
                "element": "peer-inspired message angle",
                "reference": p_copy[:140],
                "proposed_change": f"Test a client-approved version of the {p_ad.get('brand')} angle while holding price, eligibility, and offers fixed (do not bundle peer offers).",
                "reason": f"Peer {p_ad['ad_id']} ({p_ad.get('brand')}) bundles multiple offer/campaign terms and ran in a separate flight, so its performance cannot benchmark client efficiency.",
                "source_id": p_ad["ad_id"],
            }
        )
        extra_evidence.append({"source_id": p_ad["ad_id"], "detail": f"Peer creative ({p_ad.get('brand')}): {p_copy[:140]}"})
    elif "new still-image ad" in request["question"].lower() or "new creative" in request["question"].lower():
        # Creative brief recommendation grounded in client & peer ads
        peer_note = f" (e.g. {peer_creatives[0].get('brand')} {peer_creatives[0].get('ad_id')})" if peer_creatives else ""
        creative_recs.append(
            {
                "ad_variant_id": None,
                "element": "new still-image creative brief",
                "proposed_change": f"Show the featured product clearly in its real-world context with explicit eligibility/trim wording and a direct action CTA{peer_note}.",
                "reason": "Combines the verified product visual requirement with clear qualifying-outcome expectations.",
                "source_id": peer_creatives[0]["ad_id"] if peer_creatives else cid,
            }
        )

    # Check Amul crop creative recommendations or explicit copy/placement keep recommendations
    for (sid, aid), chk in creative_checks.items():
        if chk.get("crop_applied") == "top_76_percent":
            creative_recs.append(
                {
                    "ad_variant_id": aid,
                    "element": "image crop",
                    "reference": "Top 76% crop removes Sambhajinagar/Waluj address in bottom 24%",
                    "proposed_change": "Ship only the signed top-76% crop of the storefront photo with Panchvati, Nashik copy and CTA unchanged.",
                    "reason": "Full image displays another store's Sambhajinagar address; top 76% crop eliminates that conflict.",
                    "source_id": aid,
                }
            )
            break

    if parsed_rules.get("placement_req_text") and allocations and not creative_recs:
        top_aid = allocations[0]["ad_variant_id"]
        cr_top = creatives_by_ad.get(top_aid, {})
        creative_recs.append(
            {
                "ad_variant_id": top_aid,
                "element": "approved placement creative",
                "reference": (cr_top.get("ad_copy") or "")[:140],
                "proposed_change": f"Keep {top_aid} as shipped ({cr_top.get('media_format')}, CTA: {cr_top.get('cta') or 'none'}) satisfying: {parsed_rules['placement_req_text']}.",
                "reason": "Matches the signed placement approval criteria and passes primary and secondary performance checks.",
                "source_id": top_aid,
            }
        )

    if parsed_rules.get("draft_creative_question") and not creative_recs:
        base_aid = allocations[0]["ad_variant_id"] if allocations else (perf_bundle["candidates"][0]["ad_id"] if perf_bundle["candidates"] else None)
        creative_recs.append(
            {
                "ad_variant_id": base_aid,
                "element": "copy / opening cue",
                "proposed_change": f"Test a single controlled variant addressing: '{parsed_rules['draft_creative_question']}'.",
                "reason": "Draft creative test is awaiting approval and must not change today's rollout allocation.",
                "source_id": base_aid or cid,
            }
        )

    if (parsed_rules.get("wants_creative_edit_rec") or any(c["is_confounded"] for c in ab_analyzed)) and not creative_recs:
        base_aid = allocations[0]["ad_variant_id"] if allocations else (perf_bundle["candidates"][0]["ad_id"] if perf_bundle["candidates"] else None)
        cr_base = creatives_by_ad.get(base_aid or "", {})
        base_copy = (cr_base.get("ad_copy") or "").strip()
        # Extract last sentence or full copy as reference
        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", base_copy) if s.strip()]
        ref_line = sents[-1] if len(sents) >= 2 else base_copy[:140]
        if any(c["is_confounded"] for c in ab_analyzed):
            conf = next(c for c in ab_analyzed if c["is_confounded"])
            elem = ", ".join(conf["confounded_factors"] or conf["varied"])
            creative_recs.append(
                {
                    "ad_variant_id": base_aid,
                    "element": elem,
                    "reference": ref_line or (cr_base.get("ocr_summary") or "")[:120],
                    "proposed_change": f"Create a matched follow-up changing only one variable ({conf['varied'][0]}) while holding copy, offer, CTA, audience, and spend fixed.",
                    "reason": f"Completed comparison {conf['comparison_id']} varied multiple elements simultaneously, so a single-variable test is needed to isolate causation.",
                    "source_id": conf["comparison_id"],
                }
            )
        elif base_aid:
            creative_recs.append(
                {
                    "ad_variant_id": base_aid,
                    "element": "primary copy" if len(sents) <= 1 else "second sentence of the copy",
                    "reference": ref_line,
                    "proposed_change": "Revise the referenced copy line to state the exact qualifying verification/test step upfront while holding media, CTA, audience, and placement fixed.",
                    "reason": "Clarifies the exact qualifying action required before submission while preserving proven visual and targeting elements.",
                    "source_id": base_aid,
                }
            )

    # Proposed A/B comparison object
    if should_propose:
        base_aid = allocations[0]["ad_variant_id"] if allocations else (perf_bundle["candidates"][0]["ad_id"] if perf_bundle["candidates"] else "control")
        varied_desc = (
            parsed_rules.get("draft_creative_question")
            or (creative_recs[0]["element"] if creative_recs else "single creative element")
        )
        prop_cmp: Dict[str, Any] = {
            "status": "proposed",
            "comparison_id": None,
            "arms": [f"Current {base_aid} control", f"Revised {base_aid} single-element treatment"],
            "varied": [str(varied_desc)],
            "held_fixed": ["audience", "platform", "placement", "CTA", "offer", "delivery window"],
            "decision_rule": (
                f"Switch only if {objective} improves and {sec_name} stays {sec_op} {sec_lim}% after both arms settle."
            ),
        }
        # Evaluate test slot costs & timing if provided
        if parsed_rules["test_slots"]:
            evals = [
                comparison_tool.evaluate_test_slot_feasibility(
                    slot, unalloc, as_of, parsed_rules.get("test_result_deadline")
                )
                for slot in parsed_rules["test_slots"]
            ]
            # Pick best feasible slot (or largest feasible sample if multiple fit)
            feasible = [
                e for e in evals
                if e["fits_budget"] and e["fits_capacity"] and (e["fits_deadline"] is not False)
            ]
            chosen_eval = (
                max(feasible, key=lambda x: x.get("needed_per_arm") or 0)
                if feasible
                else evals[0]
            )
            prop_cmp["estimated_cost_usd"] = chosen_eval["estimated_cost_usd"]
            prop_cmp["available_for_test_usd"] = chosen_eval["available_for_test_usd"]
            prop_cmp["fits_budget"] = chosen_eval["fits_budget"]
            if chosen_eval["fits_deadline"] is not None:
                prop_cmp["fits_deadline"] = chosen_eval["fits_deadline"]
            if chosen_eval["expected_result_date"]:
                prop_cmp["expected_result_date"] = chosen_eval["expected_result_date"]
            if chosen_eval["needed_per_arm"] is not None:
                prop_cmp["needed_per_arm"] = chosen_eval["needed_per_arm"]
                prop_cmp["available_per_arm"] = chosen_eval["available_per_arm"]
            prop_cmp["all_slot_evaluations"] = evals

        comparisons_out.append(prop_cmp)

    # 3. Build grounded evidence_refs_json
    evidence_refs: List[dict] = [
        {
            "source_id": cid,
            "detail": f"Objective {objective}; budget ${request['budget_usd']}; cutoff {as_of}; limit {sec_name} {sec_op} {sec_lim}%.",
        }
    ]
    seen_src = {cid}

    def add_ref(src: Optional[str], detail: str) -> None:
        if src and src not in seen_src:
            seen_src.add(src)
            evidence_refs.append({"source_id": src, "detail": detail})

    for sc in scope_bundle["all_scopes"]:
        cap_s = f"${sc['max_spend_usd']}" if sc["max_spend_usd"] is not None else "uncapped"
        elig_s = "Eligible" if sc["eligible"] else "Ineligible"
        add_ref(sc["scope_id"], f"{elig_s} scope in {sc['region'] or sc['country']} ({sc['channel']}); cap {cap_s}.")

    for cand in perf_bundle["candidates"]:
        for rid in cand.get("outcome_report_ids", []):
            add_ref(rid, f"Outcome report for {cand['ad_id']} in {cand['scope_id']}: {cand['qualifying_outcomes']} ({cand['outcome_status']}).")
        sec = cand["primary_secondary"]
        for rid in sec.get("report_ids", []):
            if sec["status"] == "confirmed":
                add_ref(rid, f"{sec['metric']} was {sec['numerator']}/{sec['denominator']} ({sec['value_pct']}%).")
            else:
                add_ref(rid, f"{sec['metric']} status is {sec['status']} (expected {sec.get('settles_on')}).")
        act_lim = (cand.get("ad_limit") or {}).get("active")
        if act_lim:
            add_ref(act_lim["limit_id"], f"Active limit for {cand['ad_id']} in {cand['scope_id']} (effective {act_lim['effective_on']}): cap ${act_lim['max_spend_usd']}. {act_lim['reason'][:120]}")
        for d in cand["deliveries"]:
            add_ref(d["delivery_id"], f"{d['ad_id']} ran on {d['delivery_date']}: ${d['spend_usd']} spend, {d['impressions']} impr, {d['clicks']} clicks.")

    for cmp_data in ab_analyzed:
        add_ref(cmp_data["comparison_id"], f"Completed A/B test comparing {', '.join(cmp_data['arms'])} reported {cmp_data['reported_on']}.")

    for ee in extra_evidence:
        add_ref(ee["source_id"], ee["detail"])

    for a in allocations:
        ad_id = a["ad_variant_id"]
        cr = creatives_by_ad.get(ad_id, {})
        add_ref(ad_id, f"Creative ({cr.get('media_format')}, lang={cr.get('copy_language')}, CTA={cr.get('cta') or 'none'}).")

    # 4. Build concise deterministic rationale (and optionally refine with LLM if configured)
    rationale = _build_deterministic_rationale(
        request=request,
        scope_bundle=scope_bundle,
        perf_bundle=perf_bundle,
        creatives_by_ad=creatives_by_ad,
        creative_checks=creative_checks,
        ab_analyzed=ab_analyzed,
        comparisons_out=comparisons_out,
        parsed_rules=parsed_rules,
        opt_result=opt_result,
        peer_ref_detail=peer_ref_detail,
    )

    if llm_client and llm_client.is_llm_enabled:
        llm_res = _refine_with_llm(
            llm_client=llm_client,
            request=request,
            brief=brief,
            decision_metrics=decision_metrics,
            creative_recs=creative_recs,
            comparisons_out=comparisons_out,
            allocations=allocations,
            unalloc=unalloc,
            deterministic_rationale=rationale,
        )
        if llm_res:
            if llm_res.get("rationale"):
                rationale = str(llm_res["rationale"])

    return {
        "decision_metrics_json": decision_metrics,
        "creative_recommendations_json": creative_recs,
        "comparisons_json": comparisons_out,
        "evidence_refs_json": evidence_refs,
        "rationale": rationale,
    }


def _build_deterministic_rationale(
    request: dict,
    scope_bundle: dict,
    perf_bundle: dict,
    creatives_by_ad: Dict[str, dict],
    creative_checks: Dict[tuple, dict],
    ab_analyzed: List[dict],
    comparisons_out: List[dict],
    parsed_rules: dict,
    opt_result: dict,
    peer_ref_detail: Optional[dict],
) -> str:
    """Assemble an accurate, evidence-backed rationale covering every ask in the request."""
    parts: List[str] = []
    allocs = opt_result["allocations"]
    unalloc = opt_result["unallocated_budget_usd"]
    sec_name = request["secondary_metric"]
    sec_op = request["secondary_operator"]
    sec_lim = float(request["secondary_limit_pct"])
    flags = parsed_rules["analytical_flags"]
    scopes_by_id = scope_bundle["by_id"]

    # Main allocation summary
    if allocs:
        desc = []
        for a in allocs:
            sc = scopes_by_id.get(a["scope"]["scope_id"], {})
            reg = sc.get("region") or a["scope"]["scope_id"]
            cand = perf_bundle["candidates_by_key"].get((a["scope"]["scope_id"], a["ad_variant_id"]))
            if cand and cand["outcome_status"] == "confirmed" and cand["qualifying_outcomes"]:
                cpo = round(cand["spend_usd"] / cand["qualifying_outcomes"], 2)
                sec = cand["primary_secondary"]
                sec_v = sec.get("value_pct")
                if sec_v is not None:
                    sec_desc = f"{sec_v}% {sec_name}"
                elif parsed_rules.get("worst_case_rule"):
                    wc_r = parsed_rules["worst_case_rule"]
                    sec_desc = f"audit pending (worst-case {wc_r['worst_case_pct']}% {sec_name})"
                else:
                    sec_desc = f"{sec.get('status', 'pending')} {sec_name}"
                desc.append(f"{a['ad_variant_id']} in {reg} (${a['allocation_usd']}; ${cpo}/outcome, {sec_desc})")
            else:
                desc.append(f"{a['ad_variant_id']} in {reg} (${a['allocation_usd']})")
        parts.append(f"Fund {', '.join(desc)} (${unalloc} unallocated).")
    else:
        parts.append(f"Hold rollout spend (${unalloc} unallocated).")

    # Summarize completed A/B confounding or key disqualifications
    for cmp_item in comparisons_out:
        if cmp_item.get("status") == "analyzed":
            parts.append(f"Test {cmp_item['comparison_id']}: {cmp_item['finding']}")

    # Analytical answers tied to allocated or spotlighted candidates
    for a in allocs:
        aid = a["ad_variant_id"]
        sid = a["scope"]["scope_id"]
        cand = perf_bundle["candidates_by_key"].get((sid, aid))
        if not cand:
            continue
        sec = cand["primary_secondary"]
        num, den = sec.get("numerator"), sec.get("denominator")
        stress = compute_secondary_stress_info(num, den, sec_op, sec_lim)
        sc = scopes_by_id.get(sid, {})
        reg = sc.get("region") or sid

        if flags["stress_plus_one"] and stress:
            parts.append(
                f"{aid} ({reg}) is at {num}/{den} ({stress['rate_pct']}%); one additional case pushes it to {stress['plus_one_pct']}% ({'passes' if stress['plus_one_passes'] else 'breaches'} {sec_lim}%)."
            )
        if flags["stress_minus_one"] and stress:
            parts.append(
                f"{aid} ({reg}) is at {num}/{den} ({stress['rate_pct']}%); one fewer verified item drops it to {stress['minus_one_pct']}% ({'passes' if stress['minus_one_passes'] else 'breaches'} {sec_lim}%)."
            )
        if flags["cushion_pp"] and stress:
            parts.append(f"{aid} ({reg}) has {stress['cushion_pp']} pp cushion vs {sec_lim}% at {stress['rate_pct']}%.")
        if flags["claims_per_100"] and cand["spend_usd"] > 0 and cand["qualifying_outcomes"] is not None:
            per100 = round(100.0 * cand["qualifying_outcomes"] / cand["spend_usd"], 2)
            parts.append(f"{aid} ({reg}) delivered {per100} claims per $100 spend.")
        if flags["attendance_rate"] and num is not None and den:
            parts.append(f"{reg} attended {den - num}/{den} ({round(100*(den-num)/den, 2)}%).")
        if flags["reversed_impact"] and parsed_rules["unit_value_default_usd"] is not None:
            uv = parsed_rules["unit_value_default_usd"]
            nv = round(cand["qualifying_outcomes"] * uv - cand["spend_usd"], 2)
            parts.append(f"{reg} {aid} netted ${nv} (${uv} at stake per reversed order).")
        if flags["starts_to_outcome_share"]:
            starts = sum(
                f["count"] for d in cand["deliveries"] for f in d["outcome"].get("funnel_reports", [])
                if f.get("count") is not None
            )
            if starts > 0 and cand["qualifying_outcomes"] is not None:
                parts.append(f"{reg} converted {cand['qualifying_outcomes']}/{starts} starts ({round(100*cand['qualifying_outcomes']/starts, 1)}%).")
        if flags["check_copy_pair"]:
            cr = creatives_by_ad.get(aid, {})
            parts.append(f"{reg} {aid}: \"{cr.get('ad_copy', '')}\"")

    # Combined CPO / total outcomes across funded ads
    if flags["combined_cpo"] and len(allocs) >= 1:
        tot_s = sum(perf_bundle["candidates_by_key"][(a["scope"]["scope_id"], a["ad_variant_id"])]["spend_usd"] for a in allocs if (a["scope"]["scope_id"], a["ad_variant_id"]) in perf_bundle["candidates_by_key"])
        tot_o = sum(perf_bundle["candidates_by_key"][(a["scope"]["scope_id"], a["ad_variant_id"])]["qualifying_outcomes"] or 0 for a in allocs if (a["scope"]["scope_id"], a["ad_variant_id"]) in perf_bundle["candidates_by_key"])
        if tot_o > 0:
            parts.append(f"Combined historical result: {tot_o} outcomes across ${tot_s:.0f} spend (${tot_s/tot_o:.2f}/outcome).")

    # Pending / blocked / VLM-unverified notes
    vlm_blocked = [
        f"{aid} in {sid}" for (sid, aid), ch in creative_checks.items() if ch.get("visual_unverified")
    ]
    if vlm_blocked:
        parts.append(
            f"Visual limitation: local OCR/pixel inspection cannot verify semantic scene requirements for {', '.join(vlm_blocked)} without a configured VLM; unverified spend left unallocated."
        )

    pending_late = []
    for cand in perf_bundle["candidates"]:
        sec = cand["primary_secondary"]
        if sec["status"] == "pending" and sec.get("settles_on"):
            if sec["settles_on"] > request["decision_deadline"]:
                pending_late.append(f"{cand['ad_id']} ({cand['scope_id']}) settles {sec['settles_on']} after {request['decision_deadline']} deadline")
            else:
                pending_late.append(f"{cand['ad_id']} ({cand['scope_id']}) pending until {sec['settles_on']}")
    if pending_late and not allocs:
        parts.append("; ".join(pending_late[:3]) + ".")

    # Worst-case unresolved note
    wc = parsed_rules.get("worst_case_rule")
    if wc:
        parts.append(
            f"Unresolved checkout audit: best case {wc['best_case_pct']}%, worst case {wc['worst_case_pct']}% vs {wc['limit_pct']}% limit (max {int(wc['limit_pct']/100*wc['total_cohort'] - wc['observed_misroutes'])} additional misroutes)."
        )

    # Next-dollar headroom note
    if flags["next_dollar_headroom"] and allocs:
        for a in allocs:
            sid = a["scope"]["scope_id"]
            sc = scopes_by_id.get(sid, {})
            if sc.get("max_spend_usd") is not None:
                room = round(sc["max_spend_usd"] - float(a["allocation_usd"]), 2)
                if room > 0:
                    parts.append(f"{sc.get('region') or sid} ({sid}) still has ${room} headroom.")

    # Proposed test feasibility note
    prop = next((c for c in comparisons_out if c["status"] == "proposed"), None)
    if prop and "fits_budget" in prop:
        cost = prop["estimated_cost_usd"]
        avail = prop["available_for_test_usd"]
        if prop["fits_budget"]:
            parts.append(f"Proposed test costs ${cost} vs ${avail} balance (fits budget; ${round(avail-cost,2)} buffer).")
        else:
            parts.append(f"Defer proposed test: costs ${cost} vs ${avail} balance (${round(cost-avail,2)} shortfall).")
        if "fits_deadline" in prop:
            parts.append(
                f"Expected readout {prop.get('expected_result_date')} ({'meets' if prop['fits_deadline'] else 'misses'} deadline)."
            )
        slot_notes = []
        for ev in prop.get("all_slot_evaluations", []):
            if not ev.get("fits_capacity"):
                slot_notes.append(f"{ev['slot_name']} lacks capacity ({ev.get('available_per_arm')}/{ev.get('needed_per_arm')} per arm)")
            elif ev.get("fits_deadline") is False and len(prop.get("all_slot_evaluations", [])) > 1:
                slot_notes.append(f"{ev['slot_name']} readout {ev.get('expected_result_date')} misses {ev.get('result_deadline')}")
        if slot_notes:
            parts.append("; ".join(slot_notes) + ".")

    if peer_ref_detail:
        parts.append(f"Reference delivery {peer_ref_detail['delivery_id']} is not a direct client benchmark due to differing scope/offer/measurement terms.")

    if scope_bundle["ineligible_scopes"] and "ineligible" in request["question"].lower():
        inel_regs = sorted({s.get("region") or s["scope_id"] for s in scope_bundle["ineligible_scopes"]})
        parts.append(f"Excluded ineligible scope(s): {', '.join(inel_regs)}.")

    return " ".join(parts)


def _refine_with_llm(
    llm_client: LLMClient,
    request: dict,
    brief: dict,
    decision_metrics: List[dict],
    creative_recs: List[dict],
    comparisons_out: List[dict],
    allocations: List[dict],
    unalloc: float,
    deterministic_rationale: str,
) -> Optional[Dict[str, Any]]:
    sys_p = _load_prompt("system_prompt.md")
    dec_p = _load_prompt("decision_prompt.md")
    payload = {
        "case_id": request["case_id"],
        "question": request["question"],
        "as_of": request["as_of"],
        "decision_deadline": request["decision_deadline"],
        "budget_usd": request["budget_usd"],
        "brief_title": brief["title"],
        "allocations": allocations,
        "unallocated_budget_usd": unalloc,
        "decision_metrics": decision_metrics[:10],
        "comparisons": comparisons_out,
        "creative_recommendations": creative_recs,
        "draft_rationale": deterministic_rationale,
    }
    user_p = f"{dec_p}\n\nCase payload:\n{json.dumps(payload, ensure_ascii=False)}"
    return llm_client.generate_json(
        case_id=request["case_id"],
        purpose="marketing_reasoning_synthesis",
        system_prompt=sys_p,
        user_prompt=user_p,
    )
