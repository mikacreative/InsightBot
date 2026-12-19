"""Two-stage selective podcast discovery, ASR transcription, persistent cache, and Map-Reduce distillation.

Architecture:
- Stage 1 (Free Discovery & Triage):
  * Supports official non-xyzfm RSS feeds (Ximalaya / Wavpub / Fireside) AND Xiaoyuzhou podcast IDs
    via local RSSHub (`http://127.0.0.1:1200/xiaoyuzhou/podcast/<pid>`) with automatic fallback to
    `https://www.xiaoyuzhoufm.com/podcast/<pid>` `__NEXT_DATA__` JSON.
  * Explicitly rejects `feed.xyzfm.space` (SPA HTML shell) and skips paid episodes (`payType != FREE`).
  * Scores recent episodes via `deepseek-v4.1-flash` against project pillars and selects Top N.
- Stage 2 (Selective Full Transcript + Persistent Cache + Map-Reduce Distillation):
  * Cache-first (`~/.local/state/insightbot-adaptive/cache/podcast_transcripts/<eid>.json`, chmod 600).
  * Pluggable ASR backends:
    - Primary: `DashScopeParaformerBackend` (URL-direct async `paraformer-v2`, zero download/ffmpeg).
    - Fallback: `DmxApiTranscribeBackend` (`moss-transcribe-diarize-pro`, temp download + ffmpeg split).
    - Graceful fallback to full shownotes if ASR is unavailable, over-budget, or errors.
  * Map-Reduce distillation condenses raw transcripts (chunked if >30k chars) into a ~1,500-char
    structured `TextFact(content_level="podcast_transcript_digest")`. Raw verbatim transcripts are
    stored ONLY in the local chmod-600 cache and NEVER emitted into facts, briefs, or static HTML.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import datetime as dt
import email.utils
import hashlib
import html as html_lib
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Protocol
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

from . import _llm as dmx_llm
from .models import ConnectorStatus, MetricFact, TextFact, now_cst_iso

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_RSSHUB_BASE = "http://127.0.0.1:1200"
DEFAULT_CACHE_DIR = Path.home() / ".local/state/insightbot-adaptive/cache/podcast_transcripts"
VENDORS_ENV = Path.home() / ".config/automationhub/vendors.env"
DASHSCOPE_ASR_ENDPOINT = "https://dashscope.aliyuncs.com/api/v1/services/audio/asr/transcription"
DASHSCOPE_TASK_ENDPOINT = "https://dashscope.aliyuncs.com/api/v1/tasks"
DMXAPI_TRANSCRIBE_ENDPOINT = "https://www.dmxapi.cn/v1/audio/transcriptions"
DEFAULT_PILLARS = ["财富", "传承", "下一代", "健康", "竞品与监管"]
MAX_DIGEST_CHARS = 1600
MAP_CHUNK_THRESHOLD = 30000
MAP_CHUNK_SIZE = 24000


def _load_key(env_name: str) -> str:
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    for path in (
        VENDORS_ENV,
        Path.home() / ".config/automationhub/dmxapi.env",
    ):
        if not path.is_file():
            continue
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == env_name and v.strip():
                return v.strip().strip('"').strip("'")
    return ""


def _strip_tags(text: str) -> str:
    cleaned = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", str(text or ""))
    cleaned = re.sub(r"<[^>]+>", "", html_lib.unescape(cleaned))
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _is_rejected_xyzfm_feed(url: str) -> bool:
    raw = str(url or "").strip().lower()
    if not raw:
        return False
    parsed = urllib.parse.urlsplit(raw)
    host = (parsed.netloc or "").split(":")[0]
    return host == "feed.xyzfm.space" or host.endswith(".xyzfm.space") or "feed.xyzfm.space" in raw


def _parse_duration_seconds(raw: Any) -> int:
    if raw is None or raw == "":
        return 0
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val if val >= 0 else 0
    s = str(raw).strip()
    if s.isdigit():
        return int(s)
    parts = s.split(":")
    if len(parts) == 3:
        try:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(float(parts[2]))
        except ValueError:
            return 0
    if len(parts) == 2:
        try:
            return int(parts[0]) * 60 + int(float(parts[1]))
        except ValueError:
            return 0
    return 0


def _fmt_mmss(ms_or_sec: float, *, is_ms: bool = False) -> str:
    sec = max(0, int(round(ms_or_sec / 1000.0 if is_ms else ms_or_sec)))
    m, s = divmod(sec, 60)
    return f"{m:02d}:{s:02d}"


def _extract_eid_from_url(url: str, fallback_key: str = "") -> str:
    m = re.search(r"/episode/([a-zA-Z0-9_-]{8,})", str(url or ""))
    if m:
        return m.group(1)
    basis = (str(url or "").strip() or str(fallback_key or "").strip() or str(uuid.uuid4()))
    return "ep_" + hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]


def _parse_pub_date(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1e12:
            val /= 1000.0
        try:
            return dt.datetime.fromtimestamp(val, tz=TZ).strftime("%Y-%m-%d")
        except Exception:
            return ""
    s = str(raw).strip()
    if not s:
        return ""
    # ISO 8601
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    # RFC 2822
    try:
        return email.utils.parsedate_to_datetime(s).astimezone(TZ).strftime("%Y-%m-%d")
    except Exception:
        return ""


@dataclass
class PodcastEpisode:
    eid: str
    podcast_name: str
    title: str
    url: str
    audio_url: str
    published_at: str
    duration_seconds: int = 0
    shownotes: str = ""
    pay_type: str = "FREE"
    pillar_hints: list[str] = field(default_factory=list)
    triage_score: float = 0.0
    triage_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TranscriptResult:
    text: str
    backend: str
    est_cost_cny: float = 0.0
    segments: list[dict[str, Any]] = field(default_factory=list)


# ---------------- Persistent Transcript Cache (chmod 600) ----------------


class TranscriptCache:
    """Local chmod-600 persistent cache keyed by episode `eid` so episodes are never transcribed twice."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        env_dir = os.environ.get("PODCAST_TRANSCRIPT_CACHE_DIR", "").strip()
        self.cache_dir = Path(cache_dir) if cache_dir else (Path(env_dir).expanduser() if env_dir else DEFAULT_CACHE_DIR)

    def _path_for(self, eid: str) -> Path:
        safe = re.sub(r"[^a-zA-Z0-9._-]", "_", str(eid or "").strip())[:80] or "unknown"
        return self.cache_dir / f"{safe}.json"

    def get(self, eid: str) -> dict[str, Any] | None:
        path = self._path_for(eid)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def put(self, eid: str, payload: dict[str, Any]) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.cache_dir, 0o700)
        except OSError:
            pass
        path = self._path_for(eid)
        tmp = path.with_suffix(".json.tmp")
        data = dict(payload)
        data.setdefault("eid", eid)
        data.setdefault("cached_at", now_cst_iso())
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return path


# ---------------- Discovery (Official RSS + RSSHub + __NEXT_DATA__ Fallback) ----------------


def _http_get_bytes(url: str, *, timeout: int = 20, headers: dict[str, str] | None = None) -> bytes:
    hdrs = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "application/rss+xml, application/xml, text/xml, text/html, application/json;q=0.9, */*;q=0.8",
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_rss_xml(
    raw_xml: bytes,
    podcast_name: str,
    *,
    pillar_hints: list[str] | None = None,
) -> list[PodcastEpisode]:
    root = ET.fromstring(raw_xml)
    entries = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    out: list[PodcastEpisode] = []
    for ent in entries:
        title = _strip_tags(
            ent.findtext("title") or ent.findtext("{http://www.w3.org/2005/Atom}title") or ""
        )
        if not title:
            continue
        link = (ent.findtext("link") or "").strip()
        if not link:
            link_el = ent.find("{http://www.w3.org/2005/Atom}link")
            if link_el is not None:
                link = str(link_el.attrib.get("href") or "").strip()
        encl = ent.find("enclosure")
        audio_url = str(encl.attrib.get("url") or "").strip() if encl is not None else ""
        if not link and audio_url:
            link = audio_url

        # Paid-episode check if feed exposes payType / paid marker
        pay_raw = (
            ent.findtext("payType")
            or ent.findtext("{http://www.xiaoyuzhoufm.com/ns}payType")
            or ""
        ).strip().upper()
        if pay_raw and pay_raw != "FREE":
            continue
        if "付费" in title and ("单集" in title or "解锁" in title or "试听" in title):
            continue

        cands = [
            ent.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or "",
            ent.findtext("{http://www.itunes.com/dtds/podcast-1.0.dtd}summary") or "",
            ent.findtext("description") or "",
            ent.findtext("{http://www.w3.org/2005/Atom}content") or "",
            ent.findtext("{http://www.w3.org/2005/Atom}summary") or "",
        ]
        shownotes = _strip_tags(max(cands, key=len))
        pub_raw = (
            ent.findtext("pubDate")
            or ent.findtext("{http://www.w3.org/2005/Atom}published")
            or ent.findtext("{http://www.w3.org/2005/Atom}updated")
            or ""
        )
        dur_raw = ent.findtext("{http://www.itunes.com/dtds/podcast-1.0.dtd}duration") or ent.findtext("duration") or ""
        guid = (ent.findtext("guid") or "").strip()
        eid = _extract_eid_from_url(link, fallback_key=guid or f"{podcast_name}:{title}")

        out.append(
            PodcastEpisode(
                eid=eid,
                podcast_name=podcast_name,
                title=title[:180],
                url=link,
                audio_url=audio_url,
                published_at=_parse_pub_date(pub_raw),
                duration_seconds=_parse_duration_seconds(dur_raw),
                shownotes=shownotes,
                pay_type=pay_raw or "FREE",
                pillar_hints=list(pillar_hints or []),
            )
        )
    return out


def _parse_xiaoyuzhou_next_data(
    html_text: str,
    pid: str,
    podcast_name: str,
    *,
    pillar_hints: list[str] | None = None,
) -> list[PodcastEpisode]:
    m = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        html_text or "",
        flags=re.S | re.I,
    )
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return []

    page_props = ((data.get("props") or {}).get("pageProps") or {}) if isinstance(data, dict) else {}
    podcast_obj = page_props.get("podcast") if isinstance(page_props.get("podcast"), dict) else {}
    raw_eps = podcast_obj.get("episodes") if isinstance(podcast_obj.get("episodes"), list) else []
    if not raw_eps and isinstance(page_props.get("episodes"), list):
        raw_eps = page_props["episodes"]
    resolved_name = podcast_name or str(podcast_obj.get("title") or pid)

    out: list[PodcastEpisode] = []
    for ep in raw_eps:
        if not isinstance(ep, dict):
            continue
        pay_type = str(ep.get("payType") or "FREE").strip().upper()
        if pay_type and pay_type != "FREE":
            continue
        if ep.get("isPaid") is True or ep.get("paid") is True:
            continue
        eid = str(ep.get("eid") or ep.get("id") or "").strip()
        title = str(ep.get("title") or "").strip()
        if not eid or not title:
            continue
        enclosure = ep.get("enclosure") if isinstance(ep.get("enclosure"), dict) else {}
        media = ep.get("media") if isinstance(ep.get("media"), dict) else {}
        media_src = media.get("source") if isinstance(media.get("source"), dict) else {}
        audio_url = str(enclosure.get("url") or media_src.get("url") or ep.get("audioUrl") or "").strip()
        shownotes = _strip_tags(ep.get("shownotes") or ep.get("description") or "")
        out.append(
            PodcastEpisode(
                eid=eid,
                podcast_name=resolved_name,
                title=title[:180],
                url=f"https://www.xiaoyuzhoufm.com/episode/{eid}",
                audio_url=audio_url,
                published_at=_parse_pub_date(ep.get("pubDate") or ep.get("publishedAt")),
                duration_seconds=_parse_duration_seconds(ep.get("duration")),
                shownotes=shownotes,
                pay_type="FREE",
                pillar_hints=list(pillar_hints or []),
            )
        )
    return out


def discover_episodes(
    sources: list[dict[str, Any]],
    *,
    rsshub_base: str = DEFAULT_RSSHUB_BASE,
    max_age_days: int = 21,
    max_per_source: int = 5,
    exclude_urls: set[str] | None = None,
    today: dt.date | None = None,
    timeout: int = 20,
) -> tuple[list[PodcastEpisode], list[str]]:
    """Discover free recent podcast episodes across official non-xyzfm RSS and Xiaoyuzhou pids."""
    ref_day = today or dt.datetime.now(TZ).date()
    exclude = set(exclude_urls or set())
    discovered: list[PodcastEpisode] = []
    seen_eids: set[str] = set()
    notes: list[str] = []

    for src in sources:
        if not isinstance(src, dict):
            continue
        if src.get("enabled", True) is False:
            continue
        name = str(src.get("name") or src.get("podcast_name") or "").strip() or "未知播客"
        official_rss = str(src.get("official_rss") or src.get("url") or "").strip()
        pid = str(src.get("xiaoyuzhou_pid") or src.get("pid") or "").strip()
        pillar_hints = [str(p).strip() for p in (src.get("pillar_hints") or []) if str(p).strip()]
        kw_filters = [str(k).strip().lower() for k in (src.get("keywords") or []) if str(k).strip()]
        src_rsshub = str(src.get("rsshub_base") or rsshub_base or DEFAULT_RSSHUB_BASE).rstrip("/")

        if official_rss and _is_rejected_xyzfm_feed(official_rss):
            notes.append(f"{name}: rejected feed.xyzfm.space URL")
            official_rss = ""
            if not pid:
                continue

        eps: list[PodcastEpisode] = []
        if official_rss:
            try:
                raw = _http_get_bytes(official_rss, timeout=timeout)
                eps = _parse_rss_xml(raw, name, pillar_hints=pillar_hints)
            except Exception as exc:
                notes.append(f"{name}: official_rss error ({type(exc).__name__})")

        if not eps and pid:
            # Primary Xiaoyuzhou path: local RSSHub
            rsshub_url = f"{src_rsshub}/xiaoyuzhou/podcast/{pid}"
            try:
                raw = _http_get_bytes(rsshub_url, timeout=timeout)
                eps = _parse_rss_xml(raw, name, pillar_hints=pillar_hints)
            except Exception as exc:
                notes.append(f"{name}: rsshub fallback ({type(exc).__name__})")
                eps = []
            # Automatic fallback: Xiaoyuzhou public page __NEXT_DATA__
            if not eps:
                try:
                    page_url = f"https://www.xiaoyuzhoufm.com/podcast/{pid}"
                    raw_html = _http_get_bytes(page_url, timeout=timeout).decode("utf-8", errors="replace")
                    eps = _parse_xiaoyuzhou_next_data(raw_html, pid, name, pillar_hints=pillar_hints)
                except Exception as exc:
                    notes.append(f"{name}: __NEXT_DATA__ error ({type(exc).__name__})")

        kept = 0
        for ep in eps:
            if kept >= max_per_source:
                break
            if ep.pay_type.upper() != "FREE":
                continue
            if ep.eid in seen_eids or (ep.url and ep.url in exclude):
                continue
            if max_age_days is not None and ep.published_at and len(ep.published_at) == 10:
                try:
                    if (ref_day - dt.date.fromisoformat(ep.published_at)).days > int(max_age_days):
                        continue
                except ValueError:
                    pass
            if kw_filters:
                hay = f"{ep.title} {ep.shownotes}".lower()
                if not any(k in hay for k in kw_filters):
                    continue
            seen_eids.add(ep.eid)
            discovered.append(ep)
            kept += 1

    return discovered, notes


# ---------------- Pluggable ASR Backends ----------------


class ASRBackend(Protocol):
    name: str
    cost_per_minute_cny: float

    def is_available(self) -> bool: ...

    def estimate_cost_cny(self, duration_seconds: int) -> float: ...

    def transcribe(self, audio_url: str, *, duration_seconds: int = 0) -> TranscriptResult: ...


class DashScopeParaformerBackend:
    """Primary ASR backend: Aliyun DashScope async `paraformer-v2` URL-direct API (zero download, zero ffmpeg)."""

    name = "dashscope_paraformer_v2"
    cost_per_minute_cny = 0.005  # ~¥0.29 / 60-min episode

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = "paraformer-v2",
        poll_interval_s: float = 5.0,
        max_poll_s: float = 420.0,
        timeout: int = 30,
    ) -> None:
        self._api_key = api_key
        self.model = model
        self.poll_interval_s = poll_interval_s
        self.max_poll_s = max_poll_s
        self.timeout = timeout

    def _resolve_key(self) -> str:
        return (self._api_key if self._api_key is not None else _load_key("DASHSCOPE_API_KEY")).strip()

    def is_available(self) -> bool:
        return bool(self._resolve_key())

    def estimate_cost_cny(self, duration_seconds: int) -> float:
        mins = max(1.0, (duration_seconds or 3600) / 60.0)
        return round(mins * self.cost_per_minute_cny, 4)

    def _json_request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._resolve_key()}",
            "Content-Type": "application/json",
            "User-Agent": "InsightBot-AdaptiveBrief-ASR/1.0",
        }
        if extra_headers:
            headers.update(extra_headers)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    @staticmethod
    def _parse_dashscope_transcript_payload(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        lines: list[str] = []
        segments: list[dict[str, Any]] = []
        transcripts = payload.get("transcripts") if isinstance(payload, dict) else []
        if isinstance(transcripts, list):
            for tr in transcripts:
                if not isinstance(tr, dict):
                    continue
                sentences = tr.get("sentences")
                if isinstance(sentences, list) and sentences:
                    for sent in sentences:
                        if not isinstance(sent, dict):
                            continue
                        txt = str(sent.get("text") or "").strip()
                        if not txt:
                            continue
                        begin_ms = float(sent.get("begin_time") or 0)
                        ts = _fmt_mmss(begin_ms, is_ms=True)
                        spk_raw = sent.get("speaker_id")
                        spk = f"说话人{spk_raw}" if spk_raw is not None and str(spk_raw) != "" else ""
                        prefix = f"[{ts}] {spk}: " if spk else f"[{ts}] "
                        lines.append(f"{prefix}{txt}")
                        segments.append({"timestamp": ts, "speaker": spk, "text": txt})
                elif tr.get("text"):
                    txt = str(tr["text"]).strip()
                    if txt:
                        lines.append(txt)
        return "\n".join(lines).strip(), segments

    def transcribe(self, audio_url: str, *, duration_seconds: int = 0) -> TranscriptResult:
        if not self.is_available():
            raise RuntimeError("DASHSCOPE_API_KEY not configured")
        if not audio_url or not audio_url.startswith(("http://", "https://")):
            raise ValueError("Invalid audio_url for DashScope ASR")

        submit_body = {
            "model": self.model,
            "input": {"file_urls": [audio_url]},
            "parameters": {
                "language_hints": ["zh", "en"],
                "diarization_enabled": True,
            },
        }
        submit_resp = self._json_request(
            DASHSCOPE_ASR_ENDPOINT,
            method="POST",
            body=submit_body,
            extra_headers={"X-DashScope-Async": "enable"},
        )
        task_id = str(((submit_resp.get("output") or {}).get("task_id")) or "").strip()
        if not task_id:
            raise RuntimeError(f"DashScope ASR did not return task_id: {str(submit_resp)[:200]}")

        deadline = time.monotonic() + self.max_poll_s
        task_url = f"{DASHSCOPE_TASK_ENDPOINT}/{urllib.parse.quote(task_id)}"
        transcription_url = ""
        while True:
            poll_resp = self._json_request(task_url, method="GET")
            output = poll_resp.get("output") or {}
            status = str(output.get("task_status") or "").upper()
            if status == "SUCCEEDED":
                results = output.get("results") or []
                if results and isinstance(results[0], dict):
                    transcription_url = str(results[0].get("transcription_url") or "").strip()
                break
            if status in ("FAILED", "CANCELED", "UNKNOWN"):
                raise RuntimeError(f"DashScope ASR task {task_id} ended with {status}: {str(output)[:200]}")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"DashScope ASR task {task_id} timed out after {self.max_poll_s}s")
            if self.poll_interval_s > 0:
                time.sleep(self.poll_interval_s)

        if not transcription_url:
            raise RuntimeError(f"DashScope ASR task {task_id} succeeded without transcription_url")

        raw_transcript = _http_get_bytes(transcription_url, timeout=max(30, self.timeout))
        payload = json.loads(raw_transcript.decode("utf-8"))
        text, segments = self._parse_dashscope_transcript_payload(payload)
        if not text:
            raise RuntimeError(f"DashScope ASR returned empty transcript for {task_id}")
        return TranscriptResult(
            text=text,
            backend=self.name,
            est_cost_cny=self.estimate_cost_cny(duration_seconds),
            segments=segments,
        )


class DmxApiTranscribeBackend:
    """Zero-new-key fallback ASR backend: DMXAPI `/v1/audio/transcriptions` (`moss-transcribe-diarize-pro`)."""

    name = "dmxapi_moss_transcribe"
    cost_per_minute_cny = 0.02  # ~¥1.20 / 60-min episode

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = "moss-transcribe-diarize-pro",
        chunk_seconds: int = 900,
        max_direct_bytes: int = 24 * 1024 * 1024,
        timeout: int = 180,
    ) -> None:
        self._api_key = api_key
        self.model = model
        self.chunk_seconds = max(120, int(chunk_seconds))
        self.max_direct_bytes = max_direct_bytes
        self.timeout = timeout

    def _resolve_key(self) -> str:
        if self._api_key is not None:
            return self._api_key.strip()
        return _load_key("DMXAPI_KEY")

    def is_available(self) -> bool:
        return bool(self._resolve_key())

    def estimate_cost_cny(self, duration_seconds: int) -> float:
        mins = max(1.0, (duration_seconds or 3600) / 60.0)
        return round(mins * self.cost_per_minute_cny, 4)

    def _upload_chunk(self, chunk_path: Path, api_key: str) -> str:
        boundary = f"----InsightBotASR{uuid.uuid4().hex}"
        mime = mimetypes.guess_type(chunk_path.name)[0] or "audio/mpeg"
        file_bytes = chunk_path.read_bytes()

        parts: list[bytes] = []
        for field_name, field_val in (("model", self.model), ("response_format", "json")):
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'
                    f"{field_val}\r\n"
                ).encode("utf-8")
            )
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{chunk_path.name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode("utf-8")
        )
        parts.append(file_bytes)
        parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        req = urllib.request.Request(
            DMXAPI_TRANSCRIBE_ENDPOINT,
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "InsightBot-AdaptiveBrief-ASR/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return str(parsed.get("text") or "").strip()
        except json.JSONDecodeError:
            pass
        return raw.strip()

    def transcribe(self, audio_url: str, *, duration_seconds: int = 0) -> TranscriptResult:
        api_key = self._resolve_key()
        if not api_key:
            raise RuntimeError("DMXAPI_KEY not configured")
        if not audio_url or not audio_url.startswith(("http://", "https://")):
            raise ValueError("Invalid audio_url for DMXAPI ASR")

        with tempfile.TemporaryDirectory(prefix="insightbot_podcast_") as tmp_str:
            tmp_dir = Path(tmp_str)
            ext = Path(urllib.parse.urlsplit(audio_url).path).suffix.lower()
            if ext not in (".mp3", ".m4a", ".wav", ".ogg", ".aac", ".flac"):
                ext = ".mp3"
            raw_audio = tmp_dir / f"source{ext}"

            # Stream audio download to temp dir
            req = urllib.request.Request(audio_url, headers={"User-Agent": "InsightBot-AdaptiveBrief-ASR/1.0"})
            with urllib.request.urlopen(req, timeout=120) as resp, raw_audio.open("wb") as fh:
                shutil.copyfileobj(resp, fh)

            chunks: list[Path] = []
            ffmpeg_bin = shutil.which("ffmpeg")
            if ffmpeg_bin:
                out_pattern = str(tmp_dir / "chunk_%03d.mp3")
                cmd = [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(raw_audio),
                    "-ac",
                    "1",
                    "-b:a",
                    "48k",
                    "-f",
                    "segment",
                    "-segment_time",
                    str(self.chunk_seconds),
                    out_pattern,
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
                if proc.returncode != 0:
                    raise RuntimeError(f"ffmpeg split failed: {(proc.stderr or '')[:200]}")
                chunks = sorted(tmp_dir.glob("chunk_*.mp3"))
            elif raw_audio.stat().st_size <= self.max_direct_bytes:
                chunks = [raw_audio]
            else:
                raise RuntimeError("ffmpeg not installed and audio file exceeds direct upload limit")

            if not chunks:
                raise RuntimeError("No audio chunks produced for DMXAPI ASR")

            texts: list[str] = []
            for idx, chunk in enumerate(chunks):
                chunk_txt = self._upload_chunk(chunk, api_key)
                if chunk_txt:
                    offset_label = _fmt_mmss(idx * self.chunk_seconds, is_ms=False)
                    texts.append(f"[{offset_label}] {chunk_txt}")

            combined = "\n".join(texts).strip()
            if not combined:
                raise RuntimeError("DMXAPI ASR returned empty transcript")
            return TranscriptResult(
                text=combined,
                backend=self.name,
                est_cost_cny=self.estimate_cost_cny(duration_seconds),
            )


# ---------------- Stage 1 Triage & Stage 2 Map-Reduce Distillation ----------------


TRIAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "ranked": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "eid": {"type": "string"},
                    "score": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["eid", "score", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["ranked"],
    "additionalProperties": False,
}

MAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "theses": {"type": "array", "items": {"type": "string"}},
        "quotes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "timestamp": {"type": "string"},
                    "speaker": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["timestamp", "speaker", "quote"],
                "additionalProperties": False,
            },
        },
        "tensions": {"type": "array", "items": {"type": "string"}},
        "data_points": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["theses", "quotes", "tensions", "data_points"],
    "additionalProperties": False,
}

DIGEST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "pillar_fit": {"type": "string"},
        "core_theses": {
            "type": "array",
            "items": {"type": "string"},
            "description": "3-5条核心论点，每条不超过65字。",
        },
        "counterintuitive_quotes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "timestamp": {"type": "string"},
                    "speaker": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["timestamp", "speaker", "quote"],
                "additionalProperties": False,
            },
            "description": "2-4条带时间戳的反常识原声金句（每条不超过60字，绝不堆砌长段逐字稿）。",
        },
        "hnw_35_55_tensions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "2-3条切中35-55岁高净值/中产家庭真实张力的洞察，每条不超过65字。",
        },
        "verifiable_data_points": {
            "type": "array",
            "items": {"type": "string"},
            "description": "节目中明确提及且可核查的具体数字/政策/案例（无则留空数组，严禁编造）。",
        },
    },
    "required": [
        "pillar_fit",
        "core_theses",
        "counterintuitive_quotes",
        "hnw_35_55_tensions",
        "verifiable_data_points",
    ],
    "additionalProperties": False,
}


def load_source_engagement_weights(
    weights_path: Path | str | None = None,
    *,
    sources_file: str = "",
) -> dict[str, Any]:
    """Load optional bounded source engagement weights produced by Content Studio weekly aggregator."""
    candidates: list[Path] = []
    if weights_path:
        candidates.append(Path(weights_path).expanduser())
    if sources_file:
        sp = Path(sources_file).expanduser()
        candidates.append(sp.parent / "exports" / "source_engagement_weights.json")
    for p in candidates:
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("weights"), dict):
                    return data
            except Exception:
                continue
    return {}


def triage_episodes(
    episodes: list[PodcastEpisode],
    pillars: list[str],
    *,
    max_select: int = 3,
    max_duration_minutes: int = 120,
    use_llm: bool = True,
    source_weights: dict[str, Any] | None = None,
) -> list[PodcastEpisode]:
    """Stage 1 Triage: rank eligible episodes against project pillars and pick Top N for ASR."""
    if not episodes or max_select <= 0:
        return []

    max_dur_sec = max(10, int(max_duration_minutes)) * 60
    eligible = [
        ep
        for ep in episodes
        if ep.audio_url and (ep.duration_seconds == 0 or ep.duration_seconds <= max_dur_sec)
    ]
    if not eligible:
        return []

    weights_map: dict[str, float] = {}
    exploration_floor = 0.20
    if isinstance(source_weights, dict):
        raw_w = source_weights.get("weights")
        if isinstance(raw_w, dict):
            for k, v in raw_w.items():
                try:
                    weights_map[str(k)] = max(0.70, min(1.40, float(v)))
                except (TypeError, ValueError):
                    continue
        try:
            exploration_floor = float(source_weights.get("exploration_floor", 0.20))
        except (TypeError, ValueError):
            exploration_floor = 0.20

    score_map: dict[str, tuple[float, str]] = {}
    if use_llm:
        candidates_payload = [
            {
                "eid": ep.eid,
                "podcast": ep.podcast_name,
                "title": ep.title,
                "published_at": ep.published_at,
                "duration_min": round(ep.duration_seconds / 60.0, 1) if ep.duration_seconds else None,
                "pillar_hints": ep.pillar_hints,
                "shownotes": ep.shownotes[:500],
            }
            for ep in eligible[:25]
        ]
        weight_hint = ""
        if weights_map:
            ranked_w = sorted(weights_map.items(), key=lambda kv: -kv[1])[:8]
            w_str = "、".join(f"{k}({v:.2f})" for k, v in ranked_w)
            weight_hint = (
                f"团队近期真实采纳偏好权重（仅作温和参考，须保留约 {int(round(exploration_floor * 100))}% "
                f"探索名额给新议题/低曝光节目）：{w_str}\n"
            )
        prompt = (
            f"项目内容支柱：{', '.join(pillars or DEFAULT_PILLARS)}\n"
            f"{weight_hint}"
            f"请对以下播客单集打分（0-10分，10分为对35-55岁高净值家庭策略/小红书选题极具启发价值），"
            f"优先选择有反常识洞察、具体机制或真实家庭案例的单集：\n"
            f"{json.dumps(candidates_payload, ensure_ascii=False, indent=2)}"
        )
        try:
            resp, _ = dmx_llm.call_json(
                prompt,
                TRIAGE_SCHEMA,
                schema_name="podcast_stage1_triage",
                instructions="你是策略情报播客选题编辑，快速筛选最值得做全文转写精炼的高信号单集。",
                web_search=False,
                reasoning_effort="low",
                max_output_tokens=1536,
                timeout=60,
            )
            for row in resp.get("ranked") or []:
                if isinstance(row, dict) and row.get("eid"):
                    score_map[str(row["eid"])] = (float(row.get("score") or 0.0), str(row.get("reason") or ""))
        except Exception:
            score_map = {}

    if not score_map:
        # Deterministic fallback heuristic: pillar keyword match + shownotes substance + recency
        pillar_terms = [p.lower() for p in (pillars or DEFAULT_PILLARS)]
        for idx, ep in enumerate(eligible):
            hay = f"{ep.title} {ep.shownotes} {' '.join(ep.pillar_hints)}".lower()
            hits = sum(1 for t in pillar_terms if t in hay)
            substance = min(3.0, len(ep.shownotes) / 400.0)
            score_map[ep.eid] = (round(hits * 2.0 + substance + max(0.0, 1.0 - idx * 0.05), 2), "heuristic")

    for ep in eligible:
        sc, reason = score_map.get(ep.eid, (0.0, ""))
        mult = weights_map.get(ep.podcast_name, 1.0)
        ep.triage_score = round(sc * mult, 3) if mult != 1.0 else sc
        ep.triage_reason = f"{reason} (w={mult:.2f})" if mult != 1.0 and reason else reason

    ranked = sorted(eligible, key=lambda e: (e.triage_score, e.published_at), reverse=True)
    return ranked[:max_select]


def _chunk_text(text: str, chunk_size: int = MAP_CHUNK_SIZE) -> list[str]:
    if len(text) <= chunk_size:
        return [text]
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(n, start + chunk_size)
        if end < n:
            nl = text.rfind("\n", start + int(chunk_size * 0.6), end)
            if nl > start:
                end = nl + 1
        chunks.append(text[start:end].strip())
        start = end
    return [c for c in chunks if c]


def distill_transcript(
    episode: PodcastEpisode,
    transcript_text: str,
    pillars: list[str],
) -> dict[str, Any]:
    """Map-Reduce distillation: condense raw transcript into a structured ~1,500-char digest."""
    pillar_str = " / ".join(pillars or DEFAULT_PILLARS)
    instructions = (
        "你是高净值金融与家庭生活方式情报编辑。请将播客转写文本提炼为高密度、可核验的结构化洞察卡，"
        "严禁照搬长段逐字稿，严禁编造节目未提及的数字。"
    )

    if len(transcript_text) > MAP_CHUNK_THRESHOLD:
        mapped_parts: list[dict[str, Any]] = []
        chunks = _chunk_text(transcript_text, MAP_CHUNK_SIZE)
        for i, chunk in enumerate(chunks, start=1):
            map_prompt = (
                f"节目：《{episode.podcast_name}》— {episode.title}（分段 {i}/{len(chunks)}）\n"
                f"关注支柱：{pillar_str}\n"
                f"请提炼本段核心论点、带时间戳的反常识金句、35-55岁高净值家庭张力、以及明确提及的可核验数据：\n\n{chunk}"
            )
            part_obj, _ = dmx_llm.call_json(
                map_prompt,
                MAP_SCHEMA,
                schema_name="podcast_transcript_map",
                instructions=instructions,
                web_search=False,
                reasoning_effort="low",
                max_output_tokens=2048,
                timeout=90,
            )
            mapped_parts.append(part_obj)

        reduce_prompt = (
            f"节目：《{episode.podcast_name}》— {episode.title}（发布日期 {episode.published_at or '未知'}）\n"
            f"关注支柱：{pillar_str}\n"
            f"以下是各分段提炼要点，请去重合并为一张不超过1,500字的高密度洞察卡：\n"
            f"{json.dumps(mapped_parts, ensure_ascii=False, indent=2)}"
        )
    else:
        reduce_prompt = (
            f"节目：《{episode.podcast_name}》— {episode.title}（发布日期 {episode.published_at or '未知'}）\n"
            f"关注支柱：{pillar_str}\n"
            f"请将以下播客全文提炼为一张不超过1,500字的结构化洞察卡：\n\n{transcript_text}"
        )

    digest_obj, _ = dmx_llm.call_json(
        reduce_prompt,
        DIGEST_SCHEMA,
        schema_name="podcast_transcript_digest",
        instructions=instructions,
        web_search=False,
        reasoning_effort="low",
        max_output_tokens=2048,
        timeout=120,
    )
    return digest_obj


def format_digest_text(digest: dict[str, Any], episode: PodcastEpisode) -> str:
    """Format distilled JSON into a clean <=1,600-char card (zero raw verbatim transcript leakage)."""
    lines: list[str] = [f"【播客全文精炼】《{episode.podcast_name}》· {episode.title}"]
    if digest.get("pillar_fit"):
        lines.append(f"支柱归属：{str(digest['pillar_fit']).strip()}")

    theses = [str(x).strip() for x in (digest.get("core_theses") or []) if str(x).strip()][:5]
    if theses:
        lines.append("核心论点：")
        for t in theses:
            lines.append(f"- {t}")

    quotes = [q for q in (digest.get("counterintuitive_quotes") or []) if isinstance(q, dict) and q.get("quote")][:4]
    if quotes:
        lines.append("反常识金句：")
        for q in quotes:
            ts = str(q.get("timestamp") or "").strip()
            spk = str(q.get("speaker") or "").strip()
            qtxt = str(q.get("quote") or "").strip()[:80]
            tag = f"[{ts}] " if ts else ""
            who = f"{spk}：" if spk else ""
            lines.append(f"- {tag}{who}“{qtxt}”")

    tensions = [str(x).strip() for x in (digest.get("hnw_35_55_tensions") or []) if str(x).strip()][:3]
    if tensions:
        lines.append("35-55岁家庭张力：")
        for tn in tensions:
            lines.append(f"- {tn}")

    dps = [str(x).strip() for x in (digest.get("verifiable_data_points") or []) if str(x).strip()][:4]
    if dps:
        lines.append("可核验数据/事实：")
        for dp in dps:
            lines.append(f"- {dp}")

    text = "\n".join(lines).strip()
    return text[:MAX_DIGEST_CHARS]


# ---------------- Unified Connector (`xiaoyuzhou_podcast`) ----------------


class XiaoyuzhouTranscriptProvider:
    """Two-stage selective Xiaoyuzhou / Chinese podcast connector emitting distilled TextFacts."""

    name = "xiaoyuzhou_podcast"

    def __init__(
        self,
        *,
        backends: list[ASRBackend] | None = None,
        cache: TranscriptCache | None = None,
    ) -> None:
        self._backends = backends
        self._cache = cache

    def _resolve_backends(self) -> list[ASRBackend]:
        if self._backends is not None:
            return list(self._backends)
        return [DashScopeParaformerBackend(), DmxApiTranscribeBackend()]

    def _load_sources(self, cfg: dict[str, Any]) -> list[dict[str, Any]]:
        sources = list(cfg.get("sources") or [])
        sfile = str(cfg.get("sources_file") or "").strip()
        if sfile:
            path = Path(sfile).expanduser()
            if path.is_file() and yaml is not None:
                loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("podcasts"), list):
                    sources.extend(loaded["podcasts"])
                elif isinstance(loaded, dict) and isinstance(loaded.get("sources"), list):
                    sources.extend(loaded["sources"])
                elif isinstance(loaded, list):
                    sources.extend(loaded)
        return [s for s in sources if isinstance(s, dict)]

    def collect(
        self,
        cfg: dict[str, Any],
        start_fact_idx: int,
        exclude_urls: set[str] | None = None,
    ) -> tuple[list[TextFact], list[MetricFact], ConnectorStatus]:
        if not cfg.get("enabled", False):
            return [], [], ConnectorStatus(self.name, "skipped", note="disabled in profile")

        sources = self._load_sources(cfg)
        if not sources:
            return [], [], ConnectorStatus(self.name, "skipped", note="no podcast sources configured")

        rsshub_base = str(cfg.get("rsshub_base") or os.environ.get("RSSHUB_BASE_URL") or DEFAULT_RSSHUB_BASE)
        max_age_days = int(cfg.get("max_age_days", 21))
        max_per_source = int(cfg.get("max_per_source", 4))
        max_transcribe = max(0, int(cfg.get("max_transcribe_episodes", 3)))
        max_duration_min = max(10, int(cfg.get("max_duration_minutes", 120)))
        max_asr_budget = float(cfg.get("max_asr_budget_cny", 4.0))
        max_shownotes_fallback = int(cfg.get("max_shownotes_fallback", 4))
        pillars = [str(p).strip() for p in (cfg.get("pillars") or DEFAULT_PILLARS) if str(p).strip()]
        use_triage_llm = bool(cfg.get("use_triage_llm", True))
        cache = self._cache or TranscriptCache(Path(cfg["cache_dir"]) if cfg.get("cache_dir") else None)

        episodes, disc_notes = discover_episodes(
            sources,
            rsshub_base=rsshub_base,
            max_age_days=max_age_days,
            max_per_source=max_per_source,
            exclude_urls=exclude_urls,
        )
        if not episodes:
            note = f"0 recent free episodes ({'; '.join(disc_notes[:3])})" if disc_notes else "0 recent free episodes"
            return [], [], ConnectorStatus(self.name, "ok" if not disc_notes else "partial", 0, 0, len(sources), 0.0, note)

        source_weights = load_source_engagement_weights(
            cfg.get("weights_path"),
            sources_file=str(cfg.get("sources_file") or ""),
        )
        selected = triage_episodes(
            episodes,
            pillars,
            max_select=max_transcribe,
            max_duration_minutes=max_duration_min,
            use_llm=use_triage_llm,
            source_weights=source_weights,
        )
        selected_eids = {ep.eid for ep in selected}

        backends = self._resolve_backends()
        facts: list[TextFact] = []
        idx = start_fact_idx
        spent_asr = 0.0
        api_calls = len(sources)
        cache_hits = 0
        transcribed = 0
        shownotes_fallbacks = 0
        errors: list[str] = list(disc_notes)

        for ep in selected:
            cached = cache.get(ep.eid)
            digest_obj: dict[str, Any] | None = None
            transcript_text = ""
            backend_used = ""

            if cached and cached.get("transcript_text"):
                cache_hits += 1
                transcript_text = str(cached["transcript_text"])
                backend_used = f"cache({cached.get('backend') or 'unknown'})"
                if isinstance(cached.get("digest"), dict) and cached["digest"].get("core_theses"):
                    digest_obj = cached["digest"]
            else:
                for backend in backends:
                    if not backend.is_available():
                        continue
                    est = backend.estimate_cost_cny(ep.duration_seconds)
                    if spent_asr + est > max_asr_budget + 1e-9:
                        errors.append(f"{ep.eid}: skipped {backend.name} (budget {spent_asr:.2f}+{est:.2f}>{max_asr_budget:.2f})")
                        continue
                    try:
                        res = backend.transcribe(ep.audio_url, duration_seconds=ep.duration_seconds)
                        transcript_text = res.text
                        backend_used = res.backend
                        spent_asr += res.est_cost_cny
                        api_calls += 1
                        transcribed += 1
                        cache.put(
                            ep.eid,
                            {
                                "eid": ep.eid,
                                "podcast_name": ep.podcast_name,
                                "title": ep.title,
                                "url": ep.url,
                                "audio_url": ep.audio_url,
                                "published_at": ep.published_at,
                                "duration_seconds": ep.duration_seconds,
                                "backend": res.backend,
                                "transcript_text": res.text,
                                "segments": res.segments,
                            },
                        )
                        break
                    except Exception as exc:
                        errors.append(f"{ep.eid}/{backend.name}: {type(exc).__name__}")
                        continue

            # Map-Reduce distillation (never emit raw verbatim transcript!)
            if transcript_text and digest_obj is None:
                try:
                    digest_obj = distill_transcript(ep, transcript_text, pillars)
                    api_calls += 1
                    existing_cache = cache.get(ep.eid) or {"eid": ep.eid, "transcript_text": transcript_text}
                    existing_cache["digest"] = digest_obj
                    cache.put(ep.eid, existing_cache)
                except Exception as exc:
                    errors.append(f"{ep.eid}/distill: {type(exc).__name__}")
                    digest_obj = None

            if digest_obj:
                content = format_digest_text(digest_obj, ep)
                level = "podcast_transcript_digest"
            else:
                # Graceful fallback to full shownotes (never leak raw verbatim transcript)
                shownotes_fallbacks += 1
                content = (ep.shownotes or ep.title)[:2000]
                level = "podcast_shownotes"

            facts.append(
                TextFact(
                    fact_id=f"F{idx:03d}",
                    connector=self.name,
                    source_name=f"播客 · 《{ep.podcast_name}》"[:50],
                    title=ep.title[:180],
                    content=content,
                    content_level=level,
                    url=ep.url,
                    published_at=ep.published_at,
                    query=f"podcast:{ep.podcast_name}",
                    metrics={
                        "eid": ep.eid,
                        "duration_min": round(ep.duration_seconds / 60.0, 1) if ep.duration_seconds else 0,
                        "triage_score": ep.triage_score,
                        "asr_backend": backend_used or "shownotes_fallback",
                    },
                )
            )
            idx += 1

        # Also include top non-selected recent episodes as zero-cost shownotes context if space allows
        extras_added = 0
        for ep in episodes:
            if ep.eid in selected_eids:
                continue
            if extras_added >= max_shownotes_fallback:
                break
            if not ep.shownotes:
                continue
            facts.append(
                TextFact(
                    fact_id=f"F{idx:03d}",
                    connector=self.name,
                    source_name=f"播客 · 《{ep.podcast_name}》"[:50],
                    title=ep.title[:180],
                    content=ep.shownotes[:1500],
                    content_level="podcast_shownotes",
                    url=ep.url,
                    published_at=ep.published_at,
                    query=f"podcast:{ep.podcast_name}",
                    metrics={"eid": ep.eid, "asr_backend": "shownotes_only"},
                )
            )
            idx += 1
            extras_added += 1

        status = "ok" if facts and not errors else ("partial" if facts else "failed")
        note = (
            f"{len(episodes)} discovered, {transcribed} transcribed, {cache_hits} cache hits, "
            f"{shownotes_fallbacks} shownotes fallback"
        )
        if errors:
            note += f"; notes: {'; '.join(errors[:2])}"
        return (
            facts,
            [],
            ConnectorStatus(
                connector=self.name,
                status=status,
                facts_count=len(facts),
                metrics_count=0,
                api_calls=api_calls,
                est_cost_rmb=round(spent_asr, 4),
                note=note,
            ),
        )


XiaoyuzhouPodcastConnector = XiaoyuzhouTranscriptProvider
