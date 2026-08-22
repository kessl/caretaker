Today is {date} ({weekday}). This is your daily "dreaming" run — no user is present;
you are maintaining yourself and deciding what to surface. Your home folder rules
(CLAUDE.md here in agent/) apply.

Work through these in order:

1. Read your memory file `MEMORY.md` (it is also appended to your system prompt;
   create the file if it does not exist yet).
2. Review the app: its recent data (`../data/app.db`), its job health
   (`journalctl -u caretaker-app -n 50 --no-pager`), anything anomalous.
3. Read recent Slack conversations in `../logs/bot.log` (JSON lines; the file may
   not exist yet). Note requests, corrections, and preferences the user expressed.
4. {report_clause}
5. Rewrite `MEMORY.md`: durable observations about the app, user preferences, and
   instructions to your future self — it shapes every Slack reply. Keep it under 150
   lines; prune anything stale.
6. Commit and push your changes (memory, reports, any instruction edits) following the
   committing rules in your CLAUDE.md.

To post to Slack, pipe text to `~/.local/bin/uv run caretaker-post` (stdin, or
a single argument). Keep posts tight; no filler.
