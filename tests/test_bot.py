"""Self-check for bot.py + dream.py + app.py. Run: uv run tests/test_bot.py
(stdlib only — python3 tests/test_bot.py works too)."""

import json
import os
import stat
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import app, bot, dream

tmp = Path(tempfile.mkdtemp())
bot.SESSIONS_FILE = tmp / "sessions.json"
bot.QUEUE_FILE = tmp / "queue.json"
bot.AGENT_DIR = tmp / "agent"
bot.MEMORY_FILE = bot.AGENT_DIR / "MEMORY.md"
bot.EXCHANGE_LOG = tmp / "bot.log"
bot.AGENT_DIR.mkdir()

arg_log = tmp / "args.log"
fail_log = tmp / "fails.log"
fail_log.touch()
os.environ["ARGLOG"] = str(arg_log)
os.environ["FAILLOG"] = str(fail_log)
stub = tmp / "claude"
stub.write_text("""#!/bin/sh
echo "pwd=$(pwd) thread=$SLACK_THREAD $@" >> "$ARGLOG"
case "$@" in
  *alwaysfail*)
    echo boom >&2; exit 1 ;;
  *failtwice*)
    n=$(wc -l < "$FAILLOG")
    if [ "$n" -lt 2 ]; then echo x >> "$FAILLOG"; echo boom >&2; exit 1; fi
    echo '{"is_error":false,"result":"third time lucky","session_id":"sid-9"}' ;;
  *silentplease*)
    echo '{"is_error":false,"result":"NO_REPLY","session_id":"sid-s"}' ;;
  *reactplease*)
    echo '{"is_error":false,"result":"REACT: joy","session_id":"sid-r"}' ;;
  *"--resume stale-sid"*)
    echo '{"is_error":true,"result":"No conversation found with session ID","session_id":"none"}' ;;
  *"--resume "*)
    echo '{"is_error":false,"result":"resumed reply","session_id":"sid-2"}' ;;
  *)
    echo '{"is_error":false,"result":"fresh reply","session_id":"sid-1"}' ;;
esac
""")
stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
bot.CLAUDE_BIN = str(stub)


class FakeWeb:
    """Records chat_postMessage / reactions_add / reactions_remove calls."""

    def __init__(self):
        self.calls = []

    def chat_postMessage(self, **kwargs):
        self.calls.append(("post", kwargs))
        return {"ts": "1.0"}

    def reactions_add(self, **kwargs):
        self.calls.append(("react", kwargs))

    def reactions_remove(self, **kwargs):
        self.calls.append(("unreact", kwargs))


def last_args():
    return arg_log.read_text().splitlines()[-1]


# --- split_message ---
assert bot.split_message("short") == ["short"]
long_text = "\n".join(f"line {i} " + "x" * 80 for i in range(100))
chunks = bot.split_message(long_text, limit=1000)
assert len(chunks) > 1
assert all(len(c) <= 1000 for c in chunks)
assert "".join(chunks).replace("\n", "") == long_text.replace("\n", "")

# --- strip_mention ---
assert bot.strip_mention("<@U123> how are things?", "U123") == "how are things?"

# --- handle_message: fresh thread creates a session, runs in the agent home ---
reply = bot.handle_message("C1", "111.0", "hello")
assert reply == "fresh reply"
assert "--resume" not in last_args()
assert last_args().startswith(f"pwd={bot.AGENT_DIR.resolve()} thread=C1:111.0 ")
assert json.loads(bot.SESSIONS_FILE.read_text())["C1:111.0"] == "sid-1"

# --- handle_message: same thread resumes, stores the returned session id ---
reply = bot.handle_message("C1", "111.0", "and now?")
assert reply == "resumed reply"
assert "--resume sid-1" in last_args()
assert json.loads(bot.SESSIONS_FILE.read_text())["C1:111.0"] == "sid-2"

# --- handle_message: stale session id falls back to a fresh session ---
bot.save_sessions({"C2:222.0": "stale-sid"})
reply = bot.handle_message("C2", "222.0", "hi")
assert reply == "fresh reply"
assert json.loads(bot.SESSIONS_FILE.read_text())["C2:222.0"] == "sid-1"

# --- exchange log written as json lines ---
lines = [json.loads(l) for l in bot.EXCHANGE_LOG.read_text().splitlines()]
assert lines[0]["thread"] == "C1:111.0" and lines[0]["user"] == "hello"
assert lines[0]["reply"] == "fresh reply"

# --- handle_message: empty text (mention-only / attachment-only) is substituted ---
reply = bot.handle_message("C1", "334.0", "")
assert reply == "fresh reply"
assert last_args().endswith("<empty message>")

# --- memory file appended as system prompt when present ---
bot.MEMORY_FILE.write_text("prefer km over miles")
bot.handle_message("C1", "333.0", "units?")
assert "--append-system-prompt prefer km over miles" in last_args()

# --- should_handle ---
sessions = {"C1:111.0": "sid-2"}
mention = {"type": "app_mention", "channel": "C1", "ts": "444.0", "user": "U9", "text": "<@UBOT> hi"}
assert bot.should_handle(mention, "UBOT", sessions)
own = {"type": "message", "channel": "C1", "ts": "445.0", "user": "UBOT", "text": "me"}
assert not bot.should_handle(own, "UBOT", sessions)
botmsg = {"type": "message", "channel": "C1", "ts": "446.0", "bot_id": "B1", "text": "x"}
assert not bot.should_handle(botmsg, "UBOT", sessions)
edited = {"type": "message", "subtype": "message_changed", "channel": "C1", "ts": "447.0", "user": "U9"}
assert not bot.should_handle(edited, "UBOT", sessions)
dm = {"type": "message", "channel_type": "im", "channel": "D1", "ts": "448.0", "user": "U9", "text": "hi"}
assert bot.should_handle(dm, "UBOT", sessions)
dm_mention = {"type": "message", "channel_type": "im", "channel": "D1", "ts": "449.0", "user": "U9",
              "text": "<@UBOT> hi"}
assert bot.should_handle(dm_mention, "UBOT", sessions)  # app_mention never fires in DMs
in_thread = {"type": "message", "channel": "C1", "ts": "450.0", "thread_ts": "111.0", "user": "U9", "text": "more"}
assert bot.should_handle(in_thread, "UBOT", sessions)
untracked = {"type": "message", "channel": "C1", "ts": "451.0", "user": "U9", "text": "chatter"}
assert not bot.should_handle(untracked, "UBOT", sessions)
# a channel mention also arrives as a message event -> the message copy is skipped
mention_in_thread = {"type": "message", "channel": "C1", "ts": "452.0", "thread_ts": "111.0",
                     "user": "U9", "text": "<@UBOT> again"}
assert not bot.should_handle(mention_in_thread, "UBOT", sessions)

# --- should_handle: file_share subtype (uploads) is handled, other subtypes stay out ---
file_dm = {"type": "message", "subtype": "file_share", "channel_type": "im", "channel": "D1",
           "ts": "452.5", "user": "U9", "text": "look"}
assert bot.should_handle(file_dm, "UBOT", sessions)
file_in_thread = {"type": "message", "subtype": "file_share", "channel": "C1", "ts": "453.0",
                  "thread_ts": "111.0", "user": "U9", "text": ""}
assert bot.should_handle(file_in_thread, "UBOT", sessions)

# --- register_thread: bot-started threads (dream posts) continue without a mention ---
bot.register_thread("C8", "950.0")
sessions = bot.load_sessions()
plain_reply = {"type": "message", "channel": "C8", "ts": "951.0", "thread_ts": "950.0",
               "user": "U9", "text": "fixed?"}
assert bot.should_handle(plain_reply, "UBOT", sessions)
reply = bot.handle_message("C8", "950.0", "fixed?")
assert reply == "fresh reply"  # registered but sessionless -> fresh session
assert json.loads(bot.SESSIONS_FILE.read_text())["C8:950.0"] == "sid-1"
bot.register_thread("C8", "950.0")  # re-register never clobbers a live session
assert json.loads(bot.SESSIONS_FILE.read_text())["C8:950.0"] == "sid-1"

# --- queue: enqueue persists to disk (survives a restart) ---
bot.BACKOFF_S = [0, 0]
web = FakeWeb()
assert not bot.process_head(web)  # empty queue
bot.enqueue("C3", "600.0", "600.0", "hello queue")
assert json.loads(bot.QUEUE_FILE.read_text())[0]["text"] == "hello queue"

# --- queue: success posts the reply in-thread and removes the eyes reaction ---
assert bot.process_head(web)
posts = [c for c in web.calls if c[0] == "post"]
assert posts[0][1] == {"channel": "C3", "thread_ts": "600.0", "text": "fresh reply"}
unreacts = [c for c in web.calls if c[0] == "unreact"]
assert unreacts[0][1] == {"channel": "C3", "name": "eyes", "timestamp": "600.0"}
assert json.loads(bot.QUEUE_FILE.read_text()) == []

# --- queue: transient failures are retried until success ---
web = FakeWeb()
bot.enqueue("C4", "700.0", "700.0", "failtwice please")
assert bot.process_head(web)
assert web.calls[0][1]["text"] == "third time lucky"
assert json.loads(bot.SESSIONS_FILE.read_text())["C4:700.0"] == "sid-9"

# --- queue: permanent failure exhausts backoff, reports in-thread, drops item ---
web = FakeWeb()
bot.enqueue("C5", "800.0", "800.0", "alwaysfail")
assert bot.process_head(web)
assert "Giving up after 3 attempts" in web.calls[0][1]["text"]
assert web.calls[-1][0] == "unreact"
assert json.loads(bot.QUEUE_FILE.read_text()) == []

# --- post_destination: SLACK_THREAD env routes posts into the session's thread ---
assert bot.post_destination({"SLACK_THREAD": "C1:111.0"}) == ("C1", "111.0")
assert bot.post_destination({"SLACK_CHANNEL": "C9"}) == ("C9", None)

# --- parse_reply: silence and reaction sentinels ---
assert bot.parse_reply("NO_REPLY") == ([], None)
assert bot.parse_reply("  NO_REPLY\n") == ([], None)
assert bot.parse_reply("REACT: joy") == (["joy"], None)
assert bot.parse_reply("REACT: :eyes:, muscle\nand a comment") == (["eyes", "muscle"], "and a comment")
assert bot.parse_reply("plain answer") == ([], "plain answer")
assert bot.parse_reply("NO_REPLY is what I would say") == ([], "NO_REPLY is what I would say")

# --- queue: NO_REPLY posts nothing, still clears the eyes ack ---
web = FakeWeb()
bot.enqueue("C6", "900.0", "900.0", "silentplease")
assert bot.process_head(web)
assert [c[0] for c in web.calls] == ["unreact"]
assert json.loads(bot.QUEUE_FILE.read_text()) == []

# --- queue: REACT adds a real reaction to the triggering message, no post ---
web = FakeWeb()
bot.enqueue("C7", "910.0", "910.0", "reactplease")
assert bot.process_head(web)
assert ("react", {"channel": "C7", "name": "joy", "timestamp": "910.0"}) in web.calls
assert not [c for c in web.calls if c[0] == "post"]

# --- queue: attachments are downloaded and passed to the session as local paths ---
os.environ.setdefault("SLACK_BOT_TOKEN", "test-token")
bot.FILES_DIR = tmp / "files"
source = tmp / "shot.png"
source.write_bytes(b"png-bytes")
web = FakeWeb()
bot.enqueue("C9", "960.0", "960.0", "look at this",
            [{"id": "F1", "name": "shot.png", "url": source.as_uri()}])
assert bot.process_head(web)
assert (bot.FILES_DIR / "960.0-F1-shot.png").read_bytes() == b"png-bytes"
assert "[attachment: " in last_args() and "960.0-F1-shot.png" in last_args()
assert web.calls[0][1]["text"] == "fresh reply"

# --- attachments: two pasted screenshots share the name "image.png" and must not
# collide — one path per upload, both actually downloaded ---
one, two = tmp / "one.png", tmp / "two.png"
one.write_bytes(b"first"), two.write_bytes(b"second")
paths = bot.fetch_attachments(
    [{"id": "Fa", "name": "image.png", "url": one.as_uri()},
     {"id": "Fb", "name": "image.png", "url": two.as_uri()}], "962.0")
assert len(set(paths)) == 2, paths
assert [p.read_bytes() for p in paths] == [b"first", b"second"]

# --- attachment fetch: HTML response (missing files:read scope) raises, saves nothing ---
page = tmp / "login.html"
page.write_text("<html>sign in to Slack</html>")
try:
    bot.fetch_attachments([{"name": "shot.png", "url": page.as_uri()}], "961.0")
    raise AssertionError("expected RuntimeError on HTML response")
except RuntimeError as error:
    assert "files:read" in str(error)
assert not (bot.FILES_DIR / "961.0-shot.png").exists()

# --- harness apply script: right systemctl verbs, flags consumed ---
harness = tmp / "harness"
harness.mkdir()
for flag in ["restart-bot", "restart-bogus"]:
    (harness / flag).touch()
apply_script = Path(__file__).resolve().parent.parent / "ops" / "caretaker-harness-apply"
result = subprocess.run(["sh", str(apply_script)], capture_output=True, text=True,
                        env={**os.environ, "HARNESS_DIR": str(harness),
                             "SYSTEMCTL": "echo", "DELAY_S": "0"})
assert result.returncode == 0, result.stderr
assert "try-restart caretaker-bot.service" in result.stdout
assert "unknown flag: restart-bogus" in result.stdout
assert list(harness.iterdir()) == []

# --- dream prompt: Sunday forces the weekly report, other days decide ---
sunday = dream.build_prompt(date(2026, 8, 23))
assert "2026-08-23" in sunday and "Sunday" in sunday
assert "MANDATORY WEEKLY REPORT" in sunday
assert "reports/2026-08-23.md" in sunday
monday = dream.build_prompt(date(2026, 8, 24))
assert "MANDATORY" not in monday and "only if genuinely notable" in monday
assert "Commit and push" in monday  # self-adjustments are persisted every run

# --- placeholder app: records a row per run ---
app.DB = tmp / "app.db"
app.main()
app.main()
import sqlite3
rows = sqlite3.connect(app.DB).execute("SELECT time, bytes FROM disk_free").fetchall()
assert len(rows) == 2 and all(r[1] > 0 for r in rows)

print("ok")
