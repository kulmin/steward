"""An entry's current TOTP code, reckoned as RFC 6238 says from the otpauth URI KeePassXC keeps its secret in
(`code`), and the URI `set --field totp` stores (`stored`)."""

from __future__ import annotations

import base64
import hmac
import re
import struct
import urllib.parse

from steward.refusals import Marked, Refusal, Written

TOTP = "totp"  # the field whose value is an entry's current TOTP code, never its secret (#532)


def code(uri: str, at: float) -> str:
    """The TOTP code of the otpauth URI `uri` at the time `at` (RFC 6238): the HOTP value (RFC 4226) of the
    count of whole periods since the epoch, with the URI's digits, period and algorithm."""
    key, digits, period, algorithm = _otp(uri)
    mac = hmac.digest(key, struct.pack(">Q", int(at // period)), algorithm)
    offset = mac[-1] & 0x0F
    return f"{(int.from_bytes(mac[offset : offset + 4]) & 0x7FFFFFFF) % 10**digits:0{digits}d}"


def _otp(uri: str) -> tuple[bytes, int, int, str]:
    """The key, digits, period and algorithm of an `otpauth://totp/` URI, the form KeePassXC keeps an entry's
    TOTP secret in and exports it as, with RFC 6238's defaults: 6 digits, 30 seconds, SHA1. Anything else is
    a ValueError saying why in steward's words, quoting none of it."""
    try:
        url = urllib.parse.urlsplit(uri)
    except ValueError:  # Python's words may quote it
        url = urllib.parse.urlsplit("")
    if url.scheme.lower() != "otpauth" or url.netloc.lower() != TOTP:
        raise ValueError("it is no otpauth://totp/ URI")
    query = dict(urllib.parse.parse_qsl(url.query))
    digits, period = query.get("digits", "6"), query.get("period", "30")
    algorithm = query.get("algorithm", "SHA1").upper()
    secret = _base32(query.get("secret", ""))
    if "encoder" in query:  # KeePassXC's mark of Steam's codes
        raise ValueError("it names an encoder, as Steam's codes do, which RFC 6238 does not")
    if not re.fullmatch(r"[6-9]|10", digits):  # as KeePassXC's setup offers, up to RFC 4226's 31 bits
        raise ValueError("its digits are not 6 to 10")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", period):
        raise ValueError("its period is no whole number of seconds from 1 up")
    if algorithm not in ("SHA1", "SHA256", "SHA512"):
        raise ValueError("its algorithm is not SHA1, SHA256 or SHA512")
    try:
        key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    except ValueError:
        key = b""
    if not key:
        raise ValueError("its secret is no base32 key")
    return key, int(digits), int(period), algorithm.lower()


def _base32(secret: str) -> str:
    """A base32 secret as a site may show it, spaced, in lower case or padded, as RFC 4648 decodes it."""
    return "".join(secret.split()).upper().rstrip("=")


def stored(entry: str, given: str) -> str:
    """The otpauth URI `set --field totp` stores for `given`: the URI itself, or for a bare base32 seed one
    labelled with the entry's title, with RFC 6238's defaults; refused, naming the entry and why, unless it
    holds a TOTP secret (`_otp`)."""
    uri = given
    if not given.lower().startswith("otpauth:"):
        secret = urllib.parse.urlencode({"secret": _base32(given)})
        uri = f"otpauth://{TOTP}/{urllib.parse.quote(entry.rpartition('/')[2])}?{secret}"
    try:
        _otp(uri)
    except ValueError as error:  # its words are steward's
        refused = Marked((f"refused: the value holds no TOTP secret: {error}",))
        raise Refusal(*refused.marked("The entry", Written(entry))) from None
    return uri
