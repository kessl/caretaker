# New app checklist

Written to be followed top to bottom by a Claude Code session on your laptop,
in a clone of this template. Assumes a Debian-ish box with systemd and root SSH
access. The agent runs with `--permission-mode bypassPermissions` as its own
user — give it a machine you would give a contractor, ideally a dedicated VM
or container. One app per box.

## Before you start — have these ready

The session asks for all of these in one message, before touching anything:

1. **SSH target**, e.g. `root@box` — already authenticated from this laptop.
2. **The app**: a slug (`garmin-sync`), a paragraph on what it does, and when
   it runs (a schedule like "daily 21:00", or "long-running service").
   Optionally the box timezone (timers use it).
3. **GitHub repo** `owner/slug` to create. `gh` must be logged in.
4. **Slack**: create an app at https://api.slack.com/apps → "From an app
   manifest", pasting [slack-app-manifest.yml](slack-app-manifest.yml) with
   `name` / `display_name` changed to the slug. Then:
   - `SLACK_APP_TOKEN` (`xapp-…`): Basic Information → App-Level Tokens →
     generate with `connections:write`.
   - `SLACK_BOT_TOKEN` (`xoxb-…`): Install to Workspace → OAuth & Permissions.
   - `SLACK_CHANNEL`: channel → View channel details → bottom of About.
     Invite the bot to it (`/invite @slug`).
5. **`CLAUDE_CODE_OAUTH_TOKEN`** (`sk-ant-oat01-…`): run `claude setup-token`
   anywhere (your laptop is fine). Expires ~1 year after creation.

Below, `$T` is the SSH target and `$REPO` is `owner/slug`.

## 1. Repo

```sh
gh repo create $REPO --private --clone && cd slug
cp -R ../caretaker/template/. .
```

Work in this clone from here on.

## 2. Shape the app

The app needs three properties: it runs from a timer or service, keeps state
where the agent can inspect it (SQLite in `data/` works well), and prints to
stdout so failures land in journald. Edit:

- `src/app.py` — the app (add dependencies to `pyproject.toml`, `uv lock`).
- `ops/caretaker-app.service` / `.timer` — description and `OnCalendar`.
  Long-running app: drop the timer, make the service `Restart=always` with
  `[Install] WantedBy=multi-user.target`, and add
  `systemctl try-restart caretaker-app.service` to `post-receive`.
- `agent/CLAUDE.md` — the "The app (read paths)" section.
- `agent/dream.md` — step 2 (what to review nightly).
- `README.md` — what the app is.
- A stdlib test for the app logic in `tests/`.

```sh
python3 tests/test_app.py
git add -A && git commit -m "<slug>: initial app" && git push origin main
```

## 3. Server user and tools

```sh
ssh $T 'apt-get update && apt-get install -y git curl sqlite3 && useradd -m -s /bin/bash caretaker'
ssh $T su - caretaker <<'EOF'
curl -LsSf https://astral.sh/uv/install.sh | sh
curl -fsSL https://claude.ai/install.sh | bash
EOF
```

Set the timezone if one was given: `ssh $T timedatectl set-timezone Europe/Prague`.

## 4. Bare repo, working tree, deploy hook

```sh
ssh $T 'git init --bare -b main /srv/git/caretaker.git && chown -R caretaker:caretaker /srv/git/caretaker.git && git config --global --add safe.directory /srv/git/caretaker.git'
git remote add server $T:/srv/git/caretaker.git
git push server main
ssh $T 'chown -R caretaker:caretaker /srv/git/caretaker.git'   # root push left root-owned objects
ssh $T su - caretaker <<EOF
git clone /srv/git/caretaker.git ~/caretaker
cd ~/caretaker && git remote rename origin deploy
git remote add origin git@github.com:$REPO.git
git config user.name caretaker-agent && git config user.email caretaker@localhost
EOF
ssh $T 'install -m 755 /home/caretaker/caretaker/ops/post-receive /srv/git/caretaker.git/hooks/post-receive'
```

From then on `git push server main` from the laptop deploys: the hook
fast-forwards the working tree. The agent's own pushes
only update the bare refs — its changes are already in the working tree.

## 5. Deploy key (agent pushes to GitHub)

```sh
ssh $T su - caretaker <<'EOF'
ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519 -C caretaker
ssh-keyscan github.com >> ~/.ssh/known_hosts
EOF
ssh $T cat /home/caretaker/.ssh/id_ed25519.pub | gh repo deploy-key add - --allow-write -t caretaker -R $REPO
```

## 6. Env file

Fill [caretaker.env.example](caretaker.env.example) with the tokens from the
top and send it over stdin — never put tokens in a command line:

```sh
ssh $T 'umask 077; cat > /home/caretaker/caretaker.env && chown caretaker:caretaker /home/caretaker/caretaker.env' <<'EOF'
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
SLACK_CHANNEL=C0123456789
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...
CLAUDE_BIN=/home/caretaker/.local/bin/claude
ANTHROPIC_MODEL=claude-opus-5
EOF
```

## 7. The shared bot

From a clone of `kessl/caretaker`. `uv` is installed again for root, because root must
not run the copy in the agent's home.

```sh
ssh $T 'curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh'
scp ops/caretaker-update $T:/usr/local/sbin/
scp ops/caretaker-update.service ops/caretaker-update.timer $T:/etc/systemd/system/
ssh $T <<'EOF'
chown root:root /usr/local/sbin/caretaker-update && chmod 755 /usr/local/sbin/caretaker-update
/usr/local/sbin/caretaker-update --no-restart
for c in bot post dream cost; do ln -sfn /opt/caretaker/current/.venv/bin/caretaker-$c /usr/local/bin/caretaker-$c; done
EOF
```

On OpenRouter with a model that takes no files, a whole PDF goes to a separate OCR
service that zero-data-retention routing does not cover. This makes every session read
PDFs as page images instead:

```sh
ssh $T 'apt-get install -y poppler-utils && mkdir -p /etc/claude-code'
scp ops/managed-settings.json $T:/etc/claude-code/managed-settings.json
```

Edit the paths in `caretaker-update.service` if the app differs from the defaults.

So the agent can propose changes, give it its own clone and a deploy key for the bot
repository. The key can push branches, not `main`:

```sh
ssh $T su - caretaker <<'EOF'
ssh-keygen -t ed25519 -N '' -f ~/.ssh/bot-src -C bot-src
printf 'Host bot-src\n  HostName github.com\n  User git\n  IdentityFile ~/.ssh/bot-src\n  IdentitiesOnly yes\n' >> ~/.ssh/config
chmod 600 ~/.ssh/config
git clone https://github.com/kessl/caretaker ~/bot-src
git -C ~/bot-src remote set-url --push origin bot-src:kessl/caretaker.git
EOF
ssh $T cat /home/caretaker/.ssh/bot-src.pub | gh repo deploy-key add - --allow-write -t <slug> -R kessl/caretaker
```

## 8. systemd

```sh
ssh $T <<'EOF'
cd /home/caretaker/caretaker
cp ops/caretaker-*.service ops/caretaker-*.timer ops/caretaker-harness.path /etc/systemd/system/
install -m 755 ops/caretaker-harness-apply /usr/local/sbin/
systemctl daemon-reload
systemctl enable --now caretaker-app.timer caretaker-dream.timer caretaker-bot.service caretaker-harness.path caretaker-update.timer
EOF
```

(Long-running app: enable `caretaker-app.service` instead of the timer.)
`caretaker-harness-apply` must stay root-owned and NOT writable by `caretaker`:
root executes it on the agent's restart-flag requests.

## 9. Smoke test

```sh
ssh $T 'systemctl start caretaker-app; journalctl -u caretaker-app -n 20 --no-pager'
ssh $T 'systemctl is-active caretaker-bot; journalctl -u caretaker-bot -n 5 --no-pager'
ssh $T su - caretaker <<'EOF'
cd ~/caretaker && set -a && . ~/caretaker.env && set +a
caretaker-post "online"
git push origin main
EOF
```

Then ask the user to write in the channel and confirm the bot replies.

## Updating and rolling back

Servers update hourly and post a link to the changes. For an urgent fix: `ssh $T systemctl start caretaker-update`.
Logs: `journalctl -u caretaker-update`. The updater itself is not updated: after changing
`ops/caretaker-update`, copy it to each server as in step 7. To undo a bad version, merge a revert. A version
that failed to start is listed in `/opt/caretaker/bad`; delete the line to retry it.

## Renewals (~yearly)

- `CLAUDE_CODE_OAUTH_TOKEN` expires about a year after creation — run
  `claude setup-token` again, update the env file, `systemctl restart caretaker-bot`.
