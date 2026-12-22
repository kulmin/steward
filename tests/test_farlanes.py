"""A lane on another machine, from its home (`farlanes`), and what that machine's login runs (`hostedlogin`,
DESIGN §6.2). Two roots of one project and one origin: the lab's is home, `far` the other machine's, whose log
reaches home only by `sync`. In place of ssh, a script that does what sshd does with the forced command."""

import os

import plainfixtures
import pytest
from helpers import CHECKOUT, steward
from lanefixtures import hold
from leasefixtures import machine, sync
from systemfixtures import set_memory, write_script

from steward import config, dispatch, farlanes, lanerecord, lanes

lab = plainfixtures.lab

BRIEF = "Do the thing.\nThen the other.\n"
# `cut` holds where the next connection ends: before it, or before the answer
SSHD = """
for word; do :; done
printf '%s\\n' "$*" >> "{tmp}/ssh"
cut=$(cat "{tmp}/cut" 2>/dev/null); rm -f "{tmp}/cut"
[ "$cut" = before ] && exit 255
export SSH_ORIGINAL_COMMAND="$word"
cd "$HOME"
[ "$cut" = after ] && {{ "{steward}" hosted >/dev/null 2>&1; exit 255; }}
exec "{steward}" hosted
"""


@pytest.fixture
def far(lab):
    lab.configure(
        extra='\n[[machines]]\nname = "far"\nssh = "dev@far"\nroot = "{}"\n'.format(lab.tmp / "far-0000")
    )
    write_script(lab.bin / "ssh", SSHD.format(tmp=lab.tmp, steward=CHECKOUT / "bin" / "steward"))
    return machine(lab, "far-0000")


def start(lab, *args, brief=BRIEF):
    return lab.start("--kind", "author", "--environment", "far", *args, spec=brief)


def cut(lab, where):
    (lab.tmp / "cut").write_text(where)


def kinds(root, lane):
    return [row["kind"] for row in lanes.history(root, lane)]


def sent(lab):
    return [event["subject"].removeprefix("lane:") for event in lab.events() if event["kind"] == "lane.sent"]


def waits(lab, far, lane):
    """The agent of `lane` asked and waits, its supervisor ended."""
    lab.wait(lambda: "lane.exited" in kinds(far, lane), "the lane's exit")


def test_a_lane_is_started_answered_and_retired_on_the_other_machine_from_home(lab, far):
    lab.set_behaviour("steward lane ask --question 'Which?' --wait 0\n")
    started = start(lab, "--issue", "12")
    (lane,) = sent(lab)
    assert (started.returncode, started.stdout, started.stderr) == (0, f"{lane}\n", "")
    assert lanerecord.record(lab.root, lane) is None and BRIEF in lab.wait(lambda: lab.call(1))["stdin"]
    # Until its log is here, home says only that it sent it
    shown = steward("now", cwd=lab.root).stdout
    assert lab.status(lane) == "sent" and "no word from far" in shown and "0 lane slots in use" in shown
    waits(lab, far, lane)
    sync(far, lab.root)
    assert lab.status(lane) == "asked"
    text = "Take  the 'second';  $(id) \"one\"\n"
    # An id typed in another case names the same lane
    assert steward("lane", "reply", lane.lower(), "--body", text, cwd=lab.root).returncode == 0
    lab.wait(lambda: kinds(far, lane).count("lane.exited") == 2, "the second exit")
    assert text in lab.call(2)["stdin"]
    # The step a handoff names for it works
    handoff = steward("handoff", cwd=lab.root)
    assert lane in handoff.stderr and "`steward lane retire <lane>`" in handoff.stderr
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert (retired.returncode, retired.stdout) == (0, f"retired {lane}\n"), retired.stderr
    sync(far, lab.root)
    assert lab.status(lane) == "retired" and lane not in steward("handoff", cwd=lab.root).stderr
    calls = (lab.tmp / "ssh").read_text().splitlines()
    assert all(call.startswith("-a ") and " dev@far steward lane " in call for call in calls)


@pytest.mark.parametrize("where", ["before", "after"])
def test_a_start_whose_connection_was_cut_is_finished_by_the_same_command_with_one_agent(lab, far, where):
    cut(lab, where)
    first = start(lab)
    (lane,) = sent(lab)
    assert first.returncode == 1 and "can be reached, run the same command again" in first.stderr
    assert lab.status(lane) == "sent"
    again = start(lab)
    assert (again.returncode, again.stdout) == (0, f"{lane}\n"), again.stderr
    assert ("started on far before; its log there says exited" in again.stderr) == (where == "after")
    assert sent(lab) == [lane] and kinds(far, lane).count("lane.started") == 1
    waits(lab, far, lane)
    assert lab.call(2) is None
    # Answered, the same command is a new lane, as a second `lane start` here is
    assert start(lab).stdout != f"{lane}\n" and len(sent(lab)) == 2


def test_a_lane_already_there_whose_start_is_logged_failed_is_no_success_and_is_retired_first(lab, far):
    cut(lab, "after")
    start(lab)
    (lane,) = sent(lab)
    waits(lab, far, lane)
    lanes.append(far, lane, "lane.refused", {"reason": "tmux answered too late"}, os.environ, by="root")
    for _ in range(2):  # never a second lane while the first one's agent may run
        again = start(lab)
        assert again.returncode == 1 and "its log there says failed" in again.stderr
        assert f"`steward lane retire {lane}`" in again.stderr and sent(lab) == [lane]
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert start(lab).returncode == 0 and len(sent(lab)) == 2


@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize("action", ["reply", "send"])
def test_a_message_whose_connection_was_cut_reaches_the_lane_once(lab, far, action, where):
    # The lane asks again once it is answered: the repeat must not answer that second question
    lab.set_behaviour("steward lane ask --question 'Which?' --wait 0\n")
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    sync(far, lab.root)  # the question it answers
    cut(lab, where)
    command = ("lane", action, lane, "--body", "The second one.")
    assert steward(*command, cwd=lab.root).returncode == 1
    if where == "after":
        lab.wait(lambda: kinds(far, lane).count("lane.exited") == 2, "the second question")
    again = steward(*command, cwd=lab.root)
    assert again.returncode == 0, again.stderr
    kind = {"reply": "lane.reply", "send": "lane.message"}[action]
    assert kinds(far, lane).count(kind) == 1
    lab.wait(lambda: kinds(far, lane).count("lane.exited") == 2, "the answered lane's exit")
    # Answered, the same words are a second message
    sync(far, lab.root)
    assert steward(*command, cwd=lab.root).returncode == 0 and kinds(far, lane).count(kind) == 2
    lab.wait(lambda: kinds(far, lane).count("lane.exited") == 3, "the last exit")


@pytest.mark.parametrize("where", ["before", "after"])
def test_a_retire_whose_connection_was_cut_is_finished_by_the_same_command(lab, far, where):
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    cut(lab, where)
    first = steward("lane", "retire", lane, "--agent-stopped", cwd=lab.root)
    assert first.returncode == 1 and f"`steward lane retire {lane} --agent-stopped`" in first.stderr
    again = steward("lane", "retire", lane, cwd=lab.root)
    assert again.returncode == 0, again.stderr
    assert kinds(far, lane).count("lane.retired") == 1 and not (far / "local" / "worktrees" / lane).exists()


def test_a_message_that_machine_could_not_hand_on_is_sent_again_under_its_id(lab, far):
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    log = dispatch.worktrees_dir(far) / f"{lane}.log"
    log.unlink()
    log.mkdir()  # its relaunch is refused, the message on record there
    command = ("lane", "send", lane, "--body", "The second one.")
    assert steward(*command, cwd=lab.root).returncode == 1
    log.rmdir()
    assert steward(*command, cwd=lab.root).returncode == 0
    assert kinds(far, lane).count("lane.message") == 1
    lab.wait(lambda: kinds(far, lane).count("lane.exited") >= 2, "its relaunch")


def test_a_reply_answers_the_question_home_has_seen_never_a_later_one(lab, far):
    lab.set_behaviour("steward lane ask --question 'Which?' --wait 0\n")
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    early = steward("lane", "reply", lane, "--body", "That.", cwd=lab.root)
    assert early.returncode == 1 and "no unanswered ask in the log here yet" in early.stderr
    sync(far, lab.root)
    seen = lanes.read(far, lane).open_ask()
    lanes.append(far, lane, "lane.ask", {"question": "Delete it?"}, os.environ, by=lanes.actor(lane))
    told = steward("lane", "reply", lane, "--body", "That.", cwd=lab.root)
    assert told.returncode == 0 and "a supervisor runs it" in told.stderr
    assert f"on record on far, to ask {seen};" in told.stderr
    (reply,) = lanes.read(far, lane).messages.values()
    assert reply["data"]["ask"] == seen


def test_now_shows_at_home_that_a_far_lanes_agent_ended_with_a_message_unread(lab, far):
    lab.set_behaviour(
        f"[ -e {lab.tmp}/ran ] && exit 1; touch {lab.tmp}/ran; steward lane ask --question Q --wait 0\n"
    )
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    assert steward("lane", "send", lane, "--body", "Go on.", cwd=lab.root).returncode == 0
    ended = lambda: (state := lanes.read(far, lane)).exited and state.unread() and not state.deliverable()  # noqa: E731
    lab.wait(ended, "the last delivery")
    sync(far, lab.root)
    assert "ended with a message unread" in steward("now", cwd=lab.root).stdout


def test_the_ack_of_a_lanes_done_retires_it_on_its_machine_or_says_that_it_did_not(lab, far):
    lab.set_behaviour("steward lane done --outcome succeeded --body Done.\n")
    lane = start(lab).stdout.strip()
    waits(lab, far, lane)
    sync(far, lab.root)
    done = steward("inbox", "drain", cwd=lab.root).stdout.split()[1]
    cut(lab, "before")
    acked = steward("inbox", "drain", "--ack", done, cwd=lab.root)
    assert acked.returncode == 0 and "far gave no whole answer" in acked.stderr
    assert f"steward lane retire {lane}" in acked.stderr and "lane.retired" not in kinds(far, lane)
    # An ack sent again retires it too
    assert steward("inbox", "drain", "--ack", done, cwd=lab.root).stdout == f"retired {lane}\n"
    assert kinds(far, lane).count("lane.retired") == 1


def test_a_lane_that_never_started_there_is_retired_there_or_by_hand_at_home(lab, far):
    cut(lab, "before")
    start(lab)
    (lane,) = sent(lab)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert kinds(far, lane) == ["lane.retired"]
    (lab.tmp / "ssh").unlink()
    cut(lab, "before")
    start(lab)
    lane = sent(lab)[1]
    assert steward("lane", "retire", lane, "--by-hand", cwd=lab.root).returncode == 0
    assert lab.status(lane) == "retired" and len((lab.tmp / "ssh").read_text().splitlines()) == 1


def test_a_start_that_machine_refuses_may_be_sent_again(lab, far):
    set_memory(100)
    refused = start(lab)
    assert refused.returncode == 1 and "far: steward lane start: the host has 100 MiB" in refused.stderr
    set_memory(60000)
    assert start(lab).stdout.split() == sent(lab)


def test_home_sends_no_secret_and_nothing_without_the_lease_or_to_a_machine_not_named(lab, far):
    key = "ghp_" + "a" * 36
    refused = start(lab, brief=f"Use {key}.\n")
    assert refused.returncode == 1 and "GitHub token" in refused.stderr and key not in refused.stderr
    assert "names no fra, so nothing is sent" in start(lab, "--environment", "fra").stderr
    hold(lab.origin, "third-0000", epoch=2)
    assert "LEASE: held by third-0000" in start(lab).stderr
    assert not (lab.tmp / "ssh").exists() and sent(lab) == []


@pytest.mark.parametrize(
    "entry",
    ['ssh = "-oProxyCommand=id"\nroot = "/r"', 'ssh = "far"\nroot = "r"', 'ssh = "far x"\nroot = "/r"', ""],
)
def test_a_machine_is_a_name_an_ssh_address_and_a_root(project, entry):
    toml = project / "project.toml"
    text = toml.read_text()
    toml.write_text(f'{text}\n[[machines]]\nname = "far"\n{entry}\n')
    with pytest.raises(config.ConfigError, match=r"machines\[0\]\."):
        config.load(project)
    toml.write_text(f'{text}\n[[machines]]\nname = "far"\nssh = "far"\nroot = "~/r"\n')
    assert config.load(project).machines == (config.Machine("far", "far", "~/r"),)
    assert farlanes.record(project, "lane_x") is None
