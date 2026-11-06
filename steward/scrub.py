"""The secret scrubber on every write path (DESIGN §6.5): refuse secret-shaped content, naming the pattern."""

from __future__ import annotations

import re

# Each pattern is a private key header or a token with a known prefix. The left guard keeps a prefix inside
# a longer word (`task-…`, `risk-…`) from matching.
_EDGE = rb"(?<![A-Za-z0-9_-])"
PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("private key header", rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
        ("GitHub token", _EDGE + rb"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
        ("Anthropic API key", _EDGE + rb"sk-ant-[A-Za-z0-9_-]{20,}"),
        ("OpenAI API key", _EDGE + rb"sk-[A-Za-z0-9_-]{20,}"),
        ("Stripe secret key", _EDGE + rb"[sr]k_live_[A-Za-z0-9]{20,}"),
        ("Slack token", _EDGE + rb"xox[abprs]-[A-Za-z0-9-]{10,}"),
        ("AWS access key id", _EDGE + rb"(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"),
        ("Google API key", _EDGE + rb"AIza[0-9A-Za-z_-]{35}"),
        ("GitLab token", _EDGE + rb"glpat-[A-Za-z0-9_-]{20,}"),
        ("npm token", _EDGE + rb"npm_[A-Za-z0-9]{36}"),
        (
            "Bitwarden access token",
            rb"(?<![0-9A-Za-z])0\.[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.[A-Za-z0-9]+:",
        ),
    )
)


# What the scrub also reads as a line break, so that no left guard stands right before a token there: a
# terminal control sequence (ECMA-48: a CSI, by ESC [ or its C1, else ESC with its intermediates and final
# byte), whose final byte is often a letter, raw or with its introducer a JSON escape; and any other JSON
# escape, whose last letter or digit would guard (`\n`, `A`). An agent's output holds the first, a
# JSON line both. Every write path and doctor's secret scan read through this one view, so they cannot drift.
BREAK = re.compile(
    rb"(?:\x1b\[|\xc2\x9b|\\u001[bB]\[|\\u009[bB])[0-?]*[ -/]*[@-~]"
    rb"|(?:\x1b|\\u001[bB])[ -/]*[0-~]"
    rb"|\\(?:u[0-9A-Fa-f]{4}|.)",
    re.DOTALL,
)


class SecretError(ValueError):
    """A write held a secret-shaped string. The message names the pattern, never the value."""


def found(content: bytes | str) -> str | None:
    """The name of the first pattern that matches `content`, as it is or with each BREAK read as a line break,
    or None when it holds no secret-shaped string. A str that is not UTF-8 (a surrogate) raises, as every
    write of it would, so a check refuses it first."""
    data = content.encode() if isinstance(content, str) else content
    broken = BREAK.sub(b"\n", data)
    views = (data,) if broken == data else (data, broken)
    return next((name for name, pattern in PATTERNS for view in views if pattern.search(view)), None)


def check(content: bytes | str) -> None:
    """Raise SecretError when `content` holds a secret-shaped string."""
    if name := found(content):
        raise SecretError(f"refused: the content holds a secret-shaped string ({name})")
