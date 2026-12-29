"""Where this bot's app lives. Set per app by its systemd units; inherited by sessions."""

import os
from pathlib import Path

ROOT = Path(os.environ.get("CARETAKER_ROOT") or Path.cwd())  # the app's repo
AGENT_DIR = ROOT / os.environ.get("AGENT_DIR", "agent")  # CLAUDE.md, MEMORY.md, dream.md, reports/
ENV_FILE = Path(os.environ.get("CARETAKER_ENV_FILE", "/home/caretaker/caretaker.env"))
DATA = ROOT / "data"
LOGS = ROOT / "logs"

# The endpoint belongs here as much as the token does: a session that inherited the
# token but not the base URL would send it to the wrong provider.
CREDENTIAL_KEYS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
                   "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                   "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
                   "ANTHROPIC_DEFAULT_HAIKU_MODEL")


def session_env():
    """Environment for a claude run. The CLI strips credentials from the subprocesses
    a session spawns, so a run started from inside another session inherits none.
    Fill the gaps per key from the env file; anything already set wins."""
    env = dict(os.environ)
    if not ENV_FILE.exists():
        return env
    for line in ENV_FILE.read_text().splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key in CREDENTIAL_KEYS and not env.get(key):
            env[key] = value.strip().strip("'\"")
    return env
