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


class SecretError(ValueError):
    """A write held a secret-shaped string. The message names the pattern, never the value."""


def check(content: bytes | str) -> None:
    """Raise SecretError when `content` holds a secret-shaped string."""
    data = content.encode() if isinstance(content, str) else content
    for name, pattern in PATTERNS:
        if pattern.search(data):
            raise SecretError(f"refused: the content holds a secret-shaped string ({name})")


def redact(text: str) -> str:
    """`text` with each secret-shaped string replaced by its pattern's name, for a record that must be written
    whatever a lane put in it. Again until no pattern matches, so `check` passes it: a replacement can drop
    the guard that kept the next string from matching (`AKIA…sk-ant-…`). Each name is shorter than anything
    its pattern matches, so this ends."""
    data, found = text.encode(), True
    while found:
        found = False
        for name, pattern in PATTERNS:
            data, count = pattern.subn(f"[{name}]".encode(), data)
            found = found or count > 0
    return data.decode()
