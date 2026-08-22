# Server setup

Assumes a Debian-ish box (bare metal, VM, or container) with systemd. The agent
runs with `--permission-mode bypassPermissions` as its own user — give it a
machine you would give a contractor, ideally a dedicated VM or container.

## 1. User and tools

```sh
useradd -m caretaker
su - caretaker
curl -LsSf https://astral.sh/uv/install.sh | sh          # uv
curl -fsSL https://claude.ai/install.sh | bash           # claude CLI
claude setup-token                                       # subscription auth for headless runs
```

## 2. Repo and deploy path

```sh
# as root on the server
git init --bare /srv/git/caretaker.git
chown -R caretaker:caretaker /srv/git/caretaker.git      # the agent pushes to it
git config --global --add safe.directory /srv/git/caretaker.git

# from your machine, in a clone of your copy of this template
git remote add server root@yourbox:/srv/git/caretaker.git
git push server main

# as caretaker on the server
git clone /srv/git/caretaker.git ~/caretaker
cd ~/caretaker && git remote rename origin deploy
git remote add origin git@github.com:you/your-copy.git   # deploy key with write access
git config user.name caretaker-agent && git config user.email caretaker@localhost

# as root: install the hook (now present in the working tree)
cp /home/caretaker/caretaker/ops/post-receive /srv/git/caretaker.git/hooks/post-receive
chmod +x /srv/git/caretaker.git/hooks/post-receive
```

From then on `git push server main` from your machine deploys: the hook
fast-forwards the working tree and restarts the bot. The agent's own pushes
only update the bare refs — its changes are already in the working tree.

## 3. Slack app

Create it from `slack-app-manifest.yml` at https://api.slack.com/apps ("From an
app manifest"). Generate an app-level token with `connections:write`, install to
the workspace, invite the bot to your channel. Fill
`/home/caretaker/caretaker.env` from `caretaker.env.example` (chmod 600).

## 4. systemd

```sh
cp ops/caretaker-*.service ops/caretaker-*.timer ops/caretaker-harness.path /etc/systemd/system/
cp ops/caretaker-harness-apply /usr/local/sbin/ && chmod 755 /usr/local/sbin/caretaker-harness-apply
systemctl daemon-reload
systemctl enable --now caretaker-app.timer caretaker-dream.timer caretaker-bot.service caretaker-harness.path
```

`caretaker-harness-apply` must stay root-owned and NOT writable by `caretaker`:
root executes it on the agent's restart-flag requests.

## Renewals (~yearly)

- `claude setup-token` expires about a year after creation — regenerate as user
  caretaker, update the env file.
