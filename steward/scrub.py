"""The secret scrubber on every write path (DESIGN §6.5): refuse secret-shaped content, naming the pattern."""

from __future__ import annotations

import re

# Each pattern is a private key header or a token with a known prefix. The left guard keeps a prefix inside
# a longer word (`task-…`, `risk-…`) from matching.
_EDGE = rb"(?<![A-Za-z0-9_-])"
PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("private key header", rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"),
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


# A terminal control sequence (ECMA-48). First (group 1), what a terminal shows as nothing: a color (SGR, a
# CSI by ESC [ or its C1 character, ending in `m`), with the erase to its right that grep prints after one
# (`CSI K`), and a string up to its BEL or ST: an OSC, a hyperlink (OSC 8) included, a DCS, an SOS, a PM or an
# APC, each by ESC or by its C1 character. Its payload runs past no ESC, no C1 character and no line break, so
# an opener nothing ends (mojibake's U+009D, a closing quote's UTF-8 read as Latin-1) is read up to the next
# one at most, and the scrub stays linear in its input. Then any other CSI or ESC sequence: a cursor move, an
# erase, a reset, a character set or a mode. Every repeated group here and in PATTERNS is possessive or one
# character class, so no match keeps backtrack state for each repetition: the scrub's memory is its views'
# copies. Three gaps stay (`found`): a token glued to a word character right before a color is not matched,
# as without the color; a token-shaped part of a word that a sequence other than a color splits off reads as
# a word of its own as a terminal shows it, so its write is refused; and a tmux passthrough (`DCS tmux;`)
# doubles the ESC of the sequence it wraps, which stops its payload, so it reads as a break and a token it
# splits is not read whole.
CONTROL = re.compile(
    rb"((?:\x1b\[|\xc2\x9b)(?:[0-?]*m|0?K)"
    rb"|(?:\x1b[\]PX^_]|\xc2[\x90\x98\x9d\x9e\x9f])"
    rb"(?:[^\x07\x1b\n\xc2]++|\xc2(?![\x80-\x9f]))*+(?:\x07|\x1b\\|\xc2\x9c))"
    rb"|(?:\x1b\[|\xc2\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]"
)


class SecretError(ValueError):
    """A write held a secret-shaped string. The message names the pattern, never the value."""


def found(content: bytes | str) -> str | None:
    """The name of the first pattern that matches `content` in any of its views, or None when it holds no
    secret-shaped string. The views: the text as it is, where ESC or a C1 right before a token guards it from
    no pattern; as a terminal shows it, group 1 of CONTROL removed and any other sequence read as a line
    break, so a color's final letter right before a token hides it from no left guard, a color or a link
    inside a word still reads as that word, and text a cursor move set apart reads apart; and with every
    CONTROL removed, so a token that any sequence but a tmux passthrough splits reads whole, as every
    character of it is stored. A str that is not UTF-8 (a surrogate) raises, as every write of it would, so a
    check refuses it first."""
    data = content.encode() if isinstance(content, str) else content
    shown = CONTROL.sub(lambda control: b"" if control.lastindex else b"\n", data)
    views = dict.fromkeys((data, shown, CONTROL.sub(b"", data)))
    return next((name for name, pattern in PATTERNS for view in views if pattern.search(view)), None)


def check(content: bytes | str) -> None:
    """Raise SecretError when `content` holds a secret-shaped string."""
    if name := found(content):
        raise SecretError(f"refused: the content holds a secret-shaped string ({name})")
