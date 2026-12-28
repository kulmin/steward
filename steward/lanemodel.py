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
# its default at any other word, with no more than a warning. Codex refuses one
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
# What sets a model or an effort among an agent's own arguments, joined by NUL: an option with its value in
# the same argument or the next. Claude Code's settings can by their `env`, `maxEffortLevel` or
# `availableModels` (2.1.358), given whole or as the sources to load, which `launch_args` leaves out
SETS = {
    "claude": re.compile(
        r"(?:^|\0)--(?:model|effort|fallback-model|advisor|(?:managed-)?settings|setting-sources)(?:[=\0]|$)"
    ),
    "codex": re.compile(
        r"(?:^|\0)(?:-m|--model(?:[=\0]|$)|(?:-c|--config)[=\0]?\s*(?:model|model_reasoning_effort)\s*=)"
    ),
}


def chosen(project: config.Config, args: argparse.Namespace) -> tuple[str, str, str]:
    """The lane's agent, and the model and effort the coordinator chose for its task: the options', else, for
    Codex, project.toml's. Refused without either, or with `default`, Claude Code's alias for whatever the
    account runs on, so no lane runs on what nobody chose; and with Fable, whichever of its names says so
    (#890)."""
    laneaction.check_utf8(args, "model", "effort")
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
    return agent, model, effort


def check_extra(project: config.Config, agent: str) -> None:
    """Refuse a plain lane whose extra arguments from project.toml set a model or an effort, or can (`SETS`):
    they come after the chosen ones and win, or add a second model, while the lists would show the chosen
    (#890)."""
    extra = project.codex_args if agent == "codex" else project.claude_args
    if SETS[agent].search("\0".join(extra)):
        raise laneaction.UsageError(
            f"plain.{agent}_args in project.toml sets a model or an effort, or names settings "
            "that can, which would win over the lane's own or add a model: take it out there"
        )


def shown(row: sqlite3.Row | dict) -> str:
    """The model and effort of a lane's row, as its start recorded them: one before #890 may have neither."""
    return f"{row['model'] or 'no model'}, {row['effort'] or 'no effort'}"
