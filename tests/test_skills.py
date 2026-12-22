import os
import re
import shlex
import subprocess
import textwrap
from pathlib import Path

import pytest

from steward import cli, watch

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


def test_the_coordinator_skill_says_what_each_watcher_line_means():
    # The relay notifies the coordinator of each line a watcher prints: one the skill does not name, it cannot
    # act on
    text = (SKILLS / "steward-coordinator" / "SKILL.md").read_text()
    tags = {tag for watcher in watch.registered().values() for tag in watcher.tags.values()}
    assert "ISSUE" in tags and not {tag for tag in tags if f"`{tag}" not in text}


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


# The skills' own snippets, run against fakes that serve one PR.
SHELL = re.compile(r"^ *```sh\n(.*?)^ *```", re.MULTILINE | re.DOTALL)  # indented under a list item too
HEAD = "a" * 40
VALUES = {"N": "18", "owner": "o", "repo": "r", "sha": HEAD}


def run_snippet(tmp_path, skill, containing, fakes, cwd=None):
    blocks = SHELL.findall((SKILLS / skill / "SKILL.md").read_text())
    (block,) = [block for block in blocks if containing in block]
    script = re.sub(r"<([a-zA-Z-]+)>", lambda m: VALUES.get(m[1], m[0]), textwrap.dedent(block))
    for name, body in fakes.items():
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    cwd = cwd or tmp_path
    return subprocess.run(["bash", "-c", script], cwd=cwd, env=env, capture_output=True, text=True)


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


def test_the_lane_contract_makes_lane_done_orcas_worker_done_and_forbids_orcas_own_send():
    # Orca's worker brief has a lane send a worker_done of its own; sent beside `lane done`'s, Orca stores it
    # as a status that can type its nudge into the coordinator (#637). Every lane's brief carries it.
    text = (SKILLS / "steward-lane" / "SKILL.md").read_text()
    (paragraph,) = [each for each in re.split(r"\n\s*\n", text) if "orchestration send" in each]
    assert "`steward lane done` is the `worker_done`" in paragraph
    assert "Never run `orca` or `orca-ide orchestration send`" in paragraph
