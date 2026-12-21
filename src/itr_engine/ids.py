"""Stable identifiers for evidence, assertions, and economic events."""

import hashlib
from typing import Any

from .canonical import canonical_json_bytes


def _identifier(namespace: str, value: Any) -> str:
    digest = hashlib.sha256(canonical_json_bytes(value)).hexdigest()
    return "%s:%s" % (namespace, digest)


def evidence_id(source_type: str, content_sha256: str) -> str:
    if not source_type:
        raise ValueError("source_type is required")
    if len(content_sha256) != 64:
        raise ValueError("content_sha256 must be a SHA-256 hex digest")
    int(content_sha256, 16)
    return "evidence:%s:%s" % (source_type, content_sha256.lower())


def source_assertion_id(
    evidence_identifier: str,
    locator: str,
    fact_type: str,
) -> str:
    return _identifier(
        "assertion",
        {
            "evidence_id": evidence_identifier,
            "fact_type": fact_type,
            "locator": locator,
        },
    )


def economic_event_id(event_type: str, business_key: Any) -> str:
    if not event_type:
        raise ValueError("event_type is required")
    return _identifier("event:%s" % event_type, business_key)

