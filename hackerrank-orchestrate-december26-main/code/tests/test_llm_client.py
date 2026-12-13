import sys
import time
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from llm_client import LLMClient  # noqa: E402


def test_call_with_retry_recovers_from_429(monkeypatch, tmp_path: Path):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    client = LLMClient(token_log_path=tmp_path / "token_usage.jsonl", max_rpm=0, max_retries=3)
    attempts = 0

    def flaky_call():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: Please retry in 4.5s (retryDelay: 4s)")
        return {"ok": True}

    result = client._call_with_retry(flaky_call)
    assert result == {"ok": True}
    assert attempts == 2
    assert len(sleeps) == 1
    assert sleeps[0] >= 5.0  # parsed 4.5s + 1.0s buffer


def test_generate_json_retries_on_malformed_json(tmp_path: Path):
    import json
    from types import SimpleNamespace

    log_path = tmp_path / "token_usage.jsonl"
    client = LLMClient(token_log_path=log_path, max_rpm=0)
    calls = 0

    class FakeModels:
        def generate_content(self, model, contents, config):
            nonlocal calls
            calls += 1
            text = "{bad_json: true" if calls == 1 else "```json\n{\"status\": \"ok\"}\n```"
            return SimpleNamespace(
                text=text,
                usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=20),
            )

    client._genai_client = SimpleNamespace(models=FakeModels())
    payload, usage = client.generate_json("Return JSON", case_id="case_retry")

    assert payload == {"status": "ok"}
    assert calls == 2
    assert usage["case_id"] == "case_retry"
    lines = [json.loads(l) for l in log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 2
    assert all(l["input_tokens"] == 100 and l["output_tokens"] == 20 for l in lines)


def test_parse_json_response_unwraps_single_element_list():
    parsed = LLMClient._parse_json_response('[{"media_type": "image", "visual_summary": "ok"}]')
    assert parsed == {"media_type": "image", "visual_summary": "ok"}
