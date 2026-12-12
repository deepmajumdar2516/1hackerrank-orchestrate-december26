"""Strict CSV reading/writing matching the official HackerRank submission contract."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Dict, List


OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]

JSON_COLUMNS = [
    "allocations_json",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
]


def to_compact_json(value: Any) -> str:
    """Serialize list/dict to compact single-line UTF-8 JSON."""
    if isinstance(value, str):
        parsed = json.loads(value)
        return json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def format_budget_number(val: float) -> Any:
    """Format USD number cleanly (integer when exact whole dollar, else rounded 2 decimals)."""
    rounded = round(float(val), 2)
    if abs(rounded - round(rounded)) < 1e-9:
        return int(round(rounded))
    return rounded


def write_output_csv(rows: List[Dict[str, Any]], output_path: Path) -> None:
    """Write output rows with UTF-8 encoding, LF line endings, and exact required headers."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=OUTPUT_COLUMNS,
            lineterminator="\n",
            quoting=csv.QUOTE_MINIMAL,
        )
        writer.writeheader()
        for row in rows:
            out_row = {
                "case_id": str(row["case_id"]),
                "allocations_json": to_compact_json(row["allocations_json"]),
                "unallocated_budget_usd": format_budget_number(row["unallocated_budget_usd"]),
                "decision_metrics_json": to_compact_json(row["decision_metrics_json"]),
                "creative_recommendations_json": to_compact_json(row["creative_recommendations_json"]),
                "comparisons_json": to_compact_json(row["comparisons_json"]),
                "evidence_refs_json": to_compact_json(row["evidence_refs_json"]),
                "rationale": " ".join(str(row["rationale"]).splitlines()).strip(),
            }
            writer.writerow(out_row)


def read_output_csv(path: Path) -> List[Dict[str, str]]:
    """Read an output CSV file and return ordered dict rows."""
    with open(path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if list(reader.fieldnames or []) != OUTPUT_COLUMNS:
            raise ValueError(f"Header mismatch: expected {OUTPUT_COLUMNS}, got {reader.fieldnames}")
        return list(reader)
