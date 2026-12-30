# Caretaker

[![tests](https://github.com/kessl/caretaker/actions/workflows/tests.yml/badge.svg)](https://github.com/kessl/caretaker/actions/workflows/tests.yml)

A template for personal software with a resident agent: a small app, plus a
Claude Code agent that lives on the same machine, runs the app, watches it,
answers questions about it in Slack, and changes it on request.

Generative app builders made writing software cheap. Owning software —
operating it, noticing when it breaks, adapting it as your needs drift — is
still expensive, and that cost is why most personal software never gets built.
The caretaker covers the owning part. Background and origin:
[docs/introducing-caretaker.md](docs/introducing-caretaker.md).

## The pattern

Coding agents are usually summoned: you open a session, it does a task, it
forgets. A caretaker is resident. Residency means four things:

- **A clock.** systemd timers run the app on schedule and give the agent a
  nightly "dreaming" run: review the week's data and conversations, maintain
  memory, decide whether anything is worth telling you.
- **An inbox.** A Slack bot maps each thread to a persistent `claude -p`
  session. Any message in its channels starts one; replies in the thread resume it.
  Screenshots and files come along as attachments the session can read.
- **Memory.** `agent/MEMORY.md` is appended to every session's system prompt
  and rewritten each night. Operational knowledge — the quirks of your data,
  your preferences, what broke last month — accumulates outside the code.
- **Initiative.** The agent posts when something is notable (a broken job, an
  anomaly, a milestone) and stays silent otherwise. Sundays it writes a weekly
  report.

The agent may edit its app's repository under a protocol: tests pass → commit →
push → touch a restart flag. A root-owned watcher applies the flags ~75 s later, so
a live turn can finish first.

The bot itself is shared. It lives in this repository, runs from a root-owned copy in
`/opt/caretaker`, and every server updates to the newest tested `main` within about an
hour. If a version does not start, the server goes back to the previous one. Agents
propose changes as pull requests; only the owner merges. This repository is public
and holds code only: each agent's memory and data stay in its own app's repository.

```mermaid
flowchart LR
    you([you]) <-- "Slack thread" --> bot["shared bot<br/>(one claude -p session per thread)"]
    apptimer["app timer"] --> app["your app"]
    dreamtimer["dream timer<br/>(nightly)"] --> session
    bot --> session["agent session<br/>cwd agent/, MEMORY.md in system prompt"]
    app --> data[("data/ + logs/")]
    session -- "reads" --> data
    session -- "edits, commits, pushes" --> repo["the app's repo<br/>(app, agent/)"]
    session -- "touches .harness/restart-*" --> watcher["root watcher<br/>(applies restarts, not agent-writable)"]
```

## Layout

| Path | Purpose |
|------|---------|
| `src/caretaker/bot.py` | Slack Socket Mode bot: one Claude session per thread, disk-backed queue with backoff, attachments, voice transcripts, `NO_REPLY` / `REACT:`. |
| `src/caretaker/dream.py` | The nightly run. The prompt is the app's own `agent/dream.md`. |
| `src/caretaker/costs.py` | What each reply cost, from OpenRouter; shown under it. |
| `src/caretaker/AGENT.md` | General instructions given to every agent. |
| `ops/caretaker-update` | Hourly updater with rollback, plus its systemd units. |
| `ops/propose` | How an agent proposes a change: tests, private-data check, a link to open the pull request. |
| `template/` | A starter app: placeholder job, `agent/` home, systemd units, deploy hook. |
| `tests/` | Self-checks, stdlib only: `python3 tests/test_bot.py`, and so on. CI runs them. |

Settings are environment variables in the app's systemd units: `CARETAKER_ROOT` (the
app's repo), `AGENT_DIR` (default `agent`), `CARETAKER_ENV_FILE`, `CLAUDE_TIMEOUT_S`.

## Quickstart

Gather the inputs listed at the top of [ops/README.md](ops/README.md) (SSH
target, app description, GitHub repo name, Slack tokens, Claude token), then
open Claude Code in a clone of this repo and say *"set up a new app from
ops/README.md"*. The checklist covers shaping the app, the server, systemd,
and a smoke test. When it finishes, @mention the bot, ask it about the app,
ask it to change something.

## Updates

Updates arrive hourly: `ops/caretaker-update.timer` moves each server to the newest
tested `main`, restarts the bot and posts a link to what changed.

## Costs and risks

- The agent runs `claude -p --permission-mode bypassPermissions` as its own
  user. Give it a machine you would give a contractor: a dedicated VM or
  container. The off-limits list in its protocol is convention plus file
  permissions; the pieces that must hold no matter what (deploy hook, restart
  applier) are root-owned, and secrets live in an env file outside the repo.
- A merge here runs on every server within about an hour. The updater requires passing
  tests and undoes a version that cannot connect to Slack, but a bug that only shows
  while answering needs a revert. Protect the account that can merge.
- `ops/propose` refuses changes that look like they contain private data. It is a
  safety net, not a guarantee: a pushed branch is public at once.
- Claude usage: a subscription token from `claude setup-token` covers chat and
  the nightly run. That token expires roughly yearly and must be regenerated.
- Slack is the only chat surface here. The transport is confined to
  `src/caretaker/bot.py`; porting to another chat system means reimplementing one file.

## Lineage

Extracted from a personal health-data pipeline that has run this way since
August 2026 — the agent in that deployment reviews wearable data nightly,
maintains its own memory and instructions, transcribes voice messages, and has
shipped harness changes to itself. The pattern combines named ideas: Robin
Sloan's [home-cooked software](https://www.robinsloan.com/notes/home-cooked-app/),
Ink & Switch's [malleable software](https://www.inkandswitch.com/essay/malleable-software/),
ambient agents, and the reflection step from
[Generative Agents](https://arxiv.org/abs/2304.03442) (Park et al., 2023).

MIT license.
