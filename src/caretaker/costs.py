"""Per-turn LLM spend, exact from OpenRouter's generation endpoint.

Why the generation endpoint and not the model-list price: OpenRouter is a
router, and with ZDR strict every call is pinned to one provider (Modal) whose
rates are ~12x the listing's cheapest endpoint — measured 2026-12-28, the model
page says $0.02/M prompt while the billed `usage` matches $0.25/M prompt,
$1.00/M completion, $0.005/M cache-read exactly across 29 calls. So the billed
number comes per generation, looked up by the `requestId` the CLI writes on
each assistant row (`gen-...`); transcript tokens price a fallback only.

Each session is one Claude Code transcript under
~/.claude/projects/<cwd-slug>/<session-id>.jsonl. Rows repeat a message once
per content block with the SAME message.id, so usage is summed per unique id.
"""

import argparse
import json
import os
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from caretaker.settings import AGENT_DIR, LOGS

PROJECTS_DIR = Path.home() / ".claude" / "projects"
COST_LOG = LOGS / "llm-cost.jsonl"
GEN_URL = "https://openrouter.ai/api/v1/generation?id={}"
GEN_TIMEOUT_S = 8
# fallback only: measured Modal rates for the pinned ZDR provider, $/token
FALLBACK_RATES = {"prompt": 2.5e-7, "completion": 1.0e-6, "cache_read": 5.0e-9}


def _epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    return value.timestamp()


def _parse_ts(stamp):
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def transcript_path(session_id, cwd=AGENT_DIR):
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    return PROJECTS_DIR / slug / f"{session_id}.jsonl"


def turn_usage(session_id, since, cwd=AGENT_DIR):
    """Tokens of every unique API call in the session since `since`."""
    path = transcript_path(session_id, cwd)
    if not path.exists():
        return None
    cutoff = _epoch(since)
    seen = set()
    rows = []
    try:
        fh = path.open()
    except OSError:
        return None
    with fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("type") != "assistant":
                continue
            message = entry.get("message")
            if not isinstance(message, dict) or not message.get("usage"):
                continue
            stamp = _parse_ts(entry.get("timestamp"))
            if stamp is None or stamp.timestamp() < cutoff:
                continue
            uid = message.get("id") or entry.get("requestId") or entry.get("uuid")
            if uid in seen:
                continue
            seen.add(uid)
            usage = message["usage"] or {}
            rows.append({
                "request_id": entry.get("requestId"),
                "model": message.get("model"),
                "input": int(usage.get("input_tokens") or 0),
                "cache_write": int(usage.get("cache_creation_input_tokens") or 0),
                "cache_read": int(usage.get("cache_read_input_tokens") or 0),
                "output": int(usage.get("output_tokens") or 0),
            })
    if not rows:
        return None
    return {
        "calls": len(rows),
        "input": sum(r["input"] for r in rows),
        "cache_write": sum(r["cache_write"] for r in rows),
        "cache_read": sum(r["cache_read"] for r in rows),
        "output": sum(r["output"] for r in rows),
        "models": sorted({r["model"] for r in rows if r["model"]}),
        "rows": rows,
    }


def generation_cost(request_id, token=None):
    """The billed `usage` of one generation, or None if it cannot be read."""
    token = token or os.environ.get("ANTHROPIC_AUTH_TOKEN")
    if not request_id or not request_id.startswith("gen-") or not token:
        return None
    url = GEN_URL.format(urllib.parse.quote(request_id))
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=GEN_TIMEOUT_S) as resp:
            data = json.load(resp).get("data") or {}
        cost = data.get("usage")
        if cost is None:
            return None
        return {"cost_usd": float(cost), "provider": data.get("provider_name")}
    except Exception:
        return None


def _estimate(row):
    return ((row["input"] + row["cache_write"]) * FALLBACK_RATES["prompt"]
            + row["cache_read"] * FALLBACK_RATES["cache_read"]
            + row["output"] * FALLBACK_RATES["completion"])


def turn_cost(session_id, since, cwd=AGENT_DIR):
    usage = turn_usage(session_id, since, cwd)
    if not usage:
        return None
    rows = usage.pop("rows")
    ids = sorted({r["request_id"] for r in rows if r["request_id"]})
    looked = {}
    if ids:
        with ThreadPoolExecutor(max_workers=5) as pool:
            for rid, got in zip(ids, pool.map(generation_cost, ids)):
                if got:
                    looked[rid] = got
    cost = 0.0
    estimated = 0
    providers = set()
    for row in rows:
        got = looked.get(row["request_id"])
        if got is not None:
            cost += got["cost_usd"]
            if got.get("provider"):
                providers.add(got["provider"])
        else:
            cost += _estimate(row)
            estimated += 1
    usage["cost_usd"] = cost
    usage["estimated"] = estimated > 0
    usage["providers"] = sorted(providers)
    return usage


def _read_log():
    if not COST_LOG.exists():
        return []
    out = []
    for line in COST_LOG.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def record(kind, thread, session_id, usage):
    COST_LOG.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "kind": kind,
        "thread": thread,
        "session": session_id,
        "calls": usage.get("calls", 0),
        "input": usage.get("input", 0),
        "cache_write": usage.get("cache_write", 0),
        "cache_read": usage.get("cache_read", 0),
        "output": usage.get("output", 0),
        "cost_usd": round(usage.get("cost_usd") or 0.0, 8),
        "estimated": bool(usage.get("estimated")),
        "providers": usage.get("providers", []),
        "models": usage.get("models", []),
    }
    with COST_LOG.open("a") as fh:
        fh.write(json.dumps(row) + "\n")


def thread_total(thread):
    return sum(r.get("cost_usd") or 0.0 for r in _read_log() if r.get("thread") == thread)


def record_turn(kind, thread, session_id, since, cwd=AGENT_DIR):
    usage = turn_cost(session_id, since, cwd)
    if not usage:
        return None
    record(kind, thread, session_id, usage)
    if thread:
        usage["thread_usd"] = thread_total(thread)
    return usage


def fmt_cost(usd):
    if usd is None:
        return "n/a"
    if usd < 0.00005:
        return "<0.01¢"
    if usd < 1:
        return f"{usd * 100:.2f}¢"
    return f"${usd:.2f}"


def fmt_tokens(count):
    if count >= 1_000_000:
        return f"{count / 1e6:.1f}M"
    if count >= 10_000:
        return f"{count / 1000:.0f}k"
    if count >= 1000:
        return f"{count / 1000:.1f}k"
    return str(count)


def footer_text(usage):
    """One muted line under a reply: turn/thread cost, tokens, cache share."""
    approx = "~" if usage.get("estimated") else ""
    cost = f"{approx}{fmt_cost(usage.get('cost_usd'))}"
    thread = usage.get("thread_usd")
    # a first turn's thread total IS the turn cost — print it once
    if thread is not None and abs(thread - (usage.get("cost_usd") or 0)) > 1e-12:
        cost += f"/{approx}{fmt_cost(thread)}"
    cached = usage.get("cache_read", 0)
    prompt_tokens = usage.get("input", 0) + usage.get("cache_write", 0) + cached
    parts = [
        cost,
        f"{fmt_tokens(prompt_tokens)} in/{fmt_tokens(usage.get('output', 0))} out",
    ]
    if cached and prompt_tokens:
        parts.append(f"{round(100 * cached / prompt_tokens)}% cached")
    return " · ".join(parts)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="caretaker-cost")
    parser.add_argument("--day", help="local date YYYY-MM-DD")
    parser.add_argument("--thread", help="channel:thread_ts")
    parser.add_argument("--recent", type=int, default=0, help="last N turns")
    args = parser.parse_args(argv)
    rows = _read_log()
    if args.day:
        rows = [r for r in rows if (r.get("time") or "").startswith(args.day)]
    if args.thread:
        rows = [r for r in rows if r.get("thread") == args.thread]
    if args.recent:
        rows = rows[-args.recent:]
    if not rows:
        print("no cost rows")
        return
    if not args.day and not args.thread:
        by_day = {}
        for row in rows:
            day = (row.get("time") or "")[:10]
            slot = by_day.setdefault(day, [0, 0.0])
            slot[0] += 1
            slot[1] += row.get("cost_usd") or 0.0
        for day in sorted(by_day):
            turns, cost = by_day[day]
            print(f"{day}  {turns:4d} turns  {fmt_cost(cost):>10}")
    else:
        for row in rows:
            print(f"{row.get('time')}  {row.get('kind', '?'):6}  "
                  f"{(row.get('thread') or '-'):24}  {row.get('calls', 0):3d} calls  "
                  f"{fmt_cost(row.get('cost_usd'))}")
    total = sum(r.get("cost_usd") or 0.0 for r in rows)
    print(f"{len(rows)} turns  total {fmt_cost(total)}")
