"""Origin's lease in `steward resume` (`resumelease`): taken by compare-and-swap after exactly the lease the
sync check read, stolen only by the owner's words, named in each refusal once the take landed, finished by a
run again after a cut, and the owner requests its release carries."""

import errno
import os
import re

import pytest
import resumefixtures
from helpers import steward
from lanefixtures import git
from leasefixtures import OTHER, SINCE, commit, host
from resumefixtures import AGAIN, HELD, TAKER, change, logged, resume, sync
from systemfixtures import Cut, cut

from steward import cli, lanes, lease, leasechange, owner, park, refusals, repositories, resumelease

# The fixtures of resume's tests
lab = resumefixtures.lab
syncthing = resumefixtures.syncthing
taker = resumefixtures.taker


def test_resume_resolves_each_owner_request_its_release_does_not_carry_and_revives_none_resolved_since(
    project, monkeypatch, capsys
):
    # Two requests open here from before the release resume takes over from, which carries one: the other
    # was resolved on the machine that released, so it is resolved here; one resolved here since stays so
    # when resume runs again (#448).
    monkeypatch.chdir(project)
    need = ["--need", "n", "--why", "w", "--step", "s"]
    _, kept = (steward("owner", "request", *need).stdout.strip() for _ in range(2))
    release = lease.Lease("", "h", 1, "", "2026-01-01T00:00:00.000Z", "2999-01-01T00:00:00.000Z")
    release = release._replace(requests=tuple(pair for pair in owner.carry(project) if pair[0] == kept))
    resumelease.record_vouched(project, release)
    assert [each["id"] for each in owner.open_requests(project)] == [kept]
    assert steward("owner", "resolve", kept).returncode == 0
    resumelease.record_vouched(project, release)
    assert owner.open_requests(project) == []


# Each write of `steward resume` that B12 adds, in order, by where a row cuts it off just after it
# (`systemfixtures.cut`, at the call that makes the next write), as `test_redispatch.REDISPATCH_CUTS`: the
# take's, which empties the vouch record and logs its event (`leasechange.take`, as `lease take` makes it),
# its push, and the vouch record filled from the release the take took over from
# (`resumelease.record_vouched`). Every write after them is B11's, which
# `test_resume.test_a_resume_takes_over_a_root_handed_off_on_another_and_runs_again_safely` runs again
RESUME_CUTS = {
    "emptied": (leasechange, "_push"),
    "taken": (resumelease, "record_vouched"),
    "vouched": (repositories, "make_root"),
}


@pytest.mark.parametrize("cut_at", RESUME_CUTS)
def test_a_resume_cut_off_after_any_write_of_its_take_or_vouch_is_finished_by_a_run_again(
    lab, syncthing, monkeypatch, capsys, cut_at
):
    lane, branch = "lane_01PARKED", "steward/parked"
    tip, environ = git("rev-parse", "main", cwd=lab.origin), dict(os.environ)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    digest = park.digested(started)
    change(lab, host(lab.root), 1, released=True, parked=((lane, digest),))
    sync(lab)
    monkeypatch.chdir(lab.taker)
    with park.vouching(lab.taker) as found:  # what an earlier lease of this host's vouched for
        found["lane_01EARLIER"] = ("ab" * 32, None)
    with monkeypatch.context() as patched:
        cut(patched, *RESUME_CUTS[cut_at])
        with pytest.raises(Cut):
            cli.main(["resume"])
    out = resume(capsys).out
    assert park.vouched(lab.taker) == {lane: (digest, None)}
    assert f"parked: the lease's release vouches for {lane}\n" in out
    assert f"\n  {lane}  author  no model, no effort  {branch} at {tip[:12]}: steward lane redispatch" in out
    assert commit(lab.origin)[1][2:4] == [f"host: {TAKER}", "epoch: 2"]


@pytest.mark.parametrize("state", ["held", "steal", "bare"])
def test_a_resume_takes_the_lease_by_cas_and_steals_it_only_by_the_owners_words(lab, taker, capsys, state):
    change(lab, OTHER, 2)  # a machine that never handed off holds it
    if state == "bare":
        assert cli.main(["resume", "--steal"]) == 2
        assert (
            capsys.readouterr().err
            == "steward resume: usage error: --steal needs --reason <the owner's words>\n"
        )
        return
    if state == "held":
        said = resume(capsys, code=1).err
        assert re.fullmatch(
            f"steward resume: LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\); hand it off there with "
            "`steward handoff`, or, if that machine is gone for good, only with the owner's explicit OK, "
            '`steward resume --steal --reason "<the owner\'s words>"`; `steward resume` again is safe\n',
            said,
        )
        assert commit(lab.origin)[1][2:4] == [f"host: {OTHER}", "epoch: 2"] and not logged(
            taker, "run.started"
        )
        return
    resume(capsys, "--steal", "--reason", "the owner: the desktop died")
    assert commit(lab.origin)[1][2:5] == [f"host: {TAKER}", "epoch: 3", "reason: the owner: the desktop died"]
    assert len(logged(taker, "lease.stolen")) == 1
    # The old run, which no handoff ended, is recorded ended once; the new one is this host's, which a run
    # again keeps
    ended = [{"run": None, "host": OTHER, "epoch": 2}]
    assert [event["data"] for event in logged(taker, "run.ended")] == ended
    resume(capsys)
    assert [event["data"] for event in logged(taker, "run.ended")] == ended
    (started,) = logged(taker, "run.started")
    assert started["data"] == {"run": None, "backend": "plain"} and started["epoch"] == 3


def test_a_resume_takes_only_the_lease_its_sync_check_read(lab, taker, capsys, monkeypatch):
    # Between step 2's check, of the lab's release whose event synced, and step 3's take, another machine's
    # release lands whose event has not: the take, after the lease checked, refuses, and takes nothing
    checked = resumelease.released

    def released(*args):
        found = checked(*args)
        change(lab, OTHER, 2, released=True, hlc="1777000000000-0000")
        return found

    monkeypatch.setattr(resumelease, "released", released)
    said = resume(capsys, code=1).err
    assert re.fullmatch(
        f"steward resume: LEASE: it changed on origin after resume checked it, so resume took nothing: it is "
        f"released by {OTHER} at {SINCE} \\(epoch 2\\) now; run resume again, which checks it again; "
        "`steward resume` again is safe\n",
        said,
    )
    assert commit(lab.origin)[1][2:4] == [f"host: {OTHER}", "epoch: 2"] and not logged(taker, "lease.taken")
    assert not logged(taker, "run.started")


@pytest.mark.parametrize("state", ["read", "logged"])
def test_a_resume_names_the_lease_in_each_refusal_once_its_take_landed(
    lab, taker, capsys, monkeypatch, state
):
    take, current, once = leasechange.take, lease.current, lease.log_once
    if state == "read":  # the read of the lease after the take fails, as origin stops answering
        taken = []
        monkeypatch.setattr(
            leasechange, "take", lambda *args, **kwargs: taken.append(1) or take(*args, **kwargs)
        )

        def read(*args, **kwargs):
            if taken:
                raise refusals.Refused("origin does not answer")
            return current(*args, **kwargs)

        monkeypatch.setattr(lease, "current", read)
        cause = "origin does not answer"
    else:  # the write of its event here fails once the push landed

        def unwritten(*args):
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(lease, "log_once", unwritten)
        cause = "[Errno 5] Input/output error"
    assert resume(capsys, code=1).err == f"steward resume: {cause}{HELD}{AGAIN}\n"
    assert commit(lab.origin)[1][2:4] == [f"host: {TAKER}", "epoch: 2"]
    for module, name, original in (
        (leasechange, "take", take),
        (lease, "current", current),
        (lease, "log_once", once),
    ):
        monkeypatch.setattr(module, name, original)
    resume(capsys)  # here already: its change logged once
    assert len(logged(taker, "lease.taken")) == 1
