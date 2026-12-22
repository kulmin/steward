"""`steward watch tool` (#585, `toolwatch`): step 1 again and again while a root coordinates, on the lab's
tool checkout, and each watcher going on with the new code; and once after each start of a lane for another
machine (#803), over that machine's login (`hostedlogin`)."""

import errno
import json
import os
import select
import shlex
import signal
import subprocess
import time
from unittest.mock import Mock

import pytest
import resumefixtures
from conftest import running_with
from helpers import TIMEOUT, run, soon, steward
from lanefixtures import git, stop
from leasefixtures import host, machine, sync
from resumefixtures import Execed, installs, logged, pushed, renewing, tool_kinds
from systemfixtures import write_script
from test_hostedlogin import LOGIN, MANAGER
from test_hostedstart import BRIEF, LANE, argv

from steward import arming, cache, events, lease, process, project, toolupdate, toolwatch, watch
from steward import relay as relay_module
from steward import renewal as renewal_module

# The fixtures of resume's tests
lab = resumefixtures.lab
launcher = resumefixtures.launcher


def test_the_tool_s_watcher_brings_a_merge_here_and_every_watcher_goes_on_with_the_new_code_unseen(
    lab, launcher, watching
):
    # The lab's project is not steward's own. Its one check runs once a day, and is in flight all along
    runs, go = lab.tmp / "runs", lab.tmp / "go"
    script = f'echo start >> "{runs}"\nwhile [ ! -e "{go}" ]; do sleep 0.05; done\necho end >> "{runs}"'
    write_script(lab.root / "c.sh", f"{script}\necho down\nexit 1")
    with (lab.root / "project.toml").open("a") as toml:
        toml.write('\n[[checks]]\nname = "c"\ngroup = "g"\ncommand = ["./c.sh"]\ninterval = 86400\n')
    toolupdate.update(lab.root)
    (old,) = installs(lab)
    for name in (".#pr.py", "gone.py"):  # an editor's lock, and a module no one can read: both are absent
        (lab.tool / "steward" / name).symlink_to("nowhere")
    tool, lanes_, checks = started = [
        watching(name, lab.root, launcher=(launcher,)) for name in ("tool", "lanes", "checks g")
    ]
    for watcher in started:
        assert watcher.line().startswith("START ")
    events.append(lab.root, "root.started", actor="root", data={}, environ=os.environ)  # a relay starts there
    relay = watching("relay", lab.root, launcher=(launcher,))
    soon(lambda: watch.relaying(lab.root) and runs.exists(), "the relay and the check's run")
    monitor = cache.monitors_dir(lab.root) / "lanes.json"
    since = json.loads(monitor.read_text())["started_at"]

    # Code that does not start: a hand's, half edited, in the checkout, and a merge's, which never gets there
    edited = lab.tool / "steward" / "pr.py"
    whole = edited.read_text()
    edited.write_text("def")
    line = tool.line()
    assert line.startswith("TOOL steward the steward in ") and "; undo or correct " in line == relay.line()
    os.utime(edited)  # saved again, no better: said once more
    assert tool.line() == relay.line() == line
    edited.write_text(whole)
    soon(lambda: tool_kinds(lab)[-1] == "tool.updated", "the edit undone")
    pushed(lab, {"steward/pr.py": "raise ImportError('broken')\n"})
    line = tool.line()
    assert line.startswith("TOOL steward the steward at the tip of ") and "ImportError: broken" in line
    assert "; merge a fix there" in line == relay.line() and git("rev-parse", "HEAD", cwd=lab.tool) == old

    # The fix: each goes on as the same watcher, whose lock is never free, and the relay after its last line.
    # A Claude root is on record, whose other watchers `steward handoff` stopped: going over starts none
    root = {"pid": os.getpid(), "started": process.start_time(os.getpid()), "agent": "claude"}
    (monitor.parent / arming.ROOT).write_text(json.dumps(root))
    assert arming.claude_root(lab.root)
    (monitor.parent / relay_module.RELAY).unlink()  # as a read of it that fails
    head = pushed(lab, {"steward/pr.py": whole, "steward/renewal.py": renewing(lab)})
    while not select.select([lanes_.process.stdout], [], [], 0)[0]:
        assert watch.running(lab.root, "lanes")
    for watcher in (lanes_, tool, relay):
        assert watcher.line() == "NEW"
    assert git("rev-parse", "HEAD", cwd=lab.tool) == head
    soon(lambda: installs(lab) == [old, head], "the install")
    assert json.loads(monitor.read_text())["started_at"] == since
    checks.quiet()  # it waits for its run, whose outcome it would lose
    valid = (lab.root / "project.toml").read_text()
    (lab.root / "project.toml").write_text(f"{valid}\n[[checks")  # which stops no watcher that runs
    go.touch()
    assert [checks.line(), checks.line()] == ["ALERT c down", "NEW"]
    assert relay.line() == "ALERT c down"
    checks.quiet()
    (lab.root / "project.toml").write_text(valid)
    checks.quiet()
    assert checks.process.poll() is None
    assert runs.read_text().split() == ["start", "end"]  # and knows that the next is due in a day
    assert tool_kinds(lab) == ["tool.stuck", *["tool.stuck", "tool.updated"] * 2]


@pytest.mark.parametrize("ends", ["stopped", "root", "refused", "role"])
def test_a_watcher_that_ends_as_it_goes_over_to_new_code_reads_as_stopped(lab, launcher, watching, ends):
    # The new code's first step sends the stop, before its handler is in place, so it lands in the exec, or
    # ends the root the watcher runs for, before its start checks that root (#749), or makes the new code
    # take a group for this watcher, which then refuses its start as a usage error (#753); or the new code's
    # role gate refuses the watcher before its start runs at all (#761). However it ends, it reads as stopped
    # once its process is gone, by its lock (`watch.running`), and not before
    root = subprocess.Popen(["sleep", "600"])
    watcher = watching(f"lanes --parent {root.pid}", lab.root, launcher=(launcher,))
    assert watcher.line().startswith("START ") and watch.running(lab.root, "lanes")
    ends_root = f"ended = __import__('steward.process').process.ends({root.pid})"
    watchers = "__import__('steward.watch').watch.WATCHERS"
    ending = {  # the root ends, and the new code waits until that shows
        "stopped": ["os.kill(os.getpid(), signal.SIGTERM)"],
        "root": [ends_root, f"os.kill({root.pid}, 9)", "while not ended():", "    pass"],
        "refused": [f"{watchers}['lanes'] = {watchers}['lanes']._replace(grouped=True)"],
        "role": [],
    }[ends]
    if ends == "role":  # as an environment the new code reads otherwise would
        gate = lab.tool / "steward" / "cli.py"
        role = "    role, lane, why = environment.role(environ, cwd, root, lanerecord.records(root))\n"
        assert gate.read_text().count(role) == 1
        gate.write_text(gate.read_text().replace(role, f'{role}    role = "lane"\n'))
    said = 'print("NEW", flush=True)\n'
    steps = "".join(f"            {line}\n" for line in ending)
    (lab.tool / "steward" / "renewal.py").write_text(renewing(lab).replace(said, said + steps))
    if ends == "role":
        assert watcher.process.wait(timeout=20) == 1
        assert b"steward watch: refused: this command writes to " in watcher.process.stderr.read()
    else:
        assert watcher.line() == "NEW"
        assert watcher.process.wait(timeout=20) == (2 if ends == "refused" else 0)
    root.kill()
    root.wait()
    assert not watch.running(lab.root, "lanes")


@pytest.mark.parametrize(
    "refused, refusal",
    [
        ("watchcmd.py", b"steward: error: unrecognized arguments ("),  # its count is argparse's
        ("lanewatch.py", b"steward watch: usage error: `steward watch lanes` takes the group"),
    ],
    ids=["argparse", "usage"],
)
def test_a_watcher_stays_on_its_code_while_the_new_code_refuses_its_arguments(
    lab, launcher, watching, refused, refusal
):
    # The new code takes no --parent, or takes a group for this watcher, both of which the watcher's exec
    # would refuse: its trial refuses them, and the watcher says why in its log (#756)
    root = subprocess.Popen(["sleep", "600"])
    watcher = watching(f"lanes --parent {root.pid}", lab.root, launcher=(launcher,))
    assert watcher.line().startswith("START ")
    code = lab.tool / "steward" / refused
    code.write_text(
        code.read_text().replace('"--parent",', '"--claude-root",')
        if refused == "watchcmd.py"
        else code.read_text() + "watch.WATCHERS['lanes'] = watch.WATCHERS['lanes']._replace(grouped=True)\n"
    )
    (lab.tool / "steward" / "renewal.py").write_text(renewing(lab))
    said, stderr = b"", watcher.process.stderr.fileno()
    while b"it stays on its code" not in said and select.select([stderr], [], [], 60)[0]:
        if not (chunk := os.read(stderr, 4096)):
            break
        said += chunk
    assert b"new code said: " + refusal in said
    watcher.process.terminate()
    assert watcher.process.wait(timeout=20) == 0  # it ran on, and stops as it always does
    assert b"NEW" not in watcher.buffer + watcher.process.stdout.read()
    root.kill()
    root.wait()


@pytest.mark.parametrize("state", ["detached", "diverged", "dirty", "install", "mode", "revert", "untracked"])
def test_a_tool_that_cannot_follow_its_branch_is_left_as_it_is_and_said_once_per_state(lab, capfd, state):
    def tick():
        toolwatch._tick(lab.root, dict(os.environ))

    def said():
        return [event["data"]["text"] for event in logged(lab.root, "tool.stuck")]

    tick()
    ours = f'# ours\ngit rev-parse HEAD >> "{lab.installs}"'
    if state == "detached":
        git("checkout", "--quiet", "--detach", cwd=lab.tool)
    elif state == "diverged":
        git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=lab.tool)
    elif state == "dirty":
        write_script(lab.tool / "install", ours)
        (lab.tool / "more").write_text("mine\n")
    elif state == "untracked":  # a file where the merge needs a directory
        (lab.tool / "thing").write_text("mine\n")
        (lab.tool_seed / "thing").mkdir()
        (lab.tool_seed / "thing" / "a").write_text("theirs\n")
    kept = git("rev-parse", "HEAD", cwd=lab.tool), git("status", "--porcelain", cwd=lab.tool)
    write_script(lab.tool_seed / "install", "exit 3" if state == "install" else "exit 0")
    if state == "mode":
        (lab.tool_seed / "install").chmod(0o644)
    elif state == "revert":  # to a steward whose hand-over would leave a stop held after it (#749)
        (lab.tool_seed / "bin" / "steward").write_text(f"print({renewal_module.RENEWED!r})")
    pushed(lab, {})
    tick()
    tick()
    arrives = state in ("install", "mode")  # each merge, so HEAD moves with it
    tried = state == "revert"  # each merge too, which fails as a commit of its own
    pushed(lab, {"more": "theirs\n"})  # one more file in the way: git's words change, the cause does not
    tick()
    tick()
    texts = said()
    assert len(texts) == 1 + (arrives or tried)
    fix = {
        "detached": "is on no branch, so steward cannot tell what to pull; finish or abort a rebase",
        "diverged": "then rebase onto origin's (`git pull --rebase`)",
        "dirty": "; commit your change, if there is one, then rebase onto origin's",
        "install": f"the tool's `install` exited 3; run {lab.tool / 'install'} and correct what it says",
        "mode": f"{lab.tool / 'install'} cannot run; check that it is there",
        "revert": "It said: it takes no hand-over from a running watcher",
    }
    fix["untracked"] = fix["dirty"]
    assert all(fix[state] in text for text in texts)
    if not arrives:
        assert (git("rev-parse", "HEAD", cwd=lab.tool), git("status", "--porcelain", cwd=lab.tool)) == kept
        # A step taken that leaves it stuck is said once more, and no further merge is
        if state == "detached":
            git("switch", "--quiet", "--create", "mine", cwd=lab.tool)
        elif tried:  # a fix that does not start either; what it says is long, and differs by trial
            pushed(lab, {"bin/steward": "raise SystemExit(__file__ + 'x' * 4000)"})
        else:
            git("add", "--all", cwd=lab.tool)
            git("commit", "--quiet", "--allow-empty", "-m", "my change", cwd=lab.tool)
        tick()
        if not tried:
            pushed(lab, {"more": "theirs again\n"})
        tick()
        (text,) = said()[len(texts) :]
        assert {"detached": "; switch back to the branch", "revert": "; merge a fix there"}.get(
            state, fix[state]
        ) in text
    # Followed again, then stuck again: a new cause, though its words are the old one's
    before = len(said())
    if state == "detached":  # by the step it names
        git("switch", "--quiet", "main", cwd=lab.tool)
    else:
        git("checkout", "--quiet", "--force", "-B", "main", "origin/main", cwd=lab.tool)
    write_script(lab.tool_seed / "install", ours)
    head = pushed(lab, {"bin/steward": f"print({renewal_module.HOLDS!r})"})
    tick()
    assert git("rev-parse", "HEAD", cwd=lab.tool) == head == installs(lab)[-1]
    git("checkout", "--quiet", "--detach", cwd=lab.tool)
    tick()
    assert len(said()) == before + 1
    # Origin's tip does not start, and the checkout holds it, with the owner's fix on top: nothing to merge
    git("switch", "--quiet", "main", cwd=lab.tool)
    pushed(lab, {"bin/steward": "raise SystemExit(1)"})
    git("pull", "--quiet", "--ff-only", cwd=lab.tool)
    git("commit", "--quiet", "--allow-empty", "-m", "a fix", cwd=lab.tool)
    tick()
    assert len(said()) == before + 1 and installs(lab)[-1] == git("rev-parse", "HEAD", cwd=lab.tool) != head
    assert capfd.readouterr().out == ""  # the watcher's stdout holds only its lines


def test_what_fails_for_now_is_said_once_it_has_lasted_and_no_cause_twice_around_it(lab, monkeypatch):
    def tick(lasting=3600):
        monkeypatch.setattr(toolwatch, "LASTING", lasting)
        toolwatch._tick(lab.root, dict(os.environ))
        return tool_kinds(lab)

    pushed(lab, {"bin/steward": "import os\nos.kill(os.getpid(), 9)"})  # a trial cut short: no verdict
    assert tick() == []
    git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=lab.tool)
    (lab.tool_seed / "link").symlink_to("/nowhere")  # which is no reason to leave a commit
    head = pushed(lab, {"bin/steward": f"print({renewal_module.HOLDS!r})"})
    assert tick(0) == ["tool.stuck"]  # diverged
    lab.tool_origin.rename(lab.tmp / "gone")
    assert tick() == ["tool.stuck"]
    assert tick(0) == tick(0) == ["tool.stuck"] * 2  # origin gave no answer
    (lab.tmp / "gone").rename(lab.tool_origin)
    assert tick() == ["tool.stuck"] * 2  # diverged, as before
    git("reset", "--quiet", "--hard", "HEAD~", cwd=lab.tool)
    assert tick() == ["tool.stuck"] * 2 + ["tool.updated"]
    assert git("rev-parse", "HEAD", cwd=lab.tool) == head


def test_a_watcher_that_cannot_go_over_stays_on_its_code_and_tries_again_after_a_while(lab, monkeypatch):
    lock = os.open(lab.tmp / "lock", os.O_RDWR | os.O_CREAT)
    renewal = renewal_module.Renewal(None, Mock(side_effect=[project.ProjectError("gone"), None, None, None]))
    trial = Mock(side_effect=[renewal_module.Later("no answer in time"), "it does not start", *[None] * 4])
    now, tried, rests = [0], [], Mock(return_value=True)
    monkeypatch.setattr(renewal_module, "starts", trial)
    with monkeypatch.context() as full:  # no descriptor left: a look at the modules that fails is no change
        for name in ("listdir", "scandir"):
            full.setattr(os, name, Mock(side_effect=OSError(errno.ENFILE, "too many open files")))
        renewal.go(lock, lambda: False, rests)
    assert not trial.called
    monkeypatch.setattr(renewal_module, "_code", lambda: ["new"])
    monkeypatch.setattr(os, "execve", Mock(side_effect=[OSError(errno.ENOMEM, "no memory"), Execed()]))
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    after = renewal_module.RETRIED
    # At 2 * after, the project does not resolve; at 3 * after, no exec
    for now[0] in (0, after - 1, after, 2 * after - 1, 2 * after, 3 * after - 1, 3 * after, 4 * after - 1):
        renewal.go(lock, lambda: False, rests)
        tried.append(trial.call_count)
        assert rests.call_args.args == (False,)  # it stays, so it holds nothing back
        assert not watch.STOPS & signal.pthread_sigmask(signal.SIG_BLOCK, ()) and not os.get_inheritable(lock)
    assert tried == [1, 1, 2, 2, 3, 3, 4, 4]  # neither at once nor never
    now[0] = 4 * after
    monkeypatch.setattr(renewal_module, "_code", Mock(side_effect=[["edited"], *[["half an edit"]] * 3]))
    renewal.go(lock, lambda: False, rests)  # saved during the trial, which so says nothing of it
    assert trial.call_count == 5 and rests.call_args.args == (False,)
    with pytest.raises(Execed):  # once that passed its own, at once
        renewal.go(lock, lambda: False, rests)
    os.close(lock)


LANES = (LANE, f"{LANE[:-1]}B")


@pytest.fixture
def far(lab, launcher):
    """The lab as the machine without the lease, which its `home` starts lanes on over the login (`sent`)."""
    git("update-ref", "-d", lease.REF, cwd=lab.origin)
    lab.home = machine(lab, "home-0000")
    assert steward("lease", "take", cwd=lab.home).returncode == 0
    for name in ("systemctl", "launchctl"):
        write_script(lab.bin / name, MANAGER)
    yield lab
    stop(lab)


def sent(far, lane, *newer):
    """What the login that starts `lane` answered, by the tool's own code."""
    words = argv(far.home, home=host(far.home), epoch=1, lane=lane)[1:]
    asked = shlex.join(["steward", "lane", "--project", str(far.root), *words, *newer])
    environ = {**os.environ, **LOGIN, "SSH_ORIGINAL_COMMAND": asked}
    return run([far.tool / "bin" / "steward", "hosted"], far.tmp, environ, BRIEF, True, TIMEOUT, execed=True)


def tried():
    """Wait until the try to update after each start has ended."""
    home = f"HOME={os.environ['HOME']}"
    soon(lambda: not any(line.endswith(" hosted") for line in running_with(home).values()), "tries' end")


@pytest.mark.parametrize(
    "newer, code",
    [((), 0), (("--newer", "x"), 2), ("project.toml", 1)],
    ids=["started", "of a newer home", "of a newer project.toml"],
)
def test_a_start_for_another_machine_leaves_the_tool_here_at_origin_s_tip_and_never_waits(far, newer, code):
    if newer == "project.toml":  # synced from home, whose newer code takes the value
        far.configure(agent="newer-agent")
        newer = ()
    go = far.tmp / "go"
    waits = f'env | grep ^SSH_ > "{far.tmp}/env"\nwhile [ ! -e "{go}" ]; do sleep 0.05; done'
    write_script(far.tool_seed / "install", f'{waits}\ngit rev-parse HEAD >> "{far.installs}"')
    head = pushed(far, {})
    for lane in LANES:  # each answered before the update of the first is done
        answered = sent(far, lane, *newer)
        assert answered.returncode == code, answered.stderr
    assert installs(far) == []
    go.touch()
    tried()
    assert git("rev-parse", "HEAD", cwd=far.tool) == head and installs(far) == [head]
    assert (far.tmp / "env").read_text() == "SSH_AUTH_SOCK=/own\n"


@pytest.mark.parametrize("why", ["diverged", "gone"])
def test_a_tool_that_cannot_be_updated_starts_each_lane_and_its_home_s_log_says_why_once(far, why):
    if why == "diverged":
        git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=far.tool)
        pushed(far, {"more": "theirs\n"})
    else:  # which a root says once it has lasted an hour, as it tries again
        far.tool_origin.rename(far.tmp / "gone")
    for lane in LANES:
        assert sent(far, lane).returncode == 0
        far.wait_kind(lane, "lane.exited")
    tried()
    sync(far.root, far.home)
    (stuck,) = logged(far.home, "tool.stuck")
    said = {"diverged": "cannot fast-forward to its branch on origin", "gone": "could not be updated, so"}
    assert f"{far.tool}, the tool's own checkout, {said[why]}" in stuck["data"]["text"]
