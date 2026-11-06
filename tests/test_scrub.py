import json
import os
import time
import tracemalloc

import pytest
from helpers import steward

from steward import events, scrub

# Built at run time, so no secret-shaped literal sits in the repo for a scanner to flag. Each starts with the
# secret itself, so a test can put any character right before it.
SECRETS = {
    "private key header": "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAA",
    "pgp private key": "-----BEGIN PGP " + "PRIVATE KEY BLOCK-----",
    "GitHub token": "ghp_" + "A1b2" * 9,
    "GitHub fine-grained token": "github_pat_" + "11ABCDEFG" * 4,
    "Anthropic API key": "sk-ant-" + "api03-" + "x9" * 20,
    "OpenAI API key": "sk-proj-" + "Ab3" * 10,
    "Stripe secret key": "sk_live_" + "4eC39Hq" * 4,
    "Slack token": "xoxb-" + "1234567890-abcdef",
    "AWS access key id": "AKIA" + "IOSFODNN7EXAMPLE",
    "Google API key": "AIza" + "SyD" * 11 + "xy",
    "GitLab token": "glpat-" + "x" * 20,
    "npm token": "npm_" + "a1" * 18,
    "Bitwarden access token": "0."
    + "48c78342-1635-48a6-accd-afbe01336365"
    + ".C0tMmQqHnAp1h0gL8bngprlPOYutt0:B3h5D==",
}
HARMLESS = [
    "the private key lives in the vault, never in the log",
    "-----BEGIN PUBLIC KEY-----",
    "-----BEGIN CERTIFICATE-----",
    "task-runner-for-the-new-release-pipeline",
    "risk-assessment-for-the-merge-window",
    "ghp_short",
    "sk-12",
    "AKIA lowercase akiaiosfodnn7example",
    "release 0.1.0 and uuid 48c78342-1635-48a6-accd-afbe01336365",
    # As a terminal shows them: one word that `grep --color` colors from its `sk-`, and a backslash that is
    # just a backslash, in a path and in quoted code
    f"the ri{chr(0x1B)}[01;31m{chr(0x1B)}[Ksk-assessment-for-the-quarterly-report is due",
    "C:\\ask-the-coordinator-before-merging",
    "print('a\\nsk-learn-compatible-estimators')",
]


@pytest.mark.parametrize("secret", SECRETS.values(), ids=SECRETS.keys())
def test_secret_shaped_strings_are_refused(secret):
    with pytest.raises(scrub.SecretError):
        scrub.check(secret)


@pytest.mark.parametrize("text", HARMLESS)
def test_ordinary_text_passes(text):
    scrub.check(text)


def test_a_refused_note_names_the_pattern_never_the_value_and_writes_nothing(project):
    token = SECRETS["GitHub token"]
    result = steward("note", f"deploy with {token}", "--project", str(project))
    assert result.returncode == 1
    assert "GitHub token" in result.stderr
    assert token not in result.stderr + result.stdout
    assert events.log_files(project) == []


def test_a_refused_blob_is_never_stored(project):
    result = steward("blob", "put", stdin=SECRETS["private key header"], cwd=project)
    assert result.returncode == 1
    assert "private key header" in result.stderr
    assert not any((project / "state" / "blobs").rglob("*"))


# Every character JSON writes as an escape (`\n`, `\t`, `\u001b`, ...): a letter or digit then sits right
# before the secret in the log line, so scrubbing the line instead of the raw text would let the secret by.
ESCAPED = [chr(code) for code in range(0x20)]
assert all(json.dumps(char) != f'"{char}"' for char in ESCAPED)


@pytest.mark.parametrize("secret", SECRETS.values(), ids=SECRETS.keys())
def test_a_secret_after_any_escaped_character_is_refused_and_writes_nothing(project, secret):
    leaked = []
    for char in ESCAPED:
        try:
            events.append(
                project, "note", actor="root", data={"text": f"here:{char}{secret}"}, environ=os.environ
            )
        except scrub.SecretError:
            continue
        leaked.append(f"U+{ord(char):04X}")
    assert leaked == []
    assert events.log_files(project) == []


# Terminal control sequences an agent prints, whose final byte is a letter or digit: a CSI by ESC or by its C1
# character, a character set's designation, a reset; and a progress line's redraw and a cursor move, after
# which a terminal shows the token apart from the word before it. Inside the token, every character of which
# is stored: a hyperlink (OSC 8), ended by ST or BEL, every other string (a tmux passthrough's or a sixel's
# DCS, a kitty image's APC, an SOS, a PM), by ESC or by its C1 character, `tput sgr0`'s reset, a character
# set's designation, a mode a progress bar or a shell sets, a keypad mode and a cursor move.
ESC, ST = chr(0x1B), chr(0x9C)
SEQUENCES = [
    *(f"here:{each}" for each in (f"{ESC}[31m", f"{ESC}[38;5;196m", f"{chr(0x9B)}1m", f"{ESC}(B", f"{ESC}c")),
    f"Fetching packages 42{ESC}[2K{ESC}[1G",
    f"42{ESC}[5;1H",
]
SPLITS = [
    f"{ESC}]8;;https://example.com/x{ESC}\\",
    f"{ESC}]8;;https://example.com/x{chr(7)}",
    f"{chr(0x9D)}8;;https://example.com/x{ST}",
    *(f"{ESC}Ptmux;x{ESC}\\", f"{ESC}Pq#0;2;0;0;0{ESC}\\", f"{chr(0x90)}q#0;2;0;0;0{ST}"),
    *(f"{ESC}_Gf=100,a=T;QUFB{ESC}\\", f"{chr(0x9F)}Gf=100,a=T;QUFB{ST}"),
    *(f"{ESC}Xa;b{ESC}\\", f"{chr(0x98)}a;b{ST}", f"{ESC}^a;b{ESC}\\", f"{chr(0x9E)}a;b{ST}"),
    *(f"{ESC}(B{ESC}[m", f"{ESC}(B", f"{ESC}[?25l", f"{ESC}[?2004h", f"{ESC}=", f"{ESC}[1C"),
]


@pytest.mark.parametrize("secret", SECRETS.values(), ids=SECRETS.keys())
def test_a_secret_after_a_terminal_control_sequence_is_refused_and_writes_nothing(project, secret):
    leaked = []
    texts = {
        **{each: each + secret for each in SEQUENCES},
        **{each: secret[:6] + each + secret[6:] for each in SPLITS},
    }
    for sequence, text in texts.items():
        try:
            events.append(project, "note", actor="root", data={"text": text}, environ=os.environ)
        except scrub.SecretError:
            continue
        leaked.append(repr(sequence))
    assert leaked == []
    assert events.log_files(project) == []


# The worst shapes for time and memory, 2 MiB each. A closing quote's UTF-8 read as Latin-1 holds U+009D, a
# C1 OSC opener nothing ends, on one line, where an OSC payload read to the line's end from each opener took
# some minutes. One opener and a payload nothing ends, of letters or of nbsp, and a key header's long run of
# words, where a repeated group's backtrack state grew memory to some 140 and 50 bytes for each byte read.
QUOTE = "".join(map(chr, (0xE2, 0x20AC, 0x9D)))
WORST = {
    "mojibake": f"she said {QUOTE}the release is ready{QUOTE} and left " * 40000,
    "string payload": f"{ESC}]" + "a" * 2**21,
    "C1 string payload of nbsp": chr(0x9F) + chr(0xA0) * 2**20,
    "key header run": "-----BEGIN " + "RSA " * 2**19,
}


@pytest.mark.parametrize("text", WORST.values(), ids=WORST.keys())
def test_a_long_line_of_a_worst_shape_scrubs_in_linear_time_and_bounded_memory(text):
    data = text.encode()
    assert len(data) > 2**21
    tracemalloc.start()
    start = time.monotonic()
    try:
        assert scrub.found(data) is None
        took, (_, peak) = time.monotonic() - start, tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert took < 5
    # Each view is a copy of the text, made from slices of it: some 3 bytes for each byte read
    assert peak < 8 * len(data)
