"""The model and effort a lane runs on: what its start takes, chosen by the coordinator for its task or
refused (`chosen`), and what the lists show of it (`shown`)."""

from __future__ import annotations

import argparse
import sqlite3

from steward import config, dispatch, laneaction, refusals

# Where the coordinator reads which model and effort a task needs, named by its path, as a running session may
# have loaded the skill of an older steward
MODEL_CHOICE = dispatch.CHECKOUT / "skills" / "steward-dispatch" / "SKILL.md"
# Claude Code's levels: it runs on its default at any other, with no more than a warning. Codex refuses one
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def chosen(project: config.Config, args: argparse.Namespace) -> tuple[str, str, str]:
    """The lane's agent, and the model and effort the coordinator chose for its task: the options', else, for
    Codex, project.toml's. Refused without either, or with `default`, Claude Code's alias for whatever the
    account runs on, so no lane runs on what nobody chose; and with Fable, whichever of its names says so, in
    the arguments project.toml adds to the agent's own too, which come after steward's and win (#890)."""
    for option, value in (("--model", args.model), ("--effort", args.effort)):
        if value is not None and refusals.escaped(value) != value:  # lane.started holds it, which is UTF-8
            raise laneaction.UsageError(f"{option} {refusals.escaped(value)} is not UTF-8")
    agent = args.agent or project.agent
    codex = agent == "codex"
    model = args.model or (project.codex_model if codex else "")
    effort = args.effort or (project.codex_effort if codex else "")
    table = f"by the task, from the table under Model choice in {MODEL_CHOICE}"
    given = {"--model": model, "--effort": effort}
    if missing := [option for option, value in given.items() if value.strip().lower() in ("", "default")]:
        toml = ", or set plain.codex_model and plain.codex_effort in project.toml" if codex else ""
        raise laneaction.UsageError(
            f"no {' and no '.join(missing)} chosen, and a lane never runs on a default: pass --model and "
            f"--effort, both chosen {table}{toml}"
        )
    if not codex and effort not in CLAUDE_EFFORTS:
        raise laneaction.UsageError(
            f"--effort {effort!r} is none of {', '.join(CLAUDE_EFFORTS)}: pass one of them, chosen {table}"
        )
    if "fable" in model.lower():
        raise laneaction.UsageError(
            f"the model is {model!r}, and no lane ever runs on Fable: pass another with --model, chosen "
            f"{table}"
        )
    name, extra = ("codex_args", project.codex_args) if codex else ("claude_args", project.claude_args)
    if any("fable" in each.lower() for each in extra):
        raise laneaction.UsageError(
            f"plain.{name} in project.toml names Fable, and no lane ever runs on it: take it out there"
        )
    return agent, model, effort


def shown(row: sqlite3.Row | dict) -> str:
    """The model and effort of a lane's row, as its start recorded them: one before #890 may have neither."""
    return f"{row['model'] or 'no model'}, {row['effort'] or 'no effort'}"
