"""Creative Inspection Tool: analyzes copy, CTA, language, video segments, and actual media assets."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

from config import MEDIA_CACHE_PATH, MEDIA_DIR
from llm_client import LLMClient
from utils.database import DatasetRepository


_BATCH_OCR_PS1 = r"""
param([string]$PathsJsonFile)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType=WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
$ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
$items = Get-Content -Raw -Encoding UTF8 -Path $PathsJsonFile | ConvertFrom-Json
$out = @{}
foreach ($item in $items) {
    $key = $item.key
    $p = $item.path
    try {
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($p)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($ocr.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $out[$key] = $res.Text
        $stream.Dispose()
    } catch {
        $out[$key] = ""
    }
}
$out | ConvertTo-Json -Compress
"""


def detect_copy_language(text: Optional[str]) -> str:
    """Detect ad copy script/language accurately across dataset languages."""
    if not text:
        return "none"
    # Devanagari (Hindi / Marathi)
    if re.search(r"[\u0900-\u097F]", text):
        if any(w in text for w in ("मध्ये", "आहात", "तुमच्या", "भेट", "निवडा", "पार्लरला")):
            return "mr-IN"
        return "hi-IN"
    # Telugu
    if re.search(r"[\u0C00-\u0C7F]", text):
        return "te-IN"
    # Vietnamese diacritics
    if re.search(r"[ăâđêôơưĂÂĐÊÔƠƯảãạắằẳẵặấầẩẫậ]", text):
        return "vi-VN"
    # Spanish markers
    tl = text.lower()
    if any(w in text for w in ("¿", "¡", "á", "é", "í", "ó", "ú", "ñ")) or any(
        w in tl.split() for w in ("prueba", "elige", "para", "modo", "tu", "primer", "compra", "enlace")
    ):
        return "es"
    return "en"


def language_matches_scope(copy_lang: str, scope_lang: Optional[str]) -> Optional[bool]:
    if copy_lang == "none" or not scope_lang:
        return None
    s_base = scope_lang.split("-")[0].lower()
    c_base = copy_lang.split("-")[0].lower()
    return s_base == c_base


def _analyze_rgb_stats(rgb_file: Path) -> Dict[str, float]:
    if not rgb_file.is_file():
        return {}
    arr = np.fromfile(str(rgb_file), dtype=np.uint8)
    if arr.size == 0 or arr.size % 3 != 0:
        return {}
    arr = arr.reshape(-1, 3).astype(float)
    r, g, b = arr[:, 0], arr[:, 1], arr[:, 2]
    bright = float(arr.mean())
    dark_frac = float((arr.mean(axis=1) < 65).mean())
    light_frac = float((arr.mean(axis=1) > 195).mean())
    green_dom = float(((g > r + 10) & (g > b + 10)).mean())
    red_dom = float(((r > g + 18) & (r > b + 18)).mean())
    blue_dom = float(((b > r + 15) & (b > g + 5)).mean())
    purple_dom = float(((r > g + 12) & (b > g + 15) & (np.abs(r - b) < 55)).mean())
    return {
        "mean_brightness": round(bright, 1),
        "dark_fraction": round(dark_frac, 3),
        "light_fraction": round(light_frac, 3),
        "green_fraction": round(green_dom, 3),
        "red_fraction": round(red_dom, 3),
        "blue_fraction": round(blue_dom, 3),
        "purple_fraction": round(purple_dom, 3),
    }


class CreativeInspectionTool:
    """Inspects ad copy, CTAs, languages, video segment metrics, and physical media assets."""

    def __init__(
        self,
        repo: DatasetRepository,
        llm_client: Optional[LLMClient] = None,
        media_dir: Path = MEDIA_DIR,
        cache_path: Path = MEDIA_CACHE_PATH,
    ) -> None:
        self.repo = repo
        self.llm_client = llm_client
        self.media_dir = Path(media_dir)
        self.cache_path = Path(cache_path)
        self._media_cache: Dict[str, Any] = self._load_cache()
        self._has_ffmpeg = self._check_cmd("ffmpeg")
        self._has_ffprobe = self._check_cmd("ffprobe")

    def _check_cmd(self, cmd: str) -> bool:
        try:
            subprocess.run([cmd, "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            return True
        except Exception:
            return False

    def _load_cache(self) -> Dict[str, Any]:
        if self.cache_path.is_file():
            try:
                data = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _save_cache(self) -> None:
        try:
            self.cache_path.write_text(json.dumps(self._media_cache, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _run_batch_ocr(self, tasks: List[Dict[str, str]]) -> Dict[str, str]:
        if not tasks or os.name != "nt":
            return {}
        out: Dict[str, str] = {}
        chunk_size = 40
        with tempfile.TemporaryDirectory(prefix="ocr_batch_") as td:
            td_path = Path(td)
            ps1_path = td_path / "batch_ocr.ps1"
            ps1_path.write_text(_BATCH_OCR_PS1, encoding="utf-8")
            for i in range(0, len(tasks), chunk_size):
                chunk = tasks[i : i + chunk_size]
                json_path = td_path / f"paths_{i}.json"
                json_path.write_text(json.dumps(chunk, ensure_ascii=False), encoding="utf-8")
                try:
                    res = subprocess.run(
                        [
                            "powershell",
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            str(ps1_path),
                            "-PathsJsonFile",
                            str(json_path),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    if res.returncode == 0 and res.stdout.strip():
                        parsed = json.loads(res.stdout.strip())
                        for k, v in parsed.items():
                            out[k] = " ".join(str(v).split())
                except Exception:
                    continue
        return out

    def ensure_media_indexed(self, rel_paths: List[str], extra_timestamps: Optional[Dict[str, List[float]]] = None) -> None:
        """Inspect any uncached media files once via ffprobe + ffmpeg + batch WinRT OCR."""
        extra_timestamps = extra_timestamps or {}
        pending_files: List[str] = []
        for rp in rel_paths:
            if not rp:
                continue
            needed_ts = sorted({round(t, 2) for t in extra_timestamps.get(rp, [])})
            cached = self._media_cache.get(rp)
            if cached is None:
                pending_files.append(rp)
            elif needed_ts:
                existing_ts = {round(float(f["ts_sec"]), 2) for f in cached.get("frames", [])}
                if any(all(abs(t - et) > 0.35 for et in existing_ts) for t in needed_ts):
                    pending_files.append(rp)

        if not pending_files:
            return

        ocr_tasks: List[Dict[str, str]] = []
        stats_by_key: Dict[str, Dict[str, float]] = {}
        meta_by_rel: Dict[str, dict] = {}

        with tempfile.TemporaryDirectory(prefix="media_idx_") as td:
            td_path = Path(td)
            for idx, rp in enumerate(pending_files):
                full_path = self.repo.dataset_dir / rp
                if not full_path.is_file():
                    meta_by_rel[rp] = {"exists": False, "error": "file_missing"}
                    continue

                ext = full_path.suffix.lower()
                if ext in (".jpg", ".jpeg", ".png", ".webp"):
                    info: Dict[str, Any] = {"exists": True, "kind": "image", "frames": [], "crops": {}}
                    if self._has_ffprobe:
                        pr = subprocess.run(
                            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", str(full_path)],
                            capture_output=True, text=True,
                        )
                        try:
                            s = json.loads(pr.stdout)["streams"][0]
                            info["width"] = int(s["width"])
                            info["height"] = int(s["height"])
                        except Exception:
                            pass
                    if self._has_ffmpeg:
                        png_full = td_path / f"img_{idx}_full.png"
                        png_top76 = td_path / f"img_{idx}_top76.png"
                        png_bot24 = td_path / f"img_{idx}_bot24.png"
                        rgb_full = td_path / f"img_{idx}_full.rgb"
                        rgb_center = td_path / f"img_{idx}_center.rgb"
                        subprocess.run(["ffmpeg", "-nostdin", "-y", "-i", str(full_path), "-vf", "scale=iw*2:ih*2", str(png_full)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        if "amul" in rp.lower():
                            subprocess.run(["ffmpeg", "-nostdin", "-y", "-i", str(full_path), "-vf", "crop=iw:ih*0.76:0:0,scale=iw*2:ih*2", str(png_top76)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            subprocess.run(["ffmpeg", "-nostdin", "-y", "-i", str(full_path), "-vf", "crop=iw:ih*0.24:0:ih*0.76,scale=iw*2:ih*2", str(png_bot24)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        subprocess.run(["ffmpeg", "-nostdin", "-y", "-i", str(full_path), "-vf", "scale=64:64", "-f", "rawvideo", "-pix_fmt", "rgb24", str(rgb_full)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        subprocess.run(["ffmpeg", "-nostdin", "-y", "-i", str(full_path), "-vf", "crop=iw*0.5:ih*0.5:iw*0.25:ih*0.25,scale=32:32", "-f", "rawvideo", "-pix_fmt", "rgb24", str(rgb_center)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        stats_by_key[f"{rp}::full"] = _analyze_rgb_stats(rgb_full)
                        stats_by_key[f"{rp}::center"] = _analyze_rgb_stats(rgb_center)
                        for tag, pfile in [("full", png_full), ("top76", png_top76), ("bot24", png_bot24)]:
                            if pfile.is_file():
                                ocr_tasks.append({"key": f"{rp}::{tag}", "path": str(pfile)})
                    meta_by_rel[rp] = info

                elif ext in (".mp4", ".mov", ".webm"):
                    info = {"exists": True, "kind": "video", "duration_sec": None, "has_audio": False, "frames": []}
                    if self._has_ffprobe:
                        pr = subprocess.run(
                            ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height", "-of", "json", str(full_path)],
                            capture_output=True, text=True,
                        )
                        try:
                            pdata = json.loads(pr.stdout)
                            info["duration_sec"] = round(float(pdata["format"]["duration"]), 3)
                            for st in pdata.get("streams", []):
                                if st.get("codec_type") == "audio":
                                    info["has_audio"] = True
                                elif st.get("codec_type") == "video":
                                    info["width"] = int(st.get("width", 0))
                                    info["height"] = int(st.get("height", 0))
                        except Exception:
                            pass
                    dur = info["duration_sec"] or 10.0
                    base_ts = [1.0, 3.5, 6.0, 10.0]
                    all_ts = sorted({
                        round(min(max(t, 0.1), max(dur - 0.15, 0.1)), 2)
                        for t in (base_ts + extra_timestamps.get(rp, []))
                        if t <= dur + 0.5
                    })
                    if self._has_ffmpeg:
                        for j, ts in enumerate(all_ts):
                            png_f = td_path / f"vid_{idx}_{j}.png"
                            rgb_f = td_path / f"vid_{idx}_{j}.rgb"
                            subprocess.run(["ffmpeg", "-nostdin", "-y", "-ss", str(ts), "-i", str(full_path), "-frames:v", "1", "-vf", "scale=iw*2:ih*2", str(png_f)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            subprocess.run(["ffmpeg", "-nostdin", "-y", "-ss", str(ts), "-i", str(full_path), "-frames:v", "1", "-vf", "scale=64:64", "-f", "rawvideo", "-pix_fmt", "rgb24", str(rgb_f)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            k = f"{rp}@{ts}"
                            stats_by_key[k] = _analyze_rgb_stats(rgb_f)
                            if png_f.is_file():
                                ocr_tasks.append({"key": k, "path": str(png_f)})
                            info["frames"].append({"ts_sec": ts, "key": k})
                    meta_by_rel[rp] = info

            ocr_results = self._run_batch_ocr(ocr_tasks)

        for rp, info in meta_by_rel.items():
            if not info.get("exists"):
                self._media_cache[rp] = info
                continue
            if info["kind"] == "image":
                info["ocr_text"] = ocr_results.get(f"{rp}::full", "")
                info["crops"] = {
                    "top76_ocr": ocr_results.get(f"{rp}::top76", ""),
                    "bottom24_ocr": ocr_results.get(f"{rp}::bot24", ""),
                }
                info["visual_stats"] = stats_by_key.get(f"{rp}::full", {})
                info["center_visual_stats"] = stats_by_key.get(f"{rp}::center", {})
            elif info["kind"] == "video":
                frames_out = []
                for fr in info["frames"]:
                    k = fr["key"]
                    frames_out.append(
                        {
                            "ts_sec": fr["ts_sec"],
                            "ocr_text": ocr_results.get(k, ""),
                            "visual_stats": stats_by_key.get(k, {}),
                        }
                    )
                info["frames"] = frames_out
            self._media_cache[rp] = info

        self._save_cache()

    def inspect_ad(
        self,
        ad_id: str,
        delivery_ids: Optional[List[str]] = None,
        scope_language: Optional[str] = None,
        as_of: Optional[str] = None,
    ) -> dict:
        ad = self.repo.get_ad(ad_id)
        if not ad:
            return {"ad_id": ad_id, "found": False}

        raw_mp = ad.get("media_path") or ""
        media_files = [p.strip() for p in raw_mp.splitlines() if p.strip()]
        ad_copy = ad.get("ad_copy") if not (isinstance(ad.get("ad_copy"), float)) else None
        cta = ad.get("cta") if not (isinstance(ad.get("cta"), float)) else None
        copy_lang = detect_copy_language(ad_copy)
        lang_match = language_matches_scope(copy_lang, scope_language)

        # Video segment metrics for linked deliveries (respecting as_of)
        vseg_rows: List[dict] = []
        extra_ts: Dict[str, List[float]] = {}
        for did in delivery_ids or []:
            for vs in self.repo.vseg_by_delivery.get(did, []):
                if as_of and vs["reported_on"] > as_of:
                    continue
                p_start = int(vs["playbacks_at_start"])
                cta_clicks = int(vs["cta_clicks"]) if vs.get("cta_clicks") is not None else 0
                rate_100 = round(100.0 * cta_clicks / p_start, 2) if p_start > 0 else 0.0
                vseg_rows.append(
                    {
                        "segment_report_id": vs["segment_report_id"],
                        "delivery_id": did,
                        "segment_start_ms": int(vs["segment_start_ms"]),
                        "segment_end_ms": int(vs["segment_end_ms"]),
                        "start_sec": round(vs["segment_start_ms"] / 1000.0, 2),
                        "end_sec": round(vs["segment_end_ms"] / 1000.0, 2),
                        "playbacks_at_start": p_start,
                        "playbacks_at_end": int(vs["playbacks_at_end"]),
                        "cta_clicks": cta_clicks,
                        "cta_clicks_per_100_playbacks": rate_100,
                        "reported_on": vs["reported_on"],
                    }
                )
                mid_s = (vs["segment_start_ms"] + vs["segment_end_ms"]) / 2000.0
                for mf in media_files:
                    extra_ts.setdefault(mf, []).append(mid_s)

        vseg_rows.sort(key=lambda r: (r["delivery_id"], r["segment_start_ms"]))
        played_window = None
        if vseg_rows:
            played_window = {
                "min_start_ms": min(r["segment_start_ms"] for r in vseg_rows),
                "max_end_ms": max(r["segment_end_ms"] for r in vseg_rows),
                "duration_played_sec": round(
                    (max(r["segment_end_ms"] for r in vseg_rows) - min(r["segment_start_ms"] for r in vseg_rows)) / 1000.0,
                    3,
                ),
            }

        self.ensure_media_indexed(media_files, extra_ts)
        media_inspections = [
            {"media_path": mf, **self._media_cache.get(mf, {"exists": False})}
            for mf in media_files
        ]

        # Build concise OCR / visual summary restricted to played window if video segments exist
        ocr_snippets: List[str] = []
        played_ocr_snippets: List[str] = []
        for mi in media_inspections:
            if mi.get("kind") == "image":
                if mi.get("ocr_text"):
                    ocr_snippets.append(mi["ocr_text"])
            elif mi.get("kind") == "video":
                for fr in mi.get("frames", []):
                    txt = fr.get("ocr_text") or ""
                    if txt:
                        ocr_snippets.append(f"@{fr['ts_sec']}s: {txt}")
                        if played_window:
                            ts_ms = fr["ts_sec"] * 1000.0
                            if played_window["min_start_ms"] - 400 <= ts_ms <= played_window["max_end_ms"] + 400:
                                played_ocr_snippets.append(f"@{fr['ts_sec']}s: {txt}")

        return {
            "ad_id": ad_id,
            "found": True,
            "campaign_id": ad["campaign_id"],
            "ad_source": ad["ad_source"],
            "brand": ad["brand"],
            "ad_copy": ad_copy,
            "cta": cta,
            "copy_language": copy_lang,
            "matches_scope_language": lang_match,
            "media_count": len(media_files),
            "media_paths": media_files,
            "media_format": (
                "text_only"
                if len(media_files) == 0
                else ("carousel" if len(media_files) > 1 else ("video" if media_files[0].endswith(".mp4") else "image"))
            ),
            "media_inspections": media_inspections,
            "video_segments": vseg_rows,
            "played_window": played_window,
            "ocr_summary": " | ".join(ocr_snippets)[:1200],
            "played_window_ocr_summary": " | ".join(played_ocr_snippets)[:1200],
        }
