"""Daily "dreaming" run: review the app and recent talk, maintain memory, maybe report."""

import subprocess
import sys
import time
from datetime import date, datetime, timezone

from caretaker import bot, costs
from caretaker.settings import AGENT_DIR, LOGS, ROOT

PROMPT_FILE = AGENT_DIR / "dream.md"  # the app's own prompt
DREAM_LOG_DIR = LOGS / "dream"

DREAM_TIMEOUT_S = 3600
ATTEMPTS = 3
FAST_FAIL_S = 60             # under this a run is too quick to have done anything
LATE_RETRY_CEILING_S = 900   # past this a late failure is left for a human to read
RETRY_DELAY_S = 30

SUNDAY_CLAUSE = (
    "MANDATORY WEEKLY REPORT: write this week's report — how the app ran, what "
    "changed, what broke, what you fixed or should fix — save it to reports/{date}.md, "
    "and post the full text to Slack via caretaker-post."
)
WEEKDAY_CLAUSE = (
    "Decide whether today warrants a message (anomaly, milestone, broken job, something "
    "the user asked to be told about). Post a brief note via caretaker-post only if "
    "genuinely notable — most days should end in silence."
)


def build_prompt(today):
    clause = SUNDAY_CLAUSE if today.isoweekday() == 7 else WEEKDAY_CLAUSE
    return PROMPT_FILE.read_text().format(date=today.isoformat(),
                                          weekday=today.strftime("%A"),
                                          report_clause=clause.format(date=today.isoformat()))


def side_effects(today):
    """The traces a dream run leaves once it affects anything outside itself: a
    Slack post adds a line to POST_LOG, a commit moves HEAD, and the log file is
    written last. MEMORY.md is deliberately not counted — a retry
    rewrites it anyway."""
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    posts = bot.POST_LOG.stat().st_size if bot.POST_LOG.exists() else 0
    return (posts,
            head.stdout.strip(),
            (DREAM_LOG_DIR / f"{today.isoformat()}.md").exists())


def safe_to_retry(elapsed, baseline, today):
    """A failure is safe to repeat when it provably changed nothing yet."""
    if elapsed <= FAST_FAIL_S:
        return True                               # too quick to have done anything
    if elapsed > LATE_RETRY_CEILING_S:
        return False                              # did too much to repeat blindly
    return side_effects(today) == baseline


def run_with_retry(prompt, today=None, attempts=ATTEMPTS, sleep=time.sleep):
    """Retry failures that left no trace outside the run itself.

    Elapsed time alone is too blunt: a run can die after minutes having only
    edited MEMORY.md, and refusing to retry that would lose the day.
    """
    today = today or date.today()
    baseline = side_effects(today)
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        try:
            return bot.run_claude(prompt, timeout_s=DREAM_TIMEOUT_S)
        except (RuntimeError, ValueError) as error:
            elapsed = time.monotonic() - started
            if attempt == attempts or not safe_to_retry(elapsed, baseline, today):
                raise
            print(f"dream attempt {attempt} failed after {elapsed:.0f}s, retrying: {error}",
                  file=sys.stderr)
            sleep(RETRY_DELAY_S)


def report_failure(error):
    """A dead dream run otherwise shows only in the journal, which nobody reads."""
    detail = str(error).strip()[:600] or error.__class__.__name__
    try:
        bot.post_text("\u26a0\ufe0f *the dream run failed* \u2014 no review happened. "
                      f"The next run is the automatic retry.\n```\n{detail}\n```")
    except Exception as post_error:
        print(f"could not report the dream failure ({post_error!r})", flush=True)


def main():
    today = date.today()
    started = datetime.now(timezone.utc)
    try:
        reply, session_id = run_with_retry(build_prompt(today), today)
    except Exception as error:
        report_failure(error)
        raise
    try:
        costs.record_turn("dream", None, session_id, started)
    except Exception:
        pass  # cost accounting must never break a dream run
    DREAM_LOG_DIR.mkdir(parents=True, exist_ok=True)
    (DREAM_LOG_DIR / f"{today.isoformat()}.md").write_text(reply)
    print(reply[:2000])
