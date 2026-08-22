# A resident agent for personal software

*2026-08-22*

I run a small app that backs up and analyzes my Garmin health data: a nightly
sync into SQLite, a dashboard, a container on my home server. Plenty of people
have built that. The part worth describing is who operates it.

A Claude Code agent lives on the same machine. When I @mention it in Slack, the
message becomes a `claude -p` session on the server; replies in the thread
resume the same session. It queries the database, reads the logs, and answers.
When I send a screenshot, it reads the image. When I send a voice message, the
harness transcribes it first. Every night at 21:30 it runs unprompted: reviews
the week of data and our conversations, checks whether the sync job is healthy,
rewrites its own memory file, and decides whether anything deserves a message.
Most nights it decides on silence. Sundays it writes a weekly report.

The memory file is where this gets interesting. It is appended to every
session's system prompt and rewritten nightly, and by now it holds things
that exist nowhere in the code: that one July date is a device-onboarding stub
rather than a lazy day, that sleep rows are keyed to the wake date so joins
against training load are off by one if you forget, that I fact-check
superlatives — so before it writes "only" or "first" it now enumerates the
tables. The agent also edits the app itself. It has shipped
voice transcription, chart fixes, and changes to its own runtime — under a
protocol: tests pass, commit, push, then request a service restart by touching
a flag file that a root-owned watcher applies a minute later, outside the
agent's own process.

## Summoned and resident

Coding agents today are summoned. You open a session, it does a task, it
forgets. That model inherits an assumption from how we hire contractors:
software work is a project with an end.

A resident agent drops that assumption. It has a clock (scheduled runs), an
inbox (chat threads that map to persistent sessions), memory that accumulates
across months, and initiative — it speaks up on its own, judged against a
standing instruction that silence is the default. Those four properties turn
"a tool I invoke" into "something that looks after a system for me."

## Why bother

App builders like Lovable and Replit made construction cheap, and construction
was already the small share of what software costs over its life. The expensive
part is ownership: operating the thing, noticing when it breaks, adapting it as
your needs drift. That cost is the reason the long tail of personal software
never got built — a person with one niche need could never justify being their
own ops team, so they rented a SaaS that almost fit, or lived in a spreadsheet.

An agent that owns the software changes that arithmetic. My pipeline has had an
operator since early August; the marginal cost is a Claude subscription. This
week its nightly run reported that its own deploy pushes were failing
intermittently — with the diagnosis (object directories in the bare git repo
left root-owned by my pushes, so its pushes as an unprivileged user die
whenever a new object hashes into one), a retry that confirmed it, and the
exact `chown` commands for me to run. A summoned agent could have found that
too, if I had noticed the failures, opened a laptop, and asked.

## The mechanism, in one paragraph

A Slack bot in Socket Mode holds a thread→session map. Messages queue to disk,
survive restarts, and retry with backoff; the reply posts back into the thread.
`MEMORY.md` rides along as an appended system prompt. A systemd timer runs the
app; another runs the nightly "dream." The agent works with full permissions as
an unprivileged user on a dedicated box; what must survive the agent's
mistakes — the deploy hook, the restart applier — is root-owned, and secrets
live outside the repository. The dangerous edge is real: the agent can break the bot it speaks
through, and then it goes silent until I push a fix from my laptop. A protocol
file tells it exactly that, and so far the warning has held.

## The template

I extracted the harness into a template:
**[github.com/kessl/caretaker](https://github.com/kessl/caretaker)**. It ships
a deliberately boring placeholder app (it logs free disk space once a day) plus
everything around it: the bot, the dream run, the agent's protocol and memory,
systemd units, the deploy path, a self-check that runs on stdlib alone. Replace
one file with your own app, tell the agent what it is now looking after, and
you have a system with an operator.

None of the ingredients are new. Robin Sloan named
[home-cooked software](https://www.robinsloan.com/notes/home-cooked-app/); Ink
& Switch write about
[malleable software](https://www.inkandswitch.com/essay/malleable-software/);
"ambient agents" is an established term; the nightly reflection loop goes back
to the [Generative Agents](https://arxiv.org/abs/2304.03442) paper. What the
template adds is the working combination: one small app, one resident agent,
one protocol between them, on hardware you own.
