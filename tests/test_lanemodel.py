"""The model and effort of a lane (`lanemodel`): a start without either, on Fable or at a level Claude Code
does not know is refused before anything is made, a lane for another machine too, and both lists show them."""

import argparse
import json
import re
from types import SimpleNamespace

import plainfixtures
import pytest
from helpers import CHECKOUT, steward

from steward import laneaction, lanemodel

lab = plainfixtures.lab

START = ("lane", "start", "--kind", "author", "--spec", "-")
TABLE = str(CHECKOUT / "skills" / "steward-dispatch" / "SKILL.md")


def chosen(agent=None, model=None, effort=None, **toml):
    project = {"agent": "claude", "codex_model": "", "codex_effort": ""}
    args = argparse.Namespace(agent=agent, model=model, effort=effort)
    return lanemodel.chosen(SimpleNamespace(**project | toml), args)


@pytest.mark.parametrize(
    ("given", "refused"),
    [
        ({}, "no --model and no --effort chosen"),
        ({"effort": "high"}, "no --model chosen"),
        ({"model": "opus"}, "no --effort chosen"),
        ({"model": " ", "effort": "high"}, "no --model chosen"),
        ({"model": "default", "effort": "high"}, "no --model chosen"),
        ({"model": "opus", "effort": "hihg"}, "--effort 'hihg' is none of"),
        ({"effort": "high", "codex_model": "gpt-test"}, "no --model chosen"),  # never Codex's for Claude
        ({"agent": "codex", "model": "gpt-test"}, "or set plain.codex_model and plain.codex_effort"),
        *(
            ({"model": name, "effort": "high"}, "no lane ever runs on Fable")
            for name in (
                "fable",
                "FABLE",
                "claude-fable-5-2",
                "us.anthropic.claude-fable-5-v1:0",
                "Fable[1m]",
            )
        ),
        ({"agent": "codex", "effort": "low", "codex_model": "Fable"}, "no lane ever runs on Fable"),
    ],
)
def test_a_lane_runs_on_no_model_or_effort_nobody_chose_and_never_on_fable(given, refused):
    with pytest.raises(laneaction.UsageError, match=re.escape(refused)) as error:
        chosen(**given)
    assert TABLE in str(error.value)


@pytest.mark.parametrize(
    ("agent", "extra"),
    [
        ("claude", ["--model", "haiku"]),
        ("claude", ["--verbose", "--effort=low"]),
        ("claude", ["--fallback-model", "fable"]),
        ("claude", ["--advisor", "fable"]),
        ("claude", ["--advisor=fable"]),
        ("claude", ["--settings", '{"maxEffortLevel": "low"}']),
        ("claude", ["--managed-settings", '{"availableModels": ["haiku"]}']),
        ("claude", ["--setting-sources=project"]),
        ("codex", ["-m", "gpt-test"]),
        ("codex", ["-mgpt-test"]),
        ("codex", ["--model=gpt-test"]),
        ("codex", ["-c", 'model = "gpt-test"']),
        ("codex", ["-cmodel=gpt-test"]),
        ("codex", ["--config", "model_reasoning_effort=low"]),
        ("codex", ["--config=model_reasoning_effort=low"]),
    ],
)
def test_project_tomls_extra_arguments_set_no_model_or_effort(agent, extra):
    project = SimpleNamespace(**{f"{agent}_args": extra})
    with pytest.raises(laneaction.UsageError, match=f"plain.{agent}_args in project.toml"):
        lanemodel.check_extra(project, agent)


def test_a_codex_lane_has_what_its_start_leaves_out_from_project_toml():
    toml = {"agent": "codex", "codex_model": "gpt-test", "codex_effort": "low"}
    assert chosen(**toml) == ("codex", "gpt-test", "low")
    assert chosen(**toml, model="gpt-other", effort="xhigh") == ("codex", "gpt-other", "xhigh")


def test_a_refused_choice_makes_nothing_and_both_lists_show_a_started_lanes(lab):
    lab.configure(extra='\n[[machines]]\nname = "far"\nssh = "dev@far"\nroot = "/far"\n')
    fable = ("--model", "fable", "--effort", "high")
    for where in ((), ("--environment", "far"), ("--pr", "7", "--resume", "lane_01X")):
        for given in ((), fable):
            refused = steward(*START, *where, *given, cwd=lab.root, stdin="Do the thing.")
            assert refused.returncode == 2 and refused.stderr.count("\n") == 1 and TABLE in refused.stderr
    assert lab.events() == [] and not list((lab.root / "local").glob("lanes/*.json"))
    lane = lab.started("--kind", "author", "--model", "sonnet", "--effort", "medium")
    assert steward("lane", "list", cwd=lab.root).stdout.endswith("  claude  sonnet, medium\n")
    assert f"  {lane}  author  sonnet, medium  " in steward("now", cwd=lab.root).stdout


def test_a_plain_lane_runs_on_what_the_list_shows_whatever_project_toml_adds(lab):
    toml = lab.root / "project.toml"
    words = ["--append-system-prompt", "Never start a subagent on Fable, whatever --model says."]
    lab.configure(agent="codex")
    text = toml.read_text().replace('codex_model = ""', 'codex_model = "gpt-test"')
    text = text.replace("claude_args = []", f"claude_args = {json.dumps(words)}")
    without = re.sub(r"(?m)^codex_effort = .*\n", "", text)
    toml.write_text(without)
    start = lambda *args: steward(*START, *args, cwd=lab.root, stdin="Do the thing.")  # noqa: E731
    assert "no --effort chosen" in start().stderr and lab.events() == []
    toml.write_text(without.replace("[plain]\n", '[plain]\ncodex_effort = "low"\n'))
    lane = start().stdout.strip()
    argv = lab.wait(lambda: lab.call(1), what="the lane's agent", lane=lane)["argv"]
    assert argv[argv.index("-m") + 1] == "gpt-test" and "model_reasoning_effort=low" in argv
    assert steward("lane", "list", cwd=lab.root).stdout.endswith("  codex  gpt-test, low\n")
    claude = ("--agent", "claude", "--model", "opus", "--effort", "high")
    lane = start(*claude).stdout.strip()
    assert lab.wait(lambda: lab.call(2), what="the lane's agent", lane=lane)["argv"][-2:] == words
    toml.write_text(text.replace(json.dumps(words), '["--effort", "low"]'))
    refused = start(*claude)
    assert refused.returncode == 2 and "plain.claude_args in project.toml" in refused.stderr
