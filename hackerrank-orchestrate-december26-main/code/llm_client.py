"""Reusable LLM/VLM client wrapper with token and cost logging."""

from __future__ import annotations

import json
import mimetypes
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv

DEFAULT_LOG_PATH = Path(__file__).resolve().parent / "traces" / "token_usage.jsonl"

# Approximate USD per 1M tokens (input, output) for cost estimation
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-3-flash-preview": (0.15, 0.60),
    "gemini-3.1-flash-lite-preview": (0.075, 0.30),
}


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    in_rate, out_rate = MODEL_PRICING_PER_1M.get(model, (0.15, 0.60))
    cost = (input_tokens / 1_000_000.0) * in_rate + (
        output_tokens / 1_000_000.0
    ) * out_rate
    return round(cost, 6)


class LLMClient:
    """Wrapper around Google GenAI (with dry-run / mock support) and JSONL usage logging."""

    def __init__(
        self,
        token_log_path: Path = DEFAULT_LOG_PATH,
        env_path: Path | None = None,
        mock_fn: (
            Callable[[str, Path | None], tuple[dict[str, Any], int, int]] | None
        ) = None,
        max_rpm: float | None = None,
        max_retries: int = 6,
    ) -> None:
        if env_path is not None:
            load_dotenv(env_path, override=False)
        else:
            load_dotenv(override=False)

        self.provider = "google"
        self.model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
        self.temperature = float(os.getenv("GEMINI_TEMPERATURE", "0.0"))
        self._api_key = os.getenv("GEMINI_API_KEY", "")
        self.token_log_path = Path(token_log_path)
        self.mock_fn = mock_fn
        self.max_rpm = float(
            max_rpm if max_rpm is not None else os.getenv("GEMINI_MAX_RPM", "14")
        )
        self.max_retries = max_retries
        self._last_call_ts: float = 0.0
        self._genai_client: Any = None

    def _throttle(self) -> None:
        if self.max_rpm <= 0:
            return
        min_interval = 60.0 / self.max_rpm
        elapsed = time.monotonic() - self._last_call_ts
        if self._last_call_ts > 0 and elapsed < min_interval:
            time.sleep(min_interval - elapsed)
        self._last_call_ts = time.monotonic()

    @staticmethod
    def _is_retryable_error(exc: Exception) -> bool:
        code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        if code in {429, 500, 502, 503, 504}:
            return True
        msg = str(exc).upper()
        return any(
            tok in msg
            for tok in (
                "429",
                "RESOURCE_EXHAUSTED",
                "RATE LIMIT",
                "500",
                "502",
                "503",
                "504",
            )
        )

    @staticmethod
    def _extract_retry_delay(exc: Exception, attempt: int) -> float:
        msg = str(exc)
        m = re.search(
            r"(?:retryDelay|retry in)\D*(\d+(?:\.\d+)?)\s*s?", msg, re.IGNORECASE
        )
        if m:
            return min(90.0, float(m.group(1)) + 1.0)
        return min(60.0, 2.0 * (2**attempt))

    def _call_with_retry(self, fn: Callable[[], Any]) -> Any:
        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                return fn()
            except Exception as exc:
                if attempt >= self.max_retries or not self._is_retryable_error(exc):
                    raise
                delay = self._extract_retry_delay(exc, attempt)
                time.sleep(delay)

    @staticmethod
    def _parse_json_response(text: str) -> dict[str, Any]:
        cleaned = (text or "").strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r"\s*```$", "", cleaned).strip()
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end > start:
                parsed = json.loads(cleaned[start : end + 1])
            else:
                raise
        if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
            parsed = parsed[0]
        if not isinstance(parsed, dict):
            raise json.JSONDecodeError("Expected JSON object", cleaned, 0)
        return parsed

    def _get_client(self) -> Any:
        if self._genai_client is None:
            if not self._api_key:
                raise RuntimeError(
                    "GEMINI_API_KEY is not configured in environment/.env"
                )
            from google import genai  # lazy import so dry-run tests need no API setup

            self._genai_client = genai.Client(api_key=self._api_key)
        return self._genai_client

    def log_usage(
        self,
        *,
        case_id: str | None = None,
        ad_id: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_hit: bool = False,
        model: str | None = None,
    ) -> dict[str, Any]:
        used_model = model or self.model
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "case_id": case_id,
            "ad_id": ad_id,
            "provider": self.provider,
            "model": used_model,
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
            "cache_hit": bool(cache_hit),
            "estimated_cost_usd": (
                0.0
                if cache_hit
                else estimate_cost_usd(used_model, input_tokens, output_tokens)
            ),
        }
        self.token_log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.token_log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        return record

    def generate_json(
        self,
        prompt: str,
        *,
        media_path: Path | None = None,
        response_schema: Any = None,
        dry_run: bool = False,
        dry_run_payload: dict[str, Any] | None = None,
        case_id: str | None = None,
        ad_id: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if dry_run:
            payload = dry_run_payload if dry_run_payload is not None else {}
            usage = self.log_usage(
                case_id=case_id,
                ad_id=ad_id,
                input_tokens=0,
                output_tokens=0,
                cache_hit=False,
                model="dry-run",
            )
            return payload, usage

        if self.mock_fn is not None:
            payload, in_tok, out_tok = self.mock_fn(prompt, media_path)
            usage = self.log_usage(
                case_id=case_id,
                ad_id=ad_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_hit=False,
            )
            return payload, usage

        from google.genai import types

        client = self._get_client()
        contents: list[Any] = []
        uploaded_file = None

        if media_path is not None and media_path.exists():
            mime, _ = mimetypes.guess_type(str(media_path))
            mime = mime or "application/octet-stream"
            if mime.startswith("image/"):
                contents.append(
                    types.Part.from_bytes(data=media_path.read_bytes(), mime_type=mime)
                )
            else:
                uploaded_file = client.files.upload(file=str(media_path))
                while (
                    getattr(uploaded_file.state, "name", str(uploaded_file.state))
                    == "PROCESSING"
                ):
                    time.sleep(1.0)
                    uploaded_file = client.files.get(name=uploaded_file.name)
                contents.append(uploaded_file)

        contents.append(prompt)
        config_kwargs: dict[str, Any] = {
            "temperature": self.temperature,
            "response_mime_type": "application/json",
        }
        if response_schema is not None:
            config_kwargs["response_schema"] = response_schema
        config = types.GenerateContentConfig(**config_kwargs)
        try:
            last_exc: Exception | None = None
            for json_attempt in range(3):
                response = self._call_with_retry(
                    lambda: client.models.generate_content(
                        model=self.model,
                        contents=contents,
                        config=config,
                    )
                )
                meta = getattr(response, "usage_metadata", None)
                in_tok = int(getattr(meta, "prompt_token_count", 0) or 0)
                out_tok = int(getattr(meta, "candidates_token_count", 0) or 0)
                usage = self.log_usage(
                    case_id=case_id,
                    ad_id=ad_id,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cache_hit=False,
                )
                try:
                    payload = self._parse_json_response(response.text)
                    return payload, usage
                except json.JSONDecodeError as exc:
                    last_exc = exc
                    if json_attempt >= 2:
                        raise
            raise last_exc  # unreachable
        finally:
            if uploaded_file is not None:
                try:
                    client.files.delete(name=uploaded_file.name)
                except Exception:
                    pass
