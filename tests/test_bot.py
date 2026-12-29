"""Self-check for bot.py + dream.py, stdlib only. Run: python3 tests/test_bot.py"""

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
os.environ["CARETAKER_ENV_FILE"] = os.devnull  # never the real one
from caretaker import bot, costs, dream, settings, transcribe

tmp = Path(tempfile.mkdtemp())
bot.SESSIONS_FILE = tmp / "sessions.json"
bot.QUEUE_FILE = tmp / "queue.json"
bot.AGENT_DIR = tmp / "bot"
bot.MEMORY_FILE = bot.AGENT_DIR / "MEMORY.md"
bot.EXCHANGE_LOG = tmp / "bot.log"
bot.POST_LOG = tmp / "posts.jsonl"
costs.PROJECTS_DIR = tmp / "projects"
costs.COST_LOG = tmp / "llm-cost.jsonl"
bot.AGENT_DIR.mkdir()

arg_log = tmp / "args.log"
fail_log = tmp / "fails.log"
fail_log.touch()
os.environ["ARGLOG"] = str(arg_log)
os.environ["FAILLOG"] = str(fail_log)
stub = tmp / "claude"
stub.write_text("""#!/bin/sh
flat=$(echo "pwd=$(pwd) thread=$SLACK_THREAD $@" | tr '\\n' ' ')
echo "${flat% }" >> "$ARGLOG"  # one line per run
case "$@" in
  *alwaysfail*)
    echo boom >&2; exit 1 ;;
  *failtwice*)
    n=$(wc -l < "$FAILLOG")
    if [ "$n" -lt 2 ]; then echo x >> "$FAILLOG"; echo boom >&2; exit 1; fi
    echo '{"is_error":false,"result":"third time lucky","session_id":"sid-9"}' ;;
  *slowplease*)
    # long enough to be interrupted; the trap needs gaps between commands to fire
    trap 'exit 143' TERM
    i=0; while [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done
    echo '{"is_error":false,"result":"too late","session_id":"sid-slow"}' ;;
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
    """Records chat_postMessage / chat_update / reactions / removals."""

    def __init__(self):
        self.calls = []
        self.posted = 0

    def chat_postMessage(self, **kwargs):
        self.posted += 1
        self.calls.append(("post", kwargs))
        return {"ts": f"msg-{self.posted}"}

    def chat_update(self, **kwargs):
        self.calls.append(("update", kwargs))
        return {"ts": kwargs["ts"]}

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
assert bot.strip_mention("<@U123> what broke?", "U123") == "what broke?"

# --- handle_message: fresh thread creates a session, runs in the bot home ---
reply = bot.handle_message("C1", "111.0", "hello")
assert reply == "fresh reply"
assert "--resume" not in last_args()
assert last_args().startswith(f"pwd={bot.AGENT_DIR.resolve()} thread=C1:111.0 ")
assert json.loads(bot.SESSIONS_FILE.read_text())["C1:111.0"] == "sid-1"

# --- handle_message: same thread resumes, stores the returned session id ---
reply = bot.handle_message("C1", "111.0", "and then?")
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
bot.MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
bot.MEMORY_FILE.write_text("prefer km over miles")
bot.handle_message("C1", "333.0", "units?")
assert bot.system_prompt().startswith(bot.INSTRUCTIONS_FILE.read_text())
assert bot.system_prompt().endswith("prefer km over miles")
assert "prefer km over miles --session-id" in last_args()

# --- should_handle ---
mention = {"type": "app_mention", "channel": "C1", "ts": "444.0", "user": "U9", "text": "<@UBOT> hi"}
assert bot.should_handle(mention, "UBOT")
own = {"type": "message", "channel": "C1", "ts": "445.0", "user": "UBOT", "text": "me"}
assert not bot.should_handle(own, "UBOT")
botmsg = {"type": "message", "channel": "C1", "ts": "446.0", "bot_id": "B1", "text": "x"}
assert not bot.should_handle(botmsg, "UBOT")
edited = {"type": "message", "subtype": "message_changed", "channel": "C1", "ts": "447.0", "user": "U9"}
assert not bot.should_handle(edited, "UBOT")
dm = {"type": "message", "channel_type": "im", "channel": "D1", "ts": "448.0", "user": "U9", "text": "hi"}
assert bot.should_handle(dm, "UBOT")
dm_mention = {"type": "message", "channel_type": "im", "channel": "D1", "ts": "449.0", "user": "U9",
              "text": "<@UBOT> hi"}
assert bot.should_handle(dm_mention, "UBOT")  # app_mention never fires in DMs
in_thread = {"type": "message", "channel": "C1", "ts": "450.0", "thread_ts": "111.0", "user": "U9", "text": "more"}
assert bot.should_handle(in_thread, "UBOT")
untracked = {"type": "message", "channel": "C1", "ts": "451.0", "user": "U9", "text": "chatter"}
assert bot.should_handle(untracked, "UBOT")  # a plain channel message counts as addressed
# a channel mention also arrives as a message event -> the message copy is skipped
mention_in_thread = {"type": "message", "channel": "C1", "ts": "452.0", "thread_ts": "111.0",
                     "user": "U9", "text": "<@UBOT> again"}
assert not bot.should_handle(mention_in_thread, "UBOT")

# --- should_handle: file_share subtype (uploads) is handled, other subtypes stay out ---
file_dm = {"type": "message", "subtype": "file_share", "channel_type": "im", "channel": "D1",
           "ts": "452.5", "user": "U9", "text": "look"}
assert bot.should_handle(file_dm, "UBOT")
file_in_thread = {"type": "message", "subtype": "file_share", "channel": "C1", "ts": "453.0",
                  "thread_ts": "111.0", "user": "U9", "text": ""}
assert bot.should_handle(file_in_thread, "UBOT")

# --- bot-started threads (dream posts) continue on a plain reply, no session needed ---
plain_reply = {"type": "message", "channel": "C8", "ts": "951.0", "thread_ts": "950.0",
               "user": "U9", "text": "fixed?"}
assert bot.should_handle(plain_reply, "UBOT")
reply = bot.handle_message("C8", "950.0", "fixed?")
assert reply == "fresh reply"  # unknown thread -> fresh session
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

# --- a newer message in the same thread cuts the running turn short ---
# The interrupted prompt stays in the session transcript, so the next turn
# resumes that same session and answers both. Nothing is posted for the one that
# was cut off, and it leaves the queue without spending a retry.
web = FakeWeb()
bot.enqueue("C5", "800.0", "800.0", "slowplease")
fresh_id = None


def newer_message():
    time.sleep(1.0)
    bot.enqueue("C5", "800.0", "801.0", "actually never mind")


racer = threading.Thread(target=newer_message)
racer.start()
assert bot.process_head(web)
racer.join()
assert [c for c in web.calls if c[0] == "post"] == [], web.calls
assert [c[1]["timestamp"] for c in web.calls if c[0] == "unreact"] == ["800.0"]
assert [q["ts"] for q in json.loads(bot.QUEUE_FILE.read_text())] == ["801.0"]
# the id was chosen BEFORE the run, which is the only reason it is resumable
cut_id = json.loads(bot.SESSIONS_FILE.read_text())["C5:800.0"]
uuid.UUID(cut_id)
assert f"--session-id {cut_id}" in arg_log.read_text()
assert bot.SUPERSEDED_TEXT["C5:800.0"] == ["slowplease"]
# ...and the newer message resumes exactly that session
assert bot.process_head(web)
assert f"--resume {cut_id}" in arg_log.read_text()
assert [c[1]["text"] for c in web.calls if c[0] == "post"] == ["resumed reply"]
assert bot.SUPERSEDED_TEXT == {}

# nothing running: superseding is a no-op, never an exception
assert bot.supersede("C5:800.0") is False

# if the cut-off session cannot be resumed after all, the prompt it took with it
# is replayed into the fresh one rather than lost
bot.save_sessions({"C7:770.0": "stale-sid"})
bot.SUPERSEDED_TEXT["C7:770.0"] = ["the cut-off question"]
assert bot.handle_message("C7", "770.0", "and now this") == "fresh reply"
assert "the cut-off question" in arg_log.read_text()
assert bot.SUPERSEDED_TEXT == {}

# --- queue: transient failures are retried until success ---
web = FakeWeb()
bot.enqueue("C4", "700.0", "700.0", "failtwice please")
assert bot.process_head(web)
assert [c[1]["text"] for c in web.calls if c[0] == "post"][-1] == "third time lucky"
assert json.loads(bot.SESSIONS_FILE.read_text())["C4:700.0"] == "sid-9"

# --- queue: one error notice, edited by every retry, closed on recovery ---
fail_log.write_text("")
web = FakeWeb()
bot.enqueue("C4", "701.0", "701.0", "failtwice please")
assert bot.process_head(web)
posts = [c[1] for c in web.calls if c[0] == "post"]
updates = [c[1] for c in web.calls if c[0] == "update"]
assert len(posts) == 2, posts  # the notice, then the eventual answer
assert "claude error" in posts[0]["text"] and "attempt 1: claude exited 1: boom" in posts[0]["text"]
assert posts[1]["text"] == "third time lucky"
assert len(updates) == 2, updates  # second failure, then the recovery
assert all(u["ts"] == "msg-1" for u in updates)  # always the same message
assert "attempt 2:" in updates[0]["text"] and "attempt 1:" in updates[0]["text"]
assert "*recovered* on attempt 3" in updates[-1]["text"]
assert "attempt 1:" in updates[-1]["text"] and "attempt 2:" in updates[-1]["text"]

# --- queue: permanent failure exhausts backoff, reports in-thread, drops item ---
web = FakeWeb()
bot.enqueue("C5", "800.0", "800.0", "alwaysfail")
assert bot.process_head(web)
posts = [c[1]["text"] for c in web.calls if c[0] == "post"]
updates = [c[1]["text"] for c in web.calls if c[0] == "update"]
assert "claude error" in posts[0]  # first failure reported immediately
assert "Giving up after 3 attempts" in posts[-1]
assert len(posts) == 2, posts  # every retry edited the notice instead of posting
assert "*gave up* after 3 attempts" in updates[-1]
assert all(f"attempt {n}:" in updates[-1] for n in (1, 2, 3))
assert web.calls[-1][0] == "unreact"
assert json.loads(bot.QUEUE_FILE.read_text()) == []

# --- a failed Slack post is retried without re-running claude ---
class FlakyWeb(FakeWeb):
    def __init__(self, failures):
        super().__init__()
        self.failures = failures

    def chat_postMessage(self, **kwargs):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("slack down")
        return super().chat_postMessage(**kwargs)

runs = len(arg_log.read_text().splitlines())
web, slept = FlakyWeb(2), []
bot.enqueue("CF", "990.0", "990.0", "hello flaky")
assert bot.process_head(web, sleep=slept.append)
assert [c[1]["text"] for c in web.calls if c[0] == "post"] == ["fresh reply"]
assert slept == bot.POST_RETRY_S[:2]
assert len(arg_log.read_text().splitlines()) == runs + 1
# Slack never comes back: the item is dropped, the worker is not
bot.enqueue("CF", "991.0", "991.0", "hello dead slack")
assert bot.process_head(FlakyWeb(99), sleep=lambda s: None)
assert json.loads(bot.QUEUE_FILE.read_text()) == []

# --- the notice survives a restart: attempts and the message id ride the queue file ---
fail_log.write_text("")
web = FakeWeb()
bot.enqueue("C4", "703.0", "703.0", "failtwice please")
saved = json.loads(bot.QUEUE_FILE.read_text())
saved[0].update(attempts=1, error_ts="msg-old", error_lines=["09:00:00  attempt 1: earlier boom"])
bot.save_queue(saved)
assert bot.process_head(web)
updates = [c[1] for c in web.calls if c[0] == "update"]
assert not [c for c in web.calls if c[0] == "post" and "claude error" in c[1]["text"]]
assert updates[0]["ts"] == "msg-old" and "earlier boom" in updates[0]["text"]

# --- queue: a Slack outage while reporting the failure must not end the retry ---
class DeafWeb(FakeWeb):
    def chat_postMessage(self, **kwargs):
        if "claude error" in kwargs["text"]:
            raise RuntimeError("slack down")
        return super().chat_postMessage(**kwargs)

fail_log.write_text("")
web = DeafWeb()
bot.enqueue("C4", "702.0", "702.0", "failtwice please")
assert bot.process_head(web)
posts = [c[1]["text"] for c in web.calls if c[0] == "post"]
# the notice never landed, so nothing was edited; the recovery still gets posted,
# which is the only word on why the answer was late
assert not [c for c in web.calls if c[0] == "update"]
assert len(posts) == 2 and "*recovered* on attempt 3" in posts[0]
assert posts[1] == "third time lucky"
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

# --- attachments without an id (older queue items) still get distinct paths ---
paths = bot.fetch_attachments(
    [{"name": "image.png", "url": one.as_uri()},
     {"name": "image.png", "url": two.as_uri()}], "963.0")
assert len(set(paths)) == 2, paths
assert [p.read_bytes() for p in paths] == [b"first", b"second"]

# --- audio attachments are transcribed into the prompt, not just linked ---
assert transcribe.is_audio("a/b/voice.m4a") and transcribe.is_audio("V.WAV")
assert not transcribe.is_audio("shot.png") and not transcribe.is_audio("notes")

# --- the ephemeral env pins av: 19.0.1 dropped the kwarg faster-whisper passes ---
real_run = transcribe.subprocess.run
seen = []
def fake_run(argv, **kw):
    seen.append(argv)
    return type("R", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()
transcribe.subprocess.run = fake_run
assert transcribe.transcribe("x.m4a") == "ok"
transcribe.subprocess.run = real_run
assert "faster-whisper" in seen[0] and transcribe.AV_PIN in seen[0], seen[0]
assert transcribe.AV_PIN.startswith("av<"), transcribe.AV_PIN

voice = tmp / "voice.m4a"
voice.write_bytes(b"audio-bytes")
transcribe.transcribe = lambda path: "please reply bonk"
web = FakeWeb()
bot.enqueue("C9", "970.0", "970.0", "",
                  [{"id": "F2", "name": "voice.m4a", "url": voice.as_uri()}])
assert bot.process_head(web)
assert "[transcript of 970.0-F2-voice.m4a: please reply bonk]" in last_args()
assert "970.0-F2-voice.m4a" in last_args()  # the file itself is still offered

# --- a failing transcription degrades to a note, it must not retry the message ---
def boom(path):
    raise RuntimeError("no model")
transcribe.transcribe = boom
web = FakeWeb()
bot.enqueue("C9", "971.0", "971.0", "",
                  [{"id": "F3", "name": "voice.m4a", "url": voice.as_uri()}])
assert bot.process_head(web)
assert "[transcript of 971.0-F3-voice.m4a unavailable: no model]" in last_args()
assert web.calls[0][1]["text"] == "fresh reply"

# --- attachment fetch: HTML response (missing files:read scope) raises, saves nothing ---
page = tmp / "login.html"
page.write_text("<html>sign in to Slack</html>")
try:
    bot.fetch_attachments([{"name": "shot.png", "url": page.as_uri()}], "961.0")
    raise AssertionError("expected RuntimeError on HTML response")
except RuntimeError as error:
    assert "files:read" in str(error)
assert not (bot.FILES_DIR / "961.0-shot.png").exists()

# --- post_text: the dry-run lock writes to a file and never reaches Slack ---
post_file = tmp / "would-post.txt"
bot.post_text("hello", environ={"POST_DRY_RUN": str(post_file)})
bot.post_text("again", environ={"POST_DRY_RUN": str(post_file)})
assert post_file.read_text().count("end of post") == 2, post_file.read_text()
assert "hello" in post_file.read_text()

# --- a passing error keeps the thread's session; a second failure starts fresh ---
def transcript(session_id):
    path = costs.transcript_path(session_id, bot.AGENT_DIR)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


bot.save_sessions({"CR:1.0": "stale-sid"})
transcript("stale-sid")  # the session exists, so the error is taken as passing
try:
    bot.handle_message("CR", "1.0", "hi")
    raise AssertionError("expected the first failure to go back to the queue")
except RuntimeError:
    pass
assert bot.load_sessions()["CR:1.0"] == "stale-sid"
assert bot.handle_message("CR", "1.0", "hi", attempts=1) == "fresh reply"
bot.save_sessions({"CR:2.0": "stale-sid"})  # and through the queue
bot.enqueue("CR", "2.0", "2.0", "hi")
web = FakeWeb()
assert bot.process_head(web)
assert [c[1]["text"] for c in web.calls if c[0] == "post"][-1] == "fresh reply"

# --- session_env: gaps are filled from the env file, what is set wins ---
settings.ENV_FILE = tmp / "bot.env"
settings.ENV_FILE.write_text(
    "ANTHROPIC_MODEL=from-file\nANTHROPIC_BASE_URL='https://x'\nUNRELATED_THING=1\n")
kept = dict(os.environ)
os.environ["ANTHROPIC_MODEL"] = "from-env"
os.environ.pop("ANTHROPIC_BASE_URL", None)
env = settings.session_env()
assert (env["ANTHROPIC_MODEL"], env["ANTHROPIC_BASE_URL"]) == ("from-env", "https://x")
assert "UNRELATED_THING" not in env
os.environ.clear()
os.environ.update(kept)

# --- settings come from the environment ---
out = subprocess.run(
    [sys.executable, "-c", "from caretaker import bot; "
     "print(bot.QUEUE_FILE, bot.MEMORY_FILE, bot.CLAUDE_TIMEOUT_S)"],
    capture_output=True, text=True, check=True,
    env={**os.environ, "PYTHONPATH": sys.path[0], "CARETAKER_ROOT": "/srv/app",
         "AGENT_DIR": "bot", "CLAUDE_TIMEOUT_S": "1800"}).stdout.split()
assert out == ["/srv/app/data/queue.json", "/srv/app/bot/MEMORY.md", "1800"], out

# --- readiness: systemd is told once, and sessions do not inherit the socket ---
with tempfile.TemporaryDirectory(dir="/tmp") as short:  # unix socket paths must be short
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
        listener.bind(f"{short}/n")
        environ = {"NOTIFY_SOCKET": f"{short}/n"}
        bot.notify_ready(environ)
        assert listener.recv(64) == b"READY=1" and environ == {}
bot.notify_ready({})  # not under systemd: a no-op

# --- a post leaves the trace a dream run checks before retrying ---
sent = []


class FakeClient:
    def __init__(self, token):
        pass

    def chat_postMessage(self, **kwargs):
        sent.append(kwargs)
        return {"ts": "1.0"}


sys.modules["slack_sdk"] = type(sys)("slack_sdk")
sys.modules["slack_sdk.web"] = type(sys)("slack_sdk.web")
sys.modules["slack_sdk.web"].WebClient = FakeClient
bot.post_text("hello", environ={"SLACK_BOT_TOKEN": "t", "SLACK_THREAD": "C1:5.0"})
assert (sent[0]["channel"], sent[0]["thread_ts"]) == ("C1", "5.0")
assert "hello" not in bot.POST_LOG.read_text() and '"C1"' in bot.POST_LOG.read_text()

template = Path(__file__).resolve().parent.parent / "template"
dream.PROMPT_FILE = template / "agent" / "dream.md"
dream.DREAM_LOG_DIR = tmp / "dream"

# --- a failed dream run says so in Slack, and still fails the unit ---
sent.clear()
real_retry = dream.run_with_retry
dream.run_with_retry = lambda *a: (_ for _ in ()).throw(RuntimeError("claude exited 1: oom"))
os.environ.update(SLACK_CHANNEL="C1", SLACK_BOT_TOKEN="t")
os.environ.pop("SLACK_THREAD", None)
try:
    dream.main()
    raise AssertionError("expected the failure to propagate to systemd")
except RuntimeError as error:
    assert "oom" in str(error)
assert "dream run failed" in sent[0]["text"] and "oom" in sent[0]["text"]
dream.run_with_retry = real_retry


def leave_post():
    with bot.POST_LOG.open("a") as log:
        log.write("{}\n")


# --- dream prompt: Sunday forces the weekly report, other days decide ---
sunday = dream.build_prompt(date(2026, 8, 23))
assert "2026-08-23" in sunday and "Sunday" in sunday
assert "MANDATORY WEEKLY REPORT" in sunday
assert "reports/2026-08-23.md" in sunday
monday = dream.build_prompt(date(2026, 8, 24))
assert "MANDATORY" not in monday and "only if genuinely notable" in monday
assert "Commit and push" in monday  # self-adjustments are persisted every run

# --- dream run: a fast failure is retried ---
fail_log.write_text("")  # fresh: the stub fails the first two calls
slept = []
assert dream.run_with_retry("failtwice please", sleep=slept.append) == ("third time lucky", "sid-9")
assert slept == [dream.RETRY_DELAY_S, dream.RETRY_DELAY_S]

# --- dream run: fast failures exhaust the attempt budget and then raise ---
before = arg_log.read_text().count("\n")
try:
    dream.run_with_retry("alwaysfail", sleep=lambda s: None)
    raise AssertionError("expected RuntimeError once attempts are exhausted")
except RuntimeError as error:
    assert "claude exited 1" in str(error)
assert arg_log.read_text().count("\n") - before == dream.ATTEMPTS

# --- dream run: a LATE failure that already posted is never retried (no double post) ---
today = date(2026, 11, 12)
real_run, real_fast = bot.run_claude, dream.FAST_FAIL_S
dream.FAST_FAIL_S = -1  # every failure counts as late, so only the trace check decides

calls = []
def fail_after_posting(prompt, timeout_s=None):
    calls.append(prompt)
    leave_post()  # what caretaker-post leaves behind
    raise RuntimeError("died late, after posting to Slack")
bot.run_claude = fail_after_posting
try:
    dream.run_with_retry("whatever", today, sleep=lambda s: None)
    raise AssertionError("expected the posted-then-died failure to propagate")
except RuntimeError as error:
    assert "died late" in str(error)
assert len(calls) == 1, calls

# --- dream run: a late failure that left NO trace IS retried ---
quiet = []
def fail_leaving_nothing(prompt, timeout_s=None):
    quiet.append(prompt)
    if len(quiet) < 3:
        raise RuntimeError("died late having only edited MEMORY.md")
    return "recovered", "sid-late"
bot.run_claude = fail_leaving_nothing
slept = []
assert dream.run_with_retry("whatever", today, sleep=slept.append) == ("recovered", "sid-late")
assert len(quiet) == 3, quiet
assert slept == [dream.RETRY_DELAY_S, dream.RETRY_DELAY_S]

# --- dream run: a very long failure is left for a human even with no trace ---
real_ceiling = dream.LATE_RETRY_CEILING_S
dream.LATE_RETRY_CEILING_S = -1
long_calls = []
def fail_after_an_hour(prompt, timeout_s=None):
    long_calls.append(prompt)
    raise RuntimeError("died an hour in")
bot.run_claude = fail_after_an_hour
try:
    dream.run_with_retry("whatever", today, sleep=lambda s: None)
    raise AssertionError("expected the long failure to propagate")
except RuntimeError as error:
    assert "died an hour in" in str(error)
assert len(long_calls) == 1, long_calls

# --- dream run: side_effects notices a post, a commit and the written log ---
base = dream.side_effects(today)
leave_post()
assert dream.side_effects(today) != base, "a new post must be visible"

bot.run_claude, dream.FAST_FAIL_S = real_run, real_fast
dream.LATE_RETRY_CEILING_S = real_ceiling

print("ok")
