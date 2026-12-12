"""Configuration, paths, model provider settings, and pricing tables."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
DATASET_DIR = REPO_ROOT / "dataset"
BRIEFS_DIR = DATASET_DIR / "campaign_briefs"
MEDIA_DIR = DATASET_DIR / "media"
TRACES_DIR = CODE_DIR / "traces"
EVAL_DIR = CODE_DIR / "evaluation"
PROMPTS_DIR = CODE_DIR / "prompts"

SCORED_REQUESTS_CSV = DATASET_DIR / "marketing_requests.csv"
SAMPLE_REQUESTS_CSV = DATASET_DIR / "sample_marketing_requests.csv"
SAMPLE_OUTPUT_CSV = DATASET_DIR / "sample_output.csv"
DEFAULT_OUTPUT_CSV = REPO_ROOT / "output.csv"

MEDIA_CACHE_PATH = Path(tempfile.gettempdir()) / "hackerrank_orchestrate_media_cache_v1.json"


# Published API pricing (USD per 1M tokens) for usage reporting when API models are configured.
MODEL_PRICING_PER_1M: Dict[str, Dict[str, float]] = {
    "gemini-2.5-flash": {"input": 0.15, "output": 0.60},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.00},
    "gemini-2.0-flash": {"input": 0.10, "output": 0.40},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "gpt-4o": {"input": 2.50, "output": 10.00},
    "claude-3-5-sonnet-latest": {"input": 3.00, "output": 15.00},
    "claude-3-5-haiku-latest": {"input": 0.80, "output": 4.00},
}


def load_dotenv_safe(env_path: Optional[Path] = None) -> None:
    """Load simple KEY=VALUE lines from .env if present without overwriting OS env vars."""
    candidates = [env_path] if env_path else [REPO_ROOT / ".env", CODE_DIR / ".env"]
    for candidate in candidates:
        if candidate and candidate.is_file():
            for raw in candidate.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and v and k not in os.environ:
                    os.environ[k] = v


@dataclass
class RuntimeConfig:
    """Resolved model and execution configuration."""

    provider: str
    model_name: str
    api_key: Optional[str]
    ollama_host: str
    use_llm: bool
    use_vlm: bool
    timeout_sec: int = 45
    max_retries: int = 2


def get_runtime_config() -> RuntimeConfig:
    """Detect configured LLM/VLM provider from environment or select honest local fallback."""
    load_dotenv_safe()
    force_local = os.environ.get("AGENT_FORCE_LOCAL_FALLBACK", "false").lower() in ("1", "true", "yes")
    if not force_local:
        gemini_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if gemini_key:
            return RuntimeConfig(
                provider="google",
                model_name=os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
                api_key=gemini_key,
                ollama_host="",
                use_llm=True,
                use_vlm=True,
            )
        openai_key = os.environ.get("OPENAI_API_KEY")
        if openai_key:
            return RuntimeConfig(
                provider="openai",
                model_name=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
                api_key=openai_key,
                ollama_host="",
                use_llm=True,
                use_vlm=True,
            )
        anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
        if anthropic_key:
            return RuntimeConfig(
                provider="anthropic",
                model_name=os.environ.get("ANTHROPIC_MODEL", "claude-3-5-sonnet-latest"),
                api_key=anthropic_key,
                ollama_host="",
                use_llm=True,
                use_vlm=True,
            )
        ollama_model = os.environ.get("OLLAMA_MODEL", "").strip()
        if ollama_model:
            return RuntimeConfig(
                provider="ollama",
                model_name=ollama_model,
                api_key=None,
                ollama_host=os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/"),
                use_llm=True,
                use_vlm=False,
            )

    return RuntimeConfig(
        provider="local-deterministic-ocr",
        model_name="deterministic-marketing-engine+winrt-ocr-ffmpeg",
        api_key=None,
        ollama_host="",
        use_llm=False,
        use_vlm=False,
    )
