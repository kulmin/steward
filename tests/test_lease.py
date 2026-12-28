"""The lease read from a local bare origin (`lanefixtures`), never GitHub (`lease`): a steady read of its tip
alone, this host's own changes, a ref at no lease commit, an ssh origin, the arbiter, and the holder-only
checks."""

import argparse
import json
import os
import pathlib
import re
import subprocess

import leasefixtures
import pytest
from helpers import CHECKOUT, steward
from lanefixtures import CHOSEN, git, hold
from leasefixtures import OTHER, SINCE, T0, at, crashed, host, logged_leases, machine
from systemfixtures import write_script

from steward import config, doctor, gitrun, lease, leasecmd, owngit

# The fixture of the lease's tests
lab = leasefixtures.lab


def messages_read(lab, monkeypatch):
    """How many lease commits' messages one `lease show` reads."""
    real, read = owngit.source_git, []

    def counted(source, *args, **options):
        done = real(source, *args, **options)
        read.append(done.count("steward lease: epoch "))
        return done

    with monkeypatch.context() as patch:
        patch.setattr(owngit, "source_git", counted)
        patch.chdir(lab.root)
        assert leasecmd.run(argparse.Namespace(action="show", project=None)) == 0
    return sum(read)


def test_a_steady_read_of_the_lease_reads_its_tip_alone_however_many_changes_came_before(lab, monkeypatch):
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    first = messages_read(lab, monkeypatch)
    for action in ("release", "take") * 3:
        assert steward("lease", action, cwd=lab.root).returncode == 0
    # The ref's read and this host's newest change, the tip: after 1 change, and after 7
    assert (first, messages_read(lab, monkeypatch)) == (2, 2)


def stack(origin, changes):
    """`changes` (Leases) stacked on origin's lease ref by hand, oldest first, with no event."""
    tip = subprocess.run(["git", "rev-parse", "-q", "--verify", lease.REF], cwd=origin, capture_output=True)
    stream = b"".join(
        b"commit refs/steward/lease\ncommitter steward <steward@lab> 0 +0000\n"
        + b"data %d\n%s\n" % (len(message), message)
        + (b"from %s" % tip.stdout if n == 0 and tip.stdout else b"")
        for n, message in enumerate(change.message().encode() for change in changes)
    )
    subprocess.run(
        ["git", "fast-import", "--quiet"], cwd=origin, input=stream, check=True, capture_output=True
    )


def test_a_host_that_never_logged_a_change_reads_its_own_alone_however_many_other_hosts_made(
    lab, monkeypatch
):
    here, other = host(lab.root), machine(lab, OTHER)
    # The owner's config changes neither what the walk matches nor how a message reads
    with (pathlib.Path(os.environ["HOME"]) / ".gitconfig").open("a") as config_file:
        config_file.write("[grep]\n\tpatternType = fixed\n[i18n]\n\tcommitEncoding = latin1\n")
    assert steward("lease", "take", cwd=other, env=at(1)).returncode == 0
    assert steward("lease", "release", cwd=other, env=at(2)).returncode == 0
    crashed(lab, monkeypatch, second=5, reason="réunion")  # epoch 2, after the release: its log holds none
    # Each names this host only where no anchored line does: in a host id it begins, and a reason it ends
    near = [
        lease.Lease("", f"{here}-0", 2 + n, f"x host: {here}", T0, None, f"{1793491210000 + n}-0000")
        for n in range(1, 201)
    ]
    stack(lab.origin, near)
    # The ref's read, this host's change and its parent's; then the ref's read and this host's change
    assert [messages_read(lab, monkeypatch) for _ in range(2)] == [3, 2]
    assert logged_leases(lab.root) == [("lease.taken", here, 2)]
    shown = json.loads(steward("log", "--kind", "lease", "--json", cwd=lab.root).stdout)
    assert shown["data"]["reason"] == "réunion"


def test_every_change_of_this_host_s_its_log_lacks_is_logged_once_however_many(lab):
    here = host(lab.root)
    taken, released = (
        lease.Lease("", here, 1, "lab", T0, *end)
        for end in ((None, "1793491201000-0000"), (T0, "1793491202000-0000"))
    )
    stack(lab.origin, [taken, released])  # as if both pushes had stopped before their events
    for _ in range(2):
        assert steward("lease", "show", cwd=lab.root).returncode == 0
    assert logged_leases(lab.root) == [("lease.taken", here, 1), ("lease.released", here, 1)]


HOLDER_ONLY = {
    "lane start": ("lane", "start", *CHOSEN, "--kind", "author", "--spec", "-"),
    "pr ready": ("pr", "ready", "7"),
    "pr merge": ("pr", "merge", "7", "--record", "-"),
    "watch github": ("watch", "github"),
    "watch inbox": ("watch", "inbox"),
    "lease take": ("lease", "take"),
    "lease release": ("lease", "release"),
    "secret set": ("secret", "set", "agents/app/api"),
}


@pytest.mark.parametrize("command", HOLDER_ONLY)
def test_a_holder_only_command_refuses_with_the_lease_line_where_origin_says_another_holds_it(lab, command):
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    hold(lab.origin, OTHER, epoch=2)  # moved on origin alone: the check reads origin, never the log
    # An entry `secret set`'s own refusals pass. No agent runs, so a check after the agent's would refuse as
    # a locked vault, and one after stdin is read would move its offset
    if command == "secret set":
        toml = lab.root / "project.toml"
        toml.write_text(toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"', 1))
    (lab.tmp / "stdin").write_text("Do the thing.")
    with (lab.tmp / "stdin").open("rb") as piped:
        argv = [CHECKOUT / "bin" / "steward", *HOLDER_ONLY[command]]
        refused = subprocess.run(argv, cwd=lab.root, stdin=piped, capture_output=True, text=True, timeout=20)
        offset = os.lseek(piped.fileno(), 0, os.SEEK_CUR)
    assert refused.returncode == 1
    held = f"steward {command}: LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)\n"
    assert re.fullmatch(held, refused.stderr)
    assert command != "secret set" or offset == 0, "stdin was read"
    assert steward("now", cwd=lab.root).returncode == 0  # a read-only command works everywhere


@pytest.mark.parametrize("answers", ["https", "ssh", "ssh-as-https-hangs"])
def test_an_ssh_origin_s_lease_is_read_by_https_and_by_ssh_only_where_https_fails_or_hangs(
    lab, monkeypatch, answers
):
    # An ssh origin whose identities are absent gave no answer, and each watcher tick waited `GIT_WAIT` on it
    # (#548). So the read asks by https first, as a lane's push reaches GitHub, and by ssh only where https
    # fails, as on a host with no https credentials, or hangs, as a credential helper on a locked keyring
    # does (an ssh host that never answers stands in for it). The checkout lacks the lease commit: its fetch
    # too.
    hold(lab.origin, host(lab.root))
    git("config", "remote.origin.url", "git@github.com:kulmin/app.git", cwd=lab.source)
    serves = "sleep 60" if answers == "https" else f'exec git-upload-pack "{lab.origin}"'
    ssh = write_script(lab.tmp / "ssh", f'case "$1" in hang.invalid) exec sleep 60 ;; esac\n{serves}')
    for key, value in {"core.sshCommand": ssh, "ssh.variant": "simple"}.items():
        git("config", "--global", key, value, cwd=lab.tmp)
    https = {"ssh": lab.tmp / "nowhere", "ssh-as-https-hangs": "ssh://hang.invalid/kulmin/app.git"}
    if answers in https:
        git(
            "config",
            "--global",
            f"url.{https[answers]}.insteadOf",
            "https://github.com/kulmin/app.git",
            cwd=lab.tmp,
        )
    monkeypatch.setattr(gitrun, "GIT_WAIT", 3 if answers == "ssh-as-https-hangs" else 10)
    assert lease.hold(lab.root, dict(os.environ)).host == host(lab.root)


@pytest.mark.parametrize("kind", ["blob", "tree", "tag"])
def test_a_lease_ref_at_anything_but_a_commit_refuses_as_no_lease_commit(lab, kind):
    made = hold(lab.origin, OTHER)  # a lease commit, which only the annotated tag points to
    (lab.tmp / "blob").write_text("host: other-0000\n")
    git("tag", "-a", "-m", "lease", "lease-tag", made, cwd=lab.origin)
    target = git(
        *{
            "blob": ("hash-object", "-w", lab.tmp / "blob"),
            "tree": ("write-tree",),
            "tag": ("rev-parse", "lease-tag"),
        }[kind],
        cwd=lab.origin,
    )
    git("update-ref", lease.REF, target, cwd=lab.origin)
    shown = steward("lease", "show", cwd=lab.root)
    unlike = f"LEASE: origin's {lease.REF} is at {target}, which is no lease commit steward wrote"
    assert (shown.returncode, shown.stderr) == (1, f"steward lease show: {unlike}\n")


@pytest.mark.parametrize("state", ["missing", "elsewhere", "here", "released", "bad host id", "no arbiter"])
def test_doctor_says_whether_this_host_holds_the_lease(lab, state, monkeypatch):
    if state == "elsewhere":
        hold(lab.origin, OTHER)
    if state in ("here", "bad host id"):
        hold(lab.origin, host(lab.root))
    if state == "released":
        hold(lab.origin, host(lab.root), released_at="2026-01-02T00:00:00.000Z")
    if state == "bad host id":
        (lab.root / "local" / "host-id").write_text("Bad Id\n")
    if state == "no arbiter":
        (lab.root / "project.toml").write_text(lab.skeleton)
    monkeypatch.chdir(lab.root)
    report = doctor.diagnose(None, dict(os.environ), lab.root)
    ((status, detail),) = [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "lease"
    ]
    expected = {
        "missing": ("FAIL", re.escape(f"LEASE: no machine holds it, as origin has no {lease.REF}: ") + ".*"),
        "elsewhere": ("FAIL", f"LEASE: held by {OTHER} since {SINCE} \\(epoch 1\\)"),
        "here": ("OK", f"held by {host(lab.root)} since {SINCE} \\(epoch 1\\), here"),
        "released": ("FAIL", f"LEASE: released by {host(lab.root)} at {SINCE} \\(epoch 1\\): .*"),
        "bad host id": ("WARN", "steward cannot read the lease: .*local/host-id: not a host id: 'Bad Id'"),
        "no arbiter": ("WARN", "no lease arbiter: no ops or primary repo, so no lease check refuses"),
    }[state]
    assert status == expected[0] and re.fullmatch(expected[1], detail), detail


@pytest.mark.parametrize(
    ("roles", "arbiter"), [(("primary", "ops"), "b"), (("reference", "primary"), "b"), (("reference",), None)]
)
def test_the_arbiter_is_the_ops_repo_else_the_primary_one(tmp_path, roles, arbiter):
    repos = "".join(
        f'[[repos]]\nname = "{name}"\nslug = "o/{name}"\nrole = "{role}"\n'
        for name, role in zip("ab", roles, strict=False)
    )
    (tmp_path / "project.toml").write_text(repos)
    found = lease.arbiter(config.load(tmp_path))
    assert (found and found.name) == arbiter
