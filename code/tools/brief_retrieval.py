"""Campaign Brief Retrieval Tool: parses dataset/campaign_briefs/*.md by campaign_id."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, Optional

from config import BRIEFS_DIR


class CampaignBriefTool:
    """Retrieves and caches structured campaign briefs keyed by campaign_id."""

    def __init__(self, briefs_dir: Path = BRIEFS_DIR) -> None:
        self.briefs_dir = Path(briefs_dir)
        self._briefs_by_id: Dict[str, dict] = {}
        self._load_all()

    def _load_all(self) -> None:
        if not self.briefs_dir.is_dir():
            raise FileNotFoundError(f"Campaign briefs directory missing: {self.briefs_dir}")
        for md_path in sorted(self.briefs_dir.glob("*.md")):
            parsed = self._parse_markdown(md_path)
            if parsed and parsed.get("campaign_id"):
                self._briefs_by_id[parsed["campaign_id"]] = parsed

    def _parse_markdown(self, path: Path) -> Optional[dict]:
        text = path.read_text(encoding="utf-8")
        title_m = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
        cid_m = re.search(r"\*\*Campaign ID\*\*\s+`([^`]+)`", text)
        if not cid_m:
            return None

        def extract_field(label: str) -> str:
            m = re.search(rf"-\s+\*\*{re.escape(label)}\*\*\s+(.+)", text)
            return m.group(1).strip() if m else ""

        about_m = re.search(r"## What the campaign is about\s+(.+?)(?=\n## |\Z)", text, re.DOTALL)
        total_budget_txt = extract_field("Total budget")
        test_allow_txt = extract_field("Testing allowance")

        def parse_usd(s: str) -> Optional[float]:
            m = re.search(r"USD\s+(\d+(?:\.\d+)?)", s)
            return float(m.group(1)) if m else None

        title = title_m.group(1).strip() if title_m else path.stem
        client = title.split("·")[0].strip() if "·" in title else title

        return {
            "campaign_id": cid_m.group(1).strip(),
            "source_file": path.name,
            "title": title,
            "client": client,
            "about": " ".join((about_m.group(1) if about_m else "").split()),
            "primary_metric": extract_field("Primary metric"),
            "qualifying_outcome": extract_field("Qualifying outcome"),
            "total_budget_usd": parse_usd(total_budget_txt),
            "testing_allowance_usd": parse_usd(test_allow_txt),
            "decision_deadline_note": extract_field("Decision deadline"),
            "raw_text": text,
        }

    def retrieve(self, campaign_id: str) -> dict:
        if campaign_id not in self._briefs_by_id:
            raise KeyError(f"Campaign brief not found for {campaign_id}")
        return dict(self._briefs_by_id[campaign_id])
