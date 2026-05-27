"""Async Gemini 2.5 Flash client with sqlite cache, token bucket, and quota detection.

Cache key: (file_id, brand, param_or_bundle, prompt_hash). Errors are never
cached — only successful (or default-fallback) responses are.

Public methods:
    extract(...)        — legacy per-param call (returns value only)
    extract_bundle(...) — bundled brand call (returns dict {param: {"value", "evidence"}})

Concurrency: TokenBucket gates RPM; asyncio.Semaphore bounds in-flight. 429s
are inspected — per-minute trigger exponential backoff; per-day raise
QuotaExhausted so the pipeline can checkpoint and exit cleanly.

JSON robustness: response_mime_type='application/json' asks Gemini for native
JSON. On parse failure we retry once with a stricter prompt suffix; on second
failure we fall back to the per-param defaults.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from google import genai
from google.genai import errors as genai_errors

from src.prompts import BUNDLE_PARAM_ORDER, PARAMS, empty_bundle_defaults
from src.rate_limiter import QuotaExhausted, TokenBucket, is_daily_quota_error


MODEL = "gemini-2.5-flash"
MAX_CONCURRENT = 5
DEFAULT_RPM = 60.0
DEFAULT_BURST = 5.0
RETRY_MAX = 4
RETRY_BASE_DELAY = 1.0


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def cache_key(file_id: str, brand: str, param: str, ph: str) -> str:
    return f"{file_id}::{brand}::{param}::{ph}"


def cache_get(conn: sqlite3.Connection, key: str) -> dict | None:
    row = conn.execute(
        "SELECT response_json FROM gemini_cache WHERE cache_key = ?", (key,)
    ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except json.JSONDecodeError:
        return None


def cache_put(
    conn: sqlite3.Connection,
    key: str,
    file_id: str,
    brand: str,
    param: str,
    ph: str,
    response: dict,
    model: str,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO gemini_cache
            (cache_key, file_id, brand, param, prompt_hash, response_json, model, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            key,
            file_id,
            brand,
            param,
            ph,
            json.dumps(response, ensure_ascii=False),
            model,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()


@dataclass
class CallStats:
    cache_hits: int = 0
    api_calls: int = 0
    json_retries: int = 0
    rate_limit_retries: int = 0
    fallbacks_used: int = 0
    errors: int = 0
    quota_exhausted: bool = False


class GeminiClient:
    """Async wrapper around gemini-2.5-flash with caching + rate limiting."""

    def __init__(
        self,
        api_key: str,
        conn: sqlite3.Connection,
        model: str = MODEL,
        max_concurrent: int = MAX_CONCURRENT,
        rpm: float = DEFAULT_RPM,
        burst: float = DEFAULT_BURST,
    ) -> None:
        self._client = genai.Client(api_key=api_key)
        self._conn = conn
        self._model = model
        self._sem = asyncio.Semaphore(max_concurrent)
        self._bucket = TokenBucket(rpm=rpm, burst=burst)
        self.stats = CallStats()

    # ---------- bundled brand extraction (current pipeline path) ----------

    async def extract_bundle(
        self,
        *,
        file_id: str,
        brand: str,
        prompt: str,
    ) -> dict[str, dict[str, str]]:
        """Run one bundled call returning all 12 params + evidence for `brand`.

        Returns: {param_name: {"value": ..., "evidence": ...}}. On double
        failure, returns per-param defaults with empty evidence.
        Raises QuotaExhausted if the daily quota is hit (pipeline should checkpoint).
        """
        ph = prompt_hash(prompt)
        key = cache_key(file_id, brand, "__bundle__", ph)

        cached = cache_get(self._conn, key)
        if cached is not None:
            self.stats.cache_hits += 1
            return _coerce_bundle_shape(cached)

        parsed, ok = await self._call_json_with_retries(prompt)
        if not ok:
            self.stats.fallbacks_used += 1
            return empty_bundle_defaults()

        bundle = _coerce_bundle_shape(parsed)
        cache_put(self._conn, key, file_id, brand, "__bundle__", ph, bundle, self._model)
        return bundle

    # ---------- legacy per-param extraction (kept for backward compat) ----------

    async def extract(
        self,
        *,
        file_id: str,
        brand: str,
        param: str,
        prompt: str,
        default: Any,
    ) -> Any:
        ph = prompt_hash(prompt)
        key = cache_key(file_id, brand, param, ph)

        cached = cache_get(self._conn, key)
        if cached is not None:
            self.stats.cache_hits += 1
            return cached.get("value", default)

        parsed, ok = await self._call_json_with_retries(prompt)
        if not ok:
            self.stats.fallbacks_used += 1
            return default

        value = _unwrap(parsed)
        cache_put(
            self._conn,
            key,
            file_id,
            brand,
            param,
            ph,
            {"value": value, "model": self._model},
            self._model,
        )
        return value

    # ---------- shared internals ----------

    async def _call_json_with_retries(self, prompt: str) -> tuple[Any, bool]:
        for attempt in range(RETRY_MAX):
            try:
                text = await self._generate(prompt)
            except QuotaExhausted:
                self.stats.quota_exhausted = True
                raise
            except genai_errors.APIError as e:
                if is_daily_quota_error(e):
                    self.stats.quota_exhausted = True
                    raise QuotaExhausted(str(e)) from e
                status = getattr(e, "code", None) or getattr(e, "status_code", None)
                if status == 429 or "RESOURCE_EXHAUSTED" in str(e).upper():
                    delay = RETRY_BASE_DELAY * (2 ** attempt) + random.uniform(0, 0.5)
                    self.stats.rate_limit_retries += 1
                    await asyncio.sleep(delay)
                    continue
                self.stats.errors += 1
                return None, False
            except Exception:
                self.stats.errors += 1
                return None, False

            self.stats.api_calls += 1
            parsed = _try_parse_json(text)
            if parsed is not None:
                return parsed, True

            self.stats.json_retries += 1
            stricter = prompt + "\n\nReturn ONLY valid JSON. No prose. No markdown fences."
            try:
                text2 = await self._generate(stricter)
            except QuotaExhausted:
                self.stats.quota_exhausted = True
                raise
            except Exception:
                self.stats.errors += 1
                return None, False
            self.stats.api_calls += 1
            parsed2 = _try_parse_json(text2)
            if parsed2 is not None:
                return parsed2, True

            return None, False

        return None, False

    async def _generate(self, prompt: str) -> str:
        await self._bucket.acquire()
        async with self._sem:
            response = await self._client.aio.models.generate_content(
                model=self._model,
                contents=prompt,
                config={
                    "response_mime_type": "application/json",
                    "temperature": 0.0,
                },
            )
        return response.text or ""


def _try_parse_json(text: str) -> Any | None:
    if not text:
        return None
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return None


def _unwrap(value: Any) -> Any:
    if isinstance(value, dict) and set(value.keys()) == {"value"}:
        return value["value"]
    if isinstance(value, dict) and "value" in value and len(value) <= 2:
        return value["value"]
    return value


def _coerce_bundle_shape(parsed: Any) -> dict[str, dict[str, str]]:
    """Tolerate common shape drift: either {"params": {...}} or the bare dict."""
    if not isinstance(parsed, dict):
        return empty_bundle_defaults()
    inner = parsed.get("params") if isinstance(parsed.get("params"), dict) else parsed
    out: dict[str, dict[str, str]] = {}
    for name in BUNDLE_PARAM_ORDER:
        entry = inner.get(name) if isinstance(inner, dict) else None
        if isinstance(entry, dict):
            v = entry.get("value", PARAMS[name].default)
            e = entry.get("evidence", "")
            out[name] = {"value": _stringify(v), "evidence": _stringify(e)}
        elif entry is None:
            out[name] = {"value": str(PARAMS[name].default), "evidence": ""}
        else:
            # Model returned a bare scalar instead of {"value", "evidence"}.
            out[name] = {"value": _stringify(entry), "evidence": ""}
    return out


def _stringify(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return str(v)


async def _smoke() -> int:
    from src.runtime import get_api_key, open_cache

    try:
        key = get_api_key()
    except RuntimeError as e:
        print(f"SKIP smoke (no API key): {e}")
        return 0

    conn = open_cache()
    client = GeminiClient(api_key=key, conn=conn)
    prompt = 'Return {"value": "ok"} as JSON. Nothing else.'
    t0 = time.monotonic()
    out = await client.extract(
        file_id="__smoke__",
        brand="__smoke__",
        param="__smoke__",
        prompt=prompt,
        default="default",
    )
    elapsed = time.monotonic() - t0
    print(f"smoke result: {out!r} in {elapsed:.2f}s  stats={client.stats}")
    return 0 if out == "ok" else 1


if __name__ == "__main__":
    import sys
    sys.exit(asyncio.run(_smoke()))
