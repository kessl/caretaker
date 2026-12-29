"""Slack bot: one Claude Code session per Slack thread, via `claude -p`.

Socket Mode (outbound WebSocket, no inbound port). Every message in a channel
the bot is in — mention or not — starts (or resumes) a thread-bound claude
session (--resume, id map in SESSIONS_FILE) and is answered as if it were
addressed to the bot. Incoming messages are acked with an :eyes: reaction and
appended to a disk-backed FIFO queue so they survive restarts; a single worker
drains it, retrying with backoff on claude failures (API errors, transient
faults), and removes the reaction once the reply is posted.
A failing session is reported into the thread at once and every retry EDITS
that same message with what the attempt died of, so a dead session never
reads as being ignored and the thread keeps one live status line, not eight.
File uploads are downloaded to FILES_DIR at process time and appended to the
prompt as `[attachment: <path>]` lines for the session to Read; audio uploads
(Slack voice messages) also get a `[transcript of ...]` line, since a session
can read an image but not listen to a recording.
AGENT.md (general instructions, shipped here) and the app's own MEMORY.md are
appended to every session's system prompt. `caretaker-post` posts stdin/argv.
"""

import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from caretaker import costs, transcribe
from caretaker.settings import AGENT_DIR, DATA, LOGS, session_env

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
SESSIONS_FILE = DATA / "sessions.json"
QUEUE_FILE = DATA / "queue.json"
FILES_DIR = DATA / "files"
MEMORY_FILE = AGENT_DIR / "MEMORY.md"
INSTRUCTIONS_FILE = Path(__file__).with_name("AGENT.md")
EXCHANGE_LOG = LOGS / "bot.log"
POST_LOG = LOGS / "posts.jsonl"
MESSAGE_LIMIT_CHARS = 3900
# a Block Kit section holds 3000 chars; the reply rides in one so the muted
# cost footer can sit in a context block under it
REPLY_TEXT_LIMIT_CHARS = 2600
BACKOFF_S = [60, 120, 300, 600, 1800, 1800, 1800, 1800]
POST_RETRY_S = [5, 30, 120, 600]
CLAUDE_TIMEOUT_S = int(os.environ.get("CLAUDE_TIMEOUT_S", "600"))

QUEUE_LOCK = threading.Lock()
QUEUE_EVENT = threading.Event()
# thread key -> this turn's cost dict, handed from handle_message (which knows
# the session id) to the poster (which builds the footer)
LAST_TURN_COST = {}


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


class Superseded(Exception):
    """A newer message landed in this thread while its turn was still running.

    The interrupted prompt is already in the session transcript, so resuming
    that same session and handing it the newer message answers both — cutting
    the run short is latency saved, not work lost. Carries the session id,
    which is why every run names its own id up front: a turn killed mid-flight
    never gets to print the envelope its id would otherwise come from.
    """

    def __init__(self, session_id):
        super().__init__("superseded by a newer message in the same thread")
        self.session_id = session_id


# The one claude process the queue worker has in flight, so the Slack listener
# thread can cut it short. The worker owns "proc"; the listener only ever sets
# "superseded" and sends the signal.
RUNNING_LOCK = threading.Lock()
RUNNING = {"thread": None, "proc": None, "superseded": False}

# Prompts whose turn was cut short, per thread. Normally unused: the next turn
# resumes the very session that was interrupted and finds them already there.
# They are only replayed if that resume fails and a fresh session has to start,
# so an interrupt can never silently swallow something the user said.
SUPERSEDED_TEXT = {}


def supersede(thread):
    """Cut short the turn running for `thread`, if there is one. Returns whether
    anything was signalled — the worker turns that into a Superseded."""
    with RUNNING_LOCK:
        proc = RUNNING["proc"]
        if proc is None or RUNNING["thread"] != thread or proc.poll() is not None:
            return False
        RUNNING["superseded"] = True
    try:
        proc.terminate()   # SIGTERM; the CLI writes its transcript as it goes
    except OSError:
        return False
    return True


def system_prompt():
    parts = [INSTRUCTIONS_FILE.read_text()]
    if MEMORY_FILE.exists():
        parts.append(MEMORY_FILE.read_text())
    return "\n\n".join(parts)


def run_claude(text, session_id=None, timeout_s=None, thread=None):
    cmd = [CLAUDE_BIN, "-p", "--output-format", "json",
           "--permission-mode", "bypassPermissions"]
    cmd += ["--append-system-prompt", system_prompt()]
    if session_id:
        cmd += ["--resume", session_id]
    else:
        # name the session BEFORE it runs. A turn that gets cut short never
        # prints its envelope, so without an id chosen up front its context
        # would be unreachable — and reaching it is the whole point.
        session_id = str(uuid.uuid4())
        cmd += ["--session-id", session_id]
    cmd.append(text.strip() or "<empty message>")  # mention-only / attachment-only messages
    env = session_env()
    if thread:
        env["SLACK_THREAD"] = thread
    proc = subprocess.Popen(cmd, cwd=AGENT_DIR, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env)
    with RUNNING_LOCK:
        RUNNING.update(thread=thread, proc=proc, superseded=False)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s or CLAUDE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    finally:
        with RUNNING_LOCK:
            superseded = RUNNING["superseded"]
            RUNNING.update(thread=None, proc=None, superseded=False)
    # the reason a session failed is in the JSON envelope on stdout, not on stderr,
    # which is usually empty — read it before trusting the exit code
    try:
        out = json.loads(stdout)
    except ValueError:
        out = None
    # A finished answer is never thrown away. The terminate can land in the
    # moment after the run completed, and that answer is still the right one —
    # so the envelope is read first and only a run with nothing to show is
    # reported as superseded.
    if out is not None and proc.returncode == 0 and not out.get("is_error"):
        return out["result"], out["session_id"]
    if superseded:
        raise Superseded(session_id)
    if out is None:
        raise RuntimeError(f"claude exited {proc.returncode}: {stderr.strip()[-500:]}")
    raise RuntimeError(str(out.get("result", "unknown claude error"))[:500])


def remember_session(key, session_id):
    sessions = load_sessions()
    sessions[key] = session_id
    save_sessions(sessions)


def _turn(key, text, session_id):
    """One claude run, recording where a superseded one left off."""
    try:
        return run_claude(text, session_id, thread=key)
    except Superseded as stop:
        # point the thread at the session that was cut off, so the next message
        # resumes it and finds this prompt already in its context
        remember_session(key, stop.session_id)
        SUPERSEDED_TEXT.setdefault(key, []).append(text)
        raise


def handle_message(channel, thread_ts, text, attempts=0):
    """`attempts` is how often this message has failed already."""
    key = f"{channel}:{thread_ts}"
    started = datetime.now(timezone.utc)
    session_id = load_sessions().get(key)
    try:
        reply, new_id = _turn(key, text, session_id)
    except (RuntimeError, ValueError):
        # A passing API error must not cost the thread its context: let the queue
        # retry the same session once. Start fresh only when the session is gone
        # or has now failed twice.
        if session_id is None or (
                attempts < 1 and costs.transcript_path(session_id, AGENT_DIR).exists()):
            raise
        # carry anything an interrupted turn would otherwise have taken down with it
        carried = SUPERSEDED_TEXT.get(key, [])
        reply, new_id = _turn(key, "\n\n".join([*carried, text]), None)
    SUPERSEDED_TEXT.pop(key, None)
    remember_session(key, new_id)
    try:
        usage = costs.record_turn("thread", key, new_id, started, cwd=AGENT_DIR)
    except Exception:
        usage = None  # cost accounting must never cost a reply
    if usage:
        LAST_TURN_COST[key] = usage
    log_exchange(key, text, reply, usage)
    return reply


def log_exchange(thread, user_text, reply, usage=None):
    EXCHANGE_LOG.parent.mkdir(parents=True, exist_ok=True)
    row = {"time": datetime.now().isoformat(timespec="seconds"),
           "thread": thread, "user": user_text[:2000], "reply": reply[:2000]}
    if usage:
        row["cost_usd"] = round(usage.get("cost_usd") or 0.0, 6)
        row["thread_cost_usd"] = round(usage.get("thread_usd") or 0.0, 6)
        row["calls"] = usage.get("calls")
        row["tokens"] = {k: usage.get(k, 0)
                         for k in ("input", "cache_write", "cache_read", "output")}
    line = json.dumps(row)
    with EXCHANGE_LOG.open("a") as f:
        f.write(line + "\n")


def enqueue(channel, thread_ts, ts, text, files=None):
    with QUEUE_LOCK:
        items = load_queue()
        items.append({"channel": channel, "thread_ts": thread_ts, "ts": ts,
                      "text": text, "files": files or [], "attempts": 0})
        save_queue(items)
    QUEUE_EVENT.set()
    # A newer message makes the running turn's answer stale before it is even
    # written. Cut it short: its prompt stays in the session transcript, so the
    # next turn resumes that session and answers both — strictly less waiting.
    supersede(f"{channel}:{thread_ts}")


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
                # ponytail: Slack answers 200 + an HTML login page when the token
                # lacks files:read — fail loudly instead of saving garbage
                if "text/html" in response.headers.get("Content-Type", ""):
                    raise RuntimeError(
                        f"attachment fetch returned HTML, not the file — bot token "
                        f"likely missing the files:read scope (reinstall the Slack app): {file['url']}")
                path.write_bytes(response.read())
        paths.append(path)
    return paths


def transcript_line(path):
    """Transcribe an audio attachment; never fatal — a voice message the session
    cannot hear is still worth delivering, with the failure reason attached."""
    try:
        return f"[transcript of {path.name}: {transcribe.transcribe(path)}]"
    except Exception as error:
        return f"[transcript of {path.name} unavailable: {error}]"


def failure_notice(item, closing=None):
    """One message per failing item: a header that tracks the live state and the
    running log of what each attempt died of."""
    lines = item.get("error_lines", [])
    if closing:
        head = closing
    else:
        head = (f"\u26a0\ufe0f *claude error* \u2014 attempt {len(lines)} of "
                f"{len(BACKOFF_S) + 1} failed, retrying in "
                f"{item.get('retry_in_s', 0) // 60 or 1} min. "
                "No action needed unless it gives up.")
    return head + "\n```\n" + "\n".join(lines)[-2500:] + "\n```"


def update_failure_notice(web, item, closing=None):
    """Best effort: a failure to report a failure must not end the retry loop.

    The first failure posts; every retry EDITS that same message so the thread
    carries one live status line instead of a pile of near-identical errors.
    If the post itself never landed (Slack down at the time), the next attempt
    posts afresh rather than losing the whole history.
    """
    text = failure_notice(item, closing)
    try:
        if item.get("error_ts"):
            web.chat_update(channel=item["channel"], ts=item["error_ts"], text=text)
        else:
            posted = web.chat_postMessage(channel=item["channel"],
                                          thread_ts=item["thread_ts"], text=text)
            item["error_ts"] = posted["ts"]
    except Exception:
        pass


def record_failure(item, error):
    """A claude session that dies must never leave a thread on a bare :eyes: —
    the backoff can run ~2 h before the give-up message, which reads as the bot
    having ignored the user. Each attempt appends its reason to the one notice."""
    detail = str(error).strip() or error.__class__.__name__
    stamp = datetime.now().strftime("%H:%M:%S")
    item.setdefault("error_lines", []).append(
        f"{stamp}  attempt {item['attempts']}: {detail[:400]}")


def report_failure(web, item, error, wait_s):
    record_failure(item, error)
    item["retry_in_s"] = wait_s
    update_failure_notice(web, item)


def post_reply(web, sleep, **kwargs):
    """Post to Slack, retrying only the post: the claude turn behind it already ran
    and must not run again. Returns False once the retries are spent."""
    for wait in [*POST_RETRY_S, None]:
        try:
            web.chat_postMessage(**kwargs)
            return True
        except Exception as error:
            print(f"slack post failed: {error!r}", flush=True)
            if wait is not None:
                sleep(wait)
    return False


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
    superseded = False
    while True:
        try:
            prompt = item["text"]
            for path in fetch_attachments(item.get("files"), item["ts"]):
                prompt += f"\n[attachment: {path}]"
                if transcribe.is_audio(path):
                    prompt += "\n" + transcript_line(path)
            reply = handle_message(item["channel"], item["thread_ts"], prompt,
                                   attempts=item["attempts"])
            if item.get("error_lines"):
                update_failure_notice(web, item, closing=(
                    f"\u2705 *recovered* on attempt {item['attempts'] + 1} \u2014 "
                    "the answer follows. What failed on the way:"))
            break
        except Superseded:
            # Something newer was said in this thread. Not a failure and not a
            # retry: this prompt lives on in the session, the newer message is
            # already queued behind it, and answering it now would be answering
            # a question that has moved on.
            superseded = True
            reply = ""
            break
        except Exception as error:
            item["attempts"] += 1
            if item["attempts"] > len(BACKOFF_S):
                record_failure(item, error)
                update_failure_notice(web, item, closing=(
                    f"\u26d4 *gave up* after {item['attempts']} attempts. Every attempt:"))
                reply = (f"Giving up after {item['attempts']} attempts: {error}\n"
                         "Ask again once it looks healthy \u2014 this message is dropped from the queue.")
                break
            wait = BACKOFF_S[item["attempts"] - 1]
            report_failure(web, item, error, wait)
            with QUEUE_LOCK:
                current = load_queue()
                if current:
                    current[0] = item
                    save_queue(current)
            sleep(wait)
    if superseded:
        if item.get("error_lines"):
            update_failure_notice(web, item, closing=(
                "\u21a9\ufe0f *superseded* by a newer message in this thread, so this one "
                "was dropped. What failed on the way:"))
        try:
            web.reactions_remove(channel=item["channel"], name="eyes", timestamp=item["ts"])
        except Exception:
            pass
        with QUEUE_LOCK:
            save_queue([queued for queued in load_queue() if queued["ts"] != item["ts"]])
        return True
    reactions, text = parse_reply(reply)
    for emoji in reactions:
        try:
            web.reactions_add(channel=item["channel"], name=emoji, timestamp=item["ts"])
        except Exception:
            pass
    usage = LAST_TURN_COST.pop(f"{item['channel']}:{item['thread_ts']}", None)
    chunks = split_message(text, limit=REPLY_TEXT_LIMIT_CHARS) if text else []
    for index, chunk in enumerate(chunks):
        if index:
            sleep(1)  # chat.postMessage allows ~1 msg/s per channel
        kwargs = {"channel": item["channel"], "thread_ts": item["thread_ts"], "text": chunk}
        if usage and index == len(chunks) - 1:
            try:
                web.chat_postMessage(blocks=reply_blocks(chunk, costs.footer_text(usage)), **kwargs)
                continue
            except Exception:
                pass  # blocks rejected: never lose the reply
        if not post_reply(web, sleep, **kwargs):
            break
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
        try:
            busy = process_head(web)
        except Exception as error:  # posting/reaction failures must not kill the worker
            print(f"queue worker error: {error!r}", flush=True)
            time.sleep(5)
            continue
        if not busy:
            QUEUE_EVENT.clear()
            QUEUE_EVENT.wait()


def should_handle(event, bot_user_id):
    if event.get("bot_id") or event.get("user") == bot_user_id:
        return False
    if event.get("subtype") not in (None, "file_share"):
        return False
    if event.get("type") == "app_mention":
        return True
    if event.get("type") != "message":
        return False
    if event.get("channel_type") != "im" and f"<@{bot_user_id}>" in event.get("text", ""):
        return False  # channel mentions also arrive as app_mention — handled there
    return True  # every other channel message counts as addressed to the bot


def thread_key(event):
    return f"{event['channel']}:{event.get('thread_ts') or event['ts']}"


def strip_mention(text, bot_user_id):
    return text.replace(f"<@{bot_user_id}>", "").strip()


def _escape_mrkdwn(text):
    # Block Kit mrkdwn wants &, <, > escaped as entities; Slack renders them back
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def reply_blocks(text, footer):
    """The reply itself, with the muted cost footer in a context block."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": _escape_mrkdwn(text)}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]},
    ]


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


def notify_ready(environ=os.environ):
    """Tell systemd (Type=notify) the bot is connected, so a restart only counts as
    successful once Slack works. Popped, so claude sessions do not inherit it."""
    address = environ.pop("NOTIFY_SOCKET", None)
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(b"READY=1", address)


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
        if not should_handle(event, bot_user_id):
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

    listener = SocketModeClient(app_token=os.environ["SLACK_APP_TOKEN"], web_client=web)
    listener.socket_mode_request_listeners.append(on_request)
    threading.Thread(target=worker, args=(web,), daemon=True).start()
    listener.connect()
    print("caretaker-bot connected", flush=True)
    notify_ready()
    threading.Event().wait()


def post_destination(environ=os.environ):
    """Thread sessions carry SLACK_THREAD ("<channel>:<thread_ts>") so posts land
    in the conversation being answered; dream runs post top-level to SLACK_CHANNEL."""
    thread = environ.get("SLACK_THREAD")
    if thread:
        channel, _, ts = thread.partition(":")
        return channel, ts
    return environ["SLACK_CHANNEL"], None


def post_text(text, environ=os.environ):
    """Post text to the destination in the environment, splitting long text.

    POST_DRY_RUN names a file to append to instead of posting; it is inherited by
    every session and subprocess, so a dry run cannot reach the channel if it tries.
    """
    dry_run = environ.get("POST_DRY_RUN")
    if dry_run:
        with open(dry_run, "a") as fh:
            fh.write(text.rstrip() + "\n\n--- end of post ---\n\n")
        print(f"[dry run] not posted to Slack; appended to {dry_run}")
        return

    from slack_sdk.web import WebClient

    web = WebClient(token=environ["SLACK_BOT_TOKEN"])
    channel, thread_ts = post_destination(environ)
    chunks = split_message(text)
    parent = web.chat_postMessage(channel=channel, thread_ts=thread_ts, text=chunks[0])
    POST_LOG.parent.mkdir(parents=True, exist_ok=True)
    with POST_LOG.open("a") as log:  # how a dream run knows it already posted
        log.write(json.dumps({"time": datetime.now().isoformat(timespec="seconds"),
                              "channel": channel, "ts": parent["ts"]}) + "\n")
    for chunk in chunks[1:]:
        time.sleep(1)
        web.chat_postMessage(channel=channel, thread_ts=thread_ts or parent["ts"], text=chunk)


def post_main():
    import sys

    text = " ".join(sys.argv[1:]) or sys.stdin.read()
    if not text.strip():
        sys.exit("nothing to post")
    post_text(text)
