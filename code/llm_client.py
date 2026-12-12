"""Unified LLM & VLM client with exact token/cost accounting and honest fallback."""

from __future__ import annotations

import base64
import json
import mimetypes
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import MODEL_PRICING_PER_1M, RuntimeConfig


@dataclass
class ModelCallRecord:
    case_id: str
    purpose: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: float
    tokens_measured: bool
    latency_ms: float
    success: bool
    error: Optional[str] = None


@dataclass
class UsageAccumulator:
    """Accumulates real observed model usage across a full run (never fabricates counts)."""

    calls: List[ModelCallRecord] = field(default_factory=list)
    fallback_cases: int = 0
    llm_cases: int = 0

    def record(self, rec: ModelCallRecord) -> None:
        self.calls.append(rec)

    def summarize(self, total_requests: int) -> Dict[str, Any]:
        by_model: Dict[str, Dict[str, Any]] = {}
        for c in self.calls:
            key = (c.provider, c.model)
            k_str = f"{c.provider}::{c.model}"
            entry = by_model.setdefault(
                k_str,
                {
                    "provider": c.provider,
                    "model": c.model,
                    "calls": 0,
                    "successful_calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "estimated_cost_usd": 0.0,
                    "all_tokens_measured": True,
                },
            )
            entry["calls"] += 1
            if c.success:
                entry["successful_calls"] += 1
            entry["input_tokens"] += c.input_tokens
            entry["output_tokens"] += c.output_tokens
            entry["total_tokens"] += c.input_tokens + c.output_tokens
            entry["estimated_cost_usd"] += c.estimated_cost_usd
            if not c.tokens_measured:
                entry["all_tokens_measured"] = False

        total_calls = len(self.calls)
        in_tok = sum(c.input_tokens for c in self.calls)
        out_tok = sum(c.output_tokens for c in self.calls)
        tot_tok = in_tok + out_tok
        tot_cost = sum(c.estimated_cost_usd for c in self.calls)
        denom = max(total_requests, 1)

        return {
            "total_requests": total_requests,
            "llm_cases": self.llm_cases,
            "fallback_cases": self.fallback_cases,
            "total_model_calls": total_calls,
            "total_input_tokens": in_tok,
            "total_output_tokens": out_tok,
            "total_tokens": tot_tok,
            "avg_tokens_per_request": round(tot_tok / denom, 2),
            "estimated_total_cost_usd": round(tot_cost, 6),
            "estimated_cost_per_request_usd": round(tot_cost / denom, 6),
            "per_model": list(by_model.values()),
        }


class LLMClient:
    """Thin stdlib HTTP client for Gemini / OpenAI / Anthropic / Ollama with honest fallback."""

    def __init__(self, config: RuntimeConfig) -> None:
        self.config = config
        self.usage = UsageAccumulator()

    @property
    def is_llm_enabled(self) -> bool:
        return self.config.use_llm

    @property
    def is_vlm_enabled(self) -> bool:
        return self.config.use_vlm

    def _estimate_cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        pricing = MODEL_PRICING_PER_1M.get(model)
        if not pricing:
            return 0.0
        return (input_tokens * pricing["input"] + output_tokens * pricing["output"]) / 1_000_000.0

    def generate_json(
        self,
        case_id: str,
        purpose: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: Optional[List[Path]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Invoke configured LLM/VLM and return parsed JSON, or None if unavailable/failed."""
        if not self.config.use_llm:
            return None
        if image_paths and not self.config.use_vlm:
            image_paths = None

        t0 = time.perf_counter()
        try:
            if self.config.provider == "google":
                text, in_tok, out_tok, measured = self._call_gemini(system_prompt, user_prompt, image_paths)
            elif self.config.provider == "openai":
                text, in_tok, out_tok, measured = self._call_openai(system_prompt, user_prompt, image_paths)
            elif self.config.provider == "anthropic":
                text, in_tok, out_tok, measured = self._call_anthropic(system_prompt, user_prompt, image_paths)
            elif self.config.provider == "ollama":
                text, in_tok, out_tok, measured = self._call_ollama(system_prompt, user_prompt)
            else:
                return None

            parsed = self._extract_json(text)
            dt = (time.perf_counter() - t0) * 1000.0
            self.usage.record(
                ModelCallRecord(
                    case_id=case_id,
                    purpose=purpose,
                    provider=self.config.provider,
                    model=self.config.model_name,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    estimated_cost_usd=self._estimate_cost(self.config.model_name, in_tok, out_tok),
                    tokens_measured=measured,
                    latency_ms=round(dt, 1),
                    success=parsed is not None,
                    error=None if parsed is not None else "JSON parse failure",
                )
            )
            return parsed
        except Exception as exc:
            dt = (time.perf_counter() - t0) * 1000.0
            self.usage.record(
                ModelCallRecord(
                    case_id=case_id,
                    purpose=purpose,
                    provider=self.config.provider,
                    model=self.config.model_name,
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost_usd=0.0,
                    tokens_measured=True,
                    latency_ms=round(dt, 1),
                    success=False,
                    error=str(exc),
                )
            )
            return None

    def _extract_json(self, text: str) -> Optional[Dict[str, Any]]:
        s = text.strip()
        if s.startswith("```"):
            lines = s.splitlines()
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            s = "\n".join(lines).strip()
        try:
            obj = json.loads(s)
            return obj if isinstance(obj, dict) else None
        except Exception:
            start = s.find("{")
            end = s.rfind("}")
            if start >= 0 and end > start:
                try:
                    obj = json.loads(s[start : end + 1])
                    return obj if isinstance(obj, dict) else None
                except Exception:
                    return None
            return None

    def _http_post_json(self, url: str, headers: Dict[str, str], payload: Dict[str, Any]) -> Dict[str, Any]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.config.timeout_sec) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _encode_image(self, path: Path) -> tuple[str, str]:
        mime, _ = mimetypes.guess_type(str(path))
        mime = mime or "image/jpeg"
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        return mime, b64

    def _call_gemini(
        self, system_prompt: str, user_prompt: str, image_paths: Optional[List[Path]]
    ) -> tuple[str, int, int, bool]:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.config.model_name}:generateContent?key={self.config.api_key}"
        )
        parts: List[Dict[str, Any]] = [{"text": user_prompt}]
        for p in image_paths or []:
            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                mime, b64 = self._encode_image(p)
                parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }
        res = self._http_post_json(url, {"Content-Type": "application/json"}, payload)
        text = res["candidates"][0]["content"]["parts"][0]["text"]
        meta = res.get("usageMetadata", {})
        return text, int(meta.get("promptTokenCount", 0)), int(meta.get("candidatesTokenCount", 0)), "usageMetadata" in res

    def _call_openai(
        self, system_prompt: str, user_prompt: str, image_paths: Optional[List[Path]]
    ) -> tuple[str, int, int, bool]:
        url = "https://api.openai.com/v1/chat/completions"
        content: Any = [{"type": "text", "text": user_prompt}] if image_paths else user_prompt
        if image_paths:
            for p in image_paths:
                if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    mime, b64 = self._encode_image(p)
                    content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        payload = {
            "model": self.config.model_name,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": content},
            ],
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        res = self._http_post_json(url, headers, payload)
        text = res["choices"][0]["message"]["content"]
        usage = res.get("usage", {})
        return text, int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)), "usage" in res

    def _call_anthropic(
        self, system_prompt: str, user_prompt: str, image_paths: Optional[List[Path]]
    ) -> tuple[str, int, int, bool]:
        url = "https://api.anthropic.com/v1/messages"
        content: List[Dict[str, Any]] = []
        for p in image_paths or []:
            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                mime, b64 = self._encode_image(p)
                content.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
        content.append({"type": "text", "text": user_prompt})
        payload = {
            "model": self.config.model_name,
            "max_tokens": 1200,
            "temperature": 0.1,
            "system": system_prompt,
            "messages": [{"role": "user", "content": content}],
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": str(self.config.api_key),
            "anthropic-version": "2023-06-01",
        }
        res = self._http_post_json(url, headers, payload)
        text = "".join(b.get("text", "") for b in res.get("content", []) if b.get("type") == "text")
        usage = res.get("usage", {})
        return text, int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0)), "usage" in res

    def _call_ollama(self, system_prompt: str, user_prompt: str) -> tuple[str, int, int, bool]:
        url = f"{self.config.ollama_host}/api/chat"
        payload = {
            "model": self.config.model_name,
            "stream": False,
            "format": "json",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        res = self._http_post_json(url, {"Content-Type": "application/json"}, payload)
        text = res["message"]["content"]
        in_tok = int(res.get("prompt_eval_count", 0))
        out_tok = int(res.get("eval_count", 0))
        measured = "prompt_eval_count" in res and "eval_count" in res
        return text, in_tok, out_tok, measured
