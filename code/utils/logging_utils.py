"""Structured agent trace writer and logging helpers."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterable


def get_logger(name: str = "marketing_agent") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    return logger


def write_jsonl_traces(traces: Iterable[Dict[str, Any]], path: Path) -> int:
    """Write per-case execution traces to UTF-8 LF JSONL and return trace count."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for t in traces:
            f.write(json.dumps(t, ensure_ascii=False, default=str) + "\n")
            count += 1
    return count


def read_jsonl_traces(path: Path) -> list[Dict[str, Any]]:
    """Read per-case JSONL traces."""
    out: list[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out
