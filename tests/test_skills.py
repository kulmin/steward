import re
from pathlib import Path

import pytest

from steward import cli

SKILLS = Path(__file__).resolve().parent.parent / "skills"
FILES = sorted(SKILLS.glob("*/**/*.md"))  # each SKILL.md and its references/
# One project's terms: a skill that names them differs across projects (DESIGN §1).
PROJECT_TERMS = re.compile(r"freightclaims|touch[ -]it,?[ -]move[ -]it|zitadel|dokploy", re.IGNORECASE)
ORCA = re.compile(r"\borca\b", re.IGNORECASE)  # orca-ide too
FENCE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)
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
    for path in FILES:
        text = path.read_text()
        code = FENCE.findall(text) + re.findall(r"`([^`]+)`", FENCE.sub("", text))
        commands |= {tuple(words.split()) for span in code for words in COMMAND.findall(span)}
    assert commands
    for words in sorted(commands):
        with pytest.raises(SystemExit) as exited:
            cli.main([*words, "--help"])
        assert exited.value.code == 0, f"steward {' '.join(words)} is not a command"


@pytest.mark.parametrize("path", FILES, ids=lambda path: str(path.relative_to(SKILLS)))
def test_a_skill_names_orca_only_in_an_orca_paragraph_and_no_project_term(path):
    text = path.read_text()
    assert not PROJECT_TERMS.search(text)
    for paragraph in re.split(r"\n\s*\n", text):
        if not re.match(r"(\*\*)?Orca:", paragraph.lstrip()):
            assert not ORCA.search(paragraph), paragraph
