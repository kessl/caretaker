"""Self-check for ops/: the updater, the propose script, the restart flags.
Run: python3 tests/test_ops.py (the updater part needs Linux tools and is skipped without them)"""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
tmp = Path(tempfile.mkdtemp())
os.environ["GIT_CONFIG_GLOBAL"] = os.devnull  # no commit signing or hooks from the host


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def script(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


# --- propose: what may not be published -------------------------------------------
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("propose", str(REPO / "ops" / "propose"))
propose = importlib.util.module_from_spec(importlib.util.spec_from_loader("propose", loader))
loader.exec_module(propose)

ok = ["src/caretaker/bot.py", "tests/test_bot.py", "README.md"]
assert propose.problems(ok, "def f():\n    return 'C1'  # git@github.com:o/r, a@example.com") == []
for name in ("template/agent/MEMORY.md", "src/data/app.db", "docs/shot.png", "ops/bot.env", "x.py"):
    assert propose.problems([name], ""), name
# assembled here so that this file passes its own check
planted = {"token or key": "xoxb" + "-123456789012", "email address": "jan.novak" + "@mail.cz",
           "IBAN": "CZ65" + "0800 0000 1920 0014 5399", "Slack ID": "C0AB" + "CDEF123",
           "private host": "db." + "lan"}
for what, value in planted.items():
    found = propose.problems(ok, f"x = '{value}'")
    assert any(what in line for line in found), (what, found)
    assert not any(value in line for line in found), "the report must not repeat the value"
assert "env file" in propose.problems(ok, "a hunter2hunter2 b", ["hunter2hunter2"])[0]

# --- propose: end to end against a throwaway remote ---------------------------------
origin, clone = tmp / "origin.git", tmp / "clone"
git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
git(tmp, "clone", "-q", str(origin), str(clone))
(clone / "ops").mkdir()
(clone / "tests").mkdir()
shutil.copy(REPO / "ops" / "propose", clone / "ops" / "propose")
(clone / "tests" / "test_x.py").write_text("print('ok')\n")
git(clone, "add", "-A")
git(clone, "commit", "-q", "-m", "start")
git(clone, "push", "-q", "origin", "HEAD:main")
env_file = tmp / "app.env"
env_file.write_text("SLACK_BOT_TOKEN=swordfish-swordfish\nANTHROPIC_MODEL=some/model-name\n")


def run_propose(*args):
    return subprocess.run([sys.executable, "ops/propose", *args], cwd=clone, text=True,
                          capture_output=True, env={**os.environ, "CARETAKER_ENV_FILE": str(env_file)})


def branches():
    return git(tmp, "--git-dir", str(origin), "branch", "--format=%(refname:short)").split()


git(clone, "checkout", "-q", "--detach", "origin/main")
assert run_propose("nothing-new", "x").returncode != 0
(clone / "MEMORY.md").write_text("remember this\n")
refused = run_propose("with-memory", "add notes")
assert refused.returncode != 0 and "MEMORY.md" in refused.stderr, refused.stderr
(clone / "MEMORY.md").unlink()
(clone / "tests" / "test_x.py").write_text("print('swordfish-swordfish')\n")
refused = run_propose("with-secret", "add a check")
assert refused.returncode != 0 and "env file" in refused.stderr
assert "swordfish" not in refused.stderr
(clone / "tests" / "test_x.py").write_text("raise SystemExit(1)\n")
assert "fails" in run_propose("red-tests", "break it").stderr
assert branches() == ["main"], "a refused change must not be pushed"
(clone / "tests" / "test_x.py").write_text("print('better')\n")
done = run_propose("better-check", "Print something better")
assert done.returncode == 0, done.stderr
assert "compare/main...agent/better-check" in done.stdout
assert branches() == ["agent/better-check", "main"]
assert git(clone, "log", "-1", "--format=%an %ae") == "caretaker-agent agent@example.com"
(clone / "tests" / "test_x.py").write_text("print('best')\n")  # the same topic updates it
assert run_propose("better-check", "Print the best").returncode == 0
assert git(clone, "rev-list", "--count", "origin/main..HEAD") == "1"

# --- managed settings: whole PDFs are refused, page images and other files are not ------
hook = json.loads((REPO / "ops" / "managed-settings.json").read_text())
command = hook["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
for tool_input, code in [({"file_path": "/a/X.PDF"}, 2), ({"file_path": "/a/x.pdf", "pages": "1-5"}, 0),
                         ({"file_path": "/a/x.png"}, 0)]:
    ran = subprocess.run(["sh", "-c", command], input=json.dumps({"tool_input": tool_input}),
                         capture_output=True, text=True)
    assert ran.returncode == code, (tool_input, ran)

# --- template: the restart flags are applied and consumed ------------------------------
harness = tmp / "harness"
harness.mkdir()
for flag in ("restart-app", "restart-bogus"):
    (harness / flag).touch()
result = subprocess.run(
    ["sh", str(REPO / "template" / "ops" / "caretaker-harness-apply")], capture_output=True, text=True,
    env={**os.environ, "HARNESS_DIR": str(harness), "SYSTEMCTL": "echo", "DELAY_S": "0"})
assert result.returncode == 0, result.stderr
assert "unknown flag: restart-bogus" in result.stdout
assert list(harness.iterdir()) == []

# --- updater ------------------------------------------------------------------------------
if not shutil.which("flock"):
    print("ok (updater skipped: no flock here)")
    sys.exit()

bot_repo, base = tmp / "bot", tmp / "opt"
git(tmp, "init", "-q", "-b", "main", str(bot_repo))
(bot_repo / "pyproject.toml").write_text('[project]\nname = "x"\n[project.scripts]\nsay = "hello:main"\n')
(bot_repo / "src").mkdir()
(bot_repo / "src" / "hello.py").write_text("def main():\n    print('hello')\n")
# stands in for `uv sync --directory <release> ...`
fake_uv = script(tmp / "uv", f"""echo "$@" > {tmp}/uv-args
{sys.executable} -m venv --without-pip "$4/.venv"
""")


def release(text):
    (bot_repo / "version").write_text(text)
    git(bot_repo, "add", "-A")
    git(bot_repo, "commit", "-q", "-m", text)
    return git(bot_repo, "rev-parse", "HEAD")


queue, calls, posts = tmp / "queue.json", tmp / "calls", tmp / "posts"
queue.write_text("[]")
# the fake bot starts unless the selected version says "broken"
fake_systemctl = script(tmp / "systemctl", f"""echo "$@" >> {calls}
case "$1 $2" in
  "restart bot") ! grep -q broken {base}/current/version ;;
  "is-active --quiet") exit 0 ;;
  "is-active dream") cat {tmp}/dream ;;
esac
""")
(tmp / "dream").write_text("inactive\n")


def update(*args, passed="true", **extra):
    if calls.exists():
        calls.unlink()
    done = subprocess.run(
        [str(REPO / "ops" / "caretaker-update"), *args], capture_output=True, text=True,
        env={**os.environ, "REPO": str(bot_repo), "BASE": str(base), "UV": fake_uv,
             "PYTHON": sys.executable, "SYSTEMCTL": fake_systemctl, "BOT_UNIT": "bot",
             "BUSY_UNITS": "dream", "QUEUE": str(queue), "SETTLE_S": "0", "POLL_S": "1",
             "TESTS_PASSED": passed, "WAIT_S": "2",
             "NOTIFY": script(tmp / "notify", f'echo "$1" >> {posts}\n'), **extra})
    return done, calls.read_text() if calls.exists() else ""


def current():
    return (base / "current").resolve().name


first = release("one")
done, log = update("--no-restart")
assert done.returncode == 0 and current() == first and log == "", (done, log)
assert {"--no-build", "--frozen"} <= set((tmp / "uv-args").read_text().split()), "no build scripts"
said = subprocess.run([str(base / "current/.venv/bin/say")], capture_output=True, text=True)
assert said.stdout == "hello\n", said
assert update()[1] == "", "nothing new: nothing restarted"
assert not posts.exists()

second = release("two")
assert "tests not passed" in update(passed="false")[0].stdout and current() == first
done, log = update(UV="false")
assert done.returncode != 0 and log == "" and current() == first, "a failed download changes nothing"
done, log = update()
assert done.returncode == 0 and current() == second and "restart bot" in log, done
assert (base / "releases" / first).exists(), "the previous version stays for a rollback"
assert f"compare/{first[:7]}...{second[:7]}" in posts.read_text(), "every update is announced"

# a version that does not start: back to the old one, say so, never try it again
broken = release("broken")
done, log = update()
assert done.returncode == 1 and current() == second and log.count("restart bot") == 2, done
assert broken[:7] in posts.read_text()
done, log = update()
assert "failed here before" in done.stdout and log == "" and current() == second

# the next good version is picked up; a busy bot delays it, but not for ever
third = release("three")
queue.write_text('[\n {"ts": "1"}\n]')
done, log = update()
assert current() == third and "restart bot" in log, done
assert sorted(p.name for p in (base / "releases").iterdir()) == sorted([second, third])
queue.write_text("[]")
(tmp / "dream").write_text("activating\n")
release("four")
done, log = update()
assert log.count("is-active dream") >= 2, "a running dream is waited for"
print("ok")
