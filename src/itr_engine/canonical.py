"""Canonical serialization primitives used by IDs, manifests, and artifacts."""

import dataclasses
import hashlib
import json
import math
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List


CANONICALIZATION_RELEASE = "canonical-json-sorted-decimal-string-v1"


def _normalize(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return _normalize(dataclasses.asdict(value))
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Non-finite decimal values are not canonical")
        return str(value)
    if isinstance(value, Enum):
        return _normalize(value.value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, dict):
        return {str(key): _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [_normalize(item) for item in value]
        return sorted(normalized, key=lambda item: canonical_json_bytes(item))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite floating-point values are not canonical")
        raise TypeError("Floating-point values are forbidden; use Decimal")
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise TypeError("Unsupported canonical value: %s" % type(value).__name__)


def canonical_json_bytes(value: Any) -> bytes:
    """Return stable UTF-8 JSON bytes for a supported value."""
    normalized = _normalize(value)
    text = json.dumps(
        normalized,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return text.encode("utf-8")


def canonical_sha256(value: Any) -> str:
    """Return the SHA-256 hex digest of the canonical representation."""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()
