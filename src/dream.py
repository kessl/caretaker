"""Daily "dreaming" run: review the app and recent talk, maintain memory, maybe report."""

from datetime import date
from pathlib import Path

from src import bot

PROMPT_FILE = Path(__file__).with_name("dream_prompt.md")
DREAM_LOG_DIR = bot.ROOT / "logs" / "dream"

SUNDAY_CLAUSE = (
    "MANDATORY WEEKLY REPORT: write this week's report — what the app recorded, what "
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


def main():
    today = date.today()
    reply, _ = bot.run_claude(build_prompt(today), timeout_s=3600)
    DREAM_LOG_DIR.mkdir(parents=True, exist_ok=True)
    (DREAM_LOG_DIR / f"{today.isoformat()}.md").write_text(reply)
    print(reply[:2000])
