"""Creative inspector for ad copy, CTA, images, and videos with disk caching."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from llm_client import LLMClient

DEFAULT_DATASET_DIR = Path(__file__).resolve().parent.parent / "dataset"
DEFAULT_CACHE_PATH = Path(__file__).resolve().parent / "cache" / "creatives.json"


def _connect_ads_ro(dataset_dir: Path) -> sqlite3.Connection:
    db_path = (dataset_dir / "ads.sqlite").resolve()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _detect_media_type(media_rel_path: str) -> str:
    if not media_rel_path:
        return "text"
    suffix = Path(media_rel_path).suffix.lower()
    if suffix in {".mp4", ".mov", ".webm", ".mkv"}:
        return "video"
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        return "image"
    return "unknown"


def _build_prompt(ad: dict[str, Any], media_type: str) -> str:
    video_instructions = ""
    if media_type == "video":
        video_instructions = (
            "\nFor this video, note exact timestamps (MM:SS-MM:SS) from the start of the video "
            "for key scenes/hooks (e.g., opening hook, product demos, app shots, offers, CTA). "
            "Populate key_timestamps as a list of objects with keys 'timestamp' (MM:SS-MM:SS) and 'description'."
        )
    else:
        video_instructions = "\nPopulate key_timestamps as an empty list []."

    return (
        "Inspect this ad creative and return a single JSON object with keys:\n"
        "- media_type: string ('text', 'image', or 'video')\n"
        "- visual_summary: string (concise description of what viewers see; 'Text-only ad' if no media)\n"
        "- opening_scene: string (first 00:00-00:03 scene for video, main focal element for image, or opening line for text)\n"
        "- key_timestamps: list of {timestamp, description} objects\n"
        "- copy_cta_notes: string (assessment of copy, offer, and CTA clarity)\n"
        f"{video_instructions}\n\n"
        f"Ad ID: {ad['ad_id']}\n"
        f"Brand: {ad['brand']} ({ad['ad_source']})\n"
        f"Ad Copy: {ad.get('ad_copy') or ''}\n"
        f"CTA: {ad.get('cta') or ''}\n"
        f"Media Type: {media_type}\n"
    )


def load_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    if not cache_path.exists():
        return {}
    return json.loads(cache_path.read_text(encoding="utf-8"))


def save_cache(cache_path: Path, cache: dict[str, dict[str, Any]]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def inspect_ads(
    ad_ids: list[str] | None = None,
    *,
    dataset_dir: Path = DEFAULT_DATASET_DIR,
    cache_path: Path = DEFAULT_CACHE_PATH,
    llm_client: LLMClient | None = None,
    dry_run: bool = False,
    force_refresh: bool = False,
) -> dict[str, dict[str, Any]]:
    """Inspect requested ads (or all ads) and cache structured creative analyses by ad_id."""
    client = llm_client or LLMClient()
    cache = load_cache(cache_path)

    with _connect_ads_ro(dataset_dir) as conn:
        if ad_ids:
            placeholders = ",".join("?" for _ in ad_ids)
            rows = conn.execute(
                f"SELECT * FROM ads WHERE ad_id IN ({placeholders}) ORDER BY ad_id",
                ad_ids,
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM ads ORDER BY ad_id").fetchall()

    results: dict[str, dict[str, Any]] = {}
    cache_dirty = False

    for row in rows:
        ad = dict(row)
        ad_id = ad["ad_id"]

        if not force_refresh and ad_id in cache:
            client.log_usage(
                ad_id=ad_id,
                input_tokens=0,
                output_tokens=0,
                cache_hit=True,
                model=cache[ad_id].get("model_used"),
            )
            results[ad_id] = cache[ad_id]
            continue

        media_rel = ad.get("media_path") or ""
        media_type = _detect_media_type(media_rel)
        media_abs = (dataset_dir / media_rel) if media_rel else None
        if media_abs is not None and not media_abs.exists():
            media_abs = None

        prompt = _build_prompt(ad, media_type)
        dry_payload = {
            "media_type": media_type,
            "visual_summary": f"[dry-run] {media_type} creative for {ad['brand']} ({ad_id})",
            "opening_scene": (ad.get("ad_copy") or "")[:80] if media_type == "text" else f"[dry-run] opening of {media_rel}",
            "key_timestamps": [{"timestamp": "00:00–00:03", "description": "[dry-run] opening hook"}] if media_type == "video" else [],
            "copy_cta_notes": f"CTA='{ad.get('cta') or ''}'",
        }

        try:
            parsed, usage = client.generate_json(
                prompt,
                media_path=media_abs,
                dry_run=dry_run,
                dry_run_payload=dry_payload,
                ad_id=ad_id,
            )
            if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
                parsed = parsed[0]
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected dict from creative inspection, got {type(parsed).__name__}")
            model_used = usage["model"]
        except Exception as exc:
            print(f"WARNING: creative_inspector fallback for {ad_id} ({type(exc).__name__}: {exc})", file=sys.stderr)
            parsed = {
                "media_type": media_type,
                "visual_summary": f"[fallback] {media_type} creative for {ad['brand']} ({ad_id})",
                "opening_scene": (ad.get("ad_copy") or "")[:80] if media_type == "text" else f"[fallback] {media_rel}",
                "key_timestamps": [],
                "copy_cta_notes": f"CTA='{ad.get('cta') or ''}'",
            }
            model_used = "fallback"

        entry = {
            "ad_id": ad_id,
            "campaign_id": ad["campaign_id"],
            "brand": ad["brand"],
            "ad_source": ad["ad_source"],
            "media_path": media_rel,
            "media_type": parsed.get("media_type", media_type),
            "visual_summary": parsed.get("visual_summary", ""),
            "opening_scene": parsed.get("opening_scene", ""),
            "key_timestamps": parsed.get("key_timestamps", []),
            "copy_cta_notes": parsed.get("copy_cta_notes", ""),
            "model_used": model_used,
        }
        cache[ad_id] = entry
        results[ad_id] = entry
        cache_dirty = True

    if cache_dirty:
        save_cache(cache_path, cache)

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect ad creatives and cache results.")
    parser.add_argument("--ad-ids", type=str, default="", help="Comma-separated list of ad_ids to inspect.")
    parser.add_argument("--dry-run", action="store_true", help="Run without calling external model APIs.")
    parser.add_argument("--force-refresh", action="store_true", help="Ignore existing cache entries.")
    args = parser.parse_args()

    ad_ids = [s.strip() for s in args.ad_ids.split(",") if s.strip()] or None
    results = inspect_ads(ad_ids=ad_ids, dry_run=args.dry_run, force_refresh=args.force_refresh)
    print(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
