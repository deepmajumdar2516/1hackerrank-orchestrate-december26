"""Read-only SQLite and CSV dataset repository with fast indexed lookups."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

from config import DATASET_DIR


class DatasetRepository:
    """Loads and indexes all hackathon CSVs and SQLite tables once in memory (read-only)."""

    def __init__(self, dataset_dir: Path = DATASET_DIR) -> None:
        self.dataset_dir = Path(dataset_dir)
        self.scopes_df = self._load_sqlite("case_scopes.sqlite", "case_scopes")
        self.ads_df = self._load_sqlite("ads.sqlite", "ads")
        self.ad_limits_df = self._load_sqlite("ad_limits.sqlite", "ad_limits")
        self.delivery_df = self._load_sqlite("delivery_report.sqlite", "delivery_report")
        self.outcomes_df = self._load_sqlite("outcome_reports.sqlite", "outcome_reports")
        self.secondary_df = self._load_sqlite("secondary_reports.sqlite", "secondary_reports")
        self.ab_tests_df = self._load_sqlite("ab_tests.sqlite", "ab_tests")
        self.video_seg_df = self._load_sqlite("video_segment_metrics.sqlite", "video_segment_metrics")

        # Build fast lookup maps (record dicts)
        self.ads_by_id: Dict[str, dict] = {
            r["ad_id"]: r for r in self.ads_df.to_dict("records")
        }
        self.ads_by_campaign: Dict[str, List[dict]] = {}
        for r in self.ads_df.to_dict("records"):
            self.ads_by_campaign.setdefault(r["campaign_id"], []).append(r)

        self.scopes_by_id: Dict[str, dict] = {
            r["scope_id"]: r for r in self.scopes_df.to_dict("records")
        }
        self.scopes_by_case: Dict[str, List[dict]] = {}
        self.peer_scopes: List[dict] = []
        for r in self.scopes_df.to_dict("records"):
            cid = r.get("case_id")
            if cid is None or (isinstance(cid, float) and pd.isna(cid)):
                self.peer_scopes.append(r)
            else:
                self.scopes_by_case.setdefault(str(cid), []).append(r)

        self.deliveries_by_id: Dict[str, dict] = {
            r["delivery_id"]: r for r in self.delivery_df.to_dict("records")
        }
        self.deliveries_by_scope: Dict[str, List[dict]] = {}
        for r in self.delivery_df.to_dict("records"):
            self.deliveries_by_scope.setdefault(r["scope_id"], []).append(r)

        self.limits_by_scope_ad: Dict[tuple, List[dict]] = {}
        self.limits_by_scope: Dict[str, List[dict]] = {}
        for r in self.ad_limits_df.to_dict("records"):
            self.limits_by_scope_ad.setdefault((r["scope_id"], r["ad_id"]), []).append(r)
            self.limits_by_scope.setdefault(r["scope_id"], []).append(r)

        self.outcomes_by_delivery: Dict[str, List[dict]] = {}
        for r in self.outcomes_df.to_dict("records"):
            self.outcomes_by_delivery.setdefault(r["delivery_id"], []).append(r)

        self.secondary_by_delivery: Dict[str, List[dict]] = {}
        for r in self.secondary_df.to_dict("records"):
            self.secondary_by_delivery.setdefault(r["delivery_id"], []).append(r)

        self.ab_by_delivery: Dict[str, List[dict]] = {}
        self.ab_by_comparison: Dict[str, List[dict]] = {}
        for r in self.ab_tests_df.to_dict("records"):
            self.ab_by_delivery.setdefault(r["delivery_id"], []).append(r)
            self.ab_by_comparison.setdefault(r["comparison_id"], []).append(r)

        self.vseg_by_delivery: Dict[str, List[dict]] = {}
        for r in self.video_seg_df.to_dict("records"):
            self.vseg_by_delivery.setdefault(r["delivery_id"], []).append(r)

    def _load_sqlite(self, filename: str, table: str) -> pd.DataFrame:
        db_path = self.dataset_dir / filename
        if not db_path.is_file():
            raise FileNotFoundError(f"Missing required SQLite database: {db_path}")
        uri = f"file:{db_path.as_posix()}?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        try:
            df = pd.read_sql_query(f'SELECT * FROM "{table}"', con)
        finally:
            con.close()
        return df

    def load_requests(self, csv_path: Path) -> List[dict]:
        """Load requests CSV preserving original order and clean Python None for missing floats."""
        df = pd.read_csv(csv_path)
        records: List[dict] = []
        for row in df.to_dict("records"):
            cleaned = {}
            for k, v in row.items():
                if isinstance(v, float) and pd.isna(v):
                    cleaned[k] = None
                else:
                    cleaned[k] = v
            records.append(cleaned)
        return records

    def get_delivery(self, delivery_id: str) -> Optional[dict]:
        return self.deliveries_by_id.get(delivery_id)

    def get_ad(self, ad_id: str) -> Optional[dict]:
        return self.ads_by_id.get(ad_id)

    def get_scope(self, scope_id: str) -> Optional[dict]:
        return self.scopes_by_id.get(scope_id)
