"""The owner's settings as git resolves them (`owngit.settings`, `lane_written`): steward's git sees a
lane's tree as the lane's own git does, takes the owner's settings from a file their config includes, and
refuses an include by a condition or one that leads where a lane writes, by its name."""

import os
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import APP
from helpers import steward
from lanefixtures import GIT_ENV, git
from plainfixtures import worktree_of
from systemfixtures import needs

from steward import changes, dispatch, gitfetch, lanetree, owngit, refusals
from steward.project import register, registry_path

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize(
    "key, value, change",
    [("core.filemode", "false", "chmod +x README"), ("core.ignorecase", "true", "echo app > readme")],
    ids=["a mode git does not trust", "a name of another case"],
)
def test_stewards_git_sees_a_lanes_tree_as_the_lanes_own_git_does(lab, key, value, change):
    # The repository's config says how its trees' files compare with their index (git writes such settings
    # at clone, for the filesystem): what the lane's own git shows as no change is none to steward's either,
    # so a resume and a retire never refuse over it.
    git("config", key, value, cwd=lab.source)
    lab.set_behaviour(f"{change}\nsteward lane done --outcome succeeded --body done")
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.exited")
    assert git("status", "--porcelain", cwd=worktree_of(lab, paused)) == ""
    lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused)
    lab.wait_kind(lane, "lane.exited")
    for each in (paused, lane):
        result = steward("lane", "retire", each, cwd=lab.root)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("level", ["--global", "--local"])
def test_stewards_reads_take_the_owners_settings_from_a_file_their_config_includes(tmp_path, level):
    # The owner keeps origin's URL and core.filemode in a file their global config, or the repository's,
    # includes, the repository's one in its git directory, by a path relative to it: steward asks origin by
    # that URL's transport, and its git compares the tree as theirs does, as git reads their config (#429).
    source = tmp_path / "src" / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    (source / "README").write_text("app\n")
    git("add", "README", cwd=source)
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "app", cwd=source)
    included = source / ".git" / "owner.inc" if level == "--local" else tmp_path / "owner.inc"
    included.write_text(
        '[remote "origin"]\n\turl = git@github.com:kulmin/app.git\n[core]\n\tfilemode = false\n'
    )
    git("config", level, "include.path", "owner.inc" if level == "--local" else str(included), cwd=source)
    os.chmod(source / "README", 0o755)
    assert gitfetch.origin_url(source, "kulmin/app") == "git@github.com:kulmin/app.git"
    assert owngit.source_git(source, "status", "--porcelain").strip() == git(
        "status", "--porcelain", cwd=source
    )


@pytest.mark.parametrize(
    "held",
    [
        "in its config",
        "in a file it includes",
        "in its file by a condition",
        "by a path from git's prefix",
        "by a path from HOME not UTF-8",
    ],
)
def test_a_start_refuses_an_include_the_repositorys_config_makes_by_a_condition_naming_it(tmp_path, held):
    # Steward copies how git compares a tree once, for every tree of the repository (`own_common`): an
    # include of the repository's config by a condition, which may hold for some trees and not others, would
    # set what steward could not copy for them all, so the copy refuses, naming the file and the line, and
    # makes nothing (#429); so does one whose file sets that by another include by a condition, which git
    # follows from no tree where the first does not hold, and one by a path git expands (`%(prefix)/`, `~/`),
    # its bytes kept where they are not UTF-8. One by a path git cannot expand, which it follows from no
    # tree, refuses nothing. The owner's own global config may hold one: steward's git matches it per tree.
    if held == "by a path from HOME not UTF-8":
        needs("names of any bytes", tmp_path)
    source = tmp_path / "src" / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    git("config", "includeIf.onbranch:nomatch.path", "~nosuchuser/config", cwd=source)
    feature, inner = tmp_path / "feature.inc", tmp_path / "inner.inc"
    named = str(feature)
    if held == "by a path from git's prefix":  # git's own install prefix, as git expands it
        expand = ("--type=path", "--default", "%(prefix)/", "--get", "include.path")
        prefix = git("config", "--file", os.devnull, *expand, cwd=tmp_path)
        named = f"%(prefix)/{os.path.relpath(feature, prefix)}"
    if held == "by a path from HOME not UTF-8":
        feature = Path(os.environ["HOME"]) / os.fsdecode(b"caf\xe9.inc")
        named = f"~/{feature.name}"
    nested = held == "in its file by a condition"
    (inner if nested else feature).write_text("[core]\n\tfilemode = false\n")
    if nested:  # a line git lists for no tree where the include of its file does not hold
        feature.write_text(f'[includeIf "onbranch:feature"]\n\tpath = {inner}\n')
    file = tmp_path / "chain.inc" if held == "in a file it includes" else source / ".git" / "config"
    if held == "in a file it includes":
        git("config", "include.path", str(file), cwd=source)
    git(
        "config",
        "--file",
        str(file),
        "includeIf.onbranch:feature.path",
        named,
        cwd=source,
    )
    with pytest.raises(refusals.Refused) as refused:
        owngit.own_common(source)
    assert str(refused.value) == (
        "steward copies how git compares a tree of app once, for every tree, from the repository's config "
        "and each file it includes, so it follows no include there by a condition, which may hold for some "
        "trees and not others, of a file that sets how; set that in the repository's config itself, or in a "
        "file a plain `include.path` names, or keep the `includeIf` in your global config, where steward's "
        f"git matches it for each tree as yours does; then run this again. The file: {file}. The line: "
        f"includeif.onbranch:feature.path = {named}"
    )
    assert not (tmp_path / "local" / "git" / "app").exists()


def test_a_retire_reads_the_owners_excludes_file_as_the_lanes_own_git_does_on_its_branch(
    tmp_path, monkeypatch
):
    # The owner's global config names their excludes file for `feature` alone (`includeIf "onbranch:"`): a
    # retire's count of a lane's work on `feature` reads it as the lane's own git does, never as src/app's on
    # `main`, so a file it ignores is no work (#429). An include git never follows there, by a path it could
    # not expand, fails no read of steward's, as none of git's.
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    source = tmp_path / "src" / "app"
    git("init", "--quiet", "--initial-branch=main", str(source), cwd=tmp_path)
    (source / "README").write_text("app\n")
    git("add", "README", cwd=source)
    git("commit", "--quiet", "-m", "app", cwd=source)
    (tmp_path / "ignore").write_text("*.log\n")
    (tmp_path / "excludes.inc").write_text(f"[core]\n\texcludesFile = {tmp_path / 'ignore'}\n")
    git("config", "--global", "includeIf.onbranch:feature.path", str(tmp_path / "excludes.inc"), cwd=source)
    git("config", "--global", "includeIf.onbranch:nomatch.path", "~nosuchuser/config", cwd=source)
    tree = dispatch.worktrees_dir(tmp_path) / "lane_a"
    head = git("rev-parse", "HEAD", cwd=source)
    lanetree.add_worktree(source, tree, dispatch.Target(head, "feature", "main", "new-branch", APP))
    (tree / "x.log").write_text("built\n")
    assert git("status", "--porcelain", cwd=tree) == ""  # as the lane's own git counts it
    launch = {"worktree": str(tree), "gitdir": git("rev-parse", "--absolute-git-dir", cwd=tree)}
    assert changes.changed(source, launch, None) == []


@pytest.mark.folding
@pytest.mark.parametrize(
    "named", ["STATE/owner.inc", "STATE/D/owner.inc"], ids=["a file", "a link on its way"]
)
def test_an_include_named_in_another_case_where_a_lane_writes_refuses_by_name(tmp_path, folding, named):
    # Where names fold, as on macOS's APFS, git opens an include of `STATE/…` in the lane-written `state/`:
    # the file there, and one past a link a lane may have swapped in on the way, refuse as in their own case,
    # each directory judged by its identity, never its text (#429).
    source = tmp_path / "src" / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    url = '[remote "origin"]\n\turl = https://github.com/kulmin/app.git\n'
    for at in (tmp_path / "state", tmp_path / "owners"):
        at.mkdir()
        (at / "owner.inc").write_text(url)
    (tmp_path / "state" / "d").symlink_to(tmp_path / "owners")
    git("config", "--global", "include.path", str(tmp_path / named), cwd=source)
    with pytest.raises(refusals.Refused) as refused:
        gitfetch.origin_url(source, "kulmin/app")
    assert str(refused.value).endswith(f". The file: {tmp_path / named}. The setting: remote.origin.url")


def test_a_start_whose_owners_config_holds_an_include_line_refuses_while_the_registry_cannot_be_read(lab):
    # A file an include line of the owner's names is judged against the roots of every project registered
    # here (#429): while steward cannot read the registry, a start that reads a config holding one refuses,
    # naming it, never taking it for one that lists no other project, though git follows no include there.
    # One with no include line never reads it
    # (`test_a_registry_steward_cannot_read_refuses_only_what_reads_it`).
    registry = registry_path(os.environ)
    registry.write_text("[[projects]\n")
    git("config", "--global", "includeIf.gitdir:/nowhere/.path", str(lab.tmp / "owner.inc"), cwd=lab.tmp)
    result = lab.start("--kind", "author")
    assert result.returncode == 1, result.stderr
    assert (
        f"the config git reads in {lab.source} holds an include line, whose file steward judges against the "
        "root of every project registered on this host, and it cannot read the registry; correct it"
    ) in result.stderr
    assert f". The error: {registry}: " in result.stderr


@pytest.mark.parametrize(
    "planted, level",
    [
        ("a lane's tree", "--global"),
        ("state", "--local"),
        ("the cache", "--local"),
        ("a plain lane's temporary directory", "--global"),
        ("the repository's refs", "--local"),
        ("a link into state", "--global"),
        ("an include of its own", "--local"),
        ("an include of its own, read by type", "--local"),
        ("another project's state", "--global"),
        ("a link in state", "--global"),
        ("a link to a directory in state", "--global"),
        ("a compare setting, at the copy", "--local"),
    ],
)
def test_an_include_that_leads_where_a_lane_writes_refuses_by_name(tmp_path, planted, level):
    # The owner's config includes a file where a Codex lane writes, of this project or another registered on
    # the host, though it cannot write that config: the include would set what the lane could not as a key.
    # Steward follows none, by the file's real path, nor one such a file includes, nor one whose path as git
    # names it passes a directory a lane writes, where the lane may swap the file, or a directory on its way,
    # for a link to one of the owner's once git read it; and refuses, naming the file and the setting (#429).
    source = tmp_path / "src" / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    url = '[remote "origin"]\n\turl = https://github.com/kulmin/app.git\n'
    file = {
        "a lane's tree": dispatch.worktrees_dir(tmp_path) / "lane_a" / "owner.inc",
        "the cache": tmp_path / "local" / "cache" / "owner.inc",
        "a plain lane's temporary directory": tmp_path / "local" / "t" / "1qea359" / "owner.inc",
        "the repository's refs": source / ".git" / "refs" / "owner.inc",
        "another project's state": tmp_path / "other" / "state" / "owner.inc",
    }.get(planted, tmp_path / "state" / "owner.inc")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(url)
    included, key = file, "remote.origin.url"
    register(tmp_path / "other", os.environ)
    if planted == "a link into state":
        included = tmp_path / "owner.inc"
        included.symlink_to(file)
    elif planted == "a link in state":  # as the lane left it once git read its own file there
        (tmp_path / "owner.inc").write_text(url)
        file.unlink()
        file.symlink_to(tmp_path / "owner.inc")
    elif planted == "a link to a directory in state":
        (tmp_path / "owners").mkdir()
        (tmp_path / "owners" / "owner.inc").write_text(url)
        (tmp_path / "state" / "d").symlink_to(tmp_path / "owners")
        included = tmp_path / "state" / "d" / "owner.inc"
    elif planted.endswith("at the copy"):  # as the copy of how git compares a tree reads it (`own_common`)
        file.write_text("[core]\n\tfilemode = false\n")
        key = "core.filemode"
    elif planted.startswith("an include of its own"):  # the owner's file, which the lane's names
        (tmp_path / "owner.inc").write_text(url)
        file.write_text(f"[include]\n\tpath = {tmp_path / 'owner.inc'}\n")
        key = "include.path"
    git("config", level, "include.path", str(included), cwd=source)
    with pytest.raises(refusals.Refused) as refused:
        if planted.endswith("read by type"):  # as resume reads `submodule.*.active`
            owngit.settings(tmp_path, source, r"^remote\.origin\.url$", kind="bool-or-str")
        elif planted.endswith("at the copy"):
            owngit.own_common(source)
        else:
            gitfetch.origin_url(source, "kulmin/app")
    assert str(refused.value) == (
        f"git in {source} reads a setting steward uses from a file a lane may write, which never steers "
        "steward; unset it in that file, and point no include of yours where a lane writes. The file: "
        f"{included}. The setting: {key}"
    )
