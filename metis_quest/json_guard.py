"""Strict RFC-8259 JSON intake and canonical serialization (pure stdlib)."""

from __future__ import annotations

import json
import math
from typing import Any, NoReturn

MAX_JSON_DEPTH = 64


class StrictJSONError(ValueError):
    """Raised when JSON fails strict RFC-8259, depth, duplicate-key, or safety checks."""


def _check_nesting_depth(text: str, max_depth: int) -> None:
    """Iterative depth scanner so deeply nested payloads fail before parser recursion."""
    depth = 0
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise StrictJSONError(f"JSON nesting depth exceeds {max_depth}.")
        elif ch in "}]":
            depth = max(0, depth - 1)


def _reject_constant(token: str) -> NoReturn:
    raise StrictJSONError(f"Non-finite JSON constant rejected: {token!r}.")


def _parse_finite_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise StrictJSONError(f"Non-finite or overflow float rejected: {token!r}.")
    return val


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise StrictJSONError(f"Duplicate JSON object key rejected: {key!r}.")
        out[key] = value
    return out


def strict_loads(raw: str | bytes, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """Parse JSON strictly under RFC-8259 with bounded depth and zero dup/NaN/NUL tolerance."""
    if isinstance(raw, bytes):
        if b"\x00" in raw:
            raise StrictJSONError("Embedded NUL byte rejected in JSON input.")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StrictJSONError(f"Invalid UTF-8 in JSON input: {exc}") from exc
    elif isinstance(raw, str):
        if "\x00" in raw:
            raise StrictJSONError("Embedded NUL character rejected in JSON input.")
        text = raw
    else:
        raise StrictJSONError(f"Expected str or bytes for JSON input, got {type(raw).__name__}.")

    if max_depth < 1:
        raise StrictJSONError("max_depth must be >= 1.")

    _check_nesting_depth(text, max_depth)

    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_constant,
            parse_float=_parse_finite_float,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except StrictJSONError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise StrictJSONError(f"Invalid JSON payload: {exc}") from exc

    stack: list[Any] = [parsed]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if "\x00" in cur or any(0xD800 <= ord(c) <= 0xDFFF for c in cur):
                raise StrictJSONError("NUL character or lone UTF-16 surrogate rejected in JSON string.")
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, dict):
            for k, v in cur.items():
                stack.append(k)
                stack.append(v)

    return parsed


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize obj to deterministic ASCII RFC-8259 compact JSON bytes."""
    try:
        rendered = json.dumps(
            obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise StrictJSONError(f"Cannot canonicalize non-RFC-8259 value: {exc}") from exc
    return rendered.encode("ascii")


def canonical_json_text(obj: Any) -> str:
    """Serialize obj to deterministic ASCII RFC-8259 compact JSON text."""
    return canonical_json_bytes(obj).decode("ascii")
