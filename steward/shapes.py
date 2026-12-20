"""What steward takes from outside, and only once it fits: the JSON value a text holds (`parsed`), whether
a value is of a shape (`fits`) that SQLite can store (`bindable`), and what a file of steward's under
`local/` holds (`stored`)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from steward import safefiles


def parsed(text: str | bytes | None) -> object:
    """The JSON value `text` holds, or None when it holds none steward reads: no text, bytes that are not
    UTF-8 (for which `json.loads` would guess an encoding and pass surrogates), not JSON, or nested deeper
    than the decoder reads (a RecursionError, which is no ValueError). For all text from outside."""
    try:
        return json.loads(text.decode() if isinstance(text, bytes) else text)
    except (TypeError, ValueError, RecursionError):
        return None


def stored(path: Path, shape: object, *, top: Path) -> object:
    """What a file steward writes under `local/` holds, or None when it holds nothing steward can use: the
    file cannot be read (`safefiles.contents`, below `top`), holds no JSON (`parsed`), or holds a value not of
    `shape` (`fits`). A hand or a lane may write there, so a value reaches SQLite, a log line or argv only
    once it fits."""
    try:
        found = parsed(safefiles.contents(path, top=top))
    except OSError:
        return None
    return found if fits(found, shape) else None


# A shape (`fits`): an item of an argv, a str as `Path` is that may also hold a NUL: project.toml can escape
# one into an agent's argument, and `plainspawn.spawn` refuses it before `Popen` meets it.
ARGUMENT = object()


def fits(value: object, shape: object) -> bool:
    """Whether `value` is of `shape`: a type, exactly (a bool is no int), that SQLite can store (`bindable`);
    a range, an int in it; `Path`, a str for a path, which `os.fsencode` takes, so also one that is not UTF-8
    as steward keeps it (surrogate escapes), and which holds no NUL, as no path a writer gives does; ARGUMENT,
    such a str that may hold a NUL; a set of shapes, each of which it is; a dict of the shapes of the keys an
    object may hold, each also None; a list of one shape, every item's; or a tuple of the shapes of a list of
    that length. Any other str may hold a NUL, as an id from the cache or Orca may: a sink that cannot take
    one refuses it there (`orca.call`)."""
    if isinstance(shape, dict):
        return isinstance(value, dict) and all(
            value.get(key) is None or fits(value[key], each) for key, each in shape.items()
        )
    if isinstance(shape, set):
        return all(fits(value, each) for each in shape)
    if isinstance(shape, list):
        return isinstance(value, list) and all(fits(item, shape[0]) for item in value)
    if isinstance(shape, tuple):
        return isinstance(value, list) and len(value) == len(shape) and all(map(fits, value, shape))
    if isinstance(shape, range):
        return type(value) is int and value in shape
    if shape is Path or shape is ARGUMENT:
        if type(value) is not str or (shape is Path and "\0" in value):  # every path call refuses a NUL
            return False
        try:
            os.fsencode(value)
        except UnicodeEncodeError:  # a surrogate that escapes no byte
            return False
        return True
    return type(value) is shape and bindable(value)


def bindable(value: object) -> bool:
    """Whether SQLite can store `value`: not an object or array, an int past 64 bits or a lone surrogate."""
    if isinstance(value, int):
        return -(2**63) <= value < 2**63
    if isinstance(value, str):
        try:
            value.encode()
        except UnicodeEncodeError:
            return False
        return True
    return value is None or isinstance(value, float)
