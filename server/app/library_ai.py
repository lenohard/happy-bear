"""Web-client transcription, summary, and model settings.

The library service keeps its own SQLite queue and a mode-0600 config file.
It does not depend on the remote-jobs service. Transcript and summary rows are
written to the shared iCloud library with an updated_at optimistic lock.
"""

from __future__ import annotations

import json
import math
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .library import snapshot_dir
from .library_source import connect_source as _connect_source
from .soniox_client import DEFAULT_MODEL as DEFAULT_SONIOX_MODEL

logger = logging.getLogger("app.library_ai")

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen3.7-plus"
PROTOCOLS = ("chat", "response", "message")
PROTOCOL_PATHS = {"chat": "/chat/completions", "response": "/responses", "message": "/messages"}
JOB_TYPES = ("transcribe", "summary", "transcribe_summary")
# Only used for the Anthropic-style protocol, whose upstreams require max_tokens and
# do not always advertise a ceiling; large enough that reasoning cannot eat it all.
MESSAGE_MAX_TOKENS_FALLBACK = 131072
TERMINAL = {"succeeded", "failed", "canceled"}

router = APIRouter(prefix="/v1/library/ai")
_service: "AiService | None" = None


class ConfigUpdate(BaseModel):
    baseUrl: str | None = None
    protocol: str | None = None
    model: str | None = None
    reasoningEffort: str | None = None
    apiKey: str | None = None
    sonioxModel: str | None = None
    languageHints: list[str] | None = None
    sonioxApiKey: str | None = None


class JobCreate(BaseModel):
    trackIds: list[str] = Field(default_factory=list)
    type: str
    force: bool = False


class JobDelete(BaseModel):
    ids: list[str] = Field(default_factory=list)


class Cancelled(Exception):
    pass


def config_path() -> Path:
    override = os.environ.get("POLARBEAR_AI_CONFIG")
    return Path(override).expanduser() if override else snapshot_dir() / "ai-config.json"


def jobs_db_path() -> Path:
    override = os.environ.get("POLARBEAR_AI_JOBS_DB")
    return Path(override).expanduser() if override else snapshot_dir() / "ai-jobs.sqlite"


def endpoint_url(base_url: str, protocol: str) -> str:
    return normalize_base(base_url) + PROTOCOL_PATHS.get(protocol, "/chat/completions")


def models_url(base_url: str) -> str:
    return normalize_base(base_url) + "/models"


def normalize_base(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/messages", "/models"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
    return base


def default_config() -> dict[str, Any]:
    return {
        "baseUrl": DEFAULT_BASE_URL,
        "protocol": "chat",
        "model": DEFAULT_MODEL,
        "reasoningEffort": "",
        "apiKey": "",
        "sonioxModel": DEFAULT_SONIOX_MODEL,
        "languageHints": ["zh", "en"],
        "sonioxApiKey": "",
    }


def public_config(raw: dict[str, Any], *, soniox_key: str) -> dict[str, Any]:
    hints = raw.get("languageHints") if isinstance(raw.get("languageHints"), list) else ["zh", "en"]
    return {
        "baseUrl": str(raw.get("baseUrl") or DEFAULT_BASE_URL),
        "protocol": raw.get("protocol") if raw.get("protocol") in PROTOCOLS else "chat",
        "model": str(raw.get("model") or DEFAULT_MODEL),
        "reasoningEffort": str(raw.get("reasoningEffort") or ""),
        "hasApiKey": bool(str(raw.get("apiKey") or "").strip()),
        "sonioxModel": str(raw.get("sonioxModel") or DEFAULT_SONIOX_MODEL),
        "languageHints": [str(item) for item in hints if str(item).strip()],
        "hasSonioxApiKey": bool(soniox_key.strip()),
    }


def parse_models(payload: Any) -> list[dict[str, str]]:
    if isinstance(payload, list):
        data = payload
    elif isinstance(payload, dict):
        data = payload.get("data")
        if data is None:
            data = payload.get("models")
    else:
        data = None
    if not isinstance(data, list):
        return []
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in data:
        if isinstance(item, str):
            model_id, name, provider = item, None, None
        elif isinstance(item, dict):
            model_id = item.get("id") or item.get("name")
            name = item.get("display_name") or item.get("name")
            provider = item.get("owned_by") or item.get("provider")
        else:
            continue
        if not isinstance(model_id, str) or not model_id or model_id in seen:
            continue
        seen.add(model_id)
        entry = {"id": model_id}
        if isinstance(name, str) and name and name != model_id:
            entry["name"] = name
        if not isinstance(provider, str) or not provider:
            provider = model_id.split("/", 1)[0] if "/" in model_id else ""
        if provider:
            entry["provider"] = provider
        models.append(entry)
    models.sort(key=lambda item: item["id"].lower())
    return models


def cleaned_json(raw: str) -> str:
    trimmed = (raw or "").strip()
    if trimmed.startswith("```"):
        first = trimmed.find("\n")
        trimmed = trimmed[first + 1 :] if first >= 0 else trimmed
        closing = trimmed.rfind("```")
        if closing >= 0:
            trimmed = trimmed[:closing]
    start = trimmed.find("{")
    end = trimmed.rfind("}")
    if start < 0 or end < start:
        return trimmed.strip()
    return trimmed[start : end + 1].strip()


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _ms(raw: dict[str, Any], prefix: str) -> int | None:
    ms = raw.get(f"{prefix}_ms")
    if isinstance(ms, (int, float)) and not isinstance(ms, bool):
        return int(ms)
    time_ms = raw.get(f"{prefix}_time_ms")
    if isinstance(time_ms, (int, float)) and not isinstance(time_ms, bool):
        return int(time_ms)
    seconds = raw.get(f"{prefix}_seconds")
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
        return int(seconds * 1000)
    return None


def parse_summary_response(raw: str) -> dict[str, Any]:
    cleaned = cleaned_json(raw)
    if not cleaned:
        raise RuntimeError("AI 未返回任何摘要内容")
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RuntimeError("摘要响应不是有效的 JSON") from exc
    summary = payload.get("summary") if isinstance(payload, dict) else None
    if not isinstance(summary, dict):
        raise RuntimeError("摘要响应缺少 summary 字段")
    body = summary.get("overview") if isinstance(summary.get("overview"), str) else ""
    body = body.strip()
    if not body:
        raise RuntimeError("摘要正文为空")
    corrections: dict[str, str] = {}
    raw_corrections = summary.get("suggested_corrections")
    if isinstance(raw_corrections, dict):
        for key, value in raw_corrections.items():
            if isinstance(key, str) and isinstance(value, str) and key.strip() and value.strip() and key.strip() != value.strip():
                corrections[key.strip()] = value.strip()
    sections = []
    for section in payload.get("sections") if isinstance(payload.get("sections"), list) else []:
        if not isinstance(section, dict):
            continue
        start = _ms(section, "start")
        blurb = section.get("summary") if isinstance(section.get("summary"), str) else ""
        if start is None or not blurb.strip():
            continue
        end = _ms(section, "end")
        sections.append(
            {
                "orderIndex": int(section["order"]) if isinstance(section.get("order"), int) else 0,
                "startTimeMs": max(0, start),
                "endTimeMs": None if end is None else max(0, end),
                "title": section.get("title").strip() if isinstance(section.get("title"), str) and section["title"].strip() else None,
                "summary": blurb.strip(),
                "keywords": _string_list(section.get("keywords")),
            }
        )
    sections.sort(key=lambda item: (item["startTimeMs"], item["orderIndex"]))
    for index, section in enumerate(sections):
        section["orderIndex"] = index
    translations = []
    for entry in payload.get("translations") if isinstance(payload.get("translations"), list) else []:
        if not isinstance(entry, dict):
            continue
        start = _ms(entry, "start")
        text = entry.get("translation") if isinstance(entry.get("translation"), str) else ""
        if start is None or not text.strip():
            continue
        translations.append(
            {
                "orderIndex": int(entry["order"]) if isinstance(entry.get("order"), int) else 0,
                "startTimeMs": max(0, start),
                "translation": text.strip(),
            }
        )
    translations.sort(key=lambda item: (item["startTimeMs"], item["orderIndex"]))
    for index, item in enumerate(translations):
        item["orderIndex"] = index
    title = summary.get("title") if isinstance(summary.get("title"), str) else None
    return {
        "summaryTitle": title.strip() if title and title.strip() else None,
        "summaryBody": body,
        "keywords": _string_list(summary.get("keywords")),
        "mentionedItems": _string_list(summary.get("mentioned_items")),
        "suggestedCorrections": corrections,
        "sections": sections,
        "translations": translations,
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sqlite_now() -> str:
    stamp = datetime.now(timezone.utc)
    return stamp.strftime("%Y-%m-%d %H:%M:%S.") + f"{stamp.microsecond // 1000:03d}"


def _http_error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _validate_base_url(value: str) -> str:
    base = normalize_base(value)
    parts = urlsplit(base)
    if parts.scheme not in {"http", "https"} or not parts.netloc or " " in value:
        raise _http_error(400, "INVALID_CONFIG", "Base URL 必须是 http(s) 地址")
    return base


def _clip(text: str, limit: int = 100000) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    return text[:head] + "\n...[transcript truncated]...\n" + text[-(limit - head) :]


def _timecode(ms: int) -> str:
    total = max(0, int(ms)) // 1000
    hours, minutes, seconds = total // 3600, (total % 3600) // 60, total % 60
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def make_summary_prompts(track: dict[str, Any], collection: dict[str, Any] | None, segments: list[dict[str, Any]]) -> tuple[str, str]:
    system = (
        "You are an audiobook editor. Produce accurate summaries and outlines of narrated recordings. "
        "The transcript may have some typos, try to fix them use the correct ones in your summary. "
        "Output strictly valid JSON using the schema provided. Keep sections chronological, non-overlapping, "
        "and representative of the actual transcript. Reuse the provided millisecond timestamps so the app can seek directly. "
        "Reply in the same language as the transcript. Use corrections in summary and sections."
    )
    schema = """{
  "summary": {
    "suggested_corrections": {"incorrect spelling": "correct spelling"},
    "title": "optional short title",
    "overview": "Summarizing the overall track",
    "keywords": ["keyword1", "keyword2"],
    "mentioned_items": ["Title (Author)"]
  },
  "sections": [{"order": 1, "start_ms": 0, "end_ms": 180000, "title": "optional", "summary": "1-2 sentences", "keywords": ["topic"]}],
  "translations": [{"order": 1, "start_ms": 0, "translation": "optional, songs or transcripts under 5 minutes only"}]
}"""
    lines = [f"Track title: {track.get('displayName') or track.get('filename') or '未命名'}"]
    author = (collection or {}).get("author") or track.get("author")
    if author:
        lines.append(f"Author/Narrator: {author}")
    if collection and collection.get("title"):
        lines.append(f"Collection: {collection['title']}")
    duration = track.get("duration")
    if isinstance(duration, (int, float)):
        total = int(duration)
        lines.append(f"Duration: {total // 60}m {total % 60:02d}s")
    if collection and collection.get("description"):
        lines.append(f"Collection description: {collection['description']}")
    excerpt = []
    for segment in sorted(segments, key=lambda item: int(item.get("startMs") or 0)):
        text = " ".join(str(segment.get("text") or "").split())
        if text:
            start = int(segment.get("startMs") or 0)
            excerpt.append(f"[{_timecode(start)} | start_ms={start}] {text}")
    user = f"""You will receive ordered transcript segments with timestamps.

Metadata:
{chr(10).join(lines)}

Requirements:
- Decide whether the transcript is primarily song lyrics or a regular narration.
- If it is a song or short transcript (under 5 minutes): describe it in summary.overview and do not include sections.
- Otherwise follow the normal audiobook summary workflow.
- Only include translations when the track is a song or the transcript is under 5 minutes.
- Provide a concise overview (2-3 sentences).
- Sections must use start_ms integers copied from the transcript. Keep end_ms optional.
- Provide up to 5 concise keywords per section and globally.
- Extract mentioned books or movies into mentioned_items.
- suggested_corrections keys and values must differ, and stay in the same language.
- Use corrected spellings in the summary. Output ONLY JSON matching this schema.
- Always use Chinese for the result no matter what the input language is.

{schema}

Transcript segments:
{_clip(chr(10).join(excerpt) or "No transcript available.")}
"""
    return system, user


class AiService:
    def __init__(self, store: Any, mirror: Any) -> None:
        self.store = store
        self.mirror = mirror
        self.config_path = config_path()
        self.db_path = jobs_db_path()
        self._config_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._proc_lock = threading.Lock()
        self._max_tokens_cache: dict[tuple[str, str], int] = {}

    def start(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    track_id TEXT NOT NULL,
                    track_title TEXT NOT NULL DEFAULT '',
                    type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0,
                    phase TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    force INTEGER NOT NULL DEFAULT 0,
                    model TEXT,
                    usage_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS idx_ai_jobs_track ON jobs(track_id, status)")
            now = _now()
            db.execute(
                "UPDATE jobs SET status='queued', phase='服务重启，重新排队', progress=0, updated_at=? WHERE status='running'",
                (now,),
            )
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, name="polarbear-ai", daemon=True)
            self._thread.start()
            self._wake.set()

    def _db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _read_config(self) -> dict[str, Any]:
        raw = default_config()
        with self._config_lock:
            if self.config_path.exists():
                try:
                    loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise RuntimeError("模型配置文件无法读取") from exc
                if isinstance(loaded, dict):
                    raw.update({key: loaded[key] for key in raw if key in loaded})
        if raw.get("protocol") not in PROTOCOLS:
            raw["protocol"] = "chat"
        if not isinstance(raw.get("languageHints"), list):
            raw["languageHints"] = ["zh", "en"]
        return raw

    def load_config(self) -> dict[str, Any]:
        try:
            return self._read_config()
        except RuntimeError as exc:
            raise _http_error(500, "CONFIG_UNREADABLE", str(exc)) from exc

    def soniox_key(self, raw: dict[str, Any] | None = None) -> str:
        config = raw if raw is not None else self.load_config()
        stored = str(config.get("sonioxApiKey") or "").strip()
        if stored:
            return stored
        return os.environ.get("SONIOX_API_KEY", "").strip()

    def public(self) -> dict[str, Any]:
        raw = self.load_config()
        return public_config(raw, soniox_key=self.soniox_key(raw))

    def update_config(self, payload: ConfigUpdate) -> dict[str, Any]:
        fields = payload.model_fields_set
        raw = self.load_config()
        if "baseUrl" in fields and payload.baseUrl is not None:
            raw["baseUrl"] = _validate_base_url(payload.baseUrl)
        if "protocol" in fields and payload.protocol is not None:
            if payload.protocol not in PROTOCOLS:
                raise _http_error(400, "INVALID_CONFIG", "协议必须是 chat、response 或 message")
            raw["protocol"] = payload.protocol
        if "model" in fields and payload.model is not None:
            model = payload.model.strip()
            if len(model) > 200:
                raise _http_error(400, "INVALID_CONFIG", "模型 ID 无效")
            # An empty model keeps the saved one: listing the available models must
            # not depend on already having a model ID.
            if model:
                raw["model"] = model
        if "reasoningEffort" in fields and payload.reasoningEffort is not None:
            effort = payload.reasoningEffort.strip()
            if effort not in {"", "none", "low", "medium", "high"}:
                raise _http_error(400, "INVALID_CONFIG", "思考强度无效")
            raw["reasoningEffort"] = effort
        if "apiKey" in fields and payload.apiKey is not None and payload.apiKey.strip():
            raw["apiKey"] = payload.apiKey.strip()
        if "sonioxApiKey" in fields and payload.sonioxApiKey is not None and payload.sonioxApiKey.strip():
            raw["sonioxApiKey"] = payload.sonioxApiKey.strip()
        if "sonioxModel" in fields and payload.sonioxModel is not None:
            model = payload.sonioxModel.strip()
            if not model or len(model) > 120:
                raise _http_error(400, "INVALID_CONFIG", "转录模型无效")
            raw["sonioxModel"] = model
        if "languageHints" in fields and payload.languageHints is not None:
            hints = []
            for item in payload.languageHints:
                text = str(item).strip()
                if text and text not in hints and len(text) <= 16:
                    hints.append(text)
                if len(hints) >= 8:
                    break
            if not hints:
                raise _http_error(400, "INVALID_CONFIG", "至少保留一个语言提示")
            raw["languageHints"] = hints
        self._write_config(raw)
        return public_config(raw, soniox_key=self.soniox_key(raw))

    def _write_config(self, raw: dict[str, Any]) -> None:
        path = self.config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        os.chmod(path, 0o600)

    def list_models(self) -> dict[str, Any]:
        raw = self.load_config()
        key = str(raw.get("apiKey") or "").strip()
        if not key:
            raise _http_error(400, "MISSING_API_KEY", "请先填写 API Key")
        url = models_url(str(raw.get("baseUrl") or ""))
        try:
            response = httpx.get(url, headers=self._headers(raw, key), timeout=30, trust_env=False)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            raise _http_error(502, "MODEL_LIST_FAILED", f"模型列表失败（HTTP {exc.response.status_code}）") from exc
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            raise _http_error(502, "MODEL_LIST_FAILED", "无法连接模型服务") from exc
        return {"models": parse_models(payload)}

    def _headers(self, raw: dict[str, Any], key: str) -> dict[str, str]:
        if raw.get("protocol") == "message":
            return {"x-api-key": key, "anthropic-version": "2023-06-01"}
        return {"Authorization": f"Bearer {key}"}

    def create_jobs(self, track_ids: list[str], job_type: str, force: bool) -> list[dict[str, Any]]:
        if job_type not in JOB_TYPES:
            raise _http_error(400, "INVALID_JOB", "任务类型无效")
        unique = [track_id for track_id in dict.fromkeys(track_ids) if track_id]
        if not unique:
            raise _http_error(400, "INVALID_JOB", "请选择至少一首曲目")
        if len(unique) > 100:
            raise _http_error(400, "INVALID_JOB", "一次最多提交 100 首")
        jobs = []
        for track_id in unique:
            detail = self.store.track_detail(track_id)
            if detail is None:
                raise _http_error(404, "NOT_FOUND", f"找不到曲目 {track_id}")
            title = str(detail["track"].get("displayName") or detail["track"].get("filename") or track_id)
            jobs.append(self._enqueue(track_id, title, job_type, force))
        self._wake.set()
        return jobs

    def _enqueue(self, track_id: str, title: str, job_type: str, force: bool) -> dict[str, Any]:
        now = _now()
        with self._db() as db:
            existing = db.execute(
                "SELECT * FROM jobs WHERE track_id=? AND status IN ('queued','running') ORDER BY created_at DESC LIMIT 1",
                (track_id,),
            ).fetchone()
            if existing and existing["status"] == "queued":
                db.execute(
                    "UPDATE jobs SET type=?, force=?, track_title=?, phase='排队中', updated_at=? WHERE id=?",
                    (job_type, 1 if force or existing["force"] else 0, title, now, existing["id"]),
                )
                row = db.execute("SELECT * FROM jobs WHERE id=?", (existing["id"],)).fetchone()
                return self._public_job(row)
            if existing:
                return self._public_job(existing)
            job_id = str(uuid.uuid4())
            db.execute(
                "INSERT INTO jobs(id,track_id,track_title,type,status,progress,phase,error,force,model,usage_json,created_at,updated_at) "
                "VALUES(?,?,?,?, 'queued', 0, '排队中', NULL, ?, NULL, NULL, ?, ?)",
                (job_id, track_id, title, job_type, 1 if force else 0, now, now),
            )
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._public_job(row)

    def list_jobs(self, track_id: str | None = None) -> list[dict[str, Any]]:
        with self._db() as db:
            if track_id:
                rows = db.execute(
                    "SELECT * FROM jobs WHERE track_id=? ORDER BY updated_at DESC LIMIT 200",
                    (track_id,),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT 200").fetchall()
        return [self._public_job(row) for row in rows]

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise _http_error(404, "NOT_FOUND", "任务不存在")
        return self._public_job(row)

    def cancel(self, job_id: str) -> dict[str, Any]:
        now = _now()
        with self._db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise _http_error(404, "NOT_FOUND", "任务不存在")
            if row["status"] in TERMINAL:
                return self._public_job(row)
            db.execute(
                "UPDATE jobs SET status='canceled', phase='已取消', error=NULL, updated_at=? WHERE id=? AND status IN ('queued','running')",
                (now, job_id),
            )
            updated = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        with self._proc_lock:
            proc = self._procs.get(job_id)
        if proc is not None and proc.poll() is None:
            proc.kill()
        return self._public_job(updated)

    def delete_failed(self, job_id: str) -> dict[str, Any]:
        with self._db() as db:
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise _http_error(404, "NOT_FOUND", "任务不存在")
            if row["status"] != "failed":
                raise _http_error(409, "JOB_NOT_FAILED", "只能删除失败的任务")
            db.execute("DELETE FROM jobs WHERE id=? AND status='failed'", (job_id,))
        return {"deleted": True}

    def delete_failed_many(self, job_ids: list[str]) -> dict[str, Any]:
        unique = list(dict.fromkeys(job_id for job_id in job_ids if job_id))
        if not unique:
            raise _http_error(400, "INVALID_JOB", "请先选择失败的任务")
        if len(unique) > 200:
            raise _http_error(400, "INVALID_JOB", "一次最多删除 200 条任务")
        placeholders = ",".join("?" for _ in unique)
        with self._db() as db:
            rows = db.execute(
                f"SELECT id, status FROM jobs WHERE id IN ({placeholders})",
                unique,
            ).fetchall()
            found = {row["id"]: row["status"] for row in rows}
            if len(found) != len(unique):
                raise _http_error(404, "NOT_FOUND", "部分任务不存在，请刷新后重试")
            if any(status != "failed" for status in found.values()):
                raise _http_error(409, "JOB_NOT_FAILED", "只能删除失败的任务，请刷新后重试")
            db.execute(
                f"DELETE FROM jobs WHERE id IN ({placeholders}) AND status='failed'",
                unique,
            )
        return {"deleted": len(unique)}

    def retry(self, job_id: str) -> dict[str, Any]:
        now = _now()
        with self._db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise _http_error(404, "NOT_FOUND", "任务不存在")
            if row["status"] in {"queued", "running"}:
                return self._public_job(row)
            active = db.execute(
                "SELECT id FROM jobs WHERE track_id=? AND status IN ('queued','running') AND id!=? LIMIT 1",
                (row["track_id"], job_id),
            ).fetchone()
            if active:
                raise _http_error(409, "JOB_ACTIVE", "这首曲目已有进行中的任务")
            db.execute(
                "UPDATE jobs SET status='queued', progress=0, phase='排队中', error=NULL, model=NULL, usage_json=NULL, updated_at=? WHERE id=?",
                (now, job_id),
            )
            updated = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        self._wake.set()
        return self._public_job(updated)

    def _public_job(self, row: sqlite3.Row) -> dict[str, Any]:
        usage = None
        if row["usage_json"]:
            try:
                parsed = json.loads(row["usage_json"])
                usage = parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                usage = None
        return {
            "id": row["id"],
            "trackId": row["track_id"],
            "trackTitle": row["track_title"],
            "type": row["type"],
            "status": row["status"],
            "progress": float(row["progress"] or 0),
            "phase": row["phase"] or "",
            "error": row["error"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "model": row["model"],
            "usage": usage,
        }

    def _loop(self) -> None:
        while not self._stop.is_set():
            job_id = self._claim()
            if not job_id:
                self._wake.wait(2)
                self._wake.clear()
                continue
            try:
                self._run(job_id)
            except Cancelled:
                continue
            except Exception as exc:  # noqa: BLE001 - job boundary
                logger.exception("ai job failed")
                self._finish(job_id, "failed", error=str(exc)[:500] or "任务失败", phase="失败")

    def _claim(self) -> str | None:
        now = _now()
        with self._db() as db:
            row = db.execute(
                "SELECT id FROM jobs WHERE status='queued' ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            updated = db.execute(
                "UPDATE jobs SET status='running', phase='开始', progress=0.01, updated_at=? WHERE id=? AND status='queued'",
                (now, row["id"]),
            )
            return row["id"] if updated.rowcount else None

    def _running(self, job_id: str) -> bool:
        with self._db() as db:
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        return bool(row and row["status"] == "running")

    def _touch(self, job_id: str, *, phase: str | None = None, progress: float | None = None, model: str | None = None) -> None:
        if not self._running(job_id):
            raise Cancelled()
        sets = ["updated_at=?"]
        values: list[Any] = [_now()]
        if phase is not None:
            sets.append("phase=?")
            values.append(phase)
        if progress is not None:
            sets.append("progress=?")
            values.append(max(0.0, min(0.99, progress)))
        if model is not None:
            sets.append("model=?")
            values.append(model)
        values.append(job_id)
        with self._db() as db:
            db.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id=? AND status='running'", values)

    def _finish(self, job_id: str, status: str, *, phase: str, error: str | None = None, model: str | None = None, usage: dict[str, Any] | None = None) -> None:
        with self._db() as db:
            current = db.execute("SELECT status, model, usage_json FROM jobs WHERE id=?", (job_id,)).fetchone()
            if current is None or current["status"] != "running":
                return
            db.execute(
                "UPDATE jobs SET status=?, progress=?, phase=?, error=?, model=?, usage_json=?, updated_at=? WHERE id=? AND status='running'",
                (
                    status,
                    1 if status == "succeeded" else 0,
                    phase,
                    error,
                    model if model is not None else current["model"],
                    json.dumps(usage, ensure_ascii=False) if usage else current["usage_json"],
                    _now(),
                    job_id,
                ),
            )

    def _run(self, job_id: str) -> None:
        with self._db() as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job is None or job["status"] != "running":
            return
        detail = self.store.track_detail(job["track_id"])
        if detail is None:
            self._finish(job_id, "failed", phase="失败", error="曲目不存在")
            return
        track = detail["track"]
        collection = detail.get("collection")
        self._touch(job_id, phase="检查书库（需要时从 iCloud 下载）", progress=0.02)
        needs_summary = job["type"] in {"summary", "transcribe_summary"}
        transcript = self._latest_transcript(job["track_id"])
        snapshot_ok = True
        if job["type"] in {"transcribe", "transcribe_summary"} and (job["force"] or transcript is None):
            location = str(track.get("locationType") or "")
            if location in {"text", "cachedText"}:
                text = self.store.text_content(job["track_id"])
                if not text or not text.strip():
                    raise RuntimeError("文本内容为空，无法生成转录")
                self._touch(job_id, phase="写入文本转录", progress=0.4)
                transcript = self._write_transcript(
                    track,
                    text.strip(),
                    [{"text": text.strip(), "startMs": 0, "endMs": 0, "speaker": None, "language": "zh"}],
                    "zh",
                    expected_id=transcript["id"] if transcript else None,
                    expected_updated_at=transcript["updated_at"] if transcript else None,
                    job_id=job_id,
                )
            else:
                self._touch(job_id, phase="准备音频", progress=0.05)
                audio = self._ensure_audio(job["track_id"], job_id)
                self._touch(job_id, phase="正在转录", progress=0.35)
                result = self._transcribe(job_id, audio, track, collection)
                language = next((item.get("language") for item in result["segments"] if item.get("language")), None) or "zh"
                self._touch(job_id, phase="写入转录", progress=0.62)
                transcript = self._write_transcript(
                    track,
                    result["text"],
                    result["segments"],
                    str(language),
                    expected_id=transcript["id"] if transcript else None,
                    expected_updated_at=transcript["updated_at"] if transcript else None,
                    job_id=job_id,
                )
            snapshot_ok = self._refresh_snapshot()
            if not snapshot_ok:
                self._touch(job_id, phase="转录已写入，快照刷新失败")
        elif transcript is not None:
            self._touch(job_id, phase="已有转录，跳过", progress=0.45)
        if not self._running(job_id):
            return
        usage = None
        model = None
        if needs_summary:
            if transcript is None:
                raise RuntimeError("该曲目无完整转录，无法生成摘要")
            segments = self._segments(transcript["id"])
            if not segments:
                raise RuntimeError("转录没有可用文本")
            self._touch(job_id, phase="正在生成摘要", progress=0.72)
            parsed, model, usage = self._summarize(track, collection, segments)
            guard = self._summary_guard(job["track_id"])
            self._touch(job_id, phase="写入摘要", progress=0.9)
            self._write_summary(job, transcript, parsed, model, guard)
            snapshot_ok = self._refresh_snapshot() and snapshot_ok
        if self._running(job_id):
            phase = "完成" if snapshot_ok else "完成，但书库快照刷新失败"
            self._finish(job_id, "succeeded", phase=phase, model=model, usage=usage)

    def _ensure_audio(self, track_id: str, job_id: str) -> Path:
        path = self.mirror.local_path(track_id)
        if path:
            return path
        try:
            self.mirror.start_one(track_id)
        except KeyError as exc:
            raise RuntimeError("这首曲目没有可下载的音频") from exc
        deadline = time.time() + 30 * 60
        while time.time() < deadline:
            if not self._running(job_id):
                raise Cancelled()
            path = self.mirror.local_path(track_id)
            if path and path.stat().st_size > 0:
                return path
            status = self.mirror.track_status(track_id) or {}
            if status.get("status") == "failed":
                raise RuntimeError(str(status.get("error") or "音频下载失败"))
            expected = int(status.get("expectedBytes") or 0)
            downloaded = int(status.get("downloadedBytes") or 0)
            fraction = downloaded / expected if expected else 0
            self._touch(job_id, phase="正在下载音频", progress=0.05 + min(fraction, 1) * 0.25)
            time.sleep(2)
        raise RuntimeError("等待音频下载超时")

    def _transcribe(self, job_id: str, audio: Path, track: dict[str, Any], collection: dict[str, Any] | None) -> dict[str, Any]:
        raw = self._read_config()
        key = self.soniox_key(raw)
        if not key:
            raise RuntimeError("请先在模型设置中填写 Soniox API Key")
        context = " · ".join(
            part for part in (str(track.get("displayName") or ""), str((collection or {}).get("title") or "")) if part
        )
        payload = json.dumps(
            {
                "apiKey": key,
                "audioPath": str(audio),
                "model": raw.get("sonioxModel") or DEFAULT_SONIOX_MODEL,
                "languageHints": raw.get("languageHints") or ["zh", "en"],
                "context": context,
                "maxWaitSeconds": 7200,
            },
            ensure_ascii=False,
        )
        proc = subprocess.Popen(
            [sys.executable, "-m", "app.library_ai_stt"],
            cwd=str(Path(__file__).resolve().parent.parent),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        with self._proc_lock:
            self._procs[job_id] = proc
        started = time.monotonic()
        last_touch = started
        pending_input: str | None = payload
        try:
            # communicate() drains stdout/stderr while waiting, so a large
            # transcript cannot fill the pipe and deadlock the child.
            while True:
                try:
                    stdout, stderr = proc.communicate(input=pending_input, timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    pending_input = None
                if not self._running(job_id):
                    raise Cancelled()
                now = time.monotonic()
                if now - last_touch >= 2:
                    last_touch = now
                    elapsed = int(now - started)
                    # Soniox reports no percentage: show elapsed time and creep
                    # toward 60% (the next step, writing, starts at 62%).
                    self._touch(
                        job_id,
                        phase=f"正在转录（Soniox 处理中，已 {elapsed // 60} 分 {elapsed % 60:02d} 秒）",
                        progress=0.35 + 0.25 * (1 - math.exp(-elapsed / 600)),
                    )
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            raise
        finally:
            with self._proc_lock:
                self._procs.pop(job_id, None)
        if not self._running(job_id):
            raise Cancelled()
        if proc.returncode != 0:
            raise RuntimeError((stderr or "转录失败").strip()[:500])
        try:
            result = json.loads(stdout or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("转录结果无法解析") from exc
        segments = result.get("segments") if isinstance(result.get("segments"), list) else []
        text = str(result.get("text") or "").strip()
        clean = [item for item in segments if isinstance(item, dict) and str(item.get("text") or "").strip()]
        if not text and not clean:
            raise RuntimeError("转录结果为空")
        if not text:
            text = "\n".join(str(item.get("text") or "").strip() for item in clean)
        return {"text": text, "segments": clean}

    def _latest_transcript(self, track_id: str) -> sqlite3.Row | None:
        conn = _connect_source(self.store.source)
        try:
            return conn.execute(
                "SELECT id, updated_at, language FROM transcripts WHERE track_id=? AND job_status='complete' "
                "ORDER BY updated_at DESC LIMIT 1",
                (track_id,),
            ).fetchone()
        finally:
            conn.close()

    def _segments(self, transcript_id: str) -> list[dict[str, Any]]:
        conn = _connect_source(self.store.source)
        try:
            rows = conn.execute(
                "SELECT text, start_time_ms, end_time_ms, speaker, language FROM transcript_segments "
                "WHERE transcript_id=? ORDER BY start_time_ms",
                (transcript_id,),
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "text": str(row["text"] or ""),
                "startMs": int(row["start_time_ms"] or 0),
                "endMs": int(row["end_time_ms"] or 0),
                "speaker": row["speaker"],
                "language": row["language"],
            }
            for row in rows
            if str(row["text"] or "").strip()
        ]

    def _write_transcript(
        self,
        track: dict[str, Any],
        text: str,
        segments: list[dict[str, Any]],
        language: str,
        *,
        expected_id: str | None,
        expected_updated_at: str | None,
        job_id: str,
    ) -> sqlite3.Row:
        if not self._running(job_id):
            raise Cancelled()
        now = _sqlite_now()
        conn = _connect_source(self.store.source)
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = None
            if expected_id:
                existing = conn.execute("SELECT id, updated_at FROM transcripts WHERE id=?", (expected_id,)).fetchone()
                if existing is None or str(existing["updated_at"]) != str(expected_updated_at):
                    raise RuntimeError("写入中止：转录在生成期间已变化")
            elif conn.execute(
                "SELECT id FROM transcripts WHERE track_id=? AND job_status='complete' LIMIT 1",
                (track["id"],),
            ).fetchone():
                raise RuntimeError("写入中止：生成期间出现了新的转录")
            transcript_id = expected_id or str(uuid.uuid4())
            if existing:
                conn.execute(
                    "UPDATE transcripts SET language=?, full_text=?, job_status='complete', job_id=?, error_message=NULL, updated_at=? WHERE id=?",
                    (language or "zh", text, job_id, now, transcript_id),
                )
            else:
                conn.execute(
                    "INSERT INTO transcripts(id,track_id,collection_id,language,full_text,created_at,updated_at,job_status,job_id,error_message) "
                    "VALUES(?,?,?,?,?,?,?,'complete',?,NULL)",
                    (transcript_id, track["id"], track.get("collectionId") or "", language or "zh", text, now, now, job_id),
                )
            conn.execute("DELETE FROM transcript_segments WHERE transcript_id=?", (transcript_id,))
            wrote = 0
            for segment in segments:
                segment_text = str(segment.get("text") or "").strip()
                if not segment_text:
                    continue
                conn.execute(
                    "INSERT INTO transcript_segments(id,transcript_id,text,start_time_ms,end_time_ms,confidence,speaker,language) "
                    "VALUES(?,?,?,?,?,NULL,?,?)",
                    (
                        str(uuid.uuid4()),
                        transcript_id,
                        segment_text,
                        int(segment.get("startMs") or 0),
                        int(segment.get("endMs") or 0),
                        segment.get("speaker"),
                        segment.get("language") or language,
                    ),
                )
                wrote += 1
            if wrote == 0 and text.strip():
                conn.execute(
                    "INSERT INTO transcript_segments(id,transcript_id,text,start_time_ms,end_time_ms,confidence,speaker,language) "
                    "VALUES(?,?,?,?,?,NULL,?,?)",
                    (str(uuid.uuid4()), transcript_id, text.strip(), 0, 0, None, language),
                )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
            row = conn.execute(
                "SELECT id, updated_at, language FROM transcripts WHERE id=?",
                (transcript_id,),
            ).fetchone()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if row is None:
            raise RuntimeError("转录写入后无法读回")
        return row

    def _summarize(
        self,
        track: dict[str, Any],
        collection: dict[str, Any] | None,
        segments: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
        raw = self._read_config()
        key = str(raw.get("apiKey") or "").strip()
        if not key:
            raise RuntimeError("请先在模型设置中填写 API Key")
        model = str(raw.get("model") or DEFAULT_MODEL)
        system, user = make_summary_prompts(track, collection, segments)
        body = self._llm_body(raw, model, system, user)
        url = endpoint_url(str(raw.get("baseUrl") or ""), str(raw.get("protocol") or "chat"))
        try:
            response = httpx.post(url, headers={**self._headers(raw, key), "Content-Type": "application/json"}, json=body, timeout=180, trust_env=False)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text[:180].replace("\n", " ")
            raise RuntimeError(f"摘要请求失败（HTTP {exc.response.status_code}）{detail}") from exc
        except (httpx.HTTPError, json.JSONDecodeError) as exc:
            raise RuntimeError("无法连接摘要模型") from exc
        text = self._llm_text(str(raw.get("protocol") or "chat"), payload)
        if not text.strip():
            raise RuntimeError("模型没有返回摘要文本")
        usage = payload.get("usage") if isinstance(payload, dict) and isinstance(payload.get("usage"), dict) else None
        return parse_summary_response(text), model, usage

    def _llm_body(self, raw: dict[str, Any], model: str, system: str, user: str) -> dict[str, Any]:
        protocol = raw.get("protocol") or "chat"
        effort = str(raw.get("reasoningEffort") or "")
        # No output-length cap: the gateway applies the model's own limit, and a
        # client-side cap makes reasoning models spend the whole budget thinking
        # and answer nothing (502 "cut at its length").
        if protocol == "response":
            body: dict[str, Any] = {"model": model, "instructions": system, "input": user}
        elif protocol == "message":
            # Anthropic-style endpoints reject a request without max_tokens (400
            # "Field required"), so send the model's own ceiling rather than a cap.
            body = {
                "model": model,
                "system": system,
                "messages": [{"role": "user", "content": user}],
                "max_tokens": self._message_max_tokens(raw, model),
            }
        else:
            body = {
                "model": model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": 0.2,
            }
        if effort and effort != "none" and protocol != "message":
            body["reasoning_effort"] = effort
        return body

    def _message_max_tokens(self, raw: dict[str, Any], model: str) -> int:
        base = normalize_base(str(raw.get("baseUrl") or ""))
        cache_key = (base, model)
        cached = self._max_tokens_cache.get(cache_key)
        if cached:
            return cached
        key = str(raw.get("apiKey") or "").strip()
        limit = MESSAGE_MAX_TOKENS_FALLBACK
        try:
            response = httpx.get(
                models_url(base),
                headers={"Authorization": f"Bearer {key}", "x-api-key": key},
                timeout=30,
                trust_env=False,
            )
            response.raise_for_status()
            data = response.json().get("data")
            for item in data if isinstance(data, list) else []:
                if isinstance(item, dict) and item.get("id") == model:
                    value = item.get("max_output_tokens")
                    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                        limit = value
                    break
        except (httpx.HTTPError, json.JSONDecodeError, AttributeError, TypeError):
            pass
        self._max_tokens_cache[cache_key] = limit
        return limit

    def _llm_text(self, protocol: str, payload: dict[str, Any]) -> str:
        if protocol == "response":
            if isinstance(payload.get("output_text"), str):
                return payload["output_text"]
            parts: list[str] = []
            for item in payload.get("output") or []:
                if not isinstance(item, dict):
                    continue
                content = item.get("content")
                if isinstance(content, str):
                    parts.append(content)
                elif isinstance(content, list):
                    parts.extend(str(part.get("text") or "") for part in content if isinstance(part, dict))
            return "".join(parts)
        if protocol == "message":
            content = payload.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
            return ""
        choices = payload.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return ""
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
        return ""

    def _summary_guard(self, track_id: str) -> sqlite3.Row | None:
        conn = _connect_source(self.store.source)
        try:
            return conn.execute("SELECT id, updated_at, created_at, translation_segments_json FROM track_summaries WHERE track_id=?", (track_id,)).fetchone()
        finally:
            conn.close()

    def _write_summary(self, job: sqlite3.Row, transcript: sqlite3.Row, parsed: dict[str, Any], model: str, guard_before: sqlite3.Row | None) -> None:
        if not self._running(job["id"]):
            raise Cancelled()
        now = _sqlite_now()
        conn = _connect_source(self.store.source)
        try:
            conn.execute("BEGIN IMMEDIATE")
            current_transcript = conn.execute("SELECT updated_at FROM transcripts WHERE id=?", (transcript["id"],)).fetchone()
            if current_transcript is None or str(current_transcript["updated_at"]) != str(transcript["updated_at"]):
                raise RuntimeError("写入中止：转录在摘要生成期间已变化")
            existing = conn.execute(
                "SELECT id, created_at, updated_at, translation_segments_json FROM track_summaries WHERE track_id=?",
                (job["track_id"],),
            ).fetchone()
            if guard_before is None and existing is not None:
                raise RuntimeError("写入中止：生成期间出现了新的摘要记录")
            if guard_before is not None and (existing is None or str(existing["updated_at"]) != str(guard_before["updated_at"])):
                raise RuntimeError("写入中止：摘要在生成期间已被其他设备修改")
            summary_id = str(existing["id"]) if existing else job["track_id"]
            created_at = str(existing["created_at"]) if existing else now
            translations = parsed["translations"]
            if translations:
                translations_json = json.dumps(
                    [
                        {"id": str(uuid.uuid4()), "orderIndex": item["orderIndex"], "startTimeMs": item["startTimeMs"], "translation": item["translation"]}
                        for item in translations
                    ],
                    ensure_ascii=False,
                )
            else:
                translations_json = existing["translation_segments_json"] if existing else None
            values = (
                transcript["id"],
                transcript["language"] or "zh",
                parsed["summaryTitle"],
                parsed["summaryBody"],
                json.dumps(parsed["keywords"], ensure_ascii=False),
                json.dumps(parsed["mentionedItems"], ensure_ascii=False),
                json.dumps(parsed["suggestedCorrections"], ensure_ascii=False),
                translations_json,
                len(parsed["sections"]),
                model,
                now,
                job["id"],
                now,
            )
            if existing:
                conn.execute(
                    "UPDATE track_summaries SET transcript_id=?, language=?, summary_title=?, summary_body=?, keywords_json=?, "
                    "mentioned_items_json=?, suggested_corrections_json=?, translation_segments_json=?, section_count=?, "
                    "model_identifier=?, generated_at=?, status='complete', error_message=NULL, last_job_id=?, updated_at=? WHERE track_id=?",
                    (*values, job["track_id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO track_summaries(id,track_id,transcript_id,language,summary_title,summary_body,keywords_json,"
                    "mentioned_items_json,suggested_corrections_json,translation_segments_json,section_count,model_identifier,"
                    "generated_at,status,error_message,last_job_id,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,? ,?,'complete',NULL,?,?,?)",
                    (summary_id, job["track_id"], *values[:11], job["id"], created_at, now),
                )
            conn.execute("DELETE FROM track_summary_sections WHERE track_summary_id=?", (summary_id,))
            for section in parsed["sections"]:
                conn.execute(
                    "INSERT INTO track_summary_sections(id,track_summary_id,order_index,start_time_ms,end_time_ms,title,summary,keywords_json,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        str(uuid.uuid4()),
                        summary_id,
                        section["orderIndex"],
                        section["startTimeMs"],
                        section["endTimeMs"],
                        section["title"],
                        section["summary"],
                        json.dumps(section["keywords"], ensure_ascii=False),
                        now,
                        now,
                    ),
                )
            conn.commit()
            # Checkpoint after commit so iCloud sees the main file updated.
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _refresh_snapshot(self) -> bool:
        try:
            status = self.store.refresh(force=True)
            if status.error or not status.db_ready:
                logger.error("library snapshot refresh after AI write failed: %s", status.error or "数据库尚未就绪")
                return False
            return True
        except Exception:
            logger.exception("library snapshot refresh after AI write failed")
            return False


def initialize(store: Any, mirror: Any) -> AiService:
    global _service
    if _service is None:
        _service = AiService(store, mirror)
        _service.start()
    return _service


def service() -> AiService:
    if _service is None:
        raise _http_error(503, "AI_NOT_READY", "AI 服务尚未启动")
    return _service


@router.get("/config")
def read_config() -> dict[str, Any]:
    return service().public()


@router.put("/config")
def write_config(payload: ConfigUpdate) -> dict[str, Any]:
    return service().update_config(payload)


@router.get("/models")
def read_models() -> dict[str, Any]:
    return service().list_models()


@router.get("/jobs")
def read_jobs(trackId: str | None = None) -> dict[str, Any]:
    return {"jobs": service().list_jobs(trackId)}


@router.post("/jobs")
def create_jobs(payload: JobCreate) -> dict[str, Any]:
    return {"jobs": service().create_jobs(payload.trackIds, payload.type, payload.force)}


@router.get("/jobs/{job_id}")
def read_job(job_id: str) -> dict[str, Any]:
    return service().get_job(job_id)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, Any]:
    return service().cancel(job_id)


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: str) -> dict[str, Any]:
    return service().retry(job_id)


@router.delete("/jobs/{job_id}")
def delete_job(job_id: str) -> dict[str, Any]:
    return service().delete_failed(job_id)


@router.delete("/jobs")
def delete_jobs(payload: JobDelete) -> dict[str, Any]:
    return service().delete_failed_many(payload.ids)
