"""Self-check for costs.py: per-turn usage, exact generation pricing, footer.
Run: python3 tests/test_costs.py"""

import json
import os
import stat
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
os.environ["CARETAKER_ENV_FILE"] = os.devnull  # never the real one
from caretaker import bot, costs

tmp = Path(tempfile.mkdtemp())
costs.PROJECTS_DIR = tmp / "projects"
costs.COST_LOG = tmp / "llm-cost.jsonl"
cwd = tmp / "bot"
cwd.mkdir()


def write_transcript(session_id, rows):
    path = costs.transcript_path(session_id, cwd)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    return path


def assistant_row(ts, uid, request_id, input_t, cache_read, output, model="deepseek/x"):
    return {"type": "assistant", "timestamp": ts, "requestId": request_id,
            "message": {"id": uid, "model": model, "usage": {
                "input_tokens": input_t, "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": cache_read, "output_tokens": output}}}


now = datetime.now(timezone.utc)
since = now - timedelta(seconds=1)
ts = (now + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
old = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")

# rows repeat the same message id once per content block: counted once
write_transcript("sid-basic", [
    assistant_row(old, "msg-old", "gen-old", 999, 0, 999),          # before cutoff
    assistant_row(ts, "msg-1", "gen-1", 100, 0, 20),
    assistant_row(ts, "msg-1", "gen-1", 100, 0, 20),                # duplicate block
    assistant_row(ts, "msg-2", "gen-2", 10, 2000, 30),
    {"type": "user", "timestamp": ts, "message": {"role": "user", "content": "hi"}},
])
usage = costs.turn_usage("sid-basic", since, cwd)
assert usage["calls"] == 2, usage
assert (usage["input"], usage["cache_read"], usage["output"]) == (110, 2000, 50), usage
assert usage["models"] == ["deepseek/x"]
assert costs.turn_usage("sid-missing", since, cwd) is None

# exact billed cost per generation; a failed lookup falls back to tokens
billed = {"gen-1": {"cost_usd": 0.0015, "provider": "Modal"},
          "gen-2": {"cost_usd": 0.0007, "provider": "Modal"}}
calls = []


def fake_generation(request_id, token=None):
    calls.append(request_id)
    return billed.get(request_id)


costs.generation_cost = fake_generation
turn = costs.turn_cost("sid-basic", since, cwd)
assert abs(turn["cost_usd"] - 0.0022) < 1e-12, turn
assert turn["estimated"] is False
assert turn["providers"] == ["Modal"]
assert sorted(calls) == ["gen-1", "gen-2"]

# one generation missing -> estimated flag set, tokens priced at fallback rates
del billed["gen-2"]
turn2 = costs.turn_cost("sid-basic", since, cwd)
assert turn2["estimated"] is True
est = 10 * costs.FALLBACK_RATES["prompt"] + 2000 * costs.FALLBACK_RATES["cache_read"] \
    + 30 * costs.FALLBACK_RATES["completion"]
assert abs(turn2["cost_usd"] - (0.0015 + est)) < 1e-12, turn2

# record + cumulative thread total across turns
billed["gen-2"] = {"cost_usd": 0.0007, "provider": "Modal"}
first = costs.record_turn("thread", "C1:1.0", "sid-basic", since, cwd)
assert abs(first["thread_usd"] - 0.0022) < 1e-12
second = costs.record_turn("thread", "C1:1.0", "sid-basic", since, cwd)
assert abs(second["thread_usd"] - 0.0044) < 1e-12
assert abs(costs.thread_total("C1:1.0") - 0.0044) < 1e-12
assert costs.thread_total("other") == 0.0
rows = [json.loads(l) for l in costs.COST_LOG.read_text().splitlines()]
assert rows[0]["calls"] == 2 and rows[0]["kind"] == "thread"

# footer: turn/thread cost, calls, tokens, cache share
text = costs.footer_text(first)
assert text.startswith("0.22¢ · "), text
assert "0.22¢/" not in text, text
assert "95% cached" in text and "in/50 out" in text, text
assert costs.footer_text(second).startswith("0.22¢/0.44¢ · "), costs.footer_text(second)
assert "call" not in text and "call" not in costs.footer_text(second)
assert costs.footer_text({"cost_usd": 0.012, "thread_usd": 0.5, "calls": 1,
                          "input": 10, "cache_read": 0, "cache_write": 0,
                          "output": 5}) == "1.20¢/50.00¢ · 10 in/5 out"
assert costs.fmt_cost(0.00001) == "<0.01¢" and costs.fmt_cost(1.25) == "$1.25"

# block footer: section with escaped mrkdwn + muted context block
blocks = bot.reply_blocks("a < b & c", "0.22¢ turn")
assert blocks[0]["type"] == "section"
assert blocks[0]["text"]["text"] == "a &lt; b &amp; c"
assert blocks[1]["type"] == "context"
assert blocks[1]["elements"][0]["text"] == "0.22¢ turn"

# end to end: handle_message prices the turn, process_head posts blocks
bot.SESSIONS_FILE = tmp / "sessions.json"
bot.QUEUE_FILE = tmp / "queue.json"
bot.EXCHANGE_LOG = tmp / "bot.log"
bot.AGENT_DIR = tmp / "bot2"
bot.AGENT_DIR.mkdir()
stub = tmp / "claude"
stub.write_text('#!/bin/sh\necho \'{"is_error":false,"result":"priced reply","session_id":"sid-cost"}\'\n')
stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
bot.CLAUDE_BIN = str(stub)
costs.PROJECTS_DIR = tmp / "projects2"
costs.COST_LOG = tmp / "llm-cost2.jsonl"
cwd = bot.AGENT_DIR
write_transcript("sid-cost", [assistant_row(ts, "msg-c", "gen-c", 100, 0, 25)])
billed["gen-c"] = {"cost_usd": 0.003, "provider": "Modal"}


class FakeWeb:
    def __init__(self):
        self.calls = []

    def chat_postMessage(self, **kwargs):
        self.calls.append(("post", kwargs))
        return {"ts": "m1"}

    def chat_update(self, **kwargs):
        self.calls.append(("update", kwargs))

    def reactions_add(self, **kwargs):
        pass

    def reactions_remove(self, **kwargs):
        pass


bot.BACKOFF_S = [0, 0]
web = FakeWeb()
bot.enqueue("C9", "9.0", "9.0", "hello")
assert bot.process_head(web)
posts = [c[1] for c in web.calls if c[0] == "post"]
assert len(posts) == 1, posts
assert posts[0]["text"] == "priced reply"
blocks = posts[0]["blocks"]
assert blocks[0]["text"]["text"] == "priced reply"
assert blocks[1]["type"] == "context"
footer = blocks[1]["elements"][0]["text"]
assert footer == "0.30¢ · 100 in/25 out", footer
assert not bot.LAST_TURN_COST
exchange = json.loads(bot.EXCHANGE_LOG.read_text().splitlines()[-1])
assert abs(exchange["cost_usd"] - 0.003) < 1e-9 and exchange["calls"] == 1

print("test_costs OK")
