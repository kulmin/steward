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


# A terminal control sequence (ECMA-48), as a terminal shows it. First (group 1), what it shows as nothing: a
# color (SGR, a CSI by ESC [ or its C1 character, ending in `m`), with the erase to its right that grep prints
# after one (`CSI K`), and an OSC string up to its BEL or ST, a hyperlink (OSC 8) included. Then any other CSI
# or ESC sequence, which moves the cursor, erases or resets, read as a line break. The scrub reads each text
# as it is, where ESC or a C1 right before a token guards it from no pattern, and as its reader sees it: a
# color's final letter right before a token hides it from no left guard, a color or a link inside a word
# still reads as that one word, and text a cursor move set apart reads apart. A token glued to a word
# character right before a color stays unmatched, as without the color.
CONTROL = re.compile(
    rb"((?:\x1b\[|\xc2\x9b)(?:[0-?]*m|0?K)|(?:\x1b\]|\xc2\x9d)[^\x07\x1b\n]*?(?:\x07|\x1b\\|\xc2\x9c))"
    rb"|(?:\x1b\[|\xc2\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]"
)


class SecretError(ValueError):
    """A write held a secret-shaped string. The message names the pattern, never the value."""


def found(content: bytes | str) -> str | None:
    """The name of the first pattern that matches `content`, as it is or as a terminal shows it (each CONTROL
    removed or read as a line break), or None when it holds no secret-shaped string. A str that is not UTF-8
    (a surrogate) raises, as every write of it would, so a check refuses it first."""
    data = content.encode() if isinstance(content, str) else content
    shown = CONTROL.sub(lambda control: b"" if control.lastindex else b"\n", data)
    views = (data,) if shown == data else (data, shown)
    return next((name for name, pattern in PATTERNS for view in views if pattern.search(view)), None)


def check(content: bytes | str) -> None:
    """Raise SecretError when `content` holds a secret-shaped string."""
    if name := found(content):
        raise SecretError(f"refused: the content holds a secret-shaped string ({name})")
