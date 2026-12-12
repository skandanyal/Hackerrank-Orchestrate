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
