"""What the tests of lanes on the Orca backend share: the lab (`lab`, `lanefixtures.orca_lab`), the calls
the fake `orca-ide` logged (`orca_calls`, `commands`, `flag`) and the reads and waits on its state (`raw`,
`mailbox`, `worker_running`, `keeps`, `answered`), the author's set of servers (`author_set`), a refusal's
words (`KEY`, `KEY_WITHHELD`, `STAYS`), and the inbox line doctor shows while a watcher holds the pull
(`inbox_line`, `NO_RUN`, `watcher_runs`); a lane's event data (`data_of`), the fake Orca's state
(`fake_orca`), the run's mailbox and whether all of it was taken (`run_mailbox`, `taken`), and a message a
lane's agent sends (`orca_send`, `DONE`), and that agent ended by its owner (`owner_stops`)."""

import contextlib
import json
import os
import re
import signal
import subprocess

import pytest
from lanefixtures import orca_lab
from wording import WITHHELD

from steward import cache, doctor, lanerecord, locks, safefiles


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    yield from orca_lab(project, tmp_path, fake_bin, monkeypatch, made)


def orca_calls(lab):
    path = lab.orca / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def commands(lab):
    return [
        " ".join(part for part in call["argv"][:2] if not part.startswith("-")) for call in orca_calls(lab)
    ]


def flag(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


def author_set(lab):
    """The project selects two servers, and the author's set is one of them, `dokploy-staging`."""
    toml = lab.root / "project.toml"
    text = toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"')
    text = text.replace("servers = []", 'servers = ["cloudflare", "dokploy-staging"]', 1)
    toml.write_text(re.sub(r"(?m)^\[mcp\.roles\].*$", '[mcp.roles]\nauthor = ["dokploy-staging"]', text))


def answered(lab, dispatch):
    """When the fake's `worker-start` of `dispatch` answered (`time.time()`)."""
    return json.loads((lab.orca / "state.json").read_text())["dispatches"][dispatch]["answered"]


KEY = "AIza" + "b" * 35
KEY_WITHHELD = WITHHELD.replace("GitHub token", "Google API key")


def mailbox(lab, handle):
    return [
        entry
        for entry in json.loads((lab.orca / "state.json").read_text())["messages"].values()
        if entry["to_handle"] == handle
    ]


def raw(*argv):
    result = subprocess.run(["orca-ide", *argv, "--json"], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)["result"]


def owner_stops(lab, lane):
    """The owner ends the lane's agent, as they do before they say so with `--agent-stopped`."""
    os.killpg(lab.worker(lanerecord.owned(lab.root, lane))["pid"], signal.SIGKILL)


def worker_running(lab):
    """Whether any worker process the fake started (its agent terminal), or a terminal steward opened for
    one, still runs."""
    running, state = False, json.loads((lab.orca / "state.json").read_text())
    for worker in [*state["dispatches"].values(), *state["terminals"].values()]:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(worker["pid"], 0)
            running = True
    return running


def keeps(tasks=""):
    """What a start refused once it bound the lab's first Run says it leaves in Orca, before Orca's words: no
    command of Orca's removes a task or unbinds a Run (#582). `tasks`, the tasks it made there."""
    cannot = "removes a task or unbinds a Run" if tasks else "unbinds a Run"
    held = f"{tasks} in " if tasks else ""
    return (
        f"; Orca keeps {held}the Run this start bound to the coordinator's terminal, as no command of Orca's "
        f"{cannot}: the next lane start dispatches into that Run"
    )


def inbox_line(lab, env=None):
    checks = {
        check["name"]: check
        for check in doctor.diagnose(None, {**os.environ, **(env or {})}, lab.root)["checks"]
    }
    return checks["inbox"]["status"], checks["inbox"]["detail"]


NO_RUN = ("OK", "log (no live Orca lane and no kept Run, so no Orca Run to pull)")  # never "plain" (#580)


def watcher_runs(lab):
    """As while this host's inbox watcher runs, so a retire leaves the pull to it (`watch.running`)."""
    return locks.locked(
        cache.monitors_dir(lab.root) / "inbox.lock", top=safefiles.local_dir(lab.root), cause="held"
    )


STAYS = "so the worktree stays: stop the worker first"


def fake_orca(lab):
    return json.loads((lab.orca / "state.json").read_text())


def data_of(lab, lane, kind):
    return next(event["data"] for event in lab.events(lane) if event["kind"] == kind)


def run_mailbox(lab):
    return [entry for entry in fake_orca(lab)["messages"].values() if entry["to_handle"] == "run:run_test"]


def taken(lab):
    return all(entry["read"] for entry in run_mailbox(lab))


def orca_send(lab, lane, kind, *args):
    ids = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", ids["task"], "--dispatch-id", ids["dispatch"], "--from", ids["terminal"]]
    sent = subprocess.run(
        ["orca-ide", "orchestration", "send", "--type", kind, *ids, *args, "--json"], capture_output=True
    )
    assert sent.returncode == 0, sent.stdout


DONE = ["--subject", "done", "--body", "found it", "--outcome", "succeeded"]
