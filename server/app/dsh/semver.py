"""SemVer versions and npm version ranges, as DSH checks plugin compatibility:
``semver.satisfies(version, range, { includePrerelease: true })``.

Ranges follow node-semver: ``||`` alternatives, space-separated comparators,
``^``, ``~``, x-ranges (``1.x``, ``*``, ``1.2``) and hyphen ranges (``1 - 2.3``).
With includePrerelease, prerelease versions are compared like any other.
"""

import re
from functools import cmp_to_key
from typing import List, Optional, Tuple

Version = Tuple[int, int, int, Tuple[str, ...]]

VERSION = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?$"
)
PARTIAL = re.compile(
    r"^v?(\d+|[xX*])(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?$"
)


def parse(text: str) -> Optional[Version]:
    match = VERSION.match((text or "").strip())
    if not match:
        return None
    major, minor, patch, pre = match.groups()
    return int(major), int(minor), int(patch), tuple(pre.split(".")) if pre else ()


def valid(text: str) -> bool:
    return parse(text) is not None


def is_prerelease(text: str) -> bool:
    version = parse(text)
    return bool(version and version[3])


def _cmp_pre(a: Tuple[str, ...], b: Tuple[str, ...]) -> int:
    if a == b:
        return 0
    if not a:
        return 1  # a release is greater than its prereleases
    if not b:
        return -1
    for x, y in zip(a, b):
        if x == y:
            continue
        xn, yn = x.isdigit(), y.isdigit()
        if xn and yn:
            return -1 if int(x) < int(y) else 1
        if xn != yn:
            return -1 if xn else 1  # numeric identifiers sort first
        return -1 if x < y else 1
    return -1 if len(a) < len(b) else 1


def compare(a: Version, b: Version) -> int:
    if a[:3] != b[:3]:
        return -1 if a[:3] < b[:3] else 1
    return _cmp_pre(a[3], b[3])


def compare_text(a: str, b: str) -> int:
    pa, pb = parse(a), parse(b)
    if pa is None or pb is None:
        return 0
    return compare(pa, pb)


def sort_desc(versions: List[str]) -> List[str]:
    return sorted((v for v in versions if valid(v)), key=cmp_to_key(compare_text), reverse=True)


# ---------------------------------------------------------------------------
# Ranges
# ---------------------------------------------------------------------------

Comparator = Tuple[str, Version]
ZERO_PRE = ("0",)  # "X.Y.Z-0": the lowest prerelease of X.Y.Z  # (op, version), op in <, <=, >, >=, =


def _is_x(part: Optional[str]) -> bool:
    return part is None or part in ("x", "X", "*")


def _partial(text: str):
    match = PARTIAL.match(text)
    if not match:
        raise ValueError(f"invalid version in range: {text}")
    major, minor, patch, pre = match.groups()
    return major, minor, patch, tuple(pre.split(".")) if pre else ()


def _floor(major, minor, patch, pre) -> Version:
    # includePrerelease: the lower bound of a partial version takes in its prereleases ("-0")
    if not pre and (_is_x(minor) or _is_x(patch)):
        pre = ZERO_PRE
    return (
        0 if _is_x(major) else int(major),
        0 if _is_x(minor) else int(minor),
        0 if _is_x(patch) else int(patch),
        pre,
    )


def _x_range(op: str, text: str) -> List[Comparator]:
    major, minor, patch, pre = _partial(text)
    if _is_x(major):
        return [] if op in ("", "=", ">=", "<=") else [("<", (0, 0, 0, ZERO_PRE))]
    lo = _floor(major, minor, patch, pre)
    if not _is_x(minor) and not _is_x(patch):
        return [(op or "=", lo)]
    # Partial version
    if _is_x(minor):
        up: Version = (lo[0] + 1, 0, 0, ZERO_PRE)
    else:
        up = (lo[0], lo[1] + 1, 0, ZERO_PRE)
    if op in ("", "="):
        return [(">=", lo), ("<", up)]
    if op == ">":
        return [(">=", up)]
    if op == ">=":
        return [(">=", lo)]
    if op == "<":
        return [("<", (lo[0], lo[1], lo[2], ZERO_PRE))]
    if op == "<=":
        return [("<", up)]
    raise ValueError(op)


def _caret(text: str) -> List[Comparator]:
    major, minor, patch, pre = _partial(text)
    if _is_x(major):
        return []
    lo = _floor(major, minor, patch, pre)
    if _is_x(minor):
        return [(">=", lo), ("<", (lo[0] + 1, 0, 0, ZERO_PRE))]
    if lo[0] > 0:
        up: Version = (lo[0] + 1, 0, 0, ZERO_PRE)
    elif _is_x(patch) or lo[1] > 0:
        up = (0, lo[1] + 1, 0, ZERO_PRE)
    else:
        up = (0, 0, lo[2] + 1, ZERO_PRE)
    return [(">=", lo), ("<", up)]


def _tilde(text: str) -> List[Comparator]:
    major, minor, patch, pre = _partial(text)
    if _is_x(major):
        return []
    lo = _floor(major, minor, patch, pre)
    if _is_x(minor):
        return [(">=", lo), ("<", (lo[0] + 1, 0, 0, ZERO_PRE))]
    return [(">=", lo), ("<", (lo[0], lo[1] + 1, 0, ZERO_PRE))]


def _hyphen(a: str, b: str) -> List[Comparator]:
    lo = _x_range(">=", a)
    hi_major, hi_minor, hi_patch, hi_pre = _partial(b)
    if _is_x(hi_major):
        hi: List[Comparator] = []
    elif _is_x(hi_minor) or _is_x(hi_patch):
        hi = _x_range("<=", b)
    else:
        hi = [("<=", _floor(hi_major, hi_minor, hi_patch, hi_pre))]
    return lo + hi


COMPARATOR = re.compile(r"^(<=|>=|<|>|=|\^|~>|~)?\s*(.+)$")


def _parse_set(text: str) -> List[Comparator]:
    text = text.strip()
    hyphen = re.match(r"^(\S+)\s+-\s+(\S+)$", text)
    if hyphen:
        return _hyphen(hyphen.group(1), hyphen.group(2))
    # "> = 1.2" style spacing: join an operator with the version after it
    text = re.sub(r"(<=|>=|<|>|=|\^|~>|~)\s+", r"\1", text)
    comparators: List[Comparator] = []
    for token in text.split():
        match = COMPARATOR.match(token)
        if not match:
            raise ValueError(f"invalid comparator: {token}")
        op, version = match.group(1) or "", match.group(2)
        if op == "^":
            comparators += _caret(version)
        elif op in ("~", "~>"):
            comparators += _tilde(version)
        else:
            comparators += _x_range(op, version)
    return comparators


def parse_range(text: str) -> List[List[Comparator]]:
    text = (text or "").strip()
    if text == "":
        raise ValueError("empty range")
    return [_parse_set(part) for part in text.split("||")]


def _test(op: str, version: Version, bound: Version) -> bool:
    c = compare(version, bound)
    return {"<": c < 0, "<=": c <= 0, ">": c > 0, ">=": c >= 0, "=": c == 0}[op]


def satisfies(version: str, range_text: str) -> bool:
    """npm's satisfies with includePrerelease. An invalid or empty range is unmet."""
    parsed = parse(version)
    if parsed is None:
        return False
    try:
        sets = parse_range(range_text)
    except ValueError:
        return False
    return any(all(_test(op, parsed, bound) for op, bound in comparators) for comparators in sets)


def valid_range(range_text: str) -> bool:
    try:
        parse_range(range_text)
        return True
    except ValueError:
        return False
