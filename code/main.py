"""CLI entry point for the Marketing Decision Agent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from agent import MarketingDecisionAgent
from config import (
    DEFAULT_OUTPUT_CSV,
    SAMPLE_REQUESTS_CSV,
    SCORED_REQUESTS_CSV,
    TRACES_DIR,
)
from utils.csv_handler import write_output_csv
from utils.database import DatasetRepository
from utils.logging_utils import get_logger, write_jsonl_traces


def main() -> int:
    parser = argparse.ArgumentParser(description="Run HackerRank Orchestrate Marketing Decision Agent")
    parser.add_argument(
        "--dataset",
        choices=["scored", "sample"],
        default="scored",
        help="Which request CSV to process (default: scored -> dataset/marketing_requests.csv)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output CSV path (default: repo_root/output.csv for scored, code/traces/sample_predictions.csv for sample)",
    )
    parser.add_argument(
        "--traces-out",
        type=Path,
        default=None,
        help="JSONL trace output path",
    )
    parser.add_argument(
        "--usage-json",
        type=Path,
        default=None,
        help="Optional JSON path to save actual run usage metrics",
    )
    parser.add_argument("--limit", type=int, default=None, help="Optional max requests for quick checks")
    args = parser.parse_args()

    logger = get_logger("main")
    repo = DatasetRepository()
    req_path = SCORED_REQUESTS_CSV if args.dataset == "scored" else SAMPLE_REQUESTS_CSV
    requests = repo.load_requests(req_path)
    if args.limit is not None:
        requests = requests[: args.limit]

    out_csv = args.output
    if out_csv is None:
        out_csv = DEFAULT_OUTPUT_CSV if args.dataset == "scored" else (TRACES_DIR / "sample_predictions.csv")

    traces_out = args.traces_out
    if traces_out is None:
        traces_out = TRACES_DIR / ("scored_traces.jsonl" if args.dataset == "scored" else "sample_traces.jsonl")

    usage_json_out = args.usage_json
    if usage_json_out is None:
        usage_json_out = TRACES_DIR / ("scored_usage.json" if args.dataset == "scored" else "sample_usage.json")

    agent = MarketingDecisionAgent(repo=repo)
    logger.info(
        "Running MarketingDecisionAgent on %d %s requests (provider=%s, model=%s)",
        len(requests),
        args.dataset,
        agent.config.provider,
        agent.config.model_name,
    )

    outputs, traces, usage_summary = agent.run_batch(requests)
    write_output_csv(outputs, out_csv)
    n_traces = write_jsonl_traces(traces, traces_out)
    usage_json_out.parent.mkdir(parents=True, exist_ok=True)
    usage_json_out.write_text(json.dumps(usage_summary, indent=2), encoding="utf-8")

    passed_val = sum(1 for t in traces if t["validation"]["passed"])
    logger.info(
        "Completed %d predictions -> %s (%d traces -> %s). Validation passed: %d/%d",
        len(outputs),
        out_csv,
        n_traces,
        traces_out,
        passed_val,
        len(traces),
    )
    if passed_val != len(traces):
        for t in traces:
            if not t["validation"]["passed"]:
                logger.warning("Validation issue in %s: %s", t["case_id"], t["validation"]["errors"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
