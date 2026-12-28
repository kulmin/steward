"""The model and effort a lane runs on: what its start takes, chosen by the coordinator for its task or
refused (`chosen`), and what the lists show of it (`shown`)."""

from __future__ import annotations

import argparse
import re
import sqlite3

from steward import config, dispatch, laneaction

# Where the coordinator reads which model and effort a task needs, named by its path, as a running session may
# have loaded the skill of an older steward
MODEL_CHOICE = dispatch.CHECKOUT / "skills" / "steward-dispatch" / "SKILL.md"
# Claude Code's levels. It takes `ultracode` too, which is `xhigh` with workflows on and no level, and runs on
# its default at any other word, with no more than a warning
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# What a Claude lane runs on: a family, or a full id of one. No other name of Claude Code's: one may stand for
# Fable (`best`, before 2.1.321), for the account's own default (`default`) or for two families (`opusplan`)
CLAUDE_MODELS = re.compile(r"opus|sonnet|haiku|claude-(?:opus|sonnet|haiku)-[0-9][0-9-]*")


def chosen(project: config.Config, args: argparse.Namespace) -> tuple[str, str, str]:
    """The lane's agent, and the model and effort the coordinator chose for its task: the options', else, for
    Codex, project.toml's. Refused without either, so no lane runs on what nobody chose, and on a model no
    lane may have: for Claude any but `CLAUDE_MODELS`, for Codex, whose names are open, Fable (#890)."""
    laneaction.check_utf8(args, "model", "effort")
    agent = args.agent or project.agent
    codex = agent == "codex"
    model = args.model or (project.codex_model if codex else "")
    effort = args.effort or (project.codex_effort if codex else "")
    table = f"by the task, from the table under Model choice in {MODEL_CHOICE}"
    given = {"--model": model, "--effort": effort}
    if missing := [option for option, value in given.items() if not value.strip()]:
        toml = ", or set plain.codex_model and plain.codex_effort in project.toml" if codex else ""
        raise laneaction.UsageError(
            f"no {' and no '.join(missing)} chosen, and a lane never runs on a default: pass --model and "
            f"--effort, both chosen {table}{toml}"
        )
    if not codex and effort not in CLAUDE_EFFORTS:
        raise laneaction.UsageError(
            f"--effort {effort!r} is none of {', '.join(CLAUDE_EFFORTS)}: pass one of them, chosen {table}"
        )
    if "fable" in model.lower() if codex else not CLAUDE_MODELS.fullmatch(model):
        rule = (
            "no lane ever runs on Fable"
            if codex
            else "a Claude lane runs on opus, sonnet, haiku or a full id of one (claude-opus-<version>), "
            "never on Fable"
        )
        raise laneaction.UsageError(
            f"the model is {model!r}, and {rule}: pass another with --model, chosen {table}"
        )
    return agent, model, effort


def shown(row: sqlite3.Row | dict) -> str:
    """The model and effort of a lane's row, as its start recorded them: one before #890 may have neither."""
    return f"{row['model'] or 'no model'}, {row['effort'] or 'no effort'}"
