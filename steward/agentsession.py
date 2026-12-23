"""An agent's session by the files Claude and Codex themselves write of it: whether its last turn ended
(`ended`), and a lane's turn by them (`claude_turn`, `codex_turn`)."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from typing import BinaryIO

from steward import safefiles
from steward.dispatch import Turn

TAIL = 4 << 20  # bytes of a transcript's end read for its last turn


def ended(agent: str, transcript: BinaryIO) -> bool:
    """Whether the last turn the transcript shows ended, by its last TAIL bytes: a Claude turn with a
    `turn_duration` (interactive Claude alone writes one), a Codex one, from its `task_started`, with a
    `task_complete` or `turn_aborted`."""
    size = transcript.seek(0, os.SEEK_END)
    transcript.seek(max(0, size - TAIL))
    lines = transcript.read().split(b"\n")
    for line in reversed(lines[1:] if size > TAIL else lines):  # the first one cut in the middle
        with contextlib.suppress(ValueError, RecursionError):  # a line cut short, or nested past the decoder
            if not isinstance(row := json.loads(line), dict):
                continue
            if agent == "claude":
                ends, begins = row.get("subtype") == "turn_duration", row.get("type") in ("user", "assistant")
            else:
                payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
                kind = payload.get("type") if row.get("type") == "event_msg" else None
                ends, begins = kind in ("task_complete", "turn_aborted"), kind == "task_started"
            if ends or begins:
                return ends
    return False


def claude_turn(home: Path, session: str) -> Turn | None:
    """The turn a headless Claude runs in `session`, last written to its transcript or a subagent's in the
    config directory `home`; None while it wrote none."""
    names = (f"{session}.jsonl", f"{session}/subagents/*.jsonl")
    written = [path.stat().st_mtime for name in names for path in home.glob(f"projects/*/{name}")]
    return Turn(True, max(written)) if written else None


def codex_turn(home: Path) -> Turn | None:
    """The turn of the lane's Codex that runs on the home of its own, `home`: that of its newest interactive
    session (`source` `cli`, never a subagent's or a `codex exec`'s), last written to any; None for none."""
    paths = sorted(home.glob("sessions/*/*/*/rollout-*.jsonl"), reverse=True)
    for path in paths:
        with os.fdopen(safefiles.regular(path, os.O_RDONLY, top=home), "rb") as rollout:
            meta = json.loads(rollout.readline() or b"null")
            payload = meta.get("payload") if isinstance(meta, dict) else None
            if isinstance(payload, dict) and payload.get("source") == "cli":
                return Turn(not ended("codex", rollout), max(each.stat().st_mtime for each in paths))
    return None
