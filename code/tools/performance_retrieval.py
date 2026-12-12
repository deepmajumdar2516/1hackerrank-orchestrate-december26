"""Performance Retrieval Tool: joins deliveries, outcomes, secondary metrics, and ad_limits at as_of."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import pandas as pd

from utils.database import DatasetRepository


def _clean_opt(val):
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    return val


def _is_operational_or_provisional(defn: Optional[str]) -> bool:
    if not defn:
        return False
    dl = defn.lower()
    return "operational dashboard export" in dl


def _is_reconciliation_replacement(defn: Optional[str]) -> bool:
    if not defn:
        return False
    dl = defn.lower()
    return any(
        k in dl
        for k in (
            "signed review replacing",
            "signed seven-day reconciliation",
            "signed return reconciliation",
            "final unique qualifying outcomes",
            "final attributed outcome",
            "reconciled unique qualifying",
        )
    )


class PerformanceRetrievalTool:
    """Retrieves and pools delivery, outcome, secondary, and limit records with strict as_of filtering."""

    def __init__(self, repo: DatasetRepository) -> None:
        self.repo = repo

    def _select_outcome_snapshot(
        self,
        delivery_id: str,
        success_event: str,
        as_of: str,
    ) -> dict:
        all_rows = self.repo.outcomes_by_delivery.get(delivery_id, [])
        visible = [r for r in all_rows if r["reported_on"] <= as_of]
        future = [r for r in all_rows if r["reported_on"] > as_of]

        outcome_rows = [
            r for r in visible if r["stage"] == "outcome" and r["event"] == success_event
        ]
        if not outcome_rows:
            # Fallback to any visible outcome-stage row if exact event differs
            outcome_rows = [r for r in visible if r["stage"] == "outcome"]

        funnel_rows = [r for r in visible if r["stage"] == "funnel"]

        # Separate non-reconciled operational dashboard exports from signed/official snapshots
        operational_rows = [
            r for r in outcome_rows if _is_operational_or_provisional(_clean_opt(r.get("measurement_definition")))
        ]
        official_rows = [
            r for r in outcome_rows if not _is_operational_or_provisional(_clean_opt(r.get("measurement_definition")))
        ]
        if not official_rows:
            official_rows = outcome_rows

        selected = None
        if official_rows:
            # Latest reported_on <= as_of; if same date, prefer explicit reconciliation replacement
            official_sorted = sorted(
                official_rows,
                key=lambda r: (
                    r["reported_on"],
                    1 if _is_reconciliation_replacement(_clean_opt(r.get("measurement_definition"))) else 0,
                    r["report_id"],
                ),
            )
            selected = official_sorted[-1]

        # Also extract latest funnel snapshot per event
        latest_funnel: List[dict] = []
        by_f_event: Dict[str, List[dict]] = {}
        for fr in funnel_rows:
            by_f_event.setdefault(fr["event"], []).append(fr)
        for ev, grp in by_f_event.items():
            best_f = sorted(grp, key=lambda r: (r["reported_on"], r["report_id"]))[-1]
            cnt = _clean_opt(best_f.get("count"))
            latest_funnel.append(
                {
                    "report_id": best_f["report_id"],
                    "event": ev,
                    "count": int(cnt) if cnt is not None else None,
                    "reported_on": best_f["reported_on"],
                    "measurement_definition": _clean_opt(best_f.get("measurement_definition")),
                }
            )

        if selected is None:
            return {
                "status": "unavailable",
                "count": None,
                "report_id": None,
                "reported_on": None,
                "settles_on": None,
                "measurement_definition": None,
                "operational_snapshots": operational_rows,
                "funnel_reports": latest_funnel,
                "filtered_future_reports": [r["report_id"] for r in future],
            }

        cnt_val = _clean_opt(selected.get("count"))
        settles_on = _clean_opt(selected.get("settles_on"))
        return {
            "status": "confirmed" if cnt_val is not None else "pending",
            "count": int(cnt_val) if cnt_val is not None else None,
            "report_id": selected["report_id"],
            "event": selected["event"],
            "reported_on": selected["reported_on"],
            "settles_on": settles_on,
            "measurement_definition": _clean_opt(selected.get("measurement_definition")),
            "operational_snapshots": [
                {
                    "report_id": r["report_id"],
                    "count": int(r["count"]) if _clean_opt(r.get("count")) is not None else None,
                    "reported_on": r["reported_on"],
                    "measurement_definition": _clean_opt(r.get("measurement_definition")),
                }
                for r in operational_rows
            ],
            "funnel_reports": latest_funnel,
            "filtered_future_reports": [r["report_id"] for r in future],
        }

    def _select_secondary_snapshots(
        self,
        delivery_id: str,
        as_of: str,
    ) -> Dict[str, dict]:
        all_rows = self.repo.secondary_by_delivery.get(delivery_id, [])
        visible = [r for r in all_rows if r["reported_on"] <= as_of]
        future = [r for r in all_rows if r["reported_on"] > as_of]

        by_metric: Dict[str, List[dict]] = {}
        for r in visible:
            by_metric.setdefault(r["metric"], []).append(r)

        result: Dict[str, dict] = {}
        for metric, grp in by_metric.items():
            best = sorted(grp, key=lambda r: (r["reported_on"], r["report_id"]))[-1]
            num = _clean_opt(best.get("numerator"))
            den = _clean_opt(best.get("denominator"))
            settles_on = _clean_opt(best.get("settles_on"))
            if num is None:
                status = "pending"
                pct = None
            elif den is None or int(den) == 0:
                status = "unavailable"
                pct = None
            else:
                status = "confirmed"
                pct = round(100.0 * float(num) / float(den), 2)
            result[metric] = {
                "report_id": best["report_id"],
                "metric": metric,
                "numerator": int(num) if num is not None else None,
                "denominator": int(den) if den is not None else None,
                "value_pct": pct,
                "window_days": int(best["window_days"]),
                "reported_on": best["reported_on"],
                "settles_on": settles_on,
                "status": status,
                "prior_snapshots": [
                    {
                        "report_id": r["report_id"],
                        "numerator": int(r["numerator"]) if _clean_opt(r.get("numerator")) is not None else None,
                        "denominator": int(r["denominator"]) if _clean_opt(r.get("denominator")) is not None else None,
                        "reported_on": r["reported_on"],
                    }
                    for r in sorted(grp, key=lambda x: (x["reported_on"], x["report_id"]))[:-1]
                ],
                "filtered_future_reports": [r["report_id"] for r in future if r["metric"] == metric],
            }
        return result

    def _select_ad_limit(self, scope_id: str, ad_id: str, as_of: str) -> dict:
        rows = self.repo.limits_by_scope_ad.get((scope_id, ad_id), [])
        visible = [
            r for r in rows if r["reported_on"] <= as_of and r["effective_on"] <= as_of
        ]
        future = [
            r for r in rows if not (r["reported_on"] <= as_of and r["effective_on"] <= as_of)
        ]
        if not visible:
            return {
                "active": None,
                "all_visible": [],
                "filtered_future": [
                    {
                        "limit_id": r["limit_id"],
                        "max_spend_usd": _clean_opt(r.get("max_spend_usd")),
                        "effective_on": r["effective_on"],
                        "reported_on": r["reported_on"],
                        "reason": r["reason"],
                    }
                    for r in future
                ],
            }
        ordered = sorted(
            visible,
            key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]),
        )
        active = ordered[-1]
        return {
            "active": {
                "limit_id": active["limit_id"],
                "max_spend_usd": float(active["max_spend_usd"]) if _clean_opt(active.get("max_spend_usd")) is not None else None,
                "remaining_capacity": int(active["remaining_capacity"]) if _clean_opt(active.get("remaining_capacity")) is not None else None,
                "effective_on": active["effective_on"],
                "reported_on": active["reported_on"],
                "reason": active["reason"],
            },
            "all_visible": [
                {
                    "limit_id": r["limit_id"],
                    "max_spend_usd": float(r["max_spend_usd"]) if _clean_opt(r.get("max_spend_usd")) is not None else None,
                    "remaining_capacity": int(r["remaining_capacity"]) if _clean_opt(r.get("remaining_capacity")) is not None else None,
                    "effective_on": r["effective_on"],
                    "reported_on": r["reported_on"],
                    "reason": r["reason"],
                }
                for r in ordered
            ],
            "filtered_future": [
                {
                    "limit_id": r["limit_id"],
                    "max_spend_usd": _clean_opt(r.get("max_spend_usd")),
                    "effective_on": r["effective_on"],
                    "reported_on": r["reported_on"],
                    "reason": r["reason"],
                }
                for r in future
            ],
        }

    def retrieve_delivery_record(
        self,
        delivery_id: str,
        success_event: str,
        as_of: str,
    ) -> Optional[dict]:
        """Retrieve a single delivery with its outcome and secondary snapshots (useful for peer/ref extracts)."""
        d = self.repo.get_delivery(delivery_id)
        if not d:
            return None
        scope = self.repo.get_scope(d["scope_id"]) or {}
        ad = self.repo.get_ad(d["ad_id"]) or {}
        out_snap = self._select_outcome_snapshot(delivery_id, success_event, as_of)
        sec_map = self._select_secondary_snapshots(delivery_id, as_of)
        return {
            "delivery_id": delivery_id,
            "scope_id": d["scope_id"],
            "ad_id": d["ad_id"],
            "ad_source": ad.get("ad_source"),
            "brand": ad.get("brand"),
            "delivery_date": d["delivery_date"],
            "impressions": int(d["impressions"]),
            "clicks": int(d["clicks"]),
            "ctr_pct": round(100.0 * d["clicks"] / d["impressions"], 2) if d["impressions"] > 0 else None,
            "interactions": int(d["interactions"]) if _clean_opt(d.get("interactions")) is not None else None,
            "video_starts": int(d["video_starts"]) if _clean_opt(d.get("video_starts")) is not None else None,
            "spend_usd": float(d["spend_usd"]),
            "scope": {
                "scope_id": scope.get("scope_id"),
                "case_id": _clean_opt(scope.get("case_id")),
                "country": scope.get("country"),
                "region": _clean_opt(scope.get("region")),
                "audience": scope.get("audience"),
                "platform": scope.get("platform"),
                "channel": scope.get("channel"),
                "language": _clean_opt(scope.get("language")),
                "eligible": _clean_opt(scope.get("eligible")),
            },
            "outcome": out_snap,
            "secondary_by_metric": sec_map,
        }

    def retrieve_for_case(
        self,
        case_id: str,
        scope_ids: List[str],
        success_event: str,
        primary_secondary_metric: str,
        as_of: str,
    ) -> Dict[str, object]:
        """Retrieve all deliveries for the case's scopes and pool multi-delivery (scope_id, ad_id) pairs."""
        deliveries: List[dict] = []
        grouped: Dict[Tuple[str, str], List[dict]] = {}

        for sid in scope_ids:
            for d in self.repo.deliveries_by_scope.get(sid, []):
                did = d["delivery_id"]
                out_snap = self._select_outcome_snapshot(did, success_event, as_of)
                sec_map = self._select_secondary_snapshots(did, as_of)
                d_rec = {
                    "delivery_id": did,
                    "scope_id": sid,
                    "ad_id": d["ad_id"],
                    "delivery_date": d["delivery_date"],
                    "impressions": int(d["impressions"]),
                    "clicks": int(d["clicks"]),
                    "interactions": int(d["interactions"]) if _clean_opt(d.get("interactions")) is not None else None,
                    "video_starts": int(d["video_starts"]) if _clean_opt(d.get("video_starts")) is not None else None,
                    "spend_usd": float(d["spend_usd"]),
                    "outcome": out_snap,
                    "secondary_by_metric": sec_map,
                }
                deliveries.append(d_rec)
                grouped.setdefault((sid, d["ad_id"]), []).append(d_rec)

        pooled_candidates: List[dict] = []
        for (sid, aid), grp in grouped.items():
            total_spend = round(sum(x["spend_usd"] for x in grp), 4)
            total_imp = sum(x["impressions"] for x in grp)
            total_clicks = sum(x["clicks"] for x in grp)
            v_starts = [x["video_starts"] for x in grp if x["video_starts"] is not None]
            total_v_starts = sum(v_starts) if v_starts else None

            out_statuses = [x["outcome"]["status"] for x in grp]
            if all(s == "confirmed" for s in out_statuses):
                out_status = "confirmed"
                total_outcomes = sum(int(x["outcome"]["count"]) for x in grp)
                out_settles = None
            elif any(s == "pending" for s in out_statuses):
                out_status = "pending"
                total_outcomes = None
                settles_dates = [x["outcome"]["settles_on"] for x in grp if x["outcome"].get("settles_on")]
                out_settles = max(settles_dates) if settles_dates else None
            else:
                out_status = "unavailable"
                total_outcomes = None
                out_settles = None

            # Pool each secondary metric across constituent deliveries
            all_sec_metrics = set()
            for x in grp:
                all_sec_metrics.update(x["secondary_by_metric"].keys())

            pooled_secondary: Dict[str, dict] = {}
            for mname in sorted(all_sec_metrics):
                m_snaps = [x["secondary_by_metric"].get(mname) for x in grp if mname in x["secondary_by_metric"]]
                if len(m_snaps) < len(grp):
                    pooled_secondary[mname] = {
                        "metric": mname,
                        "status": "unavailable",
                        "numerator": None,
                        "denominator": None,
                        "value_pct": None,
                        "settles_on": None,
                        "report_ids": [s["report_id"] for s in m_snaps],
                    }
                    continue
                if all(s["status"] == "confirmed" for s in m_snaps):
                    tot_num = sum(int(s["numerator"]) for s in m_snaps)
                    tot_den = sum(int(s["denominator"]) for s in m_snaps)
                    pct = round(100.0 * tot_num / tot_den, 2) if tot_den > 0 else None
                    pooled_secondary[mname] = {
                        "metric": mname,
                        "status": "confirmed" if tot_den > 0 else "unavailable",
                        "numerator": tot_num,
                        "denominator": tot_den,
                        "value_pct": pct,
                        "window_days": m_snaps[0]["window_days"],
                        "settles_on": None,
                        "report_ids": [s["report_id"] for s in m_snaps],
                    }
                elif any(s["status"] == "pending" for s in m_snaps):
                    settles_dates = [s["settles_on"] for s in m_snaps if s.get("settles_on")]
                    dens = [s["denominator"] for s in m_snaps if s.get("denominator") is not None]
                    pooled_secondary[mname] = {
                        "metric": mname,
                        "status": "pending",
                        "numerator": None,
                        "denominator": sum(int(d) for d in dens) if len(dens) == len(m_snaps) else None,
                        "value_pct": None,
                        "window_days": m_snaps[0]["window_days"],
                        "settles_on": max(settles_dates) if settles_dates else None,
                        "report_ids": [s["report_id"] for s in m_snaps],
                    }
                else:
                    pooled_secondary[mname] = {
                        "metric": mname,
                        "status": "unavailable",
                        "numerator": None,
                        "denominator": None,
                        "value_pct": None,
                        "settles_on": None,
                        "report_ids": [s["report_id"] for s in m_snaps],
                    }

            ad_limit_info = self._select_ad_limit(sid, aid, as_of)
            pooled_candidates.append(
                {
                    "scope_id": sid,
                    "ad_id": aid,
                    "delivery_ids": [x["delivery_id"] for x in grp],
                    "deliveries": grp,
                    "spend_usd": total_spend,
                    "impressions": total_imp,
                    "clicks": total_clicks,
                    "video_starts": total_v_starts,
                    "outcome_status": out_status,
                    "qualifying_outcomes": total_outcomes,
                    "outcome_settles_on": out_settles,
                    "outcome_report_ids": [x["outcome"]["report_id"] for x in grp if x["outcome"].get("report_id")],
                    "secondary_by_metric": pooled_secondary,
                    "primary_secondary": pooled_secondary.get(
                        primary_secondary_metric,
                        {
                            "metric": primary_secondary_metric,
                            "status": "unavailable",
                            "numerator": None,
                            "denominator": None,
                            "value_pct": None,
                            "settles_on": None,
                            "report_ids": [],
                        },
                    ),
                    "ad_limit": ad_limit_info,
                }
            )

        return {
            "case_id": case_id,
            "deliveries": deliveries,
            "deliveries_by_id": {d["delivery_id"]: d for d in deliveries},
            "candidates": pooled_candidates,
            "candidates_by_key": {(c["scope_id"], c["ad_id"]): c for c in pooled_candidates},
        }
