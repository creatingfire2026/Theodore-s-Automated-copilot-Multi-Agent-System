"""Pure-Python RFC 8785 JSON Canonicalization Scheme (JCS).

Closes Audit Finding F24: replaces Python's default ``json.dumps(..., sort_keys=True)``
with strict RFC 8785 serialization:
  - Raw UTF-8 output (no unnecessary \\uXXXX escaping of non-ASCII code points)
  - Object keys sorted by UTF-16 code units (not Unicode code points)
  - ECMAScript (ES2015 / ECMA-262 7.1.12.1) IEEE-754 number formatting
  - Fail-closed rejection of NaN, Infinity, -Infinity, and lone UTF-16 surrogates
"""

from __future__ import annotations

import hashlib
import math
from typing import Any

_CONTROL_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def _escape_string(value: str) -> str:
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError(f"Lone UTF-16 surrogate U+{code:04X} is forbidden in RFC 8785")
        if ch in _CONTROL_ESCAPES:
            out.append(_CONTROL_ESCAPES[ch])
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _format_float_es2015(value: float) -> str:
    """Format a finite IEEE-754 float per ECMA-262 Section 7.1.12.1 / RFC 8785 §3.2.2.3."""
    if math.isnan(value) or math.isinf(value):
        raise ValueError("NaN and Infinity are not valid JSON / RFC 8785 numbers")
    if value == 0.0:
        return "0"

    sign = "-" if math.copysign(1.0, value) < 0 else ""
    abs_val = abs(value)

    # Python's repr(float) uses David Gay's shortest round-trip dtoa algorithm,
    # matching the shortest significand required by ES2015 Number::toString.
    raw = repr(abs_val)
    if "e" in raw or "E" in raw:
        mantissa_str, exp_str = raw.lower().split("e")
        exp = int(exp_str)
    else:
        mantissa_str = raw
        exp = 0

    if "." in mantissa_str:
        int_part, frac_part = mantissa_str.split(".")
        digits = (int_part + frac_part).lstrip("0")
        n = len(int_part.lstrip("0")) + exp
        if not int_part.lstrip("0"):
            leading_frac_zeros = len(frac_part) - len(frac_part.lstrip("0"))
            n = -leading_frac_zeros + exp
    else:
        digits = mantissa_str.lstrip("0")
        n = len(digits) + exp

    digits = digits.rstrip("0")
    k = len(digits)

    # ECMA-262 7.1.12.1 steps 6-10
    if k <= n <= 21:
        body = digits + ("0" * (n - k))
    elif 0 < n <= 21:
        body = f"{digits[:n]}.{digits[n:]}"
    elif -6 < n <= 0:
        body = f"0.{'0' * (-n)}{digits}"
    else:
        exp_val = n - 1
        exp_sign = "+" if exp_val >= 0 else "-"
        if k == 1:
            body = f"{digits}e{exp_sign}{abs(exp_val)}"
        else:
            body = f"{digits[0]}.{digits[1:]}e{exp_sign}{abs(exp_val)}"

    return f"{sign}{body}"


def _utf16_sort_key(text: str) -> bytes:
    """RFC 8785 §3.2.3: sort property names by UTF-16 code units."""
    try:
        return text.encode("utf-16-be")
    except UnicodeEncodeError as exc:
        raise ValueError(f"Invalid Unicode key for RFC 8785: {exc}") from exc


def _serialize(obj: Any) -> str:
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, int):
        # Preserve exact integer if within IEEE-754 safe range or arbitrary JSON int;
        # for floats represented as int, ES2015 matches decimal integer for |x| < 1e21.
        if -9007199254740991 <= obj <= 9007199254740991:
            return str(obj)
        return _format_float_es2015(float(obj))
    if isinstance(obj, float):
        return _format_float_es2015(obj)
    if isinstance(obj, str):
        return _escape_string(obj)
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_serialize(item) for item in obj) + "]"
    if isinstance(obj, dict):
        items: list[tuple[bytes, str, Any]] = []
        for key, val in obj.items():
            if not isinstance(key, str):
                raise TypeError(f"JSON object keys must be str, got {type(key).__name__}")
            items.append((_utf16_sort_key(key), key, val))
        items.sort(key=lambda item: item[0])
        parts = [f"{_escape_string(key)}:{_serialize(val)}" for _, key, val in items]
        return "{" + ",".join(parts) + "}"
    raise TypeError(f"Type {type(obj).__name__} is not JSON-serializable under RFC 8785")


def canonicalize(obj: Any) -> str:
    """Return the RFC 8785 canonical JSON string."""
    return _serialize(obj)


def canonicalize_bytes(obj: Any) -> bytes:
    """Return UTF-8 encoded RFC 8785 canonical JSON bytes."""
    return canonicalize(obj).encode("utf-8")


def sha256_canonical(obj: Any) -> str:
    """Return lowercase hex SHA-256 digest over RFC 8785 canonical JSON bytes."""
    return hashlib.sha256(canonicalize_bytes(obj)).hexdigest()
