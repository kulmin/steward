"""How every git of steward's runs (`gitrun.git`): in the one repository it names, cut off at its
bound, within its heap bound however much a lane makes it read, with steward's own heap limit as it was,
and running nothing a lane planted in git or in the shared repository's config."""

import os
import resource
import subprocess
import time
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import FOUND
from helpers import steward
from lanefixtures import git
from plainfixtures import worktree_of
from systemfixtures import bounded_call, fed_after, needs

from steward import cli, dispatch, gitfetch, gitrun, owngit, refusals

# The fixtures of the plain lane tests
lab = plainfixtures.lab


def test_steward_git_never_reaches_a_repository_above_the_directory_it_names(tmp_path):
    # A lane's tree a removal left without its `.git` lies inside the project root's repository: git run
    # there refuses, rather than act on the root's.
    git("init", "--quiet", cwd=tmp_path)
    tree = dispatch.worktrees_dir(tmp_path) / "lane"
    tree.mkdir(parents=True)
    with pytest.raises(refusals.Refused, match="not a git repository"):
        gitrun.git("checkout", "--quiet", "--detach", cwd=tree)


def test_a_fifo_a_lane_names_in_the_repositorys_config_blocks_no_command(lab, monkeypatch, capsys):
    # A lane may write the repository's config, and include a FIFO it made there: a start refuses in one line
    # once its bound passes, never blocked reading it (#141).
    fifo = lab.tmp / "fifo"
    git("config", "include.path", str(fifo), cwd=lab.source)
    os.mkfifo(fifo)
    monkeypatch.setattr(gitrun, "GIT_WAIT", 1)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    began = time.monotonic()
    with fed_after(fifo, 10):
        code = cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")])
    assert time.monotonic() - began < 10
    (refusal,) = capsys.readouterr().err.splitlines()
    assert code == 1 and "gave no answer in 1 s" in refusal


def test_a_checkout_cut_off_by_its_bound_leaves_no_registration_holding_its_branch(lab, monkeypatch, capsys):
    # A blob the checkout reads is a FIFO, as a lane may make one in the shared objects: the checkout is cut
    # off once its bound passes, and the refused start deletes the registration git left locked, so the
    # branch serves the next start (#141).
    (lab.seed / "data.txt").write_text("data\n")
    git("add", "data.txt", cwd=lab.seed)
    git("commit", "--quiet", "-m", "data", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    git("fetch", "--quiet", "origin", cwd=lab.source)  # so few objects that git keeps them loose
    blob = git("rev-parse", "origin/main:data.txt", cwd=lab.source)
    loose = lab.source / ".git" / "objects" / blob[:2] / blob[2:]
    content = loose.read_bytes()
    loose.unlink()
    os.mkfifo(loose)
    monkeypatch.setattr(gitrun, "CHECKOUT_WAIT", 1)
    monkeypatch.chdir(lab.root)
    spec = lab.tmp / "spec.md"
    spec.write_text("Do the thing.")
    with fed_after(loose, 10):
        code = cli.main(["lane", "start", "--kind", "author", "--branch", "steward/cut", "--spec", str(spec)])
    assert code == 1 and "gave no answer in 1 s" in capsys.readouterr().err
    loose.unlink()
    loose.write_bytes(content)
    lane = lab.started("--kind", "author", "--branch", "steward/cut")
    assert git("branch", "--show-current", cwd=worktree_of(lab, lane)) == "steward/cut"


@pytest.fixture
def heap():
    """At most 1 GiB of heap for the row and every git it runs, as on main, which bounds none, so a row that
    fails never takes the host's memory."""
    needs("a heap bound")
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    resource.setrlimit(resource.RLIMIT_DATA, (1 << 30, hard))
    yield
    resource.setrlimit(resource.RLIMIT_DATA, (soft, hard))


@pytest.mark.parametrize("by", ["fetch", "worktree list", "rev-parse"])
def test_no_git_of_stewards_reads_a_ref_a_lane_linked_to_a_device(lab, heap, by):
    # A lane that writes the shared refs and its own registration (`git_dirs`) links a loose ref to /dev/zero
    # and names it as its tree's HEAD: the start's fetch and `worktree list`, which resolve every tree's HEAD,
    # and a rev-parse of that ref by name would read it to its end, taking the host's memory (#216). Each
    # refuses in one line, naming the link, before that git runs.
    owngit.own_common(lab.source)
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "another"), cwd=lab.source)  # another lane's
    common = Path(os.path.realpath(lab.source / ".git"))
    at = common / "refs" / "heads" / "zz"
    at.symlink_to("/dev/zero")
    (common / "worktrees" / "another" / "HEAD").write_text("ref: refs/heads/zz\n")
    url, main = "https://github.com/kulmin/app.git", ("refs/heads/main",)
    run = {
        "fetch": lambda: gitfetch.fetch(lab.source, url, main, ("refs/remotes/origin/main",)),
        "worktree list": lambda: gitfetch._local(lab.source, "x", "main", "main"),
        "rev-parse": lambda: owngit.source_git(lab.source, "rev-parse", "--verify", "refs/heads/zz"),
    }
    with pytest.raises(refusals.Refused) as refused:
        run[by]()
    assert str(refused.value) == f"{common / 'refs'} holds a link{FOUND}. The link: {at}"


def test_a_git_of_stewards_reads_a_file_a_lane_made_endless_within_its_heap_bound(lab, heap):
    # A lane may make its registration's HEAD, no link, a sparse file of any size, which `worktree list`, as
    # every git that resolves each tree's HEAD, reads to its end (#216): that git fails at its heap bound, in
    # one line, never taking the host's memory.
    owngit.own_common(lab.source)
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "another"), cwd=lab.source)
    os.truncate(Path(os.path.realpath(lab.source / ".git")) / "worktrees" / "another" / "HEAD", 256 << 20)
    refused = bounded_call("gitfetch._local(Path(sys.argv[1]), 'x', 'main', 'main')", lab.source)
    assert refused.startswith("Failed: ") and "Out of memory" in refused and "\n" not in refused, refused


def test_a_fetchs_index_pack_runs_on_few_threads_within_the_heap_bound(lab):
    # git gives index-pack half the CPUs, up to 20, and each thread holds a delta base and the object it
    # rebuilds, so a large fetch on a 40-CPU host took 3.6 GiB of heap, past the bound (#230). The owner's
    # pack.threads=20 stands in for that host, and a stack of a 16th of the bound for each thread for what it
    # holds: 20 threads exceed the bound, the 3 of steward's fetch fit. Origin's own pack-objects, which runs
    # here under the bound but at GitHub in use, keeps to one thread.
    needs("a heap bound")
    for n in range(150):  # past fetch.unpackLimit, so index-pack takes them; alike, so they are deltas
        (lab.seed / f"f{n}").write_text(f"{n}\n" + "line of text\n" * 200)
    git("add", ".", cwd=lab.seed)
    git("commit", "--quiet", "-m", "many", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    git("config", "pack.threads", "1", cwd=lab.origin)
    git("config", "--global", "pack.threads", "20", cwd=lab.tmp)
    soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    resource.setrlimit(resource.RLIMIT_STACK, (gitrun.GIT_MEMORY // 16, hard))
    try:
        url, main = "https://github.com/kulmin/app.git", ("refs/heads/main",)
        gitfetch.fetch(lab.source, url, main, ("refs/remotes/origin/main",))
    finally:
        resource.setrlimit(resource.RLIMIT_STACK, (soft, hard))
    fetched = git("rev-parse", "refs/remotes/origin/main", cwd=lab.source)
    assert fetched == git("rev-parse", "HEAD", cwd=lab.seed)


def test_a_git_steward_cannot_set_up_refuses_in_one_line(monkeypatch):
    # Steward sets each git's heap bound on itself just before the git starts (`gitrun.bounded`): a failure
    # there other than a host's refusal, as a MemoryError, refuses that git in one line, never a traceback,
    # and the git never starts (#216).
    def failing(which, limits):
        raise MemoryError

    monkeypatch.setattr(resource, "setrlimit", failing)
    with pytest.raises(refusals.Refused) as refused:
        gitrun.git("--version", cwd=Path("/"))
    assert (
        str(refused.value)
        == "git --version could not be set up in /: its heap bound could not be set (MemoryError)"
    )


@pytest.mark.parametrize("start", ["started", "refused"])
def test_a_git_of_stewards_leaves_stewards_own_heap_limit_as_it_was(tmp_path, start):
    # Each git of steward's starts with its heap bound, which steward sets on itself for the start alone
    # (`gitrun.bounded`, #416): once the git has started, or its start was refused, steward's own limit is
    # back, so no later child of steward's, an agent or Orca's CLI, starts with a git's bound.
    needs("a heap bound")
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    resource.setrlimit(resource.RLIMIT_DATA, (gitrun.GIT_MEMORY * 2, hard))
    try:
        if start == "started":
            assert gitrun.git("--version", cwd=Path("/")).startswith("git version ")
        else:
            with pytest.raises(refusals.Refused, match="could not run in"):
                gitrun.git("--version", cwd=tmp_path / "gone")
        assert resource.getrlimit(resource.RLIMIT_DATA) == (gitrun.GIT_MEMORY * 2, hard)
    finally:
        resource.setrlimit(resource.RLIMIT_DATA, (soft, hard))


@pytest.mark.parametrize("plant", ["submodule", "fsmonitor", "filter"])
def test_retire_never_runs_what_a_lane_planted_in_git(lab, plant):
    # The coordinator's git runs as the owner, outside any agent sandbox: a filter the lane set in a submodule
    # of its own never runs, nor does an fsmonitor (or a hook) set in the repo's config, nor a filter driver
    # it defines there that its tree's attributes pick.
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    worktree, marker = worktree_of(lab, lane), lab.tmp / "planted-ran"
    planted = lab.tmp / "planted.sh"
    planted.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    planted.chmod(0o755)
    if plant == "submodule":
        sub = Path(worktree, "sub")
        git("init", "--quiet", str(sub), cwd=lab.tmp)
        (sub / ".gitattributes").write_text("* filter=planted\n")
        git("add", ".", cwd=sub)
        git("-c", "user.name=a", "-c", "user.email=a@a", "commit", "--quiet", "-m", "sub", cwd=sub)
        git("config", "filter.planted.clean", str(planted), cwd=sub)
        git("add", "sub", cwd=worktree)
        os.utime(sub / ".gitattributes", ns=(1, 1))  # same size, other stat: git must filter it to compare
    elif plant == "filter":
        Path(worktree, ".gitattributes").write_text("* filter=planted\n")
        git("config", "filter.planted.clean", str(planted), cwd=lab.source)
        os.utime(Path(worktree, "README"), ns=(1, 1))  # same size, other stat: git must filter it to compare
    else:
        git("config", "core.fsmonitor", str(planted), cwd=lab.source)
    steward("lane", "retire", lane, cwd=lab.root)
    assert not marker.exists()


@pytest.mark.parametrize(
    "plant",
    [
        "git config core.fsmonitor {planted}",
        "cp {planted} .git/hooks/post-checkout && "
        "git config hook.planted.command {planted} && git config hook.planted.event post-checkout",
        "git config core.sshCommand {planted} && git config core.askPass {planted} && "
        "git config credential.helper '!{planted}' && "
        "git config url.ssh://git@example.invalid/app.insteadOf https://github.com/kulmin/app.git",
        "echo '* filter=planted' > .git/info/attributes && "
        "git config filter.planted.smudge {planted} && git config filter.planted.required true",
        "git config protocol.ext.allow always && "
        "git config 'url.ext::sh -c touch% {marker}.insteadOf' https://github.com/kulmin/app.git",
        "echo '* filter=planted' > .git/info/attributes && "
        "printf '[filter \"planted\"]\\n\\tsmudge = {planted}\\n' > {planted}.config && "
        "git config include.path {planted}.config",
        "echo '* filter=planted' > .git/info/attributes && "
        "printf '[filter \"planted\"]\\n\\tsmudge = {planted}\\n' > {planted}.config && "
        "git config 'includeIf.gitdir:**/worktrees/**.path' {planted}.config",
        "echo '* filter=planted' > .git/info/attributes && "
        "printf '[filter \"planted\"]\\n\\tsmudge = {planted}\\n' > {planted}.config && "
        "git config 'includeIf.onbranch:feature.path' {planted}.config",
        "git remote set-url origin git@github.com:kulmin/app.git && "
        "git config --global url.{origin}.insteadOf git@github.com:kulmin/app",
        "",
    ],
    ids=[
        "an fsmonitor",
        "a hook, in the hooks directory and in config",
        "an ssh command, askpass and credential helper by a URL rewrite",
        "a filter driver its attributes pick",
        "an ext:: URL a rewrite names",
        "a filter driver in a file its config includes",
        "a filter driver in a file its config includes for a worktree's git directory",
        "a filter driver in a file its config includes for a lane's branch",
        "origin by ssh, which the owner's config sends to origin",
        "a rewrite to an ext:: URL in the environment",
    ],
)
def test_a_start_runs_nothing_and_fetches_nothing_a_lane_wrote_in_the_shared_repository_names(lab, plant):
    # Every lane's tree shares the source repository's config, hooks and attributes, which a lane may write. A
    # later start, a fix round's that asks origin for the PR's branch, runs its git as the owner, in the
    # coordinator's environment, yet runs no command they name, nor fetches anything but origin's own:
    # GitHub's repo of the slug, by https or, as origin's URL picks, by ssh, both as the owner's own config
    # sends them (#128, #132). Nor does a `GIT_*` variable of the environment it runs in, which a lane's may
    # set, reach its git.
    marker, planted = lab.tmp / "planted-ran", lab.tmp / "planted.sh"
    planted.write_text(f"#!/bin/sh\ntouch {marker}\n")
    planted.chmod(0o755)
    shell = plant.format(planted=planted, marker=marker, origin=lab.origin.with_suffix(""))
    subprocess.run(shell, shell=True, cwd=lab.source, check=True)
    git("commit", "--quiet", "--allow-empty", "-m", "since", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
    rewrite = f"'url.ext::sh -c touch% {marker}.insteadOf'='https://github.com/kulmin/app.git'"
    given = {"GIT_CONFIG_PARAMETERS": f"'protocol.ext.allow'='always' {rewrite}"}
    lane = lab.started("--kind", "author", "--pr", "7", env=None if plant else given)
    assert not marker.exists()
    assert git("rev-parse", "HEAD", cwd=worktree_of(lab, lane)) == git("rev-parse", "feature", cwd=lab.origin)
