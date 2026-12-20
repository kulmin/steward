"""What the tests of doctor's checks share: doctor's own project root (`project`), which each of their files
binds in place of conftest's, the variables of an Orca terminal at it, and what doctor says of Orca."""

import json
import os
import sys

import pytest
from faketools import FIXTURES, accept_bypass
from rootfixtures import initialised

from steward import syncplan
from steward.memory import link_memory

IN_ORCA = {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "pane_1"}
FIXTURE_RUN = json.loads((FIXTURES / "orca" / "run-current.json").read_text())["result"]["run"]["id"]
READS = (  # what doctor says whenever it needs Orca (#233), with what can refuse under the backend in use
    "Orca's own process and the git it runs read files lanes write in a repo's git directory and trees "
    "(a registration's, a tree's .git file, the ref a HEAD names) without steward's bounds: made sparse, "
    "one can take all of the host's memory, and made a FIFO, it can block Orca's reads, so {} in that repo "
    "can refuse (#233)"
)


@pytest.fixture
def project(isolated_env, shared, made, monkeypatch):
    """A freshly initialised project root whose path needs quoting, so each hint naming it shows it quoted,
    and the cwd, as the coordinator's; its Claude memory linked, as `steward init` links it, and synced as
    init sets it up: under ~/Projects, a Syncthing folder shared with another device (`shared`), whose
    .stignore holds steward's block. No tmux, as in the lane fixtures: at a root this deep, the host's tmux
    would fail `tmux.server` (#449), whose row in test_plaintmux runs at a root of a chosen length. The owner
    accepted Claude's Bypass Permissions warning, as in an Orca lab (#572)."""
    root = initialised(isolated_env / "Projects" / "my project", made)
    accept_bypass(isolated_env)
    link_memory(root, os.environ)
    blocked(root)
    monkeypatch.chdir(root)
    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")
    return root


def blocked(root):
    """~/Projects/.stignore with steward's block as init writes it for `root`'s project.toml now."""
    (root.parent / ".stignore").write_bytes(syncplan.planned(root.parent, root)[2])


def in_orca(root):
    """The variables of an Orca terminal at `root`."""
    return {**IN_ORCA, "ORCA_WORKTREE_ID": f"repo_root::{root}"}


def orca_path(fake_bin):
    """The path of the fake Orca CLI steward finds here. Never `orca.cli`'s answer: the rows that expect this
    are what fails when steward takes one platform's choice on the other."""
    if sys.platform == "darwin":
        return os.path.join(os.environ["ORCA_CLI_BIN_DIR"], "orca")
    return str(fake_bin / "orca-ide")
