"""Zero-dependency, zero-PII social API usage ledger writer for social-fetch / InsightBot.

Appends one line per paid social-vendor call/batch to
`~/.local/state/automationhub/social-usage.jsonl`, and updates observed balances
(e.g. JZL `remain_money`) or low-balance error signals (e.g. JustOneAPI 601/602)
in `~/.local/state/automationhub/vendor-balances.json`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
STATE_DIR = Path.home() / ".local" / "state" / "automationhub"
SOCIAL_USAGE_LOG = STATE_DIR / "social-usage.jsonl"
BALANCE_CACHE_PATH = STATE_DIR / "vendor-balances.json"
VALID_VENDORS = {"justone", "tikhub", "rnote", "jzl"}
LOW_BALANCE_THRESHOLD_CNY = 10.0


def connector_to_vendor(connector_name: str) -> str | None:
    c = str(connector_name or "").strip().lower()
    if c.startswith("justone"):
        return "justone"
    if c.startswith("tikhub"):
        return "tikhub"
    if c.startswith("rnote"):
        return "rnote"
    if c.startswith("jzl"):
        return "jzl"
    return None


def _update_balance_cache(
    vendor: str,
    *,
    balance_cny: float | None = None,
    low_balance_signal: bool | None = None,
    signal_note: str = "",
) -> None:
    if os.environ.get("AUTOMATIONHUB_DISABLE_USAGE_LOG") == "1":
        return
    try:
        cur: dict[str, Any] = {}
        if BALANCE_CACHE_PATH.is_file():
            loaded = json.loads(BALANCE_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cur = loaded
        providers = cur.get("providers")
        if not isinstance(providers, dict):
            providers = {}
        entry = dict(providers.get(vendor) or {})
        now_iso = dt.datetime.now(TZ).isoformat()
        if balance_cny is not None:
            entry["balance_cny"] = round(float(balance_cny), 2)
            entry["balance_source"] = "last_call"
            entry["observed_at"] = now_iso
            if float(balance_cny) >= LOW_BALANCE_THRESHOLD_CNY:
                entry["low_balance_signal"] = False
                entry["signal_note"] = ""
        if low_balance_signal is not None:
            entry["low_balance_signal"] = bool(low_balance_signal)
            entry["signal_at"] = now_iso
            entry["signal_note"] = str(signal_note or "")[:80]
        providers[vendor] = entry
        cur["providers"] = providers
        BALANCE_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = BALANCE_CACHE_PATH.with_suffix(f".json.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(BALANCE_CACHE_PATH)
    except Exception:
        pass


def record_social_usage(
    *,
    vendor: str,
    calls: int = 1,
    est_cost_cny: float = 0.0,
    platform: str = "",
    endpoint: str = "",
    source: str = "social_fetch",
    ok: bool = True,
    balance_cny: float | None = None,
    low_balance_signal: bool = False,
    error_code: str = "",
) -> None:
    """Append a zero-PII social API usage record (best-effort, never raises)."""
    if os.environ.get("AUTOMATIONHUB_DISABLE_USAGE_LOG") == "1":
        return
    try:
        v = str(vendor or "").strip().lower()
        if v not in VALID_VENDORS:
            return
        now = dt.datetime.now(TZ)
        event: dict[str, Any] = {
            "ts": now.isoformat(),
            "date": now.date().isoformat(),
            "vendor": v,
            "platform": str(platform or "")[:32],
            "endpoint": str(endpoint or "")[:96],
            "source": str(source or "social_fetch")[:48],
            "calls": max(0, int(calls)),
            "est_cost_cny": round(max(0.0, float(est_cost_cny)), 4),
            "ok": bool(ok),
        }
        if balance_cny is not None:
            event["balance_cny"] = round(float(balance_cny), 2)
        if low_balance_signal:
            event["low_balance_signal"] = True
        if error_code:
            event["error_code"] = str(error_code)[:32]
        SOCIAL_USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with SOCIAL_USAGE_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        if balance_cny is not None or low_balance_signal:
            _update_balance_cache(
                v,
                balance_cny=balance_cny,
                low_balance_signal=True if low_balance_signal else None,
                signal_note=error_code or "insufficient_balance",
            )
    except Exception:
        pass


def update_observed_balance(vendor: str, balance_cny: float) -> None:
    """Record a vendor balance returned inside a normal API response (e.g. JZL remain_money)."""
    v = str(vendor or "").strip().lower()
    if v in VALID_VENDORS:
        _update_balance_cache(v, balance_cny=balance_cny)


def flag_low_balance(vendor: str, note: str = "") -> None:
    """Flag a vendor whose API returned an insufficient-balance error code (e.g. JustOne 601/602)."""
    v = str(vendor or "").strip().lower()
    if v in VALID_VENDORS:
        _update_balance_cache(v, low_balance_signal=True, signal_note=note)
