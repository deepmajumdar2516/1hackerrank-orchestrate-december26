# Model Usage & Cost Report — Final Scored Run

## Execution Summary
- **Model provider**: `local-deterministic-ocr`
- **Exact model / engine name**: `deterministic-marketing-engine+winrt-ocr-ffmpeg`
- **Live LLM API active**: `False`
- **Live VLM API active**: `False`
- **Total scored requests processed**: 500
- **Cases executed via LLM API**: 0
- **Cases executed via deterministic + local OCR/ffmpeg engine**: 500

## Measured Token & API Cost Totals
| Metric | Value | Source |
| --- | --- | --- |
| Number of model API calls | 0 | Measured from runtime accumulator |
| Input token count | 0 | Measured from API responses |
| Output token count | 0 | Measured from API responses |
| Total tokens | 0 | Measured sum |
| Average tokens per request | 0.0 | Measured total / 500 |
| Estimated total cost (USD) | $0.000000 | Estimated from published per-1M rates |
| Estimated cost per request (USD) | $0.000000 | Estimated total / 500 |

## Model Usage Limitation Note
- No external LLM/VLM API key (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) or local `OLLAMA_MODEL` server was configured in the runtime environment.
- Rather than fabricating API calls or synthetic token counts, the run recorded `0` LLM API calls, `0` input/output tokens, and `$0.000000` API cost, executing via the deterministic marketing decision engine plus local `ffmpeg`/`ffprobe`/Windows Media WinRT OCR asset inspection.
- Consequence: purely semantic non-text visual scene checks (e.g., detecting specific human poses/objects without OCR text or color contrast) were honestly marked unverified rather than guessed.

