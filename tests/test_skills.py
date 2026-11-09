import os
import re
import shlex
import subprocess
import textwrap
from pathlib import Path

import pytest

from steward import cli

SKILLS = Path(__file__).resolve().parent.parent / "skills"
FILES = sorted(SKILLS.glob("*/**/*.md"))  # each SKILL.md and its references/
# The owner's: moving to a second machine (#454), moving a root on one machine (#472)
RUNBOOKS = sorted((SKILLS.parent / "docs").glob("*.md"))
# One project's terms: a skill that names them differs across projects (DESIGN §1).
PROJECT_TERMS = re.compile(r"freightclaims|touch[ -]it,?[ -]move[ -]it|zitadel|dokploy", re.IGNORECASE)
ORCA = re.compile(r"\borca\b", re.IGNORECASE)  # orca-ide too
FENCE = re.compile(r"^ *```.*?^ *```", re.MULTILINE | re.DOTALL)  # a list item's, indented, too
COMMAND = re.compile(r"(?<![\w-])steward((?: [a-z][a-z-]*)+)")


@pytest.mark.parametrize("skill", sorted(path.name for path in SKILLS.iterdir()))
def test_a_skill_has_frontmatter_naming_it_and_stays_under_300_lines(skill):
    text = (SKILLS / skill / "SKILL.md").read_text()
    frontmatter = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    assert frontmatter, "no frontmatter"
    fields = dict(line.split(": ", 1) for line in frontmatter[1].splitlines())
    assert fields["name"] == skill and fields["description"].strip()
    assert len(text.splitlines()) < 300, "move the long material to references/"


def test_every_steward_command_a_skill_names_exists(capsys):
    commands = set()
    for path in [*FILES, *RUNBOOKS]:
        text = path.read_text()
        code = FENCE.findall(text) + re.findall(r"`([^`]+)`", FENCE.sub("", text))
        commands |= {tuple(words.split()) for span in code for words in COMMAND.findall(span)}
    assert commands
    for words in sorted(commands):
        with pytest.raises(SystemExit) as exited:
            cli.main([*words, "--help"])
        assert exited.value.code == 0, f"steward {' '.join(words)} is not a command"


@pytest.mark.parametrize("runbook", RUNBOOKS, ids=lambda path: path.name)
def test_every_steward_command_line_of_a_runbook_parses_as_written(runbook):
    # The owner follows it step by step, on a machine with no steward yet too: each command it gives, flags
    # too, is the CLI's
    lines = [line.strip() for block in FENCE.findall(runbook.read_text()) for line in block.splitlines()]
    commands = [shlex.split(re.sub(r"<[^>]*>", "x", line)) for line in lines if line.startswith("steward ")]
    assert len(commands) >= 4
    for argv in commands:
        cli.build_parser().parse_args(argv[1:])


@pytest.mark.parametrize("path", FILES, ids=lambda path: str(path.relative_to(SKILLS)))
def test_a_skill_names_orca_only_in_an_orca_paragraph_and_no_project_term(path):
    text = path.read_text()
    assert not PROJECT_TERMS.search(text)
    for paragraph in re.split(r"\n\s*\n", text):
        if not re.match(r"(\*\*)?Orca:", paragraph.lstrip()):
            assert not ORCA.search(paragraph), paragraph


# The skills' own snippets, run against a fake gh and git that serve one PR.
FAKES = {
    "gh": """#!/bin/sh
case "$1 $2" in
  "pr view") printf '%s\\n' "$TITLE" ;;
  "pr merge") printf '%s\\n' "$@" > merged ;;
esac
""",
    "git": """#!/bin/sh
printf '%s\\trefs/heads/main\\n' "$BASE"
""",
}
SHELL = re.compile(r"^ *```sh\n(.*?)^ *```", re.MULTILINE | re.DOTALL)  # indented under a list item too
HEAD, BASE = "a" * 40, "b" * 40
TITLE = 'fix $(touch pwned) `touch pwned` "quoted" $HOME'  # also <title>, so a skill typing it in fails
VALUES = {"N": "18", "owner": "o", "repo": "r", "sha": HEAD,
          "base": "main", "base-sha": BASE, "record": "record.md", "title": TITLE}  # fmt: skip


def run_snippet(tmp_path, skill, containing, fakes=FAKES, cwd=None, **env):
    blocks = SHELL.findall((SKILLS / skill / "SKILL.md").read_text())
    (block,) = [block for block in blocks if containing in block]
    script = re.sub(r"<([a-zA-Z-]+)>", lambda m: VALUES.get(m[1], m[0]), textwrap.dedent(block))
    for name, body in fakes.items():
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "BASE": BASE, **env}
    cwd = cwd or tmp_path
    return subprocess.run(["bash", "-c", script], cwd=cwd, env=env, capture_output=True, text=True)


def test_the_merge_skill_passes_a_hostile_title_to_gh_without_running_it(tmp_path):
    run_snippet(tmp_path, "steward-merge", "gh pr merge", TITLE=TITLE)
    argv = (tmp_path / "merged").read_text().splitlines()
    assert not (tmp_path / "pwned").exists() and argv[argv.index("--match-head-commit") + 1] == HEAD
    assert argv[argv.index("--subject") + 1] == f"{TITLE} (#18)"


def test_the_merge_skill_does_not_merge_when_the_base_moved(tmp_path):
    result = run_snippet(tmp_path, "steward-merge", "gh pr merge", TITLE="t", BASE="c" * 40)
    assert not (tmp_path / "merged").exists() and "base moved" in result.stdout


def test_the_gate_skill_posts_its_verdict_and_leaves_the_worktree_clean(tmp_path):
    # `steward lane retire` keeps a worktree with an untracked file, so a scratch review.json strands it.
    worktree = tmp_path / "worktree"
    subprocess.run(["git", "init", "-q", worktree], check=True)
    gh = """#!/bin/sh\nprintf '%s\\n' "$@" > ../argv; cat > ../body\n"""
    run_snippet(tmp_path, "steward-gate", "/reviews", fakes={"gh": gh}, cwd=worktree)
    status = subprocess.run(["git", "status", "--porcelain"], cwd=worktree, capture_output=True, check=True)
    assert status.stdout == b""
    assert {f"commit_id={HEAD}", "event=COMMENT"} <= set((tmp_path / "argv").read_text().splitlines())
    assert (tmp_path / "body").read_text().startswith(f"Gate verdict for {HEAD}: ")
