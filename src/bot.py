"""Slack bot: one Claude Code session per Slack thread, via `claude -p`.

Socket Mode (outbound WebSocket, no inbound port). An @mention or DM starts a
thread-bound claude session; replies in the thread resume it (--resume, id map
in SESSIONS_FILE). Incoming messages are acked with an :eyes: reaction and
appended to a disk-backed FIFO queue so they survive restarts; a single worker
drains it, retrying with backoff on claude failures (API errors, exhausted
subscription window), and removes the reaction once the reply is posted.
File uploads are downloaded to FILES_DIR at process time and appended to the
prompt as `[attachment: <path>]` lines for the session to Read.
MEMORY_FILE (maintained by the daily dream job) is appended to every session's
system prompt. `caretaker-post` posts stdin/argv to $SLACK_CHANNEL.
"""

import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
SESSIONS_FILE = ROOT / "data" / "sessions.json"
QUEUE_FILE = ROOT / "data" / "queue.json"
FILES_DIR = ROOT / "data" / "files"
AGENT_DIR = ROOT / "agent"  # the agent's home: its CLAUDE.md, MEMORY.md, reports/
MEMORY_FILE = AGENT_DIR / "MEMORY.md"
EXCHANGE_LOG = ROOT / "logs" / "bot.log"
MESSAGE_LIMIT_CHARS = 3900
BACKOFF_S = [60, 120, 300, 600, 1800, 1800, 1800, 1800]
CLAUDE_TIMEOUT_S = 600

QUEUE_LOCK = threading.Lock()
QUEUE_EVENT = threading.Event()


def load_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1))


def load_sessions():
    return load_json(SESSIONS_FILE, {})


def save_sessions(sessions):
    write_json(SESSIONS_FILE, sessions)


def load_queue():
    return load_json(QUEUE_FILE, [])


def save_queue(items):
    write_json(QUEUE_FILE, items)


def run_claude(text, session_id=None, timeout_s=None, thread=None):
    cmd = [CLAUDE_BIN, "-p", "--output-format", "json",
           "--permission-mode", "bypassPermissions"]
    if MEMORY_FILE.exists():
        cmd += ["--append-system-prompt", MEMORY_FILE.read_text()]
    if session_id:
        cmd += ["--resume", session_id]
    cmd.append(text.strip() or "<empty message>")  # mention-only / attachment-only messages
    env = {**os.environ, "SLACK_THREAD": thread} if thread else None
    proc = subprocess.run(cmd, cwd=AGENT_DIR, capture_output=True, text=True,
                          env=env, timeout=timeout_s or CLAUDE_TIMEOUT_S)
    if proc.returncode != 0:
        raise RuntimeError(f"claude exited {proc.returncode}: {proc.stderr.strip()[-500:]}")
    out = json.loads(proc.stdout)
    if out.get("is_error"):
        raise RuntimeError(str(out.get("result", "unknown claude error"))[:500])
    return out["result"], out["session_id"]


def handle_message(channel, thread_ts, text):
    key = f"{channel}:{thread_ts}"
    session_id = load_sessions().get(key)
    try:
        reply, new_id = run_claude(text, session_id, thread=key)
    except (RuntimeError, ValueError):
        if session_id is None:
            raise
        reply, new_id = run_claude(text, None, thread=key)  # stale session id: start fresh
    sessions = load_sessions()
    sessions[key] = new_id
    save_sessions(sessions)
    log_exchange(key, text, reply)
    return reply


def log_exchange(thread, user_text, reply):
    EXCHANGE_LOG.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"time": datetime.now().isoformat(timespec="seconds"),
                       "thread": thread, "user": user_text[:2000], "reply": reply[:2000]})
    with EXCHANGE_LOG.open("a") as f:
        f.write(line + "\n")


def register_thread(channel, thread_ts):
    """Mark a thread as the bot's own (session id None until one starts), so
    should_handle continues it on plain replies — used by posts made outside a
    session, e.g. dream runs via caretaker-post."""
    sessions = load_sessions()
    key = f"{channel}:{thread_ts}"
    if key not in sessions:
        sessions[key] = None
        save_sessions(sessions)


def enqueue(channel, thread_ts, ts, text, files=None):
    with QUEUE_LOCK:
        items = load_queue()
        items.append({"channel": channel, "thread_ts": thread_ts, "ts": ts,
                      "text": text, "files": files or [], "attempts": 0})
        save_queue(items)
    QUEUE_EVENT.set()


def fetch_attachments(files, ts):
    """Download a message's file uploads so the claude session can Read them."""
    paths = []
    for index, file in enumerate(files or []):
        name = re.sub(r"[^\w.-]", "_", file.get("name") or "file")
        # two pasted screenshots in one message are both called "image.png", so the
        # Slack file id (index as a fallback) is what keeps them apart on disk
        key = re.sub(r"[^\w-]", "_", file.get("id") or str(index))
        path = FILES_DIR / f"{ts}-{key}-{name}"
        if not path.exists():
            FILES_DIR.mkdir(parents=True, exist_ok=True)
            request = urllib.request.Request(file["url"], headers={
                "Authorization": f"Bearer {os.environ['SLACK_BOT_TOKEN']}"})
            with urllib.request.urlopen(request) as response:
                # Slack answers 200 + an HTML login page when the token lacks
                # files:read — fail loudly instead of saving garbage
                if "text/html" in response.headers.get("Content-Type", ""):
                    raise RuntimeError(
                        f"attachment fetch returned HTML, not the file — bot token "
                        f"likely missing the files:read scope (reinstall the Slack app): {file['url']}")
                path.write_bytes(response.read())
        paths.append(path)
    return paths


def process_head(web, sleep=time.sleep):
    """Process the queue head to completion, retrying with backoff.

    Returns False when the queue is empty. Only this worker removes items;
    the listener only appends — so the head is stable, but the file is
    re-read under the lock before every write to keep concurrent appends.
    """
    with QUEUE_LOCK:
        items = load_queue()
    if not items:
        return False
    item = items[0]
    while True:
        try:
            prompt = item["text"]
            for path in fetch_attachments(item.get("files"), item["ts"]):
                prompt += f"\n[attachment: {path}]"
            reply = handle_message(item["channel"], item["thread_ts"], prompt)
            break
        except Exception as error:
            item["attempts"] += 1
            if item["attempts"] > len(BACKOFF_S):
                reply = f"Giving up after {item['attempts']} attempts: {error}"
                break
            with QUEUE_LOCK:
                current = load_queue()
                if current:
                    current[0] = item
                    save_queue(current)
            sleep(BACKOFF_S[item["attempts"] - 1])
    reactions, text = parse_reply(reply)
    for emoji in reactions:
        try:
            web.reactions_add(channel=item["channel"], name=emoji, timestamp=item["ts"])
        except Exception:
            pass
    for index, chunk in enumerate(split_message(text) if text else []):
        if index:
            sleep(1)  # chat.postMessage allows ~1 msg/s per channel
        web.chat_postMessage(channel=item["channel"], thread_ts=item["thread_ts"], text=chunk)
    try:
        web.reactions_remove(channel=item["channel"], name="eyes", timestamp=item["ts"])
    except Exception:
        pass
    with QUEUE_LOCK:
        save_queue([queued for queued in load_queue() if queued["ts"] != item["ts"]])
    return True


def parse_reply(reply):
    """Sentinels the session may use: a reply of exactly NO_REPLY means silence;
    a first line 'REACT: <names>' becomes real reactions on the user's message,
    with any remaining lines posted as the reply."""
    text = reply.strip()
    if text == "NO_REPLY":
        return [], None
    reactions = []
    if text.startswith("REACT:"):
        first_line, _, rest = text.partition("\n")
        names = first_line[len("REACT:"):].replace(",", " ").split()
        reactions = [name.strip(":") for name in names]
        text = rest.strip() or None
    return reactions, text


def worker(web):
    while True:
        if not process_head(web):
            QUEUE_EVENT.clear()
            QUEUE_EVENT.wait()


def should_handle(event, bot_user_id, sessions):
    if event.get("bot_id") or event.get("user") == bot_user_id:
        return False
    if event.get("subtype") not in (None, "file_share"):
        return False
    if event.get("type") == "app_mention":
        return True
    if event.get("type") != "message":
        return False
    if event.get("channel_type") == "im":
        return True
    if f"<@{bot_user_id}>" in event.get("text", ""):
        return False  # channel mentions also arrive as app_mention — handled there
    return thread_key(event) in sessions


def thread_key(event):
    return f"{event['channel']}:{event.get('thread_ts') or event['ts']}"


def strip_mention(text, bot_user_id):
    return text.replace(f"<@{bot_user_id}>", "").strip()


def split_message(text, limit=MESSAGE_LIMIT_CHARS):
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks or [""]


def main():
    from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
    from slack_sdk.socket_mode import SocketModeClient
    from slack_sdk.socket_mode.response import SocketModeResponse
    from slack_sdk.web import WebClient

    web = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
    web.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=2))
    bot_user_id = web.auth_test()["user_id"]
    seen = deque(maxlen=200)

    def on_request(client, request):
        # ack before the slow work — unacked envelopes are redelivered
        client.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
        if request.type != "events_api":
            return
        event = request.payload.get("event", {})
        if not should_handle(event, bot_user_id, load_sessions()):
            return
        mark = f"{event['channel']}:{event['ts']}"
        if mark in seen:  # redelivery, or the app_mention/message dual delivery
            return
        seen.append(mark)
        files = [{"id": f.get("id"), "name": f.get("name"),
                   "url": f.get("url_private_download") or f.get("url_private")}
                 for f in event.get("files", [])
                 if f.get("url_private_download") or f.get("url_private")]
        enqueue(event["channel"], event.get("thread_ts") or event["ts"], event["ts"],
                strip_mention(event.get("text", ""), bot_user_id), files)
        try:
            web.reactions_add(channel=event["channel"], name="eyes", timestamp=event["ts"])
        except Exception:
            pass

    socket = SocketModeClient(app_token=os.environ["SLACK_APP_TOKEN"], web_client=web)
    socket.socket_mode_request_listeners.append(on_request)
    threading.Thread(target=worker, args=(web,), daemon=True).start()
    socket.connect()
    print("caretaker-bot connected", flush=True)
    threading.Event().wait()


def post_destination(environ=os.environ):
    """Thread sessions carry SLACK_THREAD ("<channel>:<thread_ts>") so posts land
    in the conversation being answered; dream runs post top-level to SLACK_CHANNEL."""
    thread = environ.get("SLACK_THREAD")
    if thread:
        channel, _, ts = thread.partition(":")
        return channel, ts
    return environ["SLACK_CHANNEL"], None


def post_main():
    import sys

    from slack_sdk.web import WebClient

    text = " ".join(sys.argv[1:]) or sys.stdin.read()
    if not text.strip():
        sys.exit("nothing to post")
    web = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
    channel, thread_ts = post_destination()
    chunks = split_message(text)
    parent = web.chat_postMessage(channel=channel, thread_ts=thread_ts, text=chunks[0])
    register_thread(channel, thread_ts or parent["ts"])
    for chunk in chunks[1:]:
        time.sleep(1)
        web.chat_postMessage(channel=channel, thread_ts=thread_ts or parent["ts"], text=chunk)
