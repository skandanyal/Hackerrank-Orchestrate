import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CODE_DIR.parent
DATASET_DIR = REPO_ROOT / "dataset"

if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from creative_inspector import inspect_ads  # noqa: E402
from llm_client import LLMClient  # noqa: E402


def test_dry_run_caching_and_token_logging(tmp_path: Path):
    cache_path = tmp_path / "creatives.json"
    log_path = tmp_path / "token_usage.jsonl"
    client = LLMClient(token_log_path=log_path)

    # First run: cache miss for ad_12 (text) and ad_13 (video)
    res1 = inspect_ads(
        ad_ids=["ad_12", "ad_13"],
        dataset_dir=DATASET_DIR,
        cache_path=cache_path,
        llm_client=client,
        dry_run=True,
    )
    assert set(res1.keys()) == {"ad_12", "ad_13"}
    assert res1["ad_12"]["media_type"] == "text"
    assert res1["ad_13"]["media_type"] == "video"
    for key in ("media_type", "visual_summary", "opening_scene", "key_timestamps", "copy_cta_notes", "model_used"):
        assert key in res1["ad_12"]
        assert key in res1["ad_13"]
    assert len(res1["ad_13"]["key_timestamps"]) > 0
    assert cache_path.exists()

    # Second run: cache hit (0 external calls, cache_hit=True logged)
    res2 = inspect_ads(
        ad_ids=["ad_12", "ad_13"],
        dataset_dir=DATASET_DIR,
        cache_path=cache_path,
        llm_client=client,
        dry_run=True,
    )
    assert res2 == res1

    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 4
    assert lines[0]["cache_hit"] is False
    assert lines[1]["cache_hit"] is False
    assert lines[2]["cache_hit"] is True
    assert lines[3]["cache_hit"] is True
    assert lines[2]["estimated_cost_usd"] == 0.0
    assert lines[3]["estimated_cost_usd"] == 0.0


def test_mock_mode_counts_tokens_once_then_caches(tmp_path: Path):
    cache_path = tmp_path / "creatives.json"
    log_path = tmp_path / "token_usage.jsonl"
    call_count = 0

    def fake_model(prompt: str, media_path: Path | None):
        nonlocal call_count
        call_count += 1
        return (
            {
                "media_type": "video" if media_path else "text",
                "visual_summary": "Mock summary",
                "opening_scene": "Mock opening",
                "key_timestamps": [{"timestamp": "00:03-00:04", "description": "Order ahead phone shot"}]
                if media_path
                else [],
                "copy_cta_notes": "Clear CTA",
            },
            120,
            45,
        )

    client = LLMClient(token_log_path=log_path, mock_fn=fake_model)

    inspect_ads(ad_ids=["ad_12", "ad_13"], dataset_dir=DATASET_DIR, cache_path=cache_path, llm_client=client)
    assert call_count == 2

    inspect_ads(ad_ids=["ad_12", "ad_13"], dataset_dir=DATASET_DIR, cache_path=cache_path, llm_client=client)
    assert call_count == 2  # No additional model calls on cache hit

    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 4
    assert lines[0]["input_tokens"] == 120
    assert lines[0]["output_tokens"] == 45
    assert lines[0]["estimated_cost_usd"] > 0.0
    assert lines[2]["cache_hit"] is True
    assert lines[2]["input_tokens"] == 0


def test_creative_inspector_unwraps_list_and_falls_back_on_error(tmp_path: Path):
    cache_path = tmp_path / "creatives.json"
    log_path = tmp_path / "token_usage.jsonl"

    def flaky_model(prompt: str, media_path: Path | None):
        if "ad_13" in prompt:
            raise RuntimeError("transient failure")
        return (
            [{"media_type": "text", "visual_summary": "Unwrapped", "opening_scene": "Hi", "key_timestamps": [], "copy_cta_notes": "Good"}],
            10,
            5,
        )

    client = LLMClient(token_log_path=log_path, mock_fn=flaky_model)
    res = inspect_ads(ad_ids=["ad_12", "ad_13"], dataset_dir=DATASET_DIR, cache_path=cache_path, llm_client=client)
    assert res["ad_12"]["visual_summary"] == "Unwrapped"
    assert res["ad_13"]["model_used"] == "fallback"
    assert "[fallback]" in res["ad_13"]["visual_summary"]
