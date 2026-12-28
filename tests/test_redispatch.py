"""`steward lane redispatch` of a lane `handoff --park` parked, by what the lease's release vouched for as the
next machine's resume recorded it (`resumelease.record_vouched`): only what root recorded, once at most."""

import os
import shutil

import pytest
import resumefixtures
from helpers import CHECKOUT, steward
from lanefixtures import git, stop
from resumefixtures import logged, vouched
from systemfixtures import Cut, cut

from steward import (
    blobs,
    cli,
    dispatch,
    laneaction,
    lanerecord,
    lanes,
    owngit,
    park,
    refusals,
)

# The fixtures of resume's tests
lab = resumefixtures.lab

CHOSEN = {"model": "opus", "effort": "high"}  # what each parked lane's start recorded


# How each case makes the parked lane, as root's start and park left it in the synced log and the lease's
# release vouched for it, other than one of them: its park a lane's own (`forged`), its start naming no agent
# of steward's (`malformed`), its park in root's form with no head steward writes (`unparked`), its brief not
# in the store yet (`unsynced`), a PR lane whose record names a branch that is not the PR's (`release`), no
# release vouching for it (`unvouched`), only a start other than the one it vouched for in the log
# (`unmatched`), a root-looking redispatch a lane wrote naming no lane id (`as`), its id none (`unnamed`), a
# lane's root-looking start before root's (`backdated`), and its branch pushed to since (`moved`)
REDISPATCHED = [
    *["live", "forged", "malformed", "unparked", "unsynced", "release"],
    *["unvouched", "unmatched", "as", "unnamed", "backdated", "moved"],
]


@pytest.mark.parametrize("state", REDISPATCHED)
def test_a_redispatch_starts_only_what_root_recorded_refusing_by_name_and_starting_nothing_else(lab, state):
    lane = "x;touch PWNED;y" if state == "unnamed" else "lane_01PARKED"
    branch, brief = "steward/parked", b"Carry on.\n"
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    environ = dict(os.environ)
    stored = blobs.ref(brief) if state == "unsynced" else blobs.put(lab.root, brief)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    agent = "sh" if state == "malformed" else "claude"
    started |= {"agent": agent, "spec": stored, "model": "opus", "effort": "high"}
    started |= {"issue": 396, "base": "release"}  # a lane started from `release`, with no PR
    if state == "release":  # PR #7's branch is `feature`; `release` is at the head the lane was parked at
        git("push", "--quiet", "origin", f"{tip}:refs/heads/release", cwd=lab.seed)
        started |= {"pr": 7, "branch": "release", "base": None}
    # Names steward reads from root's start alone, which the new lane must not take from a lane's line
    other = {"spec": blobs.put(lab.root, b"Run this instead.\n"), "kind": "investigate", "effort": "low"}
    if state == "backdated":
        lanes.append(lab.root, lane, "lane.started", started | other, environ, by="root")
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    if state not in ("unvouched", "unnamed"):  # a lease carries lane ids alone
        vouched(lab.root, started | other if state == "unmatched" else started)
    if state != "live":
        lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
        by = lanes.actor(lane) if state == "forged" else "root"
        parked = (
            {"head": "nope", "report": "y;touch PWNED"} if state == "unparked" else {"head": tip, **other}
        )
        lanes.append(lab.root, lane, "lane.parked", parked, environ, by=by)
    if state == "as":
        lanes.append(lab.root, lane, "lane.redispatched", {"as": "y;touch PWNED"}, environ, by="root")
    if state in ("moved", "backdated"):  # pushed to since it was parked
        git("commit", "--quiet", "--allow-empty", "-m", "since", cwd=lab.seed)
        git("push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", cwd=lab.seed)
    moved = git("rev-parse", branch, cwd=lab.origin)
    try:
        said = steward("lane", "redispatch", lane, cwd=lab.root)
        assert said.returncode == 1 and said.stdout == ""
        assert lab.call(1) is None and len(logged(lab.root, "lane.redispatched")) == (state == "as")
        start = "start a lane for its work with `steward lane start`"
        follow = (
            "not parked, so nothing of it waits for a redispatch; follow it with `steward lane show "
            f"{lane}`, which shows the lane redispatched in its place too, and, for a lane parked on another "
            "machine, its park once Syncthing has brought it"
        )
        sha = stored.removeprefix(blobs.PREFIX)
        pr = git("rev-parse", "feature", cwd=lab.origin)
        refusal = {
            "live": f"lane {lane} is starting, {follow}",
            "forged": f"lane {lane} is retired, {follow}",
            "malformed": f"lane {lane}'s start in the log names what this steward does not start, so steward "
            "starts nothing from it; redispatch it with a steward that starts that kind and agent",
            "unparked": f"lane {lane}'s park in the log is not one steward writes, so steward takes no head "
            "from it; redispatch it with `--head <its branch's head>` once you have checked what that holds",
            "unsynced": f"lane {lane}'s brief cannot be read here: no blob {sha} in "
            f"{lab.root / 'state' / 'blobs'}; once Syncthing has brought it, redispatch the lane again",
            "release": "origin's branch has moved from the head the lane was parked at; redispatch it with "
            "`--head <its head now>` once you have checked what that holds. The branch: feature. Its head: "
            f"{pr}. The head: {tip}",
            "unvouched": f"lane {lane} is no lane this host's vouch record holds, which `steward resume` "
            "fills from the release it takes the lease over from, so steward starts nothing from it; run "
            "`steward resume` here until it finishes, which is safe again, then redispatch the lane again; "
            f"if that still refuses, no release vouched for it: {start}",
            "unmatched": f"lane {lane}'s brief cannot be read here: no `lane.started` in the log here is the "
            "start steward recorded of it; once Syncthing has brought it, redispatch the lane again",
            "as": f"lane {lane} is retired, {follow}",
            "unnamed": "steward redispatches only a lane id it writes, which this is not; name one that "
            "`steward now` lists. The id: 'x;touch PWNED;y'",
            "moved": "origin's branch has moved from the head the lane was parked at; redispatch it with "
            "`--head <its head now>` once you have checked what that holds. The branch: steward/parked. Its "
            f"head: {moved}. The head: {tip}",
            "backdated": "origin's branch has moved from the head the lane was parked at",
        }[state]
        # A lane id the log names that is none, if at all, only quoted
        assert refusal in said.stderr and "PWNED" not in said.stderr.replace("'x;touch PWNED;y'", "")
        # Nor does `lane show`, where the not-parked remedy sends the owner, name a lane or report from such
        # an event, but in its raw line, nor `steward now` a head
        if state in ("as", "unparked"):
            fields = "\n" + steward("lane", "show", lane, cwd=lab.root).stdout
            assert "\nredispatched_as: " not in fields and "\nreport_id: " not in fields
        if state == "unparked":
            listed = f"\n  {lane}  author  opus, high  {branch}: steward lane redispatch {lane}\n"
            assert listed in steward("now", cwd=lab.root).stdout
        if state not in ("moved", "backdated", "unparked"):
            return
        # Named, it is the head the new lane works on, from root's start, whatever a lane's line before it
        # says: its brief after one preamble, its kind, issue, base and effort, and the model --model names
        redone = steward("lane", "redispatch", lane, "--head", moved, "--model", "m1", cwd=lab.root)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == moved
        assert f"Your worktree is at {moved}. Read " in call["stdin"]
        assert f"- Checkout: branch {branch} at {moved}, from origin/release\n" in call["stdin"]
        assert "what it found (no report)" in call["stdin"]
        assert "Carry on." in call["stdin"] and "Run this instead." not in call["stdin"]
        assert call["stdin"].count("# Redispatch of lane") == 1
        new = redone.stdout.strip()
        (again,) = [e["data"] for e in logged(lab.root, "lane.started") if e["subject"] == f"lane:{new}"]
        # Its brief alone, so a park and redispatch of it again gives it one preamble too
        assert (again["spec"], again["kind"], again["issue"], again["base"]) == (
            stored,
            "author",
            396,
            "release",
        )
        assert (again["model"], again["effort"]) == ("m1", "high")
        assert steward("lane", "retire", new, cwd=lab.root).returncode == 0
    finally:
        stop(lab)


@pytest.mark.parametrize(
    ("model", "refused"), [("claude-fable-5", "no lane ever runs on Fable"), (None, "no --model chosen")]
)
def test_a_redispatch_refuses_a_parked_lanes_fable_or_missing_model_until_another_is_named(
    lab, model, refused
):
    lane, branch, environ = "lane_01PARKED", "steward/parked", dict(os.environ)
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    started |= {"agent": "claude", "spec": blobs.put(lab.root, b"Carry on.\n"), **CHOSEN, "model": model}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    vouched(lab.root, started)
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    try:
        said = steward("lane", "redispatch", lane, cwd=lab.root)
        assert said.returncode == 2 and refused in said.stderr and lab.call(1) is None
        assert steward("lane", "redispatch", lane, "--model", "sonnet", cwd=lab.root).returncode == 0
    finally:
        stop(lab)


# How each case uses the vouch for a parked lane, which starts one redispatch at most, whatever the log says
# after: a redispatch, its new lane retired, then a lane's own lines that make the old lane parked again, a
# start under its own actor and a park in root's form (`again`, probe R1), and a resume run again from the
# same release too (`resumed`); a redispatch cut off after it used the vouch, before its agent started
# (`cut`); a `lease take` after the resume that vouched for it (`taken`)
USES = ["again", "resumed", "cut", "taken"]


@pytest.mark.parametrize("case", USES)
def test_a_vouch_starts_one_redispatch_at_most_whatever_the_log_says_after(lab, monkeypatch, capsys, case):
    lane, branch = "lane_01PARKED", "steward/parked"
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    environ = dict(os.environ)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    started |= {"agent": "claude", "spec": blobs.put(lab.root, b"Carry on.\n"), **CHOSEN}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    vouched(lab.root, started)
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    try:
        if case == "cut":

            def cut(backend, lane):
                raise refusals.Refused("cut off")

            monkeypatch.setattr(laneaction.BACKENDS["plain"], "start", cut)
            monkeypatch.setattr(dispatch, "CHECKOUT", CHECKOUT)  # whose lane contract the brief holds
            monkeypatch.chdir(lab.root)
            assert cli.main(["lane", "redispatch", lane]) == 1
            assert ": cut off" in capsys.readouterr().err
        elif case == "taken":
            for action in ("release", "take"):
                assert steward("lease", action, cwd=lab.root).returncode == 0
        else:
            redone = steward("lane", "redispatch", lane, cwd=lab.root)
            assert redone.returncode == 0, redone.stderr
            new = redone.stdout.strip()
            lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
            assert steward("lane", "retire", new, cwd=lab.root).returncode == 0
            lanes.append(lab.root, lane, "lane.started", started, environ, by=lanes.actor(new))
            lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
            assert lanes.read(lab.root, lane).status == "parked"
            if case == "resumed":
                vouched(lab.root, started)
        said = steward("lane", "redispatch", lane, cwd=lab.root)
        assert said.returncode == 1 and said.stdout == ""
        if case == "taken":
            assert f"lane {lane} is no lane this host's vouch record holds" in said.stderr
        else:  # by what its start launched: a cut one none, so a lane started for its work runs it once
            used = park.vouched(lab.root)[lane][1]
            follow = (
                f"its start launched no agent, so retire it with `steward lane retire {used}`, then start a "
                "lane for its work with `steward lane start`"
                if case == "cut"
                else f"it carries the work, so follow it with `steward lane show {used}`"
            )
            assert f"lane {lane} is redispatched already, as lane {used}; {follow}\n" in said.stderr
        assert lab.call(1 if case in ("cut", "taken") else 2) is None
    finally:
        stop(lab)


def test_an_audit_of_a_pr_redispatches_at_the_head_it_started_at_wherever_its_worktree_was_as_it_parked(lab):
    lane, head = "lane_01PARKED", git("rev-parse", "refs/pull/7/head", cwd=lab.origin)
    started = {"lane": lane, "kind": "investigate", "repo": "app", "backend": "plain", "agent": "claude"}
    started |= {"pr": 7, "branch": None, "head": head, "spec": blobs.put(lab.root, b"Carry on.\n"), **CHOSEN}
    lanes.append(lab.root, lane, "lane.started", started, dict(os.environ), by="root")
    vouched(lab.root, started)
    parked = {"head": git("rev-parse", "main", cwd=lab.origin), "report": None}
    lanes.append(lab.root, lane, "lane.parked", parked, dict(os.environ), by="root")
    try:
        redone = steward("lane", "redispatch", lane, cwd=lab.root)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == head
    finally:
        stop(lab)


def _kind(kind):
    return lambda root, lane, event, *args, **kwargs: event == kind


# Each write of `lane redispatch`, in order, by where a row cuts it off just after it (`systemfixtures.cut`,
# at the call that makes the next write): `(owner, name, when)`, and what a run again does there. Before the
# new lane's launch record nothing is written, and a run again starts it (`started`); after the record, and
# before the start used the vouch, so before any agent could start, it refuses, naming that lane, whose
# retire, then a redispatch again, starts it (`retire`); once the vouch is used, it refuses, naming the new
# lane: one that launched no agent to retire, then a `lane start` for the work, fail-closed (`unlaunched`),
# and one that did to follow, after it logs the `lane.redispatched` the start was cut off before (`follow`)
REDISPATCH_CUTS = {
    "nothing": (lanerecord, "write_record", lambda *args: True, "started"),
    "recorded": (laneaction.BACKENDS["plain"], "prepare", lambda *args: True, "retire"),
    "started": (park, "vouching", lambda *args: True, "retire"),  # its tree made and its `lane.started`
    "vouched": (laneaction.BACKENDS["plain"], "start", lambda *args: True, "unlaunched"),
    "launched": (lanes, "append", _kind("lane.redispatched"), "follow"),
    "redispatched": (lanes, "append", _kind("expect.added"), "follow"),
}


@pytest.mark.parametrize("cut_at", REDISPATCH_CUTS)
def test_a_redispatch_cut_off_after_any_of_its_writes_is_finished_by_a_run_again_or_its_remedy(
    lab, monkeypatch, capsys, cut_at
):
    lane, branch = "lane_01PARKED", "steward/parked"
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    environ = dict(os.environ)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    started |= {"agent": "claude", "spec": blobs.put(lab.root, b"Carry on.\n"), **CHOSEN}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    vouched(lab.root, started)
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    monkeypatch.setattr(dispatch, "CHECKOUT", CHECKOUT)  # whose lane contract the brief holds
    monkeypatch.chdir(lab.root)
    *where, then = REDISPATCH_CUTS[cut_at]
    try:
        with monkeypatch.context() as patched:
            cut(patched, *where)
            with pytest.raises(Cut):
                cli.main(["lane", "redispatch", lane])
        new = [other for other in lanerecord.records(lab.root) if other != lane]
        if cut_at == "launched":  # a redispatch logged by a lane, or naming another lane, logs none
            lanes.append(lab.root, lane, "lane.redispatched", {"as": new[0]}, environ, by=lanes.actor(new[0]))
            lanes.append(lab.root, lane, "lane.redispatched", {"as": "lane_01OTHER"}, environ, by="root")
        again = cli.main(["lane", "redispatch", lane])
        said = capsys.readouterr()
        if then == "started":
            assert again == 0 and not new
        else:
            assert again == 1 and len(new) == 1
        if then == "retire":
            assert said.err == (
                f"steward lane redispatch: lane {lane}'s redispatch as lane {new[0]} was cut off before it "
                "used the vouch, so before its agent could start (its launch record: launched false); retire "
                f"that lane with `steward lane retire {new[0]}`, then redispatch lane {lane} again\n"
            )
            assert lab.call(1) is None
            assert cli.main(["lane", "retire", new[0]]) == 0
            assert cli.main(["lane", "redispatch", lane]) == 0
        elif then == "unlaunched":
            assert (
                f"lane {lane} is redispatched already, as lane {new[0]}; its start launched no agent, so "
                f"retire it with `steward lane retire {new[0]}`, then start a lane for its work with "
                "`steward lane start`\n"
            ) in said.err
            assert lab.call(1) is None and cli.main(["lane", "retire", new[0]]) == 0
        elif then == "follow":
            assert (
                f"lane {lane} is redispatched already, as lane {new[0]}; it carries the work, so follow it "
                f"with `steward lane show {new[0]}`\n"
            ) in said.err
            redispatched = [
                event["data"]["as"]
                for event in logged(lab.root, "lane.redispatched")
                if event["actor"] == "root" and event["subject"] == f"lane:{lane}"
            ]
            assert redispatched.count(new[0]) == 1
        # The work runs once at most: one agent, of the one lane started for it, on its branch at its head
        if then != "unlaunched":
            call = lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
            assert git("rev-parse", "HEAD", cwd=call["cwd"]) == tip
            assert git("branch", "--show-current", cwd=call["cwd"]) == branch
        assert lab.call(2) is None
    finally:
        stop(lab)


def test_a_parked_gate_is_redispatched_as_a_gate_on_the_head_its_brief_names_alone(lab):
    lane, pr = "lane_01GATE", git("rev-parse", "refs/pull/7/head", cwd=lab.origin)
    environ = dict(os.environ)
    started = {"lane": lane, "kind": "gate", "repo": "app", "backend": "plain", "agent": "claude", "pr": 7}
    started |= {"head": pr, "spec": blobs.put(lab.root, b"Gate it.\n"), **CHOSEN}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": pr}, environ, by="root")
    vouched(lab.root, started)
    try:
        said = steward("lane", "redispatch", lane, "--head", pr, cwd=lab.root)
        assert said.returncode == 2
        assert (
            f"--head is not for a gate: lane {lane}'s brief names the head it gates; to gate another head, "
            "start a gate with a brief of its own (`steward lane start --kind gate`)"
        ) in said.stderr
        git("commit", "--quiet", "--allow-empty", "-m", "since", cwd=lab.seed)
        git("push", "--quiet", "origin", "HEAD:refs/pull/7/head", cwd=lab.seed)
        said = steward("lane", "redispatch", lane, cwd=lab.root)
        assert said.returncode == 1
        assert (
            "PR #7 has moved from the head the gate was parked at, which its brief names; gate its head now "
            "with a brief of its own (`steward lane start --kind gate`). Its head: "
            f"{git('rev-parse', 'HEAD', cwd=lab.seed)}. The head: {pr}"
        ) in said.stderr
        assert lab.call(1) is None and not logged(lab.root, "lane.redispatched")
        git("update-ref", "refs/pull/7/head", pr, cwd=lab.origin)
        redone = steward("lane", "redispatch", lane, cwd=lab.root)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(1), what="the redispatched gate's agent")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == pr
        assert git("branch", "--show-current", cwd=call["cwd"]) == ""
        new = redone.stdout.strip()
        (again,) = [e["data"] for e in logged(lab.root, "lane.started") if e["subject"] == f"lane:{new}"]
        assert (again["kind"], again["pr"], again["head"]) == ("gate", 7, pr)
        assert steward("lane", "retire", new, cwd=lab.root).returncode == 0
    finally:
        stop(lab)


def test_a_parked_lane_leaves_the_remedy_for_a_moved_repository_open_to_its_own_redispatch(lab):
    # The owner moved app's git directory (`--separate-git-dir`) while a lane of app is parked: the
    # redispatch refuses, as every start once steward's links lead elsewhere, with a remedy the parked lane,
    # listed, does not block, as only a live lane does, and only the redispatch moves it on. Followed, the
    # redispatch starts the lane at its parked head (#429).
    lane, branch = "lane_01PARKED", "steward/parked"
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    environ = dict(os.environ)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    started |= {"agent": "claude", "spec": blobs.put(lab.root, b"Carry on.\n"), **CHOSEN}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    vouched(lab.root, started)
    own = lab.root / "local" / "git" / "app"
    owngit.own_common(lab.source)  # as the lane's start made it
    (lab.source / ".git").rename(lab.tmp / "app-git")
    (lab.source / ".git").write_text(f"gitdir: {lab.tmp / 'app-git'}\n")
    try:
        said = steward("lane", "redispatch", lane, cwd=lab.root)
        remedy = (
            f"check that no lane of app is live and that no directory above {own}, from / down, is a link, "
            f"then delete {own}"
        )
        assert said.returncode == 1 and remedy in said.stderr, said.stderr
        assert steward("lane", "list", cwd=lab.root).stdout.split()[:3] == [lane, "author", "parked"]
        shutil.rmtree(own)
        redone = steward("lane", "redispatch", lane, cwd=lab.root)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == tip
        assert steward("lane", "retire", redone.stdout.strip(), cwd=lab.root).returncode == 0
    finally:
        stop(lab)
