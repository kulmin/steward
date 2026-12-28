"""A lane's brief, in its one order (`compose`): the project preamble (`preamble`), the lane contract
(`contract`), the coordinator's brief, then each rule snippet verbatim (`snippets`)."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from steward import dispatch, safefiles
from steward.config import Config, Repo
from steward.refusals import Refusal, parts

# The repo's setup in the lane's own folder, which `lanestart.start` writes and `preamble` has the lane run
SETUP_FILE = "setup.sh"


def snippets(config: Config, kind: str) -> list[tuple[str, str]]:
    """The rule snippets for a lane kind, in `project.toml` order; a missing one refuses the start."""
    found = []
    for name in config.rules[kind]:
        path = config.root / "rules" / f"{name}.md"
        try:
            found.append((name, safefiles.contents(path, whose="owner").decode()))
        except (OSError, UnicodeDecodeError) as error:
            raise Refusal(f"the {kind} rule snippet {name} cannot be read: {path}: ", *parts(error)) from None
    return found


def contract(kind: str) -> str:
    """The lane contract (DESIGN §1): the steward-lane skill, and for a gate the steward-gate skill too."""
    names = ("steward-lane", "steward-gate") if kind == "gate" else ("steward-lane",)
    return "\n\n".join(
        (dispatch.CHECKOUT / "skills" / name / "SKILL.md").read_text(encoding="utf-8") for name in names
    )


def preamble(
    config: Config,
    lane: str,
    kind: str,
    repo: Repo,
    worktree: Path,
    scratch: Path,
    target: dispatch.Target,
    *,
    temporary: bool,
    issue: int | None,
    pr: int | None,
    sandboxed: bool,
    taken: str = "",
) -> str:
    """The project preamble: who and where the lane is, its own folder, `scratch` (`agenttmp.own_tmp`), and
    whether that is its commands' temporary directory (`temporary`), the command that runs its setup from
    `SETUP_FILE`, and that setup in a fence longer than any run of backticks it holds, what of its work was
    `taken` back from GitHub (`dispatch.Adopted`), and, in Codex's sandbox (`sandboxed`), what that setup may
    write (`plainargv.launch_args`) and how the lane clears the git state its sandbox keeps git from
    deleting."""
    if target.mode == "detached":
        checkout = f"{target.sha} (detached, on no branch: PR #{pr}'s exact head)"
    elif target.mode == "pr-branch":
        checkout = f"branch {target.branch} at {target.sha}" + ("; `git push` updates the PR" if pr else "")
        checkout += f", from origin/{target.base}" if target.base else ""
    else:
        checkout = f"new branch {target.branch} at origin/{target.base} ({target.sha})"
    lines = [
        f"# Steward lane {lane}",
        "",
        f"- Project: {config.root.name} ({config.root})",
        f"- Lane: {lane}, kind {kind}",
        f"- Repo: {repo.slug}, worktree {worktree}",
        f"- Checkout: {checkout}",
        f"- Scratch: {scratch}, for all you make outside the worktree; your retire deletes it. "
        + (
            "It is `$TMPDIR`, so temporary files go there by themselves"
            if temporary
            else "It is not `$TMPDIR`, as its path leaves a socket's no room, so name it to your commands"
        ),
    ]
    lines += [f"- Issue: #{issue}"] if issue else []
    lines += [f"- PR: #{pr}"] if pr else []
    lines += [f"- Taken back: {taken}"] if taken else []
    if sandboxed:  # the stale state the git root's lock leaves (#167), which the lane's own git dir holds
        lines.append(
            "- Git: your sandbox cannot delete a ref in a files-format repository, because git takes that "
            "lock in the git directory's root, which stays read-only. So with a git older than 2.98.0 a "
            "rebase, cherry-pick, revert or merge leaves its state behind, `git status` reports it still in "
            "progress and the next commit can take a picked commit's author: after each one ends, finished "
            'or aborted, run `find "$(git rev-parse --git-dir)" -maxdepth 1 \\( -name CHERRY_PICK_HEAD -o '
            "-name REBASE_HEAD -o -name REVERT_HEAD -o -name AUTO_MERGE \\) -delete`, which does no harm "
            "with a newer git. With any git, avoid `branch -D`, `branch -m`, `fetch --prune` and a `stash "
            "pop` or `stash drop` of the last entry, which fail or leave their ref behind"
        )
    # The lane's to run, never steward's, so a build file a lane wrote runs only with what the lane has.
    if repo.setup:
        fence = "`" * max([3, *(len(run) + 1 for run in re.findall("`+", repo.setup))])
        lines.append(
            "- Setup: first, in the worktree, run the command in the first fence exactly as written. It runs "
            "the script in the second, which steward wrote to that file; when it fails, report that as `lane "
            "done --outcome failed`, with its exit code and output"
        )
        if sandboxed:
            lines.append(
                "  Your sandbox lets it write the worktree, `Scratch` and, of the repository's git "
                "directory, its objects, refs, reflogs, LFS store and your own git directory, never the "
                "repository's config nor anything else under HOME: a store or cache it needs goes to a path "
                "in the worktree the repo ignores"
            )
        command = f'sh -c "$(cat {shlex.quote(str(scratch / SETUP_FILE))})"'
        lines += ["```", command, "```", fence, repo.setup, fence]
    return "\n".join(lines)


def compose(*parts: str) -> str:
    """The one brief order (DESIGN §1, §2): preamble, contract, brief, then each rule snippet verbatim."""
    return "\n\n".join(parts)
