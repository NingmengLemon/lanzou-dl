"""Solver for the Aliyun ESA ``acw_sc__v2`` JavaScript challenge.

Lanzou serves both its share pages and its download endpoints through Aliyun
ESA.  The first request from an unknown client does not get the page; it gets a
small obfuscated script whose only job is to compute an ``acw_sc__v2`` cookie
and reload.  Without that cookie every subsequent request is answered with the
same script, which is why a plain ``requests.get`` sees nothing useful.

The script performs two steps on a per-response hex string (``arg1``, 40 hex
characters):

1. reorder the characters through a fixed permutation table, and
2. XOR the result, two hex digits at a time, with a fixed 40-character key.

Both constants are properties of the challenge itself and do not vary between
responses; only ``arg1`` is random.  Reproducing the two steps here removes any
need for a JavaScript engine or a headless browser.

If Aliyun ever changes either constant the computed cookie stops working, and
:class:`lanzou_dl.client.ChallengeFailed` is raised instead of silently
returning a challenge page as if it were content.
"""

from __future__ import annotations

import re

COOKIE_NAME = "acw_sc__v2"

#: Fixed permutation applied to ``arg1``.  Values are 1-based positions.
PERMUTATION: tuple[int, ...] = (
    15,
    35,
    29,
    24,
    33,
    16,
    1,
    38,
    10,
    9,
    19,
    31,
    40,
    27,
    22,
    23,
    25,
    13,
    6,
    11,
    39,
    18,
    20,
    8,
    14,
    21,
    32,
    26,
    2,
    30,
    7,
    4,
    17,
    5,
    3,
    28,
    34,
    37,
    12,
    36,
)

#: Fixed key XORed into the permuted ``arg1``.
KEY = "3000176000856006061501533003690027800375"

_ARG1_RE = re.compile(r"arg1\s*=\s*'([0-9A-Fa-f]+)'")


class ChallengeError(ValueError):
    """Raised when a challenge payload cannot be answered."""


def find_arg1(body: str) -> str | None:
    """Return the ``arg1`` value of a challenge page, or ``None`` if absent."""
    match = _ARG1_RE.search(body)
    return match.group(1) if match else None


def looks_like_challenge(body: str) -> bool:
    """Whether *body* is an Aliyun challenge page rather than real content."""
    return COOKIE_NAME in body and find_arg1(body) is not None


def unsbox(arg1: str) -> str:
    """Reorder *arg1* through :data:`PERMUTATION`.

    Mirrors the challenge script: for every source position ``i`` (0-based),
    the character moves to the slot whose table entry equals ``i + 1``.
    """
    if len(arg1) != len(PERMUTATION):
        raise ChallengeError(f"arg1 has {len(arg1)} characters, expected {len(PERMUTATION)}")
    slots = {target: slot for slot, target in enumerate(PERMUTATION)}
    if len(slots) != len(PERMUTATION):
        raise ChallengeError("PERMUTATION is not a bijection over 1..40")
    out = [""] * len(PERMUTATION)
    for position, char in enumerate(arg1):
        out[slots[position + 1]] = char
    return "".join(out)


def solve(arg1: str) -> str:
    """Return the ``acw_sc__v2`` cookie value answering *arg1*."""
    shuffled = unsbox(arg1)
    if len(shuffled) != len(KEY):
        raise ChallengeError(f"permuted arg1 has {len(shuffled)} characters, expected {len(KEY)}")
    return "".join(
        f"{int(shuffled[i : i + 2], 16) ^ int(KEY[i : i + 2], 16):02x}"
        for i in range(0, len(KEY), 2)
    )
