"""Scope Retrieval Tool: resolves eligible, closed, ineligible, and peer scopes by case_id."""

from __future__ import annotations

from typing import Dict, List

import pandas as pd

from utils.database import DatasetRepository


def _clean_opt(val):
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    return val


class ScopeRetrievalTool:
    """Retrieves case_scopes and strictly separates bookable vs ineligible placements."""

    def __init__(self, repo: DatasetRepository) -> None:
        self.repo = repo

    def retrieve(self, case_id: str) -> Dict[str, object]:
        raw_scopes = self.repo.scopes_by_case.get(case_id, [])
        all_scopes: List[dict] = []
        eligible_bookable: List[dict] = []
        eligible_zero_cap: List[dict] = []
        ineligible_scopes: List[dict] = []

        for s in raw_scopes:
            elig_raw = _clean_opt(s.get("eligible"))
            elig_bool = bool(int(elig_raw) == 1) if elig_raw is not None else False
            max_spend = _clean_opt(s.get("max_spend_usd"))
            max_spend_f = float(max_spend) if max_spend is not None else None

            rec = {
                "scope_id": s["scope_id"],
                "case_id": s.get("case_id"),
                "country": s["country"],
                "region": _clean_opt(s.get("region")),
                "audience": s["audience"],
                "platform": s["platform"],
                "channel": s["channel"],
                "device": _clean_opt(s.get("device")),
                "os": _clean_opt(s.get("os")),
                "language": _clean_opt(s.get("language")),
                "age_band": _clean_opt(s.get("age_band")),
                "eligible": elig_bool,
                "max_spend_usd": max_spend_f,
                "is_bookable": bool(elig_bool and (max_spend_f is None or max_spend_f > 0.0)),
            }
            all_scopes.append(rec)
            if not elig_bool:
                ineligible_scopes.append(rec)
            elif max_spend_f is not None and max_spend_f <= 0.0:
                eligible_zero_cap.append(rec)
            else:
                eligible_bookable.append(rec)

        return {
            "case_id": case_id,
            "all_scopes": all_scopes,
            "by_id": {r["scope_id"]: r for r in all_scopes},
            "eligible_bookable": eligible_bookable,
            "eligible_zero_cap": eligible_zero_cap,
            "ineligible_scopes": ineligible_scopes,
        }
