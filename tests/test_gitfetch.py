"""What steward asks origin (`gitfetch`): the branch an author starts from and never resets, only the
ref it names, a PR's branch a fix round works on and fast-forwards, origin's SHA from the fetch itself, and
origin asked by the transport and URL the owner's config gives, never by a URL in argv."""

import functools
import shutil
import types

import plainfixtures
import pytest
from helpers import steward
from lanefixtures import git
from plainfixtures import worktree_of
from systemfixtures import write_script

from steward import blobs, gitfetch, lanerecord, laneretire, refusals

# The fixtures of the plain lane tests
lab = plainfixtures.lab


def test_an_author_branches_from_the_remote_default_branch_not_the_stale_checkout(lab):
    stale = git("rev-parse", "HEAD", cwd=lab.source)
    git("checkout", "--quiet", "-b", "elsewhere", cwd=lab.source)
    git("commit", "--quiet", "--allow-empty", "-m", "local only", cwd=lab.source)
    git("checkout", "--quiet", "main", cwd=lab.seed)
    git("commit", "--quiet", "--allow-empty", "-m", "newer main", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    fresh = git("rev-parse", "main", cwd=lab.seed)
    assert fresh != stale

    lane = lab.started("--kind", "author", "--branch", "steward/new-work")
    worktree = worktree_of(lab, lane)
    assert git("rev-parse", "HEAD", cwd=worktree) == fresh
    assert git("branch", "--show-current", cwd=worktree) == "steward/new-work"


def test_an_author_never_resets_an_existing_branch(lab):
    git("checkout", "--quiet", "-b", "steward/taken", cwd=lab.source)
    git("commit", "--quiet", "--allow-empty", "-m", "local only", cwd=lab.source)
    local = git("rev-parse", "HEAD", cwd=lab.source)
    git("checkout", "--quiet", "main", cwd=lab.source)
    result = lab.start("--kind", "author", "--branch", "steward/taken")
    assert result.returncode == 1 and "steward/taken" in result.stderr
    assert git("rev-parse", "steward/taken", cwd=lab.source) == local


@pytest.mark.parametrize(
    ("start", "named"),
    [
        pytest.param(["investigate"], "refs/remotes/origin/main", id="new-branch"),
        pytest.param(["author", "--pr", "7"], "refs/remotes/origin/feature", id="pr-branch"),
        pytest.param(["gate", "--pr", "7", "--head"], None, id="gate-into-no-ref"),
    ],
)
def test_a_start_fetches_only_the_ref_it_names(lab, monkeypatch, start, named):
    # Never a tag origin has at what it fetches, which a folding filesystem writes through the owner's tag of
    # another case, nor a ref the owner's configured refspecs map it to, nor the owner's FETCH_HEAD, nor a ref
    # in a submodule, which a recursive fetch writes in the submodule's repository. A gate names none: a ref
    # of steward's among origin's branches leaves no room for one named pr/<N>/x (#771).
    for each in ("main", "feature"):
        git("tag", f"at-{each}", each, cwd=lab.origin)
    lib = lab.tmp / "lib.git"
    git("clone", "--quiet", "--bare", str(lab.origin), str(lib), cwd=lab.tmp)
    for name, value in {"COUNT": "1", "KEY_0": "protocol.file.allow", "VALUE_0": "always"}.items():
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    git("submodule", "--quiet", "add", str(lib), "lib", cwd=lab.source)
    git("config", "fetch.recurseSubmodules", "true", cwd=lab.source)
    git("config", "--add", "remote.origin.fetch", "+refs/*:refs/remotes/mirror/*", cwd=lab.source)
    git("fetch", "--quiet", "--refmap=", "origin", "refs/tags/at-main", cwd=lab.source)  # the owner's own
    fetch_head = (lab.source / ".git" / "FETCH_HEAD").read_text()

    def others():
        listed = git("for-each-ref", "--format=%(refname) %(objectname)", cwd=lab.source).splitlines()
        return [line for line in listed if not line.startswith("refs/heads/") and line.split()[0] != named]

    git("push", "--quiet", str(lib), "feature:main", cwd=lab.seed)  # origin/main moves in lib's origin
    submodule = git("for-each-ref", cwd=lab.source / ".git" / "modules" / "lib")
    before = others()
    head = [git("rev-parse", "feature", cwd=lab.seed)] if start[0] == "gate" else []
    lab.started("--kind", *start, *head)
    assert others() == before
    assert (lab.source / ".git" / "FETCH_HEAD").read_text() == fetch_head
    assert git("for-each-ref", cwd=lab.source / ".git" / "modules" / "lib") == submodule


def test_a_fix_round_works_on_the_pr_branch_and_pushes_a_fast_forward(lab):
    before = git("rev-parse", "feature", cwd=lab.seed)
    git("config", "remote.pushDefault", "elsewhere", cwd=lab.source)  # a bare `git push` still goes to origin
    lab.set_behaviour(
        """
        git commit --quiet --allow-empty -m "fix round" && git push --quiet
        steward lane done --outcome succeeded --body pushed
        """
    )
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.done")
    worktree = worktree_of(lab, lane)
    assert git("branch", "--show-current", cwd=worktree) == "feature"
    after = git("rev-parse", "refs/heads/feature", cwd=lab.origin)
    assert git("rev-parse", f"{after}^", cwd=lab.origin) == before

    # GitHub moves the PR's ref to the pushed head. The branch is still checked out in that kept worktree, so
    # a second fix round refuses and names it.
    git("update-ref", "refs/pull/7/head", after, cwd=lab.origin)
    again = lab.start("--kind", "author", "--pr", "7")
    assert again.returncode == 1 and worktree in again.stderr


@pytest.mark.parametrize(("kind", "branch"), [("accept", "feature"), ("investigate", "")])
def test_an_accept_works_on_the_pr_branch_and_an_investigate_starts_beside_the_lane_that_holds_it(
    lab, kind, branch
):
    if not branch:
        lab.started("--kind", "author", "--pr", "7")
    lane = lab.started("--kind", kind, "--pr", "7")
    worktree, head = worktree_of(lab, lane), git("rev-parse", "refs/pull/7/head", cwd=lab.origin)
    assert git("branch", "--show-current", cwd=worktree) == branch
    assert git("rev-parse", "HEAD", cwd=worktree) == head
    told = f"- Checkout: {head} (detached, on no branch: PR #7's exact head)\n"
    brief = blobs.get(lab.root, lanerecord.record(lab.root, lane)["brief"]).decode()
    assert (told in brief) == (not branch)


@pytest.mark.parametrize("local", ["behind", "ahead"])
def test_a_fix_round_fast_forwards_a_stale_local_pr_branch_and_never_resets_one_ahead(lab, local):
    tip = git("rev-parse", "feature", cwd=lab.seed)
    git("branch", "feature", "main", cwd=lab.source)  # an older local copy of the PR branch
    if local == "ahead":
        git("checkout", "--quiet", "feature", cwd=lab.source)
        git("commit", "--quiet", "--allow-empty", "-m", "local only", cwd=lab.source)
        git("checkout", "--quiet", "main", cwd=lab.source)
    git("pack-refs", "--all", cwd=lab.source)  # packed, the branch is the lane's own by its bytes alone
    before = git("rev-parse", "feature", cwd=lab.source)
    result = lab.start("--kind", "author", "--pr", "7")
    if local == "behind":
        assert result.returncode == 0, result.stderr
        assert git("rev-parse", "HEAD", cwd=worktree_of(lab, result.stdout.strip())) == tip
    else:
        assert result.returncode == 1 and "feature" in result.stderr
        assert git("rev-parse", "feature", cwd=lab.source) == before


def test_retire_asks_by_the_transport_of_origins_first_url(lab):
    # Origin with several URLs fetches from the first, here GitHub's HTTPS; an SSH one after it, which this
    # host cannot reach, picks no transport, so a lane with nothing to lose retires.
    git("config", "--global", f"url.{lab.tmp / 'no-ssh'}.insteadOf", "git@github.com:", cwd=lab.tmp)
    lab.set_behaviour(
        "git config --add remote.origin.url git@github.com:kulmin/app.git\n"
        "steward lane done --outcome succeeded --body done"
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


@pytest.mark.parametrize("site", ["new branch", "parked branch", "local branch", "park"])
def test_a_remote_ref_a_lane_rewrites_after_the_fetch_steers_no_start_and_no_park(lab, monkeypatch, site):
    # A lane writes the shared repository's refs (`lanetree.git_dirs`): one that resets a remote-tracking ref
    # as soon as steward's fetch moved it would steer what is decided from that ref, so each decision takes
    # origin's SHA from the fetch itself (#450): the commit a new branch starts at, the head a parked lane's
    # branch must still be at, whether a local branch holds commits origin lacks, and whether origin holds a
    # parked lane's HEAD.
    url, repo = "https://github.com/kulmin/app.git", types.SimpleNamespace(default_branch="main")
    main, feature = (git("rev-parse", f"origin/{each}", cwd=lab.source) for each in ("main", "feature"))
    unpushed = git("commit-tree", "main^{tree}", "-p", "main", "-m", "local", cwd=lab.source)
    forged = {"new branch": feature, "parked branch": main, "local branch": unpushed, "park": unpushed}[site]
    fetch = gitfetch.fetch

    def rewritten(source, url, remote, ref, *rest, **named):
        tip = fetch(source, url, remote, ref, *rest, **named)
        git("update-ref", "".join(ref), forged, cwd=source)
        return tip

    monkeypatch.setattr(gitfetch, "fetch", rewritten)
    start = functools.partial(
        gitfetch.resolve_target, lab.source, repo, url, kind="author", pr=None, head=None, base=None
    )
    if site == "new branch":
        assert start(branch="x").sha == main
    elif site == "parked branch":
        assert start(branch="feature", at=feature).sha == feature
    elif site == "local branch":
        git("branch", "x", unpushed, cwd=lab.source)
        with pytest.raises(refusals.Refusal) as refused:
            start(branch="x")
        assert str(refused.value).startswith("the local branch has commits that origin's branch lacks")
    else:
        launch = {"repo": "app", "branch": "feature", "worktree": "w", "slug": "kulmin/app"}
        tip, refusal = laneretire._on_branch(lab.root, "lane_x", launch, unpushed)
        assert (tip, "it does not; push its HEAD there" in "".join(refusal)) == (None, True)


@pytest.mark.parametrize("clone", ["--separate-git-dir={tmp}/app-git", "--depth=1"], ids=["apart", "shallow"])
def test_a_start_fetches_and_checks_out_in_a_source_whose_git_directory_is_apart_or_shallow(lab, clone):
    # A source cloned with its git directory elsewhere (`.git` is a file), or shallow, as main's start took
    # it: a fix round's start fetches the PR's branch, which forks below where the shallow clone ends.
    git("checkout", "--quiet", "main", cwd=lab.seed)
    for message in ("one", "two"):
        git("commit", "--quiet", "--allow-empty", "-m", message, cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", clone.format(tmp=lab.tmp), f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    assert (lab.source / ".git").is_file() or (lab.source / ".git" / "shallow").is_file()
    lane = lab.started("--kind", "author", "--pr", "7")
    assert git("rev-parse", "HEAD", cwd=worktree_of(lab, lane)) == git("rev-parse", "feature", cwd=lab.origin)


@pytest.mark.parametrize(
    "condition",
    [
        None,
        "gitdir:{source}/",
        pytest.param(
            "hasconfig:remote.*.url:https://github.com/kulmin/app.git",
            marks=pytest.mark.skipif(
                tuple(map(int, git("--version", cwd="/").split()[2].split(".")[:2])) < (2, 36),
                reason="git before 2.36 never matches hasconfig:",
            ),
        ),
    ],
    ids=["in its config", "in its includeIf gitdir:", "in its includeIf hasconfig: on origin's URL"],
)
def test_origin_is_asked_where_the_owners_config_sends_the_source_and_by_no_url_in_argv(lab, condition):
    # The owner's config may send origin elsewhere for this repository alone (an `includeIf "gitdir:"`, as
    # for a second GitHub identity, or `"hasconfig:remote.*.url:"` on origin's URL), to a URL that holds a
    # credential: a fix round's query of origin, its fetch and a retire's query go there, and no git steward
    # runs has that URL in its argv (#128, #132). Origin by any other URL is a repository that does not
    # exist.
    real, secret = shutil.which("git"), "owner:hunter2"
    git("config", "--global", "--unset", f"url.{lab.origin.with_suffix('')}.insteadOf", cwd=lab.tmp)
    git("config", "--global", f"url.{lab.tmp}/nowhere/.insteadOf", "https://github.com/", cwd=lab.tmp)
    owner = lab.tmp / "owner.gitconfig"
    rewrite = f"url.file://{secret}@localhost{lab.origin.with_suffix('')}.insteadOf"
    where = ("--file", str(owner)) if condition else ("--global",)
    git("config", *where, rewrite, "https://github.com/kulmin/app", cwd=lab.tmp)
    if condition:
        included = f"includeIf.{condition.format(source=lab.source)}.path"
        git("config", "--global", included, str(owner), cwd=lab.tmp)
    argv = lab.tmp / "argv"
    write_script(lab.bin / "git", f'printf "%s\\n" "$*" >> {argv}\nexec {real} "$@"')
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.done")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
    assert secret not in argv.read_text()
