import json
import os
import time
import tracemalloc

import pytest
from helpers import steward

from steward import doctor, events, scrub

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
# is stored: a hyperlink (OSC 8), ended by ST or BEL, every other string (a sixel's DCS, a kitty image's
# APC, an SOS, a PM), by ESC or by its C1 character, a tmux passthrough of a hyperlink and of a color, which
# doubles each ESC it wraps, `tput sgr0`'s reset, a character set's designation, a mode a progress bar or a
# shell sets, a keypad mode and a cursor move. And at the start of every string's payload, where the letter or
# `_` that ends a DCS's, an SOS's or an APC's opener guards the token in the text as it is. And inside a
# string, after a sequence there: a color or a string a tmux passthrough wraps, and a color after a doubled
# ESC that cuts an OSC short, which a terminal ends at the first ESC.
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
    *(f"{ESC}Pq#0;2;0;0;0{ESC}\\", f"{chr(0x90)}q#0;2;0;0;0{ST}"),
    *(
        f"{ESC}Ptmux;{ESC}{ESC}]8;;https://example.com/x{ESC}{ESC}\\{ESC}\\",
        f"{ESC}Ptmux;{ESC}{ESC}[31m{ESC}\\",
    ),
    *(f"{ESC}_Gf=100,a=T;QUFB{ESC}\\", f"{chr(0x9F)}Gf=100,a=T;QUFB{ST}"),
    *(f"{ESC}Xa;b{ESC}\\", f"{chr(0x98)}a;b{ST}", f"{ESC}^a;b{ESC}\\", f"{chr(0x9E)}a;b{ST}"),
    *(f"{ESC}(B{ESC}[m", f"{ESC}(B", f"{ESC}[?25l", f"{ESC}[?2004h", f"{ESC}=", f"{ESC}[1C"),
]
OPENERS = [f"{ESC}{each}" for each in "]PX^_"] + [chr(code) for code in (0x9D, 0x90, 0x98, 0x9E, 0x9F)]
INSIDE = [f"{ESC}Ptmux;{ESC}{ESC}[31m", f"{ESC}Ptmux;{ESC}{ESC}_", f"{ESC}]0;title{ESC}{ESC}[m"]


@pytest.mark.parametrize("secret", SECRETS.values(), ids=SECRETS.keys())
def test_a_secret_after_a_terminal_control_sequence_is_refused_and_writes_nothing(project, secret):
    leaked = []
    texts = {
        **{each: each + secret for each in SEQUENCES},
        **{each: secret[:6] + each + secret[6:] for each in SPLITS},
        **{opener + end: opener + secret + end for opener in OPENERS for end in (f"{ESC}\\", chr(7), ST)},
        **{each: each + secret + f"{ESC}\\" for each in INSIDE},
    }
    for sequence, text in texts.items():
        try:
            events.append(project, "note", actor="root", data={"text": text}, environ=os.environ)
        except scrub.SecretError:
            continue
        leaked.append(repr(sequence))
    assert leaked == []
    assert events.log_files(project) == []


# The worst shapes for time and memory, of 0.5 to 2 MiB. A closing quote's UTF-8 read as Latin-1 holds U+009D,
# a C1 OSC opener nothing ends, on one line, where an OSC payload read to the line's end from each opener took
# some minutes, as each doubled ESC with an opener after it did. One opener and a payload nothing ends, of
# letters or of nbsp, and a key header's long run of words, where a repeated group's backtrack state grew
# memory to some 140 and 50 bytes for each byte read. Text dense with control sequences, where a view built
# from a piece for each match took 9 (a colored `git log -p`) to 45 bytes (sequences back to back), and as
# much in doctor's view of a JSON line with each sequence escaped. And doctor's scan of a JSON array of short
# lines, where a list of the file's lines took 11 bytes for each byte read, and a parse to tell its kind 17.
QUOTE = "".join(map(chr, (0xE2, 0x20AC, 0x9D)))
LOG = f"{ESC}[1mdiff --git a/x.py b/x.py{ESC}[m\n{ESC}[36m@@ -1 +1 @@{ESC}[m def f():\n"
LOG += f"{ESC}[31m-    return 1{ESC}[m\n{ESC}[32m+{ESC}[m{ESC}[32m    return 2{ESC}[m\n"
WORST = {
    "mojibake": (scrub.found, f"she said {QUOTE}the release is ready{QUOTE} and left " * 40000),
    "string payload": (scrub.found, f"{ESC}]" + "a" * 2**21),
    "C1 string payload of nbsp": (scrub.found, chr(0x9F) + chr(0xA0) * 2**20),
    "key header run": (scrub.found, "-----BEGIN " + "RSA " * 2**19),
    "doubled ESC before openers": (
        scrub.found,
        "".join(f"{ESC}{each}" + f"{ESC}{ESC}{each}" * 2**17 for each in "P]"),
    ),
    "ESC P back to back": (scrub.found, f"{ESC}P" * 300000),
    "CSI back to back": (scrub.found, f"{ESC}[" * 300000),
    "a color before every letter": (scrub.found, f"{ESC}[1mA" * 2**17),
    "ls --color": (scrub.found, f"{ESC}[01;34msrc{ESC}[0m  {ESC}[01;32mrun.sh{ESC}[0m\n" * 2**14),
    "git log -p --color": (scrub.found, LOG * 5000),
    "doctor's view of escaped colors": (
        lambda data: doctor._scanned(data, decoded=True, own=False)["found"],
        '{"text": "' + "\\u001b[1mA" * 2**16 + '"}\n',
    ),
    "doctor's scan of a JSON array of short lines": (
        lambda data: doctor._scanned(data, decoded=None, own=True)["found"],
        "[" + "[],\n" * 2**17 + "[]]",
    ),
}


@pytest.mark.parametrize(("scan", "text"), WORST.values(), ids=WORST.keys())
def test_a_long_line_of_a_worst_shape_scrubs_in_linear_time_and_bounded_memory(scan, text):
    data = text.encode()
    assert len(data) > 2**19
    tracemalloc.start()
    start = time.process_time()  # the scan's own work, which no other process's load lengthens (#416)
    try:
        assert scan(data) is None
        took, (_, peak) = time.process_time() - start, tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert took < 5
    # Each view is built in one buffer and is no longer than the text: the scrub holds two, doctor one more
    assert peak < 4 * len(data)
