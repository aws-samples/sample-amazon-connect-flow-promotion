# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
connect_template.py - the template contract shared by the exporter, the
importer and ``infra/scripts/promote.py``.

One copy of every rule the three components must agree on: the placeholder
encoding, the template schema version, the S3 / Git naming of a resource and
the content hash used to compare templates. ``infra/scripts/package_lambdas.sh``
copies this file into both Lambda ZIPs and the pipeline stack embeds it next
to ``promote.py``, so a change here reaches every component at once.

Placeholders
    ``${<token>_<key>}`` where ``<key>`` is the resource NAME (or ID for types
    that have no portable name), base64-encoded with ``=``, ``+`` and ``/``
    replaced by ``_eq_``, ``_plus_`` and ``_slash_`` so the placeholder stays
    a valid Terraform / SSM identifier. Templates also carry a decoded
    ``references`` block (``build_references``) so a reviewer can read what a
    template points at without decoding anything.

Schema versions
    1 - templates written before ``schema_version`` existed (field absent).
    2 - adds ``schema_version``, ``status`` (``PUBLISHED`` | ``SAVED``) and
        ``references``. Readers accept every version in
        ``SUPPORTED_SCHEMA_VERSIONS`` and reject newer ones loudly.
"""

import base64
import binascii
import hashlib
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA_VERSION = 2
SUPPORTED_SCHEMA_VERSIONS = (1, 2)

#: Resource type -> folder (Git and S3). Also the dependency-friendly order of promotion.
FOLDERS: Dict[str, str] = {
    "contact_flow_module": "contact-flow-modules",
    "view": "views",
    "contact_flow": "contact-flows",
}
PROMOTABLE_TYPES: Tuple[str, ...] = tuple(FOLDERS)

STATUS_PUBLISHED = "PUBLISHED"
STATUS_SAVED = "SAVED"

_B64_SAFE = (("=", "_eq_"), ("+", "_plus_"), ("/", "_slash_"))
_UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9._\-]")
_ENCODED = r"[A-Za-z0-9_-]+"


class UnsupportedSchemaVersion(ValueError):
    """A template written by a newer exporter than this reader understands."""


# --------------------------------------------------------------------------
# Placeholder encoding
# --------------------------------------------------------------------------
def encode_key(value: str) -> str:
    """Base64-encode ``value`` with the Terraform/SSM-safe alphabet."""
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    for raw, safe in _B64_SAFE:
        encoded = encoded.replace(raw, safe)
    return encoded


def decode_key(encoded: Optional[str]) -> Optional[str]:
    """Inverse of ``encode_key``; tolerates missing padding. None when not valid."""
    if not isinstance(encoded, str) or not encoded:
        return None
    text = encoded
    for raw, safe in _B64_SAFE:
        text = text.replace(safe, raw)
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None


def make_placeholder(token: str, key: str) -> str:
    """``${<token>_<encode_key(key)>}``."""
    return "${" + token + "_" + encode_key(key) + "}"


def placeholder_pattern(tokens: Iterable[str]) -> "re.Pattern[str]":
    """Regex matching ``${<token>_<encoded>}`` for ``tokens``; group 1 = token, group 2 = encoded key.

    Tokens are tried longest first, so ``contact_flow_module`` is never read
    as ``contact_flow`` with a key starting ``module_``.
    """
    ordered = sorted({t for t in tokens if t}, key=len, reverse=True)
    if not ordered:
        raise ValueError("placeholder_pattern needs at least one token")
    alternation = "|".join(re.escape(t) for t in ordered)
    return re.compile(r"\$\{(" + alternation + r")_(" + _ENCODED + r")\}")


#: Placeholders of the three promotable types (what promote.py follows for dependencies).
PROMOTABLE_PLACEHOLDER = placeholder_pattern(PROMOTABLE_TYPES)


def find_placeholders(value: Any, tokens: Iterable[str]) -> List[Tuple[str, str, Optional[str]]]:
    """``[(placeholder, token, decoded_key)]`` for every distinct placeholder in ``value`` (any JSON)."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    found: Dict[str, Tuple[str, str, Optional[str]]] = {}
    for match in placeholder_pattern(tokens).finditer(text):
        found.setdefault(match.group(0), (match.group(0), match.group(1), decode_key(match.group(2))))
    return [found[key] for key in sorted(found)]


def build_references(value: Any, tokens: Iterable[str]) -> Dict[str, Dict[str, Optional[str]]]:
    """``{placeholder: {"type": token, "name": decoded_key}}``, sorted by placeholder.

    Written into every template so Git diffs and approval reviews show WHAT a
    template references (``queue Sales``) instead of base64.
    """
    return {p: {"type": token, "name": name} for p, token, name in find_placeholders(value, tokens)}


# --------------------------------------------------------------------------
# Resource naming
# --------------------------------------------------------------------------
def git_file_name(name: Optional[str]) -> str:
    """Repository file name of a resource: ``/`` -> ``-``, space -> ``_``."""
    return f"{(name or 'unnamed').strip().replace('/', '-').replace(' ', '_')}.json"


def s3_key_stem(name: str) -> str:
    """S3 object stem the exporter writes (``<stem>_<timestamp>.json``): Git rules plus unsafe chars -> ``_``."""
    return _UNSAFE_KEY_CHARS.sub("_", name.strip().replace("/", "-").replace(" ", "_"))


def name_match_key(name_or_stem: Optional[str]) -> str:
    """Case-insensitive key under which a display name, a Git stem and an S3 stem all compare equal."""
    return s3_key_stem(name_or_stem or "").lower()


# --------------------------------------------------------------------------
# Hashing and schema
# --------------------------------------------------------------------------
def canonical_json(value: Any) -> str:
    """Deterministic JSON (sorted keys, no whitespace) for hashing and equality checks."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def document_sha256(document: Any) -> str:
    """SHA-256 of the canonical JSON of a template (what the promotion-order gate compares)."""
    return hashlib.sha256(canonical_json(document).encode("utf-8")).hexdigest()


def schema_version_of(document: Dict[str, Any]) -> int:
    """Schema version of a template (absent = 1); raises ``UnsupportedSchemaVersion`` when unknown."""
    raw = document.get("schema_version", 1) if isinstance(document, dict) else 1
    try:
        version = int(raw)
    except (TypeError, ValueError) as exc:
        raise UnsupportedSchemaVersion(f"schema_version {raw!r} is not an integer") from exc
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        raise UnsupportedSchemaVersion(
            f"schema_version {version} is not supported (this build reads {list(SUPPORTED_SCHEMA_VERSIONS)}); "
            "upgrade the importer / promote.py"
        )
    return version


def is_unpublished(document: Dict[str, Any]) -> bool:
    """True when a template records SAVED (draft) content. Templates without a status are treated as published."""
    return str((document or {}).get("status") or "").upper() == STATUS_SAVED
