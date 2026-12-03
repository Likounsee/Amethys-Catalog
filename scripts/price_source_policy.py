"""Explicit allowlist for price sources permitted in the public catalogue."""
from __future__ import annotations

import json
from pathlib import Path


def load_approved_price_sources(path: Path) -> frozenset[str]:
    """Load source IDs with a recorded authorization reference.

    An empty registry is intentional: no provider is authorized for production
    until its redistribution/display terms have been reviewed and recorded.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot load approved price source registry: {error}") from None

    if not isinstance(document, dict) or set(document) != {"schema_version", "sources"}:
        raise ValueError("approved price source registry has an invalid schema")
    if document["schema_version"] != 1 or not isinstance(document["sources"], list):
        raise ValueError("approved price source registry must use schema_version 1")

    approved: set[str] = set()
    for entry in document["sources"]:
        if not isinstance(entry, dict) or set(entry) != {"source", "approval_reference"}:
            raise ValueError(
                "every approved price source must contain exactly source and approval_reference"
            )
        source = entry["source"]
        reference = entry["approval_reference"]
        if (
            not isinstance(source, str)
            or not source.strip()
            or len(source) > 128
            or source != source.strip()
        ):
            raise ValueError("approved price source has an invalid source identifier")
        if (
            not isinstance(reference, str)
            or not reference.strip()
            or len(reference) > 512
        ):
            raise ValueError(f"approved price source {source!r} has no approval reference")
        if source in approved:
            raise ValueError(f"duplicate approved price source: {source}")
        approved.add(source)

    return frozenset(approved)
