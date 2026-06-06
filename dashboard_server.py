#!/usr/bin/env python3
from __future__ import annotations

import argparse
import copy
import csv
import datetime as dt
import hashlib
import io
import json
import re
import threading
import time
from dataclasses import dataclass
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parent
DEFAULT_SESSIONS = Path.home() / ".codex" / "sessions"
DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_PRICING = ROOT / "pricing.local.json" if (ROOT / "pricing.local.json").exists() else ROOT / "pricing.example.json"
VERSION = "1.3.0"
ALLOWED_BUCKETS = {1, 5, 10, 15, 30, 60}
TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


@dataclass(frozen=True)
class FileEntry:
    path: Path
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class FileSnapshot:
    entries: tuple[FileEntry, ...]
    fingerprint: str
    files_scanned: int
    newest_mtime_ns: int


@dataclass(frozen=True)
class PricingSnapshot:
    path: Path
    fingerprint: str
    currency: str
    note: str
    models: dict[str, Any]
    configured: bool


class UsageCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[tuple[Any, ...], dict[str, Any]] = {}

    def get(self, key: tuple[Any, ...]) -> dict[str, Any] | None:
        with self._lock:
            value = self._values.get(key)
            return copy.deepcopy(value) if value is not None else None

    def set(self, key: tuple[Any, ...], value: dict[str, Any]) -> None:
        with self._lock:
            if len(self._values) > 24:
                self._values.clear()
            self._values[key] = copy.deepcopy(value)


class ParsedFileCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[tuple[str, str, int, int, str], dict[str, Any]] = {}

    def get(self, key: tuple[str, str, int, int, str]) -> dict[str, Any] | None:
        with self._lock:
            return self._values.get(key)

    def set(self, key: tuple[str, str, int, int, str], value: dict[str, Any]) -> None:
        with self._lock:
            if len(self._values) > 1600:
                self._values.clear()
            self._values[key] = value


CACHE = UsageCache()
FILE_CACHE = ParsedFileCache()


def empty_usage() -> dict[str, int]:
    return {field: 0 for field in TOKEN_FIELDS}


def parse_ts(value: str | None, timezone: ZoneInfo) -> dt.datetime | None:
    if not value:
        return None
    raw = value
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return dt.datetime.fromisoformat(raw).astimezone(timezone)
    except ValueError:
        return None


def usage_from_mapping(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        value = {}
    return {field: int(value.get(field) or 0) for field in TOKEN_FIELDS}


def usage_tuple(usage: dict[str, int]) -> tuple[int, ...]:
    return tuple(usage[field] for field in TOKEN_FIELDS)


def add_usage(target: dict[str, int], source: dict[str, int]) -> None:
    for field in TOKEN_FIELDS:
        target[field] += int(source.get(field) or 0)


def subtract_usage(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
    return {field: max(int(left.get(field) or 0) - int(right.get(field) or 0), 0) for field in TOKEN_FIELDS}


def session_started_at(path: Path, timezone: ZoneInfo) -> str:
    match = re.search(r"rollout-(\d{4}-\d{2}-\d{2})T(\d{2})-(\d{2})-(\d{2})", path.name)
    if not match:
        return ""
    date, hour, minute, second = match.groups()
    try:
        parsed = dt.datetime.fromisoformat(f"{date}T{hour}:{minute}:{second}").replace(tzinfo=timezone)
        return parsed.isoformat()
    except ValueError:
        return ""


def iter_session_files(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    if not root.exists():
        return []
    return sorted(root.rglob("*.jsonl"))


def build_file_snapshot(root: Path) -> FileSnapshot:
    files = tuple(iter_session_files(root))
    entries: list[FileEntry] = []
    digest = hashlib.sha1()
    newest_mtime_ns = 0
    for path in files:
        try:
            stat = path.stat()
        except OSError:
            continue
        size = int(stat.st_size)
        mtime_ns = int(stat.st_mtime_ns)
        entries.append(FileEntry(path=path, size=size, mtime_ns=mtime_ns))
        newest_mtime_ns = max(newest_mtime_ns, mtime_ns)
        digest.update(str(path).encode("utf-8", errors="ignore"))
        digest.update(b"\0")
        digest.update(str(size).encode("ascii"))
        digest.update(b"\0")
        digest.update(str(mtime_ns).encode("ascii"))
        digest.update(b"\0")
    return FileSnapshot(
        entries=tuple(entries),
        fingerprint=digest.hexdigest(),
        files_scanned=len(entries),
        newest_mtime_ns=newest_mtime_ns,
    )


def bucket_time(timestamp: dt.datetime, minutes: int) -> str:
    minute = timestamp.minute - (timestamp.minute % minutes)
    bucket = timestamp.replace(minute=minute, second=0, microsecond=0)
    return bucket.isoformat()


def file_label(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root)) if root.is_dir() else path.name
    except ValueError:
        return path.name


def pricing_fingerprint(path: Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return f"missing:{path}"
    return f"{path}:{stat.st_size}:{stat.st_mtime_ns}"


def price_configured(models: dict[str, Any]) -> bool:
    for model_name, value in models.items():
        if str(model_name).lower() == "example":
            continue
        if not isinstance(value, dict):
            continue
        for field in ("input_per_1m", "cached_input_per_1m", "output_per_1m"):
            try:
                if float(value.get(field) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def load_pricing(path: Path) -> PricingSnapshot:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        data = {"currency": "USD", "note": "Pricing file not found; cost estimates are disabled.", "models": {}}
    except json.JSONDecodeError as exc:
        raise ValueError(f"Pricing file is not valid JSON: {path}: {exc}") from exc

    models = data.get("models") if isinstance(data, dict) else {}
    if not isinstance(models, dict):
        raise ValueError("Pricing JSON must contain a 'models' object")

    currency = str(data.get("currency") or "USD") if isinstance(data, dict) else "USD"
    note = str(data.get("note") or "") if isinstance(data, dict) else ""
    return PricingSnapshot(
        path=path,
        fingerprint=pricing_fingerprint(path),
        currency=currency,
        note=note,
        models=models,
        configured=price_configured(models),
    )


def price_for_model(pricing: PricingSnapshot, model: str) -> dict[str, Any]:
    model = model or "default"
    if model in pricing.models:
        value = pricing.models[model]
        return value if isinstance(value, dict) else {}

    lowered = model.lower()
    for candidate in sorted(pricing.models, key=len, reverse=True):
        if lowered.startswith(candidate.lower()):
            value = pricing.models[candidate]
            return value if isinstance(value, dict) else {}

    value = pricing.models.get("default", {})
    return value if isinstance(value, dict) else {}


def cost_for_usage(usage: dict[str, int], pricing: PricingSnapshot, model: str) -> float:
    rates = price_for_model(pricing, model)
    try:
        input_rate = float(rates.get("input_per_1m") or 0)
        cached_rate = float(rates.get("cached_input_per_1m", input_rate) or 0)
        output_rate = float(rates.get("output_per_1m") or 0)
    except (TypeError, ValueError):
        return 0.0

    input_tokens = int(usage.get("input_tokens") or 0)
    cached_tokens = min(int(usage.get("cached_input_tokens") or 0), input_tokens)
    uncached_tokens = max(input_tokens - cached_tokens, 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    return (
        uncached_tokens * input_rate
        + cached_tokens * cached_rate
        + output_tokens * output_rate
    ) / 1_000_000


def read_session_file(path: Path, root: Path, timezone: ZoneInfo) -> dict[str, Any] | None:
    complete = False
    last_ts: dt.datetime | None = None
    last_total = empty_usage()
    model = ""
    first_user = ""
    events: list[dict[str, Any]] = []

    try:
        handle = path.open("r", encoding="utf-8")
    except OSError:
        return None

    with handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            if event.get("type") == "turn_context":
                payload = event.get("payload") or {}
                if isinstance(payload, dict):
                    model = str(payload.get("model") or model)
                continue

            if not first_user and event.get("type") == "response_item":
                payload = event.get("payload") or {}
                if isinstance(payload, dict) and payload.get("type") == "message" and payload.get("role") == "user":
                    parts = payload.get("content") or []
                    text = " ".join(
                        part.get("text", "")
                        for part in parts
                        if isinstance(part, dict) and part.get("type") == "input_text"
                    )
                    first_user = re.sub(r"\s+", " ", text).strip()[:180]

            if event.get("type") != "event_msg":
                continue
            payload = event.get("payload") or {}
            event_type = payload.get("type")
            if event_type == "task_complete":
                complete = True
                continue
            if event_type != "token_count":
                continue

            info = payload.get("info") or {}
            total = usage_from_mapping(info.get("total_token_usage"))
            last = usage_from_mapping(info.get("last_token_usage"))
            if not any(total.values()):
                continue
            timestamp = parse_ts(event.get("timestamp"), timezone)
            if timestamp is None:
                continue

            last_ts = timestamp
            last_total = total
            events.append(
                {
                    "timestamp": timestamp,
                    "last": last,
                    "total": total,
                }
            )

    return {
        "path": path,
        "name": file_label(path, root),
        "complete": complete,
        "started_at": session_started_at(path, timezone),
        "last_seen_at": last_ts.isoformat() if last_ts else "",
        "last_ts": last_ts,
        "model": model,
        "first_user": first_user,
        "last_total": last_total,
        "events": events,
    }


def parsed_session_file(entry: FileEntry, root: Path, timezone: ZoneInfo, timezone_name: str) -> tuple[dict[str, Any] | None, bool]:
    key = (str(root), str(entry.path), entry.size, entry.mtime_ns, timezone_name)
    cached = FILE_CACHE.get(key)
    if cached is not None:
        return cached, True
    meta = read_session_file(entry.path, root, timezone)
    if meta is not None:
        FILE_CACHE.set(key, meta)
    return meta, False


def scan_codex_usage(
    session_root: Path,
    days: int,
    timezone_name: str,
    bucket_minutes: int,
    snapshot: FileSnapshot,
    pricing: PricingSnapshot,
) -> dict[str, Any]:
    timezone = ZoneInfo(timezone_name)
    started = time.perf_counter()
    now = dt.datetime.now(timezone)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days_start = today_start - dt.timedelta(days=max(days - 1, 0))

    raw_events = 0
    unique_events: dict[tuple[tuple[int, ...], tuple[int, ...]], dict[str, Any]] = {}
    session_meta: dict[str, dict[str, Any]] = {}
    file_cache_hits = 0
    file_cache_misses = 0

    for entry in snapshot.entries:
        meta, cache_hit = parsed_session_file(entry, session_root, timezone, timezone_name)
        if meta is None:
            continue
        if cache_hit:
            file_cache_hits += 1
        else:
            file_cache_misses += 1

        event_count_today = sum(1 for item in meta["events"] if today_start <= item["timestamp"] <= now)
        meta_view = {
            **meta,
            "event_count_today": event_count_today,
        }
        name = meta["name"]
        session_meta[name] = meta_view

        for item in meta["events"]:
            raw_events += 1
            key = (usage_tuple(item["total"]), usage_tuple(item["last"]))
            current = unique_events.get(key)
            if current is None or item["timestamp"] < current["timestamp"]:
                unique_events[key] = {
                    "timestamp": item["timestamp"],
                    "last": item["last"],
                    "total": item["total"],
                    "seen": 1 if current is None else current["seen"] + 1,
                    "files": {name} if current is None else set(current["files"]) | {name},
                    "session": name,
                    "model": meta_view["model"],
                    "first_user": meta_view["first_user"],
                }
            else:
                current["seen"] += 1
                current["files"].add(name)

    by_day: dict[str, dict[str, int]] = {}
    day_cursor = days_start
    while day_cursor <= today_start:
        by_day[day_cursor.date().isoformat()] = empty_usage()
        day_cursor += dt.timedelta(days=1)

    today = empty_usage()
    window_total = empty_usage()
    timeline: dict[str, dict[str, int]] = {}
    sessions: dict[str, dict[str, Any]] = {}
    counted_unique_today = 0
    counted_unique_days = 0
    duplicate_states_today = 0
    latest_event_at = ""
    today_estimated_cost = 0.0
    window_estimated_cost = 0.0
    active_today_estimated_cost = 0.0

    for event in unique_events.values():
        timestamp: dt.datetime = event["timestamp"]
        if not (days_start <= timestamp <= now):
            continue
        last = event["last"] if any(event["last"].values()) else event["total"]
        if last["total_tokens"] <= 0:
            continue

        event_model = str(event.get("model") or "default")
        event_cost = cost_for_usage(last, pricing, event_model)
        latest_event_at = max(latest_event_at, timestamp.isoformat())
        add_usage(window_total, last)
        window_estimated_cost += event_cost
        day_key = timestamp.date().isoformat()
        by_day.setdefault(day_key, empty_usage())
        add_usage(by_day[day_key], last)
        counted_unique_days += 1

        session_name = str(event.get("session") or "")
        if session_name:
            meta = session_meta.get(session_name, {})
            row = sessions.setdefault(
                session_name,
                {
                    "name": session_name,
                    "started_at": meta.get("started_at", ""),
                    "last_seen_at": meta.get("last_seen_at", ""),
                    "model": meta.get("model", ""),
                    "first_user": meta.get("first_user", ""),
                    "complete": bool(meta.get("complete", False)),
                    "active": bool(meta.get("event_count_today", 0) and not meta.get("complete", False)),
                    "event_count_today": int(meta.get("event_count_today", 0) or 0),
                    "events_counted": 0,
                    "usage": empty_usage(),
                    "today_usage": empty_usage(),
                    "latest_delta": empty_usage(),
                },
            )
            row["events_counted"] += 1
            add_usage(row["usage"], last)
            row["latest_delta"] = last

        if today_start <= timestamp <= now:
            add_usage(today, last)
            today_estimated_cost += event_cost
            counted_unique_today += 1
            if event["seen"] > 1 or len(event["files"]) > 1:
                duplicate_states_today += 1
            bucket = bucket_time(timestamp, bucket_minutes)
            timeline.setdefault(bucket, empty_usage())
            add_usage(timeline[bucket], last)
            if session_name:
                add_usage(sessions[session_name]["today_usage"], last)

    session_rows = sorted(
        sessions.values(),
        key=lambda item: (item["active"], item["today_usage"]["total_tokens"], item["usage"]["total_tokens"], item["last_seen_at"]),
        reverse=True,
    )
    for row in session_rows:
        model = str(row.get("model") or "default")
        row["estimated_cost"] = cost_for_usage(row["usage"], pricing, model)
        row["today_estimated_cost"] = cost_for_usage(row["today_usage"], pricing, model)
        if row["active"]:
            active_today_estimated_cost += row["today_estimated_cost"]

    active_sessions = [
        {
            "name": row["name"],
            "started_at": row["started_at"],
            "last_seen_at": row["last_seen_at"],
            "model": row["model"],
            "total": session_meta.get(row["name"], {}).get("last_total", row["usage"]),
            "usage": row["usage"],
            "today_usage": row["today_usage"],
            "latest_delta": row["latest_delta"],
            "event_count_today": row["event_count_today"],
            "first_user": row["first_user"],
            "estimated_cost": row["estimated_cost"],
            "today_estimated_cost": row["today_estimated_cost"],
        }
        for row in session_rows
        if row["active"]
    ]

    peak_bucket = None
    current_bucket = None
    if timeline:
        timeline_rows = [{"time": key, "usage": timeline[key]} for key in sorted(timeline)]
        peak_bucket = max(timeline_rows, key=lambda item: item["usage"]["total_tokens"])
        current_bucket = timeline_rows[-1]
    else:
        timeline_rows = []

    elapsed_ms = round((time.perf_counter() - started) * 1000)
    return {
        "version": VERSION,
        "generated_at": now.isoformat(),
        "timezone": timezone_name,
        "window": {
            "today_start": today_start.isoformat(),
            "days_start": days_start.isoformat(),
            "end": now.isoformat(),
            "days": days,
            "bucket_minutes": bucket_minutes,
        },
        "source": str(session_root),
        "files_scanned": snapshot.files_scanned,
        "raw_token_count_events": raw_events,
        "unique_token_states": len(unique_events),
        "unique_counted_today": counted_unique_today,
        "unique_counted_days": counted_unique_days,
        "duplicate_states_today": duplicate_states_today,
        "scan_ms": elapsed_ms,
        "today": today,
        "window_total": window_total,
        "by_day": [{"date": key, "usage": by_day[key]} for key in sorted(by_day)],
        "timeline": timeline_rows,
        "sessions": session_rows[:40],
        "active_sessions": active_sessions[:16],
        "insights": {
            "latest_event_at": latest_event_at,
            "peak_bucket": peak_bucket,
            "current_bucket": current_bucket,
            "active_session_count": len(active_sessions),
            "active_today_tokens": sum(row["today_usage"]["total_tokens"] for row in active_sessions),
        },
        "cost": {
            "today": today_estimated_cost,
            "window": window_estimated_cost,
            "active_today": active_today_estimated_cost,
        },
        "pricing": {
            "currency": pricing.currency,
            "source": str(pricing.path),
            "configured": pricing.configured,
            "note": pricing.note,
        },
        "cache": {
            "hit": False,
            "fingerprint": snapshot.fingerprint,
            "pricing_fingerprint": pricing.fingerprint,
            "newest_mtime_ns": snapshot.newest_mtime_ns,
            "file_hits": file_cache_hits,
            "file_misses": file_cache_misses,
        },
    }


def stamp_cached_response(data: dict[str, Any], timezone_name: str, served_ms: int) -> dict[str, Any]:
    timezone = ZoneInfo(timezone_name)
    now = dt.datetime.now(timezone)
    data["generated_at"] = now.isoformat()
    data["window"]["end"] = now.isoformat()
    data.setdefault("cache", {})
    data["cache"].update({"hit": True, "served_ms": served_ms})
    return data


def get_usage(session_root: Path, days: int, timezone_name: str, bucket_minutes: int, pricing_path: Path) -> dict[str, Any]:
    request_started = time.perf_counter()
    timezone = ZoneInfo(timezone_name)
    today_key = dt.datetime.now(timezone).date().isoformat()
    snapshot = build_file_snapshot(session_root)
    pricing = load_pricing(pricing_path)
    cache_key = (
        str(session_root),
        days,
        timezone_name,
        bucket_minutes,
        today_key,
        snapshot.fingerprint,
        pricing.fingerprint,
    )
    cached = CACHE.get(cache_key)
    if cached is not None:
        served_ms = round((time.perf_counter() - request_started) * 1000)
        return stamp_cached_response(cached, timezone_name, served_ms)

    data = scan_codex_usage(session_root, days, timezone_name, bucket_minutes, snapshot, pricing)
    data["cache"].update({"hit": False, "served_ms": round((time.perf_counter() - request_started) * 1000)})
    CACHE.set(cache_key, data)
    return data


def usage_from_query(
    query: dict[str, list[str]],
    default_sessions: Path,
    default_timezone: str,
    default_pricing: Path,
) -> tuple[Path, int, str, int, Path]:
    try:
        days = int(query.get("days", ["3"])[0])
    except ValueError:
        days = 3
    days = max(1, min(days, 30))

    try:
        bucket_minutes = int(query.get("bucket", ["5"])[0])
    except ValueError:
        bucket_minutes = 5
    bucket_minutes = bucket_minutes if bucket_minutes in ALLOWED_BUCKETS else 5

    timezone = query.get("timezone", [default_timezone])[0] or default_timezone
    session_root = Path(query.get("path", [str(default_sessions)])[0]).expanduser()
    pricing_path = Path(query.get("pricing", [str(default_pricing)])[0]).expanduser()
    return session_root, days, timezone, bucket_minutes, pricing_path


def to_csv(rows: list[dict[str, Any]], headers: list[tuple[str, str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([label for _, label in headers])
    for row in rows:
        writer.writerow([row.get(key, "") for key, _ in headers])
    return buffer.getvalue().encode("utf-8")


def flatten_usage(prefix: str, usage: dict[str, int]) -> dict[str, Any]:
    return {f"{prefix}_{field}": usage.get(field, 0) for field in TOKEN_FIELDS}


def export_rows(data: dict[str, Any], export_type: str) -> tuple[bytes, str]:
    if export_type == "days":
        rows = [
            {"date": item["date"], **flatten_usage("usage", item["usage"])}
            for item in data.get("by_day", [])
        ]
        body = to_csv(
            rows,
            [
                ("date", "date"),
                ("usage_total_tokens", "total_tokens"),
                ("usage_input_tokens", "input_tokens"),
                ("usage_cached_input_tokens", "cached_input_tokens"),
                ("usage_output_tokens", "output_tokens"),
                ("usage_reasoning_output_tokens", "reasoning_output_tokens"),
            ],
        )
        return body, "codex-token-days.csv"

    if export_type == "sessions":
        rows = []
        for item in data.get("sessions", []):
            rows.append(
                {
                    "name": item.get("name", ""),
                    "started_at": item.get("started_at", ""),
                    "last_seen_at": item.get("last_seen_at", ""),
                    "model": item.get("model", ""),
                    "active": item.get("active", False),
                    "events_counted": item.get("events_counted", 0),
                    "first_user": item.get("first_user", ""),
                    "estimated_cost": item.get("estimated_cost", 0),
                    "today_estimated_cost": item.get("today_estimated_cost", 0),
                    **flatten_usage("usage", item.get("usage", {})),
                    **flatten_usage("today", item.get("today_usage", {})),
                }
            )
        body = to_csv(
            rows,
            [
                ("name", "session"),
                ("started_at", "started_at"),
                ("last_seen_at", "last_seen_at"),
                ("model", "model"),
                ("active", "active"),
                ("events_counted", "events_counted"),
                ("usage_total_tokens", "window_total_tokens"),
                ("today_total_tokens", "today_total_tokens"),
                ("estimated_cost", "window_estimated_cost"),
                ("today_estimated_cost", "today_estimated_cost"),
                ("usage_input_tokens", "input_tokens"),
                ("usage_cached_input_tokens", "cached_input_tokens"),
                ("usage_output_tokens", "output_tokens"),
                ("usage_reasoning_output_tokens", "reasoning_output_tokens"),
                ("first_user", "first_user"),
            ],
        )
        return body, "codex-token-sessions.csv"

    rows = [
        {"time": item["time"], **flatten_usage("usage", item["usage"])}
        for item in data.get("timeline", [])
    ]
    body = to_csv(
        rows,
        [
            ("time", "bucket_start"),
            ("usage_total_tokens", "total_tokens"),
            ("usage_input_tokens", "input_tokens"),
            ("usage_cached_input_tokens", "cached_input_tokens"),
            ("usage_output_tokens", "output_tokens"),
            ("usage_reasoning_output_tokens", "reasoning_output_tokens"),
        ],
    )
    return body, "codex-token-timeline.csv"


class DashboardHandler(SimpleHTTPRequestHandler):
    server_version = f"TokenMeterDashboard/{VERSION}"
    default_sessions = DEFAULT_SESSIONS
    default_timezone = DEFAULT_TIMEZONE
    default_pricing = DEFAULT_PRICING

    def log_message(self, format: str, *args: Any) -> None:
        return

    def send_json(self, value: Any, status: int = 200) -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_csv(self, body: bytes, filename: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_empty(self, status: int = 204) -> None:
        self.send_response(status)
        self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        if parsed.path == "/favicon.ico":
            self.send_empty()
            return

        if parsed.path == "/api/health":
            session_root = Path(query.get("path", [str(self.default_sessions)])[0]).expanduser()
            pricing_path = Path(query.get("pricing", [str(self.default_pricing)])[0]).expanduser()
            snapshot = build_file_snapshot(session_root)
            self.send_json(
                {
                    "ok": True,
                    "version": VERSION,
                    "source": str(session_root),
                    "source_exists": session_root.exists(),
                    "pricing": str(pricing_path),
                    "pricing_exists": pricing_path.exists(),
                    "files_scanned": snapshot.files_scanned,
                    "generated_at": dt.datetime.now().astimezone().isoformat(),
                }
            )
            return

        if parsed.path in ("/api/usage", "/api/export"):
            try:
                session_root, days, timezone, bucket_minutes, pricing_path = usage_from_query(
                    query,
                    self.default_sessions,
                    self.default_timezone,
                    self.default_pricing,
                )
                data = get_usage(session_root, days, timezone, bucket_minutes, pricing_path)
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=500)
                return

            if parsed.path == "/api/export":
                export_type = query.get("type", ["timeline"])[0]
                if query.get("format", ["csv"])[0] == "json":
                    self.send_json(data)
                    return
                body, filename = export_rows(data, export_type)
                self.send_csv(body, filename)
                return

            self.send_json(data)
            return

        if parsed.path in ("/", "/dashboard"):
            self.path = "/dashboard.html"
        return super().do_GET()


def main() -> int:
    parser = argparse.ArgumentParser(description="Serve the local Codex token dashboard.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--sessions", default=str(DEFAULT_SESSIONS), help="Codex session log directory.")
    parser.add_argument("--timezone", default=DEFAULT_TIMEZONE, help="Timezone used for daily windows.")
    parser.add_argument("--pricing", default=str(DEFAULT_PRICING), help="Pricing JSON used for cost estimates.")
    args = parser.parse_args()

    class Handler(DashboardHandler):
        default_sessions = Path(args.sessions).expanduser()
        default_timezone = args.timezone
        default_pricing = Path(args.pricing).expanduser()

        def __init__(self, *handler_args: Any, **handler_kwargs: Any) -> None:
            super().__init__(*handler_args, directory=str(ROOT), **handler_kwargs)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Token dashboard: http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
