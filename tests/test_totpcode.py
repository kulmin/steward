"""TOTP codes (`totpcode`): RFC 6238's, with an otpauth URI's digits, period and algorithm, and a malformed
secret refused in steward's words."""

import base64

import pytest
from secretfixtures import OTP, SEED

from steward import totpcode

KEYS = {  # RFC 6238's test key for each algorithm
    "SHA1": b"12345678901234567890",
    "SHA256": b"12345678901234567890123456789012",
    "SHA512": b"1234567890123456789012345678901234567890123456789012345678901234",
}
RFC_6238 = [  # its Appendix B: the time, then the 8-digit code for each algorithm in KEYS's order
    (59, "94287082", "46119246", "90693936"),
    (1111111109, "07081804", "68084774", "25091201"),
    (1111111111, "14050471", "67062674", "99943326"),
    (1234567890, "89005924", "91819424", "93441116"),
    (2000000000, "69279037", "90698825", "38618901"),
    (20000000000, "65353130", "77737706", "47863826"),
]


@pytest.mark.parametrize(
    "uri, at, code",
    [
        (
            f"otpauth://totp/x?secret={base64.b32encode(KEYS[name]).decode()}&digits=8&algorithm={name}",
            at,
            code,
        )
        for at, *codes in RFC_6238
        for name, code in zip(KEYS, codes, strict=True)
    ]
    + [
        (f"otpauth://totp/x?secret={SEED}", 59, "287082"),
        (f"otpauth://totp/x?secret={SEED}&period=60", 119, "287082"),
        (f"otpauth://totp/x?secret={SEED}&digits=10", 59, "1094287082"),
    ],
    ids=[f"{name} at {at}" for at, *_ in RFC_6238 for name in KEYS]
    + ["defaults", "a period of 60", "10 digits"],
)
def test_totp_codes_are_rfc_6238_s_with_the_uri_s_digits_period_and_algorithm(uri, at, code):
    # RFC 6238's vectors, 8 digits each; then its defaults when the URI names none (6 digits, 30 seconds,
    # SHA1), a period of its own: count 1 at 119 seconds of 60, as at 59 of 30; and 10 digits, the most
    # KeePassXC's setup offers, RFC 4226 Appendix D's whole truncated value for count 1.
    assert totpcode.code(uri, at) == code


@pytest.mark.parametrize(
    "uri, why",
    [
        (f"otpauth://hotp/x?secret={SEED}&counter=0", "it is no otpauth://totp/ URI"),
        (f"https://totp/x?secret={SEED}", "it is no otpauth://totp/ URI"),
        (f"otpauth://[totp/x?secret={SEED}", "it is no otpauth://totp/ URI"),
        (f"{OTP}&encoder=steam", "it names an encoder, as Steam's codes do, which RFC 6238 does not"),
        (f"{OTP}&digits=11", "its digits are not 6 to 10"),
        (f"otpauth://totp/x?secret={SEED}&period=0", "its period is no whole number of seconds from 1 up"),
        (f"{OTP}&algorithm=MD5", "its algorithm is not SHA1, SHA256 or SHA512"),
        ("otpauth://totp/x?secret=0189", "its secret is no base32 key"),
        ("otpauth://totp/x", "its secret is no base32 key"),
    ],
    ids=[
        "HOTP",
        "another scheme",
        "a URI Python cannot split",
        "Steam's",
        "11 digits",
        "a period of 0",
        "MD5",
        "not base32",
        "no secret",
    ],
)
def test_a_malformed_totp_secret_says_why_in_steward_s_words(uri, why):
    # Each reason a URI holds no RFC 6238 secret, in words of steward's alone, which quote none of it, so a
    # refusal can carry them (Python's own for a URI it cannot split would quote it).
    with pytest.raises(ValueError) as raised:
        totpcode.code(uri, 0)
    assert str(raised.value) == why
