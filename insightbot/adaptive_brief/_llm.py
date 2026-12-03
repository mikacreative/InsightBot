"""Standalone DMXAPI JSON client with optional AutomationHub lib.llm delegation.

Allows ``insightbot.adaptive_brief`` to run on any machine (e.g. Mika@work)
without requiring ``~/AutomationHub`` to be present, while transparently using
``AutomationHub/lib/llm.py`` when available on the host.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
import urllib.error
import urllib.request

CHAT_ENDPOINT = "https://www.dmxapi.cn/v1/chat/completions"
DEFAULT_MODEL = os.environ.get("AUTOMATIONHUB_LLM_MODEL", "deepseek-v4.1-flash-1017")
RETRYABLE_HTTP = {408, 409, 429, 500, 502, 503, 504}
CREDENTIAL_PATHS = (
    Path.home() / ".config/automationhub/dmxapi.env",
    Path.home() / ".config/automationhub/vendors.env",
    Path.home() / "Library/Application Support/RecordingAutoProcessor/runtime/secrets.env",
)


class LLMError(RuntimeError):
    """Raised when a DMXAPI call fails after retries."""


def _load_hub_llm():
    hub = Path.home() / "AutomationHub"
    if (hub / "lib" / "llm.py").is_file():
        if str(hub) not in sys.path:
            sys.path.insert(0, str(hub))
        try:
            from lib import llm as hub_llm  # type: ignore

            return hub_llm
        except Exception:
            return None
    return None


def _load_api_key() -> str:
    env_key = os.environ.get("DMXAPI_KEY", "").strip()
    if env_key:
        return env_key
    for path in CREDENTIAL_PATHS:
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == "DMXAPI_KEY":
                val = v.strip().strip('"').strip("'")
                if val:
                    return val
    raise LLMError("DMXAPI_KEY not found in environment, dmxapi.env, or vendors.env")


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, flags=re.S | re.I)
    return m.group(1).strip() if m else cleaned


def _standalone_call_json(
    prompt: str,
    schema: dict[str, Any],
    *,
    schema_name: str = "adaptive_brief_response",
    instructions: str | None = None,
    model: str = DEFAULT_MODEL,
    web_search: bool = False,
    reasoning_effort: str | None = None,
    max_output_tokens: int = 8192,
    timeout: int = 240,
    retries: int = 3,
    **_extra: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Minimal stdlib-only DMXAPI structured JSON caller."""
    _ = web_search  # Standalone fallback uses pre-collected connector evidence
    api_key = _load_api_key()
    messages: list[dict[str, Any]] = []
    if instructions:
        messages.append({"role": "system", "content": instructions})
    messages.append({"role": "user", "content": prompt})

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max(max_output_tokens, 8192),
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": schema_name,
                "strict": True,
                "schema": schema,
            },
        },
    }
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "InsightBot-AdaptiveBrief/0.1",
    }

    last_err: Exception | None = None
    started = time.monotonic()
    for attempt in range(1, retries + 1):
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(CHAT_ENDPOINT, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices") or []
            if not choices:
                raise LLMError("DMXAPI chat returned empty choices")
            if choices[0].get("finish_reason") == "length":
                body["max_tokens"] = min(int(body["max_tokens"]) * 2, 32768)
                raise LLMError("DMXAPI chat output truncated (finish_reason=length)")
            content = (choices[0].get("message") or {}).get("content") or ""
            parsed = json.loads(_strip_json_fences(content))
            if not isinstance(parsed, dict):
                raise LLMError("DMXAPI JSON output is not an object")
            usage = data.get("usage") or {}
            meta = {
                "model": data.get("model") or model,
                "elapsed_s": round(time.monotonic() - started, 2),
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "cost": usage.get("cost"),
                "backend": "standalone_dmx",
            }
            return parsed, meta
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace")[:320]
            last_err = LLMError(f"DMXAPI HTTP {err.code}: {detail}")
            if err.code not in RETRYABLE_HTTP or attempt == retries:
                raise last_err from None
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, LLMError) as err:
            last_err = err if isinstance(err, LLMError) else LLMError(f"{type(err).__name__}: {err}")
            if attempt == retries:
                raise last_err from None
        time.sleep(min(2**attempt, 12))
    raise last_err or LLMError("DMXAPI request failed")


def call_json(
    prompt: str,
    schema: dict[str, Any],
    **kwargs: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    hub_llm = _load_hub_llm()
    if hub_llm is not None:
        return hub_llm.call_json(prompt, schema, **kwargs)
    return _standalone_call_json(prompt, schema, **kwargs)
