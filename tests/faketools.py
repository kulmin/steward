"""The fake tools a test puts first on PATH: Orca's CLI (`ORCA_FAKES`, with the answers recorded in
`FIXTURES`; `NO_ORCA` for none), and the `claude` and `codex` agents a lab runs (`FAKE_AGENT`), with Claude's
config as Claude writes it (`CLAUDE_CONFIG`, `claude_config`, `accept_bypass`) and a JSON value nested too
deep to read (`DEEP`).

Each fake agent records its arguments, stdin, environment and cwd as `calls/<n>.json`, then runs
`behaviour.sh <n> <agent>`."""

import json
import sys

from helpers import CHECKOUT

from steward import orca

FIXTURES = CHECKOUT / "tests" / "fixtures"


# The fake Orca CLI's behaviours: answer the worker-list probe with recorded output, fail it, answer it in a
# byte that is not UTF-8, or hang; or be `fakeorca.py`, which keeps state in $FAKE_ORCA_STATE and, as the
# real CLI (Node) does, reads and writes UTF-8 under any locale. That one is imported, not run as a script,
# so its bytecode is cached, and without site-packages (-I -S), which it needs none of: the suite starts it
# thousands of times. Each answers `--version` as orca-ide does, whether or not Orca runs: $FAKE_ORCA_VERSION,
# else the version steward was proven on.
HANG = 60  # seconds the hanging fake sleeps
ORCA_FAKES = {
    "answers": f'case "$*" in *run-current*) cat "{FIXTURES}/orca/run-current.json";; '
    f'*check*) cat "{FIXTURES}/orca/check-all.json";; *) cat "{FIXTURES}/orca/worker-list.json";; esac',
    "fails": "exit 1",
    "garbles": "printf '\\377'",
    "hangs": f"exec sleep {HANG}",
    "stateful": f'exec "{sys.executable}" -X utf8 -I -S -c "import sys; sys.path.insert(0, sys.argv.pop(1)); '
    f'import fakeorca" "{CHECKOUT / "tests"}" "$@"',
}
ORCA_FAKES = {
    name: f'[ "$*" = --version ] && echo "${{FAKE_ORCA_VERSION-{orca.PROVEN}}}" && exit\n{fake}'
    for name, fake in ORCA_FAKES.items()
}
# No Orca CLI here, on a Mac either, where steward looks past PATH, and in /Applications with no directory set
NO_ORCA = {"PATH": "", "ORCA_CLI_BIN_DIR": "/nowhere"}


# Claude's config as an Orca lab's HOME holds it, as Claude writes it (`claude_config`): the owner's account
# and other projects, none of them a lane's
CLAUDE_CONFIG = {
    "numStartups": 7,
    "tipsHistory": {},
    "oauthAccount": {"displayName": "Zoë Ørsted", "scopes": ["user:inference", "user:profile"]},
    "cachedRatio": 0.5,
    "projects": {"/elsewhere": {"hasTrustDialogAccepted": True, "allowedTools": [], "lastCost": 1.25}},
}


def claude_config(config):
    """`config` as Claude Code writes its config: `JSON.stringify(config, null, 2)`, past ASCII as it is."""
    return json.dumps(config, indent=2, ensure_ascii=False)


# A JSON value nested past what Python's json reads, a RecursionError, on every Python 3.11+ (#572)
DEEP = "[" * 1_000_000 + "]" * 1_000_000


def accept_bypass(home):
    """Claude's user settings in `home` as accepting its Bypass Permissions warning writes them (#572)."""
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".claude" / "settings.json").write_text('{\n  "skipDangerousModePermissionPrompt": true\n}')


FAKE_AGENT = """\
import json, os, subprocess, sys, time
calls = {calls!r}
os.makedirs(calls, exist_ok=True)
here = (os.getcwd(), os.path.realpath(os.getcwd()))
if {agent!r} == "claude" and "-p" not in sys.argv:
    # Interactive, as `steward launch` runs it in an Orca lane's terminal: its trust dialog in a folder its
    # config does not trust (or FAKE_CLAUDE_DIALOG), which it shows until it ends; else its SessionStart
    # hooks, its prompt, and the task Orca types into it (`fakeorca`)
    config = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.environ["HOME"], ".claude.json")
    try:
        with open(config) as file:
            projects = json.load(file).get("projects", {{}})
    except (OSError, ValueError, AttributeError):
        projects = {{}}
    if os.environ.get("FAKE_CLAUDE_DIALOG") or not any(
        projects.get(path, {{}}).get("hasTrustDialogAccepted") for path in here
    ):
        print("Do you trust the files in this folder?", flush=True)
        time.sleep(3600)
    settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
    for hook in settings.get("hooks", {{}}).get("SessionStart", []):
        for each in hook["hooks"]:
            subprocess.run(each["command"], shell=True, check=True)
if {agent!r} == "codex" and "exec" not in sys.argv:
    # Interactive, as `steward launch` runs it in an Orca lane's terminal: its trust dialog in a folder no
    # `-c projects` override trusts (or FAKE_CODEX_DIALOG), which it shows until it ends; else its prompt,
    # where Orca names it codex (`fakeorca`), and the task Orca types into it
    import tomllib
    settings = [value for flag, value in zip(sys.argv, sys.argv[1:]) if flag == "-c"]
    projects = {{}}
    for setting in settings:
        projects |= tomllib.loads(setting).get("projects", {{}}) if setting.startswith("projects=") else {{}}
    if os.environ.get("FAKE_CODEX_DIALOG") or not any(
        projects.get(path, {{}}).get("trust_level") == "trusted" for path in here
    ):
        print("Do you trust the contents of this directory?", flush=True)
        time.sleep(3600)
    marked = os.path.join(os.environ["FAKE_ORCA_STATE"], os.environ["ORCA_TERMINAL_HANDLE"] + ".agent")
    with open(marked, "w") as at:
        at.write("codex")
if "-p" not in sys.argv if {agent!r} == "claude" else "exec" not in sys.argv:
    typed = os.path.join(os.environ["FAKE_ORCA_STATE"], os.environ["ORCA_TERMINAL_HANDLE"] + ".input")
    while not os.path.exists(typed):
        time.sleep(0.05)
    with open(typed) as file:
        stdin = file.read()
else:
    stdin = sys.stdin.read()
number = len(os.listdir(calls)) + 1
record = {{"argv": sys.argv[1:], "stdin": stdin, "cwd": os.getcwd(), "env": dict(os.environ)}}
# Written aside, then linked in whole, so a reader never sees a partial call, and never over another
# agent's that took the same number.
staging = os.path.join(os.path.dirname(calls), f".call-{{os.getpid()}}.json")
with open(staging, "w") as file:
    json.dump(record, file)
while True:
    try:
        os.link(staging, os.path.join(calls, f"{{number}}.json"))
        break
    except FileExistsError:
        number += 1
os.unlink(staging)
sys.stdout.flush()
sys.exit(subprocess.run(["sh", {behaviour!r}, str(number), {agent!r}]).returncode)
"""
