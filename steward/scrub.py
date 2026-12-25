"""The secret scrubber on every write path (DESIGN §6.5): refuse secret-shaped content, naming the pattern."""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable


def _word(start: bytes, within: bytes = rb"[A-Za-z0-9_-]") -> bytes:
    """`start`, where no character of `within` stands before it, so a prefix inside a longer word (`task-…`,
    `risk-…`) does not match. The guard comes after `start`, as `re` jumps to a pattern's leading literal but
    tries one that leads with a guard at every byte, which took most of a scan's time (#839)."""
    return start + rb"(?<!" + within + start + rb")"


# Each pattern is a private key header or a token with a known prefix, and starts with a literal (`_word`), so
# prefixes whose first characters differ have a row each
PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("private key header", rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"),
        ("GitHub token", _word(rb"gh") + rb"[pousr]_[A-Za-z0-9]{36,}"),
        ("GitHub token", _word(rb"github_pat_") + rb"[A-Za-z0-9_]{22,}"),
        ("Anthropic API key", _word(rb"sk-ant-") + rb"[A-Za-z0-9_-]{20,}"),
        ("OpenAI API key", _word(rb"sk-") + rb"[A-Za-z0-9_-]{20,}"),
        ("Stripe secret key", _word(rb"sk_live_") + rb"[A-Za-z0-9]{20,}"),
        ("Stripe secret key", _word(rb"rk_live_") + rb"[A-Za-z0-9]{20,}"),
        ("Slack token", _word(rb"xox") + rb"[abprs]-[A-Za-z0-9-]{10,}"),
        ("AWS access key id", _word(rb"A[KS]IA") + rb"[0-9A-Z]{16}(?![0-9A-Z])"),
        ("Google API key", _word(rb"AIza") + rb"[0-9A-Za-z_-]{35}"),
        ("GitLab token", _word(rb"glpat-") + rb"[A-Za-z0-9_-]{20,}"),
        ("npm token", _word(rb"npm_") + rb"[A-Za-z0-9]{36}"),
        (
            "Bitwarden access token",
            _word(rb"0\.", rb"[0-9A-Za-z]")
            + rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.[A-Za-z0-9]+:",
        ),
    )
)


# A terminal control sequence (ECMA-48), each by ESC or by its C1 character. First (group 1), what a terminal
# shows as nothing: a color (SGR, a CSI by ESC [ or its C1 character, ending in `m`), with the erase to its
# right that grep prints after one (`CSI K`), and an OSC, a hyperlink (OSC 8) included, up to its BEL or ST.
# Then every other string, a DCS, an SOS, a PM or an APC, with its payload (group 2): the letter or `_` that
# ends most of their openers is a left guard's character. A payload runs past no ESC, no C1 character and no
# line break, so an opener nothing ends (mojibake's U+009D, a closing quote's UTF-8 read as Latin-1) is read
# up to the next one at most, and the scrub stays linear in its input. Group 2's reads on past a doubled ESC,
# the one a tmux passthrough (`DCS tmux;`) wraps, for `found` to read the sequences there (`_shown`); an OSC
# ends at it, as a terminal ends it. No opener starts right after an ESC, so no payload is read twice. Then
# any other CSI or ESC sequence: a cursor move, an erase, a reset, a character set or a mode. Every repeated
# group here and in PATTERNS is possessive or one character class, so no match keeps backtrack state for each
# repetition. Two gaps stay (`found`): a token glued to a word character right before a color is not matched,
# as without the color; and a token-shaped part of a word that a sequence other than a color or an OSC splits
# off reads as a word of its own as a terminal shows it, so its write is refused. The pattern leads with the
# byte every sequence starts with, ESC or a C1 character's first, as `re` skips to one of a leading set
# (#839), and each alternative then looks back at which it was: ESC, one after no ESC, or a C1's.
_TEXT, _END = rb"[^\x07\x1b\n\xc2]++|\xc2(?![\x80-\x9f])", rb"(?:\x07|\x1b\\|\xc2\x9c)"
_ESC, _LONE_ESC, _C1 = rb"(?<=\x1b)", rb"(?<=\x1b)(?<!\x1b\x1b)", rb"(?<=\xc2)"
_CSI = rb"(?:%s\[|%s\x9b)" % (_ESC, _C1)
CONTROL = re.compile(
    rb"[\x1b\xc2](?:"
    + rb"(%s(?:[0-?]*m|0?K)|(?:%s\]|%s\x9d)(?:%s)*+%s)" % (_CSI, _LONE_ESC, _C1, _TEXT, _END)
    + rb"|(?:%s[PX^_]|%s[\x90\x98\x9e\x9f])((?:%s|\x1b\x1b)*+)%s" % (_LONE_ESC, _C1, _TEXT, _END)
    + rb"|%s[0-?]*[ -/]*[@-~]|%s[ -/]*[0-~])" % (_CSI, _ESC)
)

# A JSON escape, whose last letter or digit right before a token hides it from the patterns' left guard
ESCAPE = re.compile(rb'\\(?:u[0-9A-Fa-f]{4}|["\\/bfnrt])')


def replaced(pattern: re.Pattern[bytes], data: bytes, piece: Callable[[re.Match[bytes]], bytes]) -> bytearray:
    """`pattern.sub(piece, data)`, built in one buffer rather than from a list of every piece, so the text's
    memory is about one copy of it however many matches it holds."""
    view, text, start = memoryview(data), bytearray(), 0
    for match in pattern.finditer(data):
        begin, end = match.span()
        text += view[start:begin]
        text += piece(match)
        start = end
    text += view[start:]
    return text


def exposed(data: bytes) -> bytes | bytearray:
    """`data`, which may be JSON, as a check for secrets is to read it: with each JSON escape as the character
    it stands for when that shows a secret, such as a token right after a `\\n` (#861), else as it is."""
    read = replaced(ESCAPE, data, lambda escape: _character(escape[0]))
    return read if found(read) else data


@functools.lru_cache(maxsize=1024)  # a text repeats a few escapes, and each parse costs more than the rest
def _character(escape: bytes) -> bytes:
    """The character a JSON escape stands for. A lone surrogate's stands for no UTF-8 character, so its bytes
    stay its own."""
    return json.loads(b'"%s"' % escape).encode(errors="surrogatepass")


def _shown(control: re.Match[bytes]) -> bytes:
    """A CONTROL match as `found`'s second view reads it: group 1 as nothing, a string as its payload between
    line breaks, read again for the sequences a tmux passthrough doubles the ESC of, and any other sequence
    as a line break. A payload holds no lone ESC and no C1 character, so no string starts in it, and this
    reads it at most twice."""
    if control.lastindex == 1:
        return b""
    return b"\n%s\n" % replaced(CONTROL, control[2], _shown) if control.lastindex else b"\n"


class SecretError(ValueError):
    """A write held a secret-shaped string. The message names the pattern, never the value."""


def found(content: bytes | str) -> str | None:
    """The name of the first pattern that matches `content` in any of its views, or None when it holds no
    secret-shaped string. The views: the text as it is, where ESC, a C1 character or an OSC's opener right
    before a token guards it from no pattern; as a terminal shows it, group 1 of CONTROL removed, any other
    string read as its payload between line breaks and any other sequence as a line break, so a color's
    final letter or a string's opener right before a token hides it from no left guard, a color or a link
    inside a word still reads as that word, and text a cursor move set apart reads apart; and with every
    CONTROL removed, so a token that any sequence it matches splits reads whole, as every character of it is
    stored. A str that is not UTF-8 (a surrogate) raises, as every write of it would, so a check refuses it
    first."""
    data = content.encode() if isinstance(content, str) else content
    shown = replaced(CONTROL, data, _shown)
    views = [data]
    for view in (shown, replaced(CONTROL, data, lambda control: b"")):
        if view not in views:
            views.append(view)
    return next((name for name, pattern in PATTERNS for view in views if pattern.search(view)), None)


def check(content: bytes | str) -> None:
    """Raise SecretError when `content` holds a secret-shaped string."""
    if name := found(content):
        raise SecretError(f"refused: the content holds a secret-shaped string ({name})")
