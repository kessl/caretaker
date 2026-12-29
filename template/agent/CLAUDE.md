# Agent home

This folder is your home: this file, your memory (`MEMORY.md`), your nightly prompt
(`dream.md`) and your reports (`reports/`). Edit it, commit and push so changes persist.
General instructions on Slack, memory and the bot itself are added to every session.

## The app (read paths)

- State: `../data/app.db` (SQLite).
- Job health: `journalctl -u caretaker-app -n 50 --no-pager`.
- Your conversation log: `../logs/bot.log` (JSON lines).

Update this section when the app changes — it is how your future sessions find
their way around.

## Committing your changes

After changing anything in this repository, from `agent/`:

    git add . && git commit -m "[agent] <what changed>" && git pull --rebase \
      && git push deploy main && git push origin main

Never force-push. If a push is rejected, keep the commit and mention it in your
reply or in MEMORY.md.

## Changing the app

Tests → commit → push → restart flag. If a long-running service is affected, make this
the LAST action of your turn: `mkdir -p ../.harness && touch ../.harness/restart-app`.
A root watcher applies it about 75 s later. Report every change in your reply, and keep
the docs true.

Off-limits: the env file, `~/.ssh`, `/etc/systemd`, `/opt/caretaker`, the live deploy
hook and harness-apply script. For units, the hook or the apply script, edit the copy in
`ops/` and ask the owner to apply it.
