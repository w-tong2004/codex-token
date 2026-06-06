#!/usr/bin/env python3
"""
Local token metering CLI.

The Codex mode reads token_count events from ~/.codex/sessions and uses the
recorded token usage instead of estimating from text.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import math
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


DEFAULT_PRICING_FILE = Path(__file__).with_name("pricing.example.json")
DEFAULT_CODEX_SESSIONS = Path.home() / ".codex" / "sessions"
TOKEN_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


@dataclass
class Usage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    total_tokens: int = 0

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.cached_input_tokens += other.cached_input_tokens
        self.output_tokens += other.output_tokens
        self.reasoning_output_tokens += other.reasoning_output_tokens
        self.total_tokens += other.total_tokens

    def as_dict(self) -> dict[str, int]:
        return {name: int(getattr(self, name)) for name in TOKEN_FIELDS}


@dataclass
class Row:
    label: str
    usage: Usage = field(default_factory=Usage)
    cost: float = 0.0


@dataclass
class FileMetric:
    path: str
    size: int


def parse_date(value: str | None, end_of_day: bool = False) -> dt.datetime | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        parsed_date = dt.date.fromisoformat(raw)
        parsed = dt.datetime.combine(parsed_date, dt.time.max if end_of_day else dt.time.min)
        parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
        return parsed
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        parsed_date = dt.date.fromisoformat(raw)
        parsed = dt.datetime.combine(parsed_date, dt.time.max if end_of_day else dt.time.min)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
    return parsed


def parse_timestamp(value: str) -> dt.datetime | None:
    try:
        return parse_date(value)
    except Exception:
        return None


def in_window(ts: dt.datetime | None, since: dt.datetime | None, until: dt.datetime | None) -> bool:
    if ts is None:
        return since is None and until is None
    if since and ts < since:
        return False
    if until and ts > until:
        return False
    return True


def load_pricing(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        raise SystemExit(f"Pricing file not found: {path}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Pricing file is not valid JSON: {path}: {exc}")
    models = data.get("models", {})
    if not isinstance(models, dict):
        raise SystemExit("Pricing JSON must contain a 'models' object")
    return data


def price_for_model(pricing: dict[str, Any], model: str) -> dict[str, float]:
    models = pricing.get("models", {})
    if model in models:
        return models[model]

    # Useful fallback for model suffixes such as "gpt-5.5-2026-06-01".
    lowered = model.lower()
    candidates = sorted(models, key=len, reverse=True)
    for candidate in candidates:
        if lowered.startswith(candidate.lower()):
            return models[candidate]

    return models.get("default", {})


def cost_for_usage(usage: Usage, pricing: dict[str, Any], model: str) -> float:
    model_price = price_for_model(pricing, model)
    input_rate = float(model_price.get("input_per_1m", 0.0))
    cached_rate = float(model_price.get("cached_input_per_1m", input_rate))
    output_rate = float(model_price.get("output_per_1m", 0.0))

    cached = min(usage.cached_input_tokens, usage.input_tokens)
    uncached = max(usage.input_tokens - cached, 0)
    return (
        uncached * input_rate
        + cached * cached_rate
        + usage.output_tokens * output_rate
    ) / 1_000_000


def usage_from_mapping(data: dict[str, Any]) -> Usage:
    return Usage(
        input_tokens=int(data.get("input_tokens") or 0),
        cached_input_tokens=int(data.get("cached_input_tokens") or 0),
        output_tokens=int(data.get("output_tokens") or 0),
        reasoning_output_tokens=int(data.get("reasoning_output_tokens") or 0),
        total_tokens=int(data.get("total_tokens") or 0),
    )


def positive_delta(current: Usage, previous: Usage | None) -> Usage:
    if previous is None:
        return current
    return Usage(
        input_tokens=max(current.input_tokens - previous.input_tokens, 0),
        cached_input_tokens=max(current.cached_input_tokens - previous.cached_input_tokens, 0),
        output_tokens=max(current.output_tokens - previous.output_tokens, 0),
        reasoning_output_tokens=max(current.reasoning_output_tokens - previous.reasoning_output_tokens, 0),
        total_tokens=max(current.total_tokens - previous.total_tokens, 0),
    )


def iter_session_files(root: Path) -> Iterable[Path]:
    if root.is_file():
        yield root
        return
    if not root.exists():
        return
    yield from sorted(root.rglob("*.jsonl"))


def current_model_from_event(event: dict[str, Any], fallback: str) -> str:
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return fallback
    model = payload.get("model")
    if isinstance(model, str) and model:
        return model
    inner = payload.get("payload")
    if isinstance(inner, dict):
        model = inner.get("model")
        if isinstance(model, str) and model:
            return model
    return fallback


def event_token_usage(event: dict[str, Any]) -> tuple[Usage, Usage | None] | None:
    payload = event.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    if not isinstance(info, dict):
        return None
    total = info.get("total_token_usage")
    if not isinstance(total, dict):
        return None
    last = info.get("last_token_usage")
    return usage_from_mapping(total), usage_from_mapping(last) if isinstance(last, dict) else None


def initial_delta(current: Usage, last: Usage | None, mode: str) -> Usage:
    if mode == "zero":
        return Usage()
    if mode == "total":
        return current
    return last or current


def add_grouped(
    groups: dict[str, Usage],
    key: str,
    usage: Usage,
) -> None:
    groups.setdefault(key, Usage()).add(usage)


def summarize_codex(args: argparse.Namespace, pricing: dict[str, Any]) -> dict[str, Any]:
    since = parse_date(args.since)
    until = parse_date(args.until, end_of_day=True)
    root = Path(args.path).expanduser()

    by_model: dict[str, Usage] = {}
    by_day: dict[str, Usage] = {}
    by_session: dict[str, Usage] = {}
    files_scanned = 0
    events_scanned = 0
    events_counted = 0

    for file_path in iter_session_files(root):
        files_scanned += 1
        previous: Usage | None = None
        current_model = args.model
        session_usage = Usage()
        try:
            handle = file_path.open("r", encoding="utf-8")
        except OSError:
            continue
        with handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "turn_context":
                    current_model = current_model_from_event(event, current_model)
                    continue
                token_usage = event_token_usage(event)
                if token_usage is None:
                    continue
                total_usage, last_usage = token_usage
                events_scanned += 1
                timestamp = parse_timestamp(str(event.get("timestamp", "")))
                delta = initial_delta(total_usage, last_usage, args.first_event) if previous is None else positive_delta(total_usage, previous)
                previous = total_usage
                if not in_window(timestamp, since, until):
                    continue
                if delta.total_tokens == 0 and (
                    delta.input_tokens + delta.output_tokens + delta.cached_input_tokens == 0
                ):
                    continue
                events_counted += 1
                add_grouped(by_model, current_model, delta)
                if timestamp:
                    add_grouped(by_day, timestamp.astimezone().date().isoformat(), delta)
                rel = file_path.relative_to(root) if root.is_dir() else file_path.name
                add_grouped(by_session, str(rel), delta)
                session_usage.add(delta)

    total = Usage()
    for usage in by_model.values():
        total.add(usage)

    model_costs = {
        model: cost_for_usage(usage, pricing, model)
        for model, usage in by_model.items()
    }

    return {
        "source": "codex",
        "path": str(root),
        "since": args.since,
        "until": args.until,
        "files_scanned": files_scanned,
        "token_count_events_scanned": events_scanned,
        "token_count_events_counted": events_counted,
        "pricing_currency": pricing.get("currency", "USD"),
        "total": total.as_dict(),
        "estimated_cost": sum(model_costs.values()),
        "by_model": {
            model: {
                **usage.as_dict(),
                "estimated_cost": model_costs[model],
            }
            for model, usage in sorted(by_model.items())
        },
        "by_day": {
            day: usage.as_dict()
            for day, usage in sorted(by_day.items())
        },
        "by_session": {
            session: usage.as_dict()
            for session, usage in sorted(by_session.items())
        },
    }


def load_text_from_paths(paths: list[str], recursive: bool, include: list[str]) -> str:
    chunks: list[str] = []
    for raw in paths:
        path = Path(raw).expanduser()
        if path.is_dir():
            iterator = path.rglob("*") if recursive else path.glob("*")
            for child in sorted(iterator):
                if not child.is_file():
                    continue
                if include and not any(fnmatch.fnmatch(child.name, pattern) for pattern in include):
                    continue
                try:
                    chunks.append(child.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    continue
        else:
            try:
                chunks.append(path.read_text(encoding="utf-8", errors="ignore"))
            except OSError as exc:
                raise SystemExit(f"Could not read {path}: {exc}")
    return "\n".join(chunks)


def estimate_tokens(text: str, model: str) -> tuple[int, str]:
    try:
        import tiktoken  # type: ignore

        try:
            encoding = tiktoken.encoding_for_model(model)
        except Exception:
            encoding = tiktoken.get_encoding("cl100k_base")
        return len(encoding.encode(text)), "tiktoken"
    except Exception:
        return fallback_token_estimate(text), "fallback-estimate"


def fallback_token_estimate(text: str) -> int:
    # Mixed CJK/Latin approximation. Good enough for local rough budgeting;
    # Codex mode should be preferred for actual Codex usage.
    count = 0
    for match in re.finditer(r"[\u4e00-\u9fff]|[A-Za-z0-9_]+|[^\s]", text):
        part = match.group(0)
        if len(part) == 1 and "\u4e00" <= part <= "\u9fff":
            count += 1
        elif re.fullmatch(r"[A-Za-z0-9_]+", part):
            count += max(1, math.ceil(len(part) / 4))
        else:
            count += 1
    return count


def summarize_text(args: argparse.Namespace, pricing: dict[str, Any]) -> dict[str, Any]:
    pieces: list[str] = []
    if args.text:
        pieces.append(args.text)
    if args.stdin:
        pieces.append(sys.stdin.read())
    if args.paths:
        pieces.append(load_text_from_paths(args.paths, args.recursive, args.include))
    text = "\n".join(pieces)
    tokens, method = estimate_tokens(text, args.model)
    usage = Usage(input_tokens=tokens, total_tokens=tokens)
    return {
        "source": "text",
        "model": args.model,
        "tokenizer": method,
        "characters": len(text),
        "pricing_currency": pricing.get("currency", "USD"),
        "total": usage.as_dict(),
        "estimated_cost": cost_for_usage(usage, pricing, args.model),
    }


def js_round_positive(value: float) -> int:
    return int(math.floor(value + 0.5))


def summarize_ccswitch(args: argparse.Namespace, pricing: dict[str, Any]) -> dict[str, Any]:
    root = Path(args.path).expanduser()
    if not root.exists():
        raise SystemExit(f"Path does not exist: {root}")
    if not root.is_dir():
        raise SystemExit(f"ccswitch mode expects a directory: {root}")

    file_count = 0
    total_size = 0
    largest = FileMetric(path="", size=0)
    top_files: list[FileMetric] = []

    def remember_file(metric: FileMetric) -> None:
        nonlocal top_files
        if args.top <= 0:
            return
        top_files.append(metric)
        top_files = sorted(top_files, key=lambda item: item.size, reverse=True)[: args.top]

    for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
        dirnames[:] = [name for name in dirnames if name not in args.exclude_dir]
        for filename in filenames:
            full_path = Path(dirpath) / filename
            try:
                size = full_path.stat().st_size
            except OSError:
                continue
            file_count += 1
            total_size += size
            try:
                label = str(full_path.relative_to(root))
            except ValueError:
                label = str(full_path)
            metric = FileMetric(path=label, size=size)
            if size > largest.size:
                largest = metric
            remember_file(metric)

    estimated_tokens = js_round_positive(total_size / 4)
    usage = Usage(input_tokens=estimated_tokens, total_tokens=estimated_tokens)
    return {
        "source": "ccswitch-config-estimate",
        "path": str(root),
        "method": "round(total_file_bytes / 4), excluding configured directories",
        "file_count": file_count,
        "total_size_bytes": total_size,
        "total_size_kb": total_size / 1024,
        "largest_file": {"path": largest.path, "size_bytes": largest.size},
        "top_files": [
            {"path": metric.path, "size_bytes": metric.size}
            for metric in top_files
        ],
        "pricing_currency": pricing.get("currency", "USD"),
        "model": args.model,
        "total": usage.as_dict(),
        "estimated_cost": cost_for_usage(usage, pricing, args.model),
    }


def format_money(value: float, currency: str) -> str:
    if value == 0:
        return f"0 {currency}"
    if abs(value) < 0.01:
        return f"{value:.6f} {currency}"
    return f"{value:.4f} {currency}"


def print_usage_table(result: dict[str, Any], show_day: bool, show_session: bool) -> None:
    currency = str(result.get("pricing_currency", "USD"))
    total = result["total"]
    print(f"Source: {result['source']}")
    if result.get("path"):
        print(f"Path: {result['path']}")
    if result.get("since") or result.get("until"):
        print(f"Window: {result.get('since') or '-'} .. {result.get('until') or '-'}")
    if result["source"] == "text":
        print(f"Tokenizer: {result['tokenizer']}")
        print(f"Characters: {result['characters']}")
    elif result["source"] == "ccswitch-config-estimate":
        print(f"Method: {result['method']}")
        print(f"File count: {result['file_count']}")
        print(f"Total size: {result['total_size_kb']:.2f} KB")
        largest = result["largest_file"]
        if largest["path"]:
            print(f"Largest file: {largest['path']} ({largest['size_bytes'] / 1024:.2f} KB)")
    else:
        print(f"Files scanned: {result['files_scanned']}")
        print(f"token_count events: {result['token_count_events_counted']} counted / {result['token_count_events_scanned']} scanned")

    print("")
    print("Totals")
    print(f"  input tokens:            {total['input_tokens']:,}")
    print(f"  cached input tokens:     {total['cached_input_tokens']:,}")
    print(f"  output tokens:           {total['output_tokens']:,}")
    print(f"  reasoning output tokens: {total['reasoning_output_tokens']:,}")
    print(f"  total tokens:            {total['total_tokens']:,}")
    print(f"  estimated cost:          {format_money(float(result['estimated_cost']), currency)}")

    by_model = result.get("by_model") or {}
    if by_model:
        print("")
        print("By model")
        for model, usage in by_model.items():
            print(
                f"  {model}: total={usage['total_tokens']:,}, "
                f"input={usage['input_tokens']:,}, cached={usage['cached_input_tokens']:,}, "
                f"output={usage['output_tokens']:,}, cost={format_money(float(usage['estimated_cost']), currency)}"
            )

    if show_day and result.get("by_day"):
        print("")
        print("By day")
        for day, usage in result["by_day"].items():
            print(f"  {day}: total={usage['total_tokens']:,}, input={usage['input_tokens']:,}, output={usage['output_tokens']:,}")

    if show_session and result.get("by_session"):
        print("")
        print("By session")
        for session, usage in result["by_session"].items():
            print(f"  {session}: total={usage['total_tokens']:,}, input={usage['input_tokens']:,}, output={usage['output_tokens']:,}")

    if result.get("top_files"):
        print("")
        print("Largest files")
        for item in result["top_files"]:
            print(f"  {item['path']}: {item['size_bytes'] / 1024:.2f} KB")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="token_meter.py",
        description="Meter local token usage and estimate cost from configurable per-model prices.",
    )
    parser.add_argument(
        "--pricing",
        default=str(DEFAULT_PRICING_FILE),
        help=f"Pricing JSON path. Default: {DEFAULT_PRICING_FILE}",
    )
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    subparsers = parser.add_subparsers(dest="command", required=True)

    codex = subparsers.add_parser("codex", help="Summarize ~/.codex/sessions token_count events.")
    codex.add_argument("--path", default=str(DEFAULT_CODEX_SESSIONS), help="Codex sessions path or a single JSONL file.")
    codex.add_argument("--since", help="Start date/time, for example 2026-06-01 or 2026-06-01T12:00:00.")
    codex.add_argument("--until", help="End date/time, for example 2026-06-06 or 2026-06-06T23:59:59.")
    codex.add_argument("--model", default="default", help="Fallback model name when a session lacks model metadata.")
    codex.add_argument(
        "--first-event",
        choices=("last", "zero", "total"),
        default="last",
        help="How to count the first token_count event in each file. Default: last.",
    )
    codex.add_argument("--by-day", action="store_true", help="Print daily breakdown.")
    codex.add_argument("--by-session", action="store_true", help="Print per-session breakdown.")

    text = subparsers.add_parser("text", help="Estimate tokens and cost for text, files, or directories.")
    text.add_argument("paths", nargs="*", help="Files or directories to read.")
    text.add_argument("--text", help="Inline text to count.")
    text.add_argument("--stdin", action="store_true", help="Read text from stdin.")
    text.add_argument("--model", default="default", help="Model name for tokenizer/pricing lookup.")
    text.add_argument("--recursive", action="store_true", help="Recursively read directories.")
    text.add_argument("--include", action="append", default=[], help="Directory file glob, e.g. --include '*.py'.")

    ccswitch = subparsers.add_parser(
        "ccswitch",
        help="Estimate configuration token footprint using ccswitch's bytes/4 method.",
    )
    ccswitch.add_argument("--path", default=str(Path.home() / ".claude"), help="Directory to scan. Default: ~/.claude.")
    ccswitch.add_argument("--model", default="default", help="Model name for pricing lookup.")
    ccswitch.add_argument("--top", type=int, default=10, help="Show N largest files. Default: 10.")
    ccswitch.add_argument(
        "--exclude-dir",
        action="append",
        default=[".git"],
        help="Directory name to skip. Default: .git. Can be repeated.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    pricing = load_pricing(Path(args.pricing).expanduser())

    if args.command == "codex":
        result = summarize_codex(args, pricing)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print_usage_table(result, args.by_day, args.by_session)
        return 0

    if args.command == "text":
        result = summarize_text(args, pricing)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print_usage_table(result, False, False)
        return 0

    if args.command == "ccswitch":
        result = summarize_ccswitch(args, pricing)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print_usage_table(result, False, False)
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
