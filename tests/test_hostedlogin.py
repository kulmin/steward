"""What the login of a machine that sends lanes here runs (`hostedlogin`, DESIGN §6.2): `steward hosted`, as
sshd runs a forced command, the lab's root being the machine without the lease."""

import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading

import plainfixtures
import pytest
from helpers import steward
from lanefixtures import git, hold
from leasefixtures import OTHER
from systemfixtures import write_script
from test_hostedstart import BRIEF, LANE, argv

from steward import hostedlogin, hostedstart, lanelock, lanerecord, lanes, plain, plaintmux
from steward.refusals import Refused

lab = plainfixtures.lab

# What sshd sets for a login, whose forwarded agent ends with it
LOGIN = {"SSH_AUTH_SOCK": "/gone", "SSH_CONNECTION": "c", "SSH_CLIENT": "c", "SSH_TTY": "t"}
MANAGER = """case "$*" in
"--user show-environment") echo SSH_AUTH_SOCK=/own ;;
"getenv SSH_AUTH_SOCK") echo /own ;;
esac"""


@pytest.fixture
def held(lab):
    """The lab with the lease held by OTHER at epoch 3, its user manager naming an ssh agent, and a lane's
    agent that asks and ends."""
    hold(lab.origin, OTHER, epoch=3)
    for name in ("systemctl", "launchctl"):
        write_script(lab.bin / name, MANAGER)
    lab.set_behaviour(f"env > {lab.tmp}/env.$$; steward lane ask --question 'Which?' --wait 0\n")
    return lab


def login(lab, *words, stdin=""):
    asked = shlex.join(["steward", "lane", "--project", str(lab.root), *words])
    return steward("hosted", cwd=lab.tmp, env={**LOGIN, "SSH_ORIGINAL_COMMAND": asked}, stdin=stdin)


def tell(lab, action, text, whole=None, lane=LANE):
    """Send `text`, which is what came of `whole` where the connection was cut."""
    given = f"{hashlib.sha256((whole or text).encode()).hexdigest()}-a"
    return login(lab, action, lane, "--given", given, "--body", "-", stdin=text)


def gone():
    """A supervisor that has ended, by a pid the system gave: macOS's ps refuses one past its own largest."""
    ended = subprocess.Popen(["true"])
    ended.wait()
    return {"pid": ended.pid, "pid_start": "1", "via": "background"}


def started(lab):
    result = login(lab, *argv(lab.root)[1:], stdin=BRIEF)
    assert (result.returncode, result.stdout, result.stderr) == (0, f"{LANE}\n", "")
    lab.wait_kind(LANE, "lane.exited")
    # The start's try to update this checkout, which no project lists, so that no later event is its
    lab.wait(lambda: "tool.stuck" in [event["kind"] for event in lab.events()], "the try to update steward")


@pytest.mark.parametrize("agent", ["the user manager's", "none"])
def test_a_lane_is_started_answered_and_retired_over_the_login_with_this_machine_s_own_agent(held, agent):
    if agent == "none":
        for name in ("systemctl", "launchctl"):
            write_script(held.bin / name, "exit 1")
    started(held)
    text = "Take  the 'second';  $(id) \"one\"\n"
    assert tell(held, "reply", text).returncode == 0
    held.wait_kind(LANE, "lane.exited", 2)
    assert text in held.call(2)["stdin"]
    # Its start and its relaunch: what the login's SSH_* variables name was gone with it
    said = [path.read_text().splitlines() for path in held.tmp.glob("env.*")]
    own = [] if agent == "none" else ["SSH_AUTH_SOCK=/own"]
    assert [[line for line in lines if line.startswith("SSH_")] for lines in said] == [own, own]
    retired = login(held, "retire", LANE, "--hosted")
    assert (retired.returncode, retired.stdout) == (0, f"retired {LANE}\n"), retired.stderr
    assert "already retired" in login(held, "retire", LANE, "--hosted").stdout


@pytest.mark.parametrize("action", ["reply", "send"])
def test_a_message_sent_again_under_its_id_reaches_the_lane_once_and_whole(held, action):
    # It came cut off halfway first; then its answer was lost, so its home repeats it, when the lane it
    # answered has no open question any more
    held.set_behaviour(
        f"[ -e {held.tmp}/asked ] && exec steward lane heartbeat --phase on\n"
        f"touch {held.tmp}/asked; steward lane ask --question 'Which?' --wait 0\n"
    )
    started(held)
    cut = tell(held, action, "Not th", whole="Not that.")
    assert cut.returncode == 1 and "send it again" in cut.stderr
    first = tell(held, action, "Not that.")
    held.wait_kind(LANE, "lane.exited", 2)
    again = tell(held, action, "Not that.")
    assert (again.returncode, again.stdout) == (0, first.stdout), again.stderr
    kind = {"reply": "lane.reply", "send": "lane.message"}[action]
    assert held.kinds(LANE).count(kind) == 1 and held.call(3) is None


@pytest.mark.parametrize("action", ["reply", "send"])
def test_a_message_to_a_lane_whose_supervisor_is_gone_relaunches_it_and_says_whether_one_runs(held, action):
    # As after a restart of the machine, where no `steward watch lanes` runs to relaunch it
    none = tell(held, action, "That.")
    assert none.returncode == 1 and "cannot be told: no lane" in none.stderr
    started(held)
    session = lanerecord.record(held.root, LANE)["session"]
    lanerecord.update_record(held.root, LANE, supervisor=gone(), exited=False, session=None)
    for _ in range(2):  # recorded, once, though nothing can resume it
        told = tell(held, action, "That.")
        assert told.returncode == 0 and "no supervisor runs it; messages it has not read: 1" in told.stderr
    lanerecord.update_record(held.root, LANE, session=session)
    held.set_behaviour(f"until [ -e {held.tmp}/end ]; do sleep 0.05; done; steward lane heartbeat --phase on")
    told = tell(held, action, "That.", lane=LANE.lower())
    (held.tmp / "end").touch()
    assert told.returncode == 0 and ": a supervisor runs it" in told.stderr
    held.wait_kind(LANE, "lane.exited", 2)
    assert held.call(2)["stdin"].count("That.") == 1 and held.call(3) is None


def test_the_login_waits_for_the_lanes_lock_to_relaunch_it_as_no_later_tick_comes(held, monkeypatch):
    started(held)
    lanerecord.update_record(held.root, LANE, supervisor=gone(), exited=False)
    lanes.append(held.root, LANE, "lane.message", {"text": "That."}, os.environ, by="root")
    with lanelock.locked(held.root, LANE):  # another command's, which ends while the login waits
        login = threading.Thread(target=hostedlogin._relaunched, args=(held.root, LANE))
        login.start()
        login.join(0.5)
    login.join()
    held.wait_kind(LANE, "lane.exited", 2)
    assert held.call(2)["stdin"].count("That.") == 1


def test_a_message_whose_relaunch_tmux_did_not_answer_is_delivered_when_it_is_sent_again(held, monkeypatch):
    started(held)
    given = f"{hashlib.sha256(b'That.').hexdigest()}-a"

    def silent(*args):
        raise plaintmux.Unanswered("no answer")

    # A tmux that ran no session of the lane's, and then runs what new-session is given, off its call's output
    # before it answers, as a server does: steward kills the group of a call whose output is still held
    pane = (
        "import subprocess, sys; print(subprocess.Popen(sys.argv[sys.argv.index('--') + 1 :],"
        " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True).pid)"
    )
    runs = f'exec {sys.executable} -c "{pane}" "$@"'
    write_script(held.bin / "tmux-says", f'case "$*" in *list-panes*) echo 1 1 other ;; *) {runs} ;; esac')
    monkeypatch.setenv("STEWARD_TMUX", "tmux-says")
    with monkeypatch.context() as patch, pytest.raises(Refused, match="send it again under its id"):
        patch.setattr(plaintmux, "run_tmux", silent)
        plain.PlainBackend(held.root, dict(os.environ)).send(LANE, "That.", given)
    assert tell(held, "send", "That.").returncode == 0
    held.wait_kind(LANE, "lane.exited", 3)  # the relaunch that never ran counts as one
    assert held.call(2)["stdin"].count("That.") == 1 and held.kinds(LANE).count("lane.message") == 1


def test_a_command_that_writes_does_nothing_while_origin_cannot_say_who_holds_the_lease(held):
    # Written at an epoch home has left since, it would never count there, though answered 0
    started(held)
    before = held.events()
    held.origin.rename(held.tmp / "gone")
    retire = ("retire", LANE, "--hosted")
    for refused in (tell(held, "reply", "That."), tell(held, "send", "That."), login(held, *retire)):
        assert refused.returncode == 1 and "nothing is done, so send it again" in refused.stderr
    assert held.events() == before and LANE in login(held, "list").stdout
    (held.tmp / "gone").rename(held.origin)
    assert login(held, *retire).returncode == 0


def test_a_retire_of_no_lane_or_of_one_whose_record_cannot_be_read_never_says_it_is_done(held):
    typo = login(held, "retire", "lane_typo", "--hosted")
    assert typo.returncode == 2 and not lanerecord.records(held.root) and held.kinds("lane_typo") == []
    started(held)
    record = lanerecord.record_path(held.root, LANE)
    worktree = lanerecord.record(held.root, LANE)["worktree"]
    held.write_record(LANE, "")
    refused = login(held, "retire", LANE, "--hosted")
    assert refused.returncode == 1 and str(record) in refused.stderr
    # The step it names
    git("worktree", "remove", "--force", worktree, cwd=held.source)
    record.unlink()
    assert login(held, "retire", LANE, "--hosted", "--by-hand").returncode == 0
    assert held.status(LANE) == "retired"


def test_a_start_that_arrives_after_its_home_retired_the_lane_starts_nothing(held):
    assert login(held, "retire", LANE, "--hosted").returncode == 0
    late = login(held, *argv(held.root)[1:], stdin=BRIEF)
    assert late.returncode == hostedstart.USED_UP and held.call(1) is None
    assert held.kinds(LANE) == ["lane.retired"]


def test_what_a_command_writes_here_carries_the_lease_its_home_took_since(held):
    # Before the sync brings that lease: at the older epoch, home would ignore the reply
    started(held)
    hold(held.origin, OTHER, epoch=7)
    assert tell(held, "reply", "That.").returncode == 0
    replied = [
        json.loads(row["line"]) for row in lanes.history(held.root, LANE) if row["kind"] == "lane.reply"
    ]
    assert [event["epoch"] for event in replied] == [7]
    held.wait_kind(LANE, "lane.exited", 2)


def test_a_project_path_relative_to_the_login_s_folder_names_that_project(held):
    asked = f"steward lane --project {held.root.relative_to(held.tmp)} list"
    ran = steward("hosted", cwd=held.tmp, env={"SSH_ORIGINAL_COMMAND": asked})
    assert (ran.returncode, ran.stderr) == (0, "")


@pytest.mark.parametrize(
    "asked",
    [
        "",
        "id",
        "steward secret get x",
        "steward log --project {root}",
        "steward lane --project {root} done --outcome failed --body x",
        "steward lane --project {root} start --kind author --spec -",
        "steward lane --project {root} start --hosted {hosted} --kind author --spec /etc/passwd",
        "steward lane --project {root} send x --given a --body /etc/passwd",
        "steward lane --project {root} send x --body -",
        "steward lane list",
        "steward lane --project {root} list; touch {root}/ran",
        "steward lane --project {root} show $(touch {root}/ran)",
        "steward lane --project '{root} list",
    ],
)
def test_the_login_runs_a_homes_lane_commands_alone_and_no_shell(held, asked):
    hosted = f"{LANE} {OTHER} 3 {'0' * 64} {'0' * 64}"
    environ = {"SSH_ORIGINAL_COMMAND": asked.format(root=held.root, hosted=hosted)}
    ran = steward("hosted", cwd=held.tmp, env=environ, stdin="x")
    assert ran.returncode == 2 and ran.stdout == "" and "passwd" not in ran.stderr
    assert not (held.root / "ran").exists() and held.events() == []
