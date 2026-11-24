# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
data_table_resolver.py — Contact Flow Exporter

Cached ``ResourceResolvers`` factory and Data Table UUID -> Name map.

Data Tables are referenced from flows and view templates by *bare* UUID (not
ARN), so the generic ARN engine cannot find them. The substitution engine asks
this module for the instance's UUID -> Name map and tokenises any matching
UUID it finds in the relevant parameters.

Resolvers are cached per instance ID because a single flow can reference
resources from several instances, and listing an instance's queues/users/...
more than once per warm container is wasted throttle budget. The cache has a
fixed TTL so resources created between invocations become visible without
waiting for a cold start.

Responsibilities:
  - _get_resource_resolvers  : cached resolver per instance (TTL-bounded)
  - _set_resource_resolvers  : inject a resolver (tests / pre-primed bulk runs)
  - _clear_resolver_cache    : drop every cached resolver
  - _get_data_table_map      : Data Table UUID -> Name (never raises)
  - _is_bare_uuid            : exact-UUID test used by the substitution engine
"""

import logging
import re
import time
from typing import Dict, Optional, Tuple

from resource_resolvers import ResourceResolvers

logger = logging.getLogger(__name__)

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_DEFAULT_TTL_SECONDS = 300

#: instance_id (lower-cased) -> (resolver, created_at epoch seconds)
_RESOLVER_CACHE: Dict[str, Tuple[ResourceResolvers, float]] = {}


def _get_resource_resolvers(instance_id: str) -> ResourceResolvers:
    """Return the cached resolver for ``instance_id``, creating it on first use.

    Instance IDs are compared case-insensitively: CloudTrail and ARNs embedded
    in flow content do not always agree on case, and two resolvers for one
    instance would double the List* traffic. Entries older than the TTL are
    rebuilt so resources created between warm invocations become resolvable.
    """
    key = (instance_id or "").lower()
    cached = _RESOLVER_CACHE.get(key)
    now = time.monotonic()
    if cached is not None and now - cached[1] < _DEFAULT_TTL_SECONDS:
        return cached[0]
    if cached is not None:
        logger.debug("Resolver cache for %s expired; rebuilding", instance_id)
    resolver = ResourceResolvers(instance_id)
    _RESOLVER_CACHE[key] = (resolver, now)
    return resolver


def _set_resource_resolvers(instance_id: str, resolver: ResourceResolvers) -> None:
    """Inject a resolver (tests and pre-primed bulk runs)."""
    _RESOLVER_CACHE[(instance_id or "").lower()] = (resolver, time.monotonic())


def _clear_resolver_cache() -> None:
    """Drop every cached resolver.

    Called at the start of a bulk export so newly created resources in the
    instance are visible; single-resource exports keep the warm cache.
    """
    _RESOLVER_CACHE.clear()


def _get_data_table_map(instance_id: str) -> Dict[str, str]:
    """Return the Data Table UUID -> Name map for ``instance_id``.

    Returns an empty dict (never raises) when the instance has no Data Tables
    or the bundled SDK predates the API; the engine then leaves bare UUIDs to
    the strict-mode check, which is where a missing table is reported loudly.
    """
    try:
        resolver = _get_resource_resolvers(instance_id)
        mapping = resolver.get_map("data_table")
        errors = resolver.load_errors()
        if "data_table" in errors:
            logger.warning(
                "Data Table listing failed for %s (%s); Data Table UUIDs cannot be tokenised",
                instance_id,
                errors["data_table"],
            )
        return mapping
    except Exception as exc:  # noqa: BLE001 - must not break a flow export
        logger.warning("Data Table listing failed for %s: %s", instance_id, exc)
        return {}


def _is_bare_uuid(value: Optional[str]) -> bool:
    """True when ``value`` is exactly a UUID (no ARN, no qualifier)."""
    return bool(value) and bool(_UUID_RE.match(str(value)))
