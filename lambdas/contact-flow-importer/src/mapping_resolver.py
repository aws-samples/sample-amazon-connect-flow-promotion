# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Mapping Resolver for Contact Flow Importer

``MappingResolver`` turns an exported, environment-portable document back into
content for the target instance: every ``${<token>_<base64(key)>}`` placeholder
written by the exporter is replaced with the target's real ARN / UUID, in the
exact format each Connect block expects.

Resolution order for every placeholder (first hit wins):

1. **Target-instance live lookup** - Name -> ARN maps built from ``List*``
   (``ResourceLoadersMixin``). The primary path.
2. **Override mappings** - the configured mapping store (``MappingStorageMixin``).
3. **Dummy fallback** - a well-formed, *typed* placeholder value per token
   (one builder per ARN shape, never a generic helper) and a WARNING. Every
   dummy is recorded; ``flow_importer`` decides whether the document may be
   imported with it (``FORCE_IMPORT_WITH_DUMMIES``) or is deferred to the next
   pass of the batch. Dummy UUIDs are deterministic (uuid5) unless
   ``STRICT_NO_RANDOM_SUBSTITUTION=false``.

Per-type output formats differ and matter: modules resolve to a bare
UUID (``:$LATEST`` in ``InvokeFlowModule``), views to an ARN (``:$LATEST`` in
``ShowView`` and view EventHooks, never doubled), Data Tables to a bare
``DataTableId``, everything else to a full ARN.

Beyond placeholders the resolver also repairs what the exporter could not
tokenise: raw *source* ARNs (``_resolve_raw_source_arns`` /
``_repair_block_arns``), raw source module and Data Table UUIDs, and the
``ActionMetadata`` display tree, and swaps environment tokens in display names.

The class is composed from six mixins so one shared cache and one API surface
cover logic split across files::

    class MappingResolver(ResourceLoadersMixin, MappingStorageMixin, MetadataRepairMixin,
                          DataTableResolverMixin, ModuleProcessorMixin, StubBuilderMixin)

Override ARNs are confined to the target: its partition, Region and instance,
and its account or one in ``ALLOWED_OVERRIDE_ACCOUNTS``; anything else is
ignored with a WARNING and the normal unresolved handling applies.

Public interface:
  - resolve_arns                       : (resolved_content, replacements) for one document
  - extract_contact_flow_dependencies  : typed names a document depends on (dependency graph)
  - write_flow_mapping                 : persist source flow ID -> target ARN (``contact_flow_id``)
"""

import copy
import json
import logging
import os
import re
import uuid
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from connect_template import decode_key, encode_key
from data_table_resolver import DataTableResolverMixin
from mapping_storage import MACHINE_FLOW_ID_TOKEN, MappingStorageMixin
from metadata_repair import MetadataRepairMixin
from module_processor import ModuleProcessorMixin
from resource_loaders import ResourceLoadersMixin
from stub_builder import StubBuilderMixin

logger = logging.getLogger(__name__)

# ==========================================================================
# Constants
# ==========================================================================
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_UUID_RE = re.compile(r"^" + _UUID + r"$")
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_]+)\}")
_LATEST = ":$LATEST"
_TRUTHY = ("true", "1", "yes", "on")
#: Unresolved FLOW references use the all-zero UUID: unmistakable in the console
#: and detectable by ``event_handlers._has_dummy_zero_flow_arns``.
_ZERO_UUID = "00000000-0000-0000-0000-000000000000"
_DUMMY_NAMESPACE = uuid.UUID("2d0c6f0e-5b1a-4c1e-8f53-6d9e1a7b4c20")

#: Every token the exporter can emit (exporter ``resource_types.ARN_REGISTRY``).
_TOKENS: Tuple[str, ...] = (
    "lambda",
    "lex_bot_alias",
    "bedrock_agent_alias",
    "bedrock_agent",
    "sns_topic",
    "sqs_queue",
    "kinesis_stream",
    "firehose",
    "s3_bucket",
    "wisdom_knowledge_base",
    "wisdom_assistant",
    "cases_domain",
    "contact_flow_module",
    "contact_flow",
    "queue",
    "routing_profile",
    "user",
    "evaluation_form",
    "hours_of_operation",
    "quick_connect",
    "prompt",
    "security_profile",
    "task_template",
    "data_table",
    "view",
    "aws_view",
    "agent_status",
    "phone_number",
    "integration_association",
)
#: Longest first so ``contact_flow_module_...`` is never split as ``contact_flow``.
_TOKENS_LONGEST_FIRST = tuple(sorted(_TOKENS, key=len, reverse=True))

#: Instance-scoped token -> ARN path segment.
_CONNECT_SEGMENTS: Dict[str, str] = {
    "contact_flow": "contact-flow",
    "contact_flow_module": "flow-module",
    "queue": "queue",
    "routing_profile": "routing-profile",
    "user": "agent",
    "evaluation_form": "evaluation-form",
    "hours_of_operation": "operating-hours",
    "quick_connect": "transfer-destination",
    "prompt": "prompt",
    "security_profile": "security-profile",
    "task_template": "task-template",
    "data_table": "data-table",
    "view": "view",
    "agent_status": "agent-state",
    "phone_number": "phone-number",
    "integration_association": "integration-association",
}
_SEGMENT_TO_TOKEN = {segment: token for token, segment in _CONNECT_SEGMENTS.items()}

#: Instance-scoped tokens with no type-specific resolution rules (name -> ARN).
#: Usernames (``user``), form titles (``evaluation_form``) and the derived
#: ``<IntegrationType>:<arn tail>`` key (``integration_association``) are
#: names for this purpose.
_NAME_KEYED_CONNECT = (
    "queue",
    "hours_of_operation",
    "routing_profile",
    "quick_connect",
    "agent_status",
    "task_template",
    "user",
    "security_profile",
    "evaluation_form",
    "integration_association",
)

#: External services whose key is a resource NAME (portable with an env swap).
_EXTERNAL_BY_NAME = {
    "sns_topic": ("sns", "{name}"),
    "sqs_queue": ("sqs", "{name}"),
    "kinesis_stream": ("kinesis", "stream/{name}"),
    "firehose": ("firehose", "deliverystream/{name}"),
    "s3_bucket": ("s3", "{name}"),
}
#: External services whose key is an account-specific ID (needs an override).
_EXTERNAL_BY_ID = {
    "bedrock_agent_alias": ("bedrock", "agent-alias/{key}"),
    "bedrock_agent": ("bedrock", "agent/{key}"),
    "wisdom_knowledge_base": ("wisdom", "knowledge-base/{key}"),
    "wisdom_assistant": ("wisdom", "assistant/{key}"),
    "cases_domain": ("cases", "domain/{key}"),
}

#: UpdateContactEventHooks child key -> resource type it targets.
#: Default agent UI hooks open a VIEW; every other hook runs a contact flow.
_HOOK_KEY_TO_RTYPE: Dict[str, str] = {
    "DefaultAgentUI": "view",
    "DisconnectAgentUI": "view",
    "OnContactAcw": "contact_flow",
    "OnAgentAcw": "contact_flow",
    "CustomerQueue": "contact_flow",
    "CustomerHold": "contact_flow",
    "CustomerWhisper": "contact_flow",
    "AgentHold": "contact_flow",
    "AgentWhisper": "contact_flow",
    "CustomerRemaining": "contact_flow",
    "PauseContact": "contact_flow",
    "ResumeContact": "contact_flow",
}

#: Raw instance-scoped Connect ARN (optionally qualified).
_RAW_CONNECT_ARN_RE = re.compile(
    r"arn:aws[a-z-]{0,10}:connect:([a-z0-9-]+):(\d{12}):instance/(" + _UUID + r")"
    r"(?:/([a-z-]+)/(" + _UUID + r"))?((?::\$[A-Z]+|:\d+)?)"
)
#: Instance-less phone number ARN.
_RAW_PHONE_ARN_RE = re.compile(r"arn:aws[a-z-]{0,10}:connect:([a-z0-9-]+):(\d{12}):phone-number/(" + _UUID + r")")

#: Action parameters holding a module / view / flow reference.
_FLOW_REF_PARAMS = ("ContactFlowId", "ContactFlowArn", "FlowId")
_DISPLAY_KEYS = ("displayName", "text", "name", "label")
_PROMPT_META_KEYS = ("prompt", "promptName", "audioPrompt", "PromptId")


#: Region prefix -> ARN partition (everything else is ``aws``).
_PARTITION_BY_REGION_PREFIX = (
    ("cn-", "aws-cn"),
    ("us-gov-", "aws-us-gov"),
    ("us-isob-", "aws-iso-b"),
    ("us-iso-", "aws-iso"),
    ("eu-isoe-", "aws-iso-e"),
    ("us-isof-", "aws-iso-f"),
)
_ACCOUNT_ID_RE = re.compile(r"^\d{12}$")


# ==========================================================================
# Module-level helpers (4)
# ==========================================================================
def _b64_decode(encoded: str) -> Optional[str]:
    """Decode the exporter's Terraform/SSM-safe base64; None on failure (never raises)."""
    return decode_key(encoded)


def _b64_encode(value: str) -> str:
    """Encode ``value`` exactly as the exporter does (``=``/``+``/``/`` made safe)."""
    return encode_key(value)


def _env_flag(raw: Optional[str], default: bool) -> bool:
    """Boolean environment flag; unset -> ``default``."""
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUTHY


def _is_uuid(value: Any) -> bool:
    """True when ``value`` is exactly a UUID (no qualifier)."""
    return isinstance(value, str) and bool(_UUID_RE.match(value))


class MappingResolver(
    ResourceLoadersMixin,
    MappingStorageMixin,
    MetadataRepairMixin,
    DataTableResolverMixin,
    ModuleProcessorMixin,
    StubBuilderMixin,
):
    """Placeholder -> target value resolution for one target instance."""

    # ======================================================================
    # Lifecycle and tokens
    # ======================================================================
    def __init__(
        self,
        connect_client: Any,
        target_env: Optional[str] = None,
        source_env: Optional[str] = None,
        region: Optional[str] = None,
        account_id: Optional[str] = None,
        s3_client: Any = None,
        export_bucket: Optional[str] = None,
    ) -> None:
        """Bind to the target instance behind ``connect_client``.

        All caches live on this object, so one resolver per invocation keeps
        List* traffic to one call per resource type no matter how many
        documents the batch contains.

        Args:
            connect_client: ``ConnectClient`` bound to the target instance; its
                boto3 client is reused for every List* call.
            target_env: target environment name (``TARGET_ENV``), used for env
                swaps and for the environment-derived mapping-store defaults.
            source_env: source environment name (``SOURCE_ENV``, default ``dev01``).
            region: target region (defaults to the client's / ``AWS_REGION``).
            account_id: target account; discovered lazily when omitted.
            s3_client: ``S3Client`` used for diagnostics (rejected modules).
            export_bucket: bucket for diagnostics (default ``S3_BUCKET``; none when unset).
        """
        self.connect = connect_client
        self.instance_id = connect_client.instance_id
        self.region = (
            region or getattr(connect_client, "region", None) or os.environ.get("AWS_REGION", "us-east-1")
        )
        self.target_env = (target_env or os.environ.get("TARGET_ENV", "")).strip()
        self.source_env = (source_env or os.environ.get("SOURCE_ENV", "dev01")).strip()
        self._account_id = account_id
        self.s3_client = s3_client
        # No derived fallback name (bucket squatting); without S3_BUCKET the
        # rejected-module diagnostics are only logged, never written.
        self.export_bucket = export_bucket or os.environ.get("S3_BUCKET", "").strip() or None
        self.archive_root = os.environ.get("ARCHIVE_ROOT", "archive").strip("/") or "archive"
        self.strict_no_random = _env_flag(os.environ.get("STRICT_NO_RANDOM_SUBSTITUTION"), True)
        self._maps: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._load_failures: Dict[str, str] = {}
        self._source_module_index: Dict[str, str] = {}
        self._source_names: Dict[Tuple[str, str], str] = {}
        self._stubs: List[Dict[str, Any]] = []
        self._batch_dummies: List[Dict[str, Any]] = []
        self._resolution_cache: Dict[Tuple[str, str, str], Tuple[str, str]] = {}
        self._dummy_seed = ""
        self._init_mapping_storage()
        self._reset_run_state()

    def _reset_run_state(self) -> None:
        """Start a fresh per-document report; caches are kept across documents.

        ``_current_content`` is the document being resolved - name recovery
        searches its metadata tree.
        """
        self._report: Dict[str, Any] = {"dummies": [], "warnings": [], "overrides": [], "live": 0, "derived": 0}
        self._replacements: Dict[str, str] = {}
        self._current_content: Dict[str, Any] = {}
        self._current_name: str = ""

    @staticmethod
    def encode_token(value: str) -> str:
        """Encoded key for ``value`` (inverse of ``decode_token``)."""
        return _b64_encode(value)

    @staticmethod
    def decode_token(encoded: str) -> str:
        """Decoded key; on failure the INPUT is returned unchanged (never raises).

        A hand-edited export may carry a readable key instead of base64;
        returning it unchanged lets name resolution still try it.
        """
        decoded = _b64_decode(encoded)
        if decoded is None:
            logger.debug("Token value %r is not valid base64; using it verbatim", encoded)
            return encoded
        return decoded

    @staticmethod
    def make_placeholder(token: str, key: str) -> str:
        """``${<token>_<base64(key)>}`` - identical to the exporter's encoding."""
        return "${" + token + "_" + _b64_encode(key) + "}"

    @staticmethod
    def _token_for_inner(inner: str) -> Optional[Tuple[str, str]]:
        """Split ``<token>_<encoded>`` into ``(token, encoded)`` using the longest token.

        Matching the longest token first is required, not an optimisation:
        ``contact_flow`` is a prefix of ``contact_flow_module`` and
        ``bedrock_agent`` of ``bedrock_agent_alias``.
        """
        for token in _TOKENS_LONGEST_FIRST:
            if inner.startswith(token + "_") and len(inner) > len(token) + 1:
                return token, inner[len(token) + 1 :]
        return None

    def _parse_placeholder(self, placeholder: str) -> Optional[Tuple[str, str, str]]:
        """``${token_enc}`` -> ``(token, encoded, decoded_key)`` or None for non-placeholders.

        Unknown tokens return None so third-party ``${...}`` strings (Lex slot
        templates, JSONPath snippets in prompts) are left untouched.

        Args:
            placeholder: the full ``${...}`` text (surrounding whitespace allowed).

        Returns:
            ``(token, encoded, decoded)`` or None. ``decoded`` falls back to the
            encoded text when it is not valid base64 (see ``decode_token``).
        """
        match = _PLACEHOLDER_RE.fullmatch(placeholder.strip()) if isinstance(placeholder, str) else None
        if not match:
            return None
        split = self._token_for_inner(match.group(1))
        if split is None:
            return None
        token, encoded = split
        return token, encoded, self.decode_token(encoded)

    def _find_placeholders(self, text: Any) -> List[str]:
        """Distinct known placeholders in ``text`` (any JSON value), in first-seen order.

        Unknown ``${...}`` strings are ignored: prompt text and Lambda input
        legitimately contain template syntax that is not ours.
        """
        haystack = text if isinstance(text, str) else json.dumps(text)
        seen: List[str] = []
        for match in _PLACEHOLDER_RE.finditer(haystack):
            if match.group(0) not in seen and self._token_for_inner(match.group(1)) is not None:
                seen.append(match.group(0))
        return seen

    @staticmethod
    def _known_tokens() -> List[str]:
        """Every token this resolver understands (used for validation messages).

        Mirrors the exporter's ``ARN_REGISTRY`` tokens; a token added there
        must be added here (and given a resolver) in the same change.
        """
        return list(_TOKENS)

    # ======================================================================
    # Environment and names
    # ======================================================================
    def _swap_env_in_name(self, text: str) -> str:
        """Replace the source env token with the target's, preserving case style.

        ``dev01`` -> ``test01``, ``DEV01`` -> ``TEST01``, ``Dev01`` -> ``Test01``.
        Word-ish boundaries prevent ``dev01`` from matching inside ``dev012``.

        Args:
            text: any display string or resource name.

        Returns:
            ``text`` with every standalone source-env token replaced; unchanged
            when either env is unset or both are the same.
        """
        if not isinstance(text, str) or not self.source_env or not self.target_env:
            return text
        if self.source_env.lower() == self.target_env.lower():
            return text
        pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(self.source_env) + r"(?![0-9])", re.IGNORECASE)

        def repl(match: "re.Match[str]") -> str:
            found = match.group(0)
            if found.isupper():
                return self.target_env.upper()
            if found[:1].isupper():
                return self.target_env[:1].upper() + self.target_env[1:]
            return self.target_env

        return pattern.sub(repl, text)

    def _name_candidates(self, name: str) -> List[str]:
        """Target names to try for a source name: as-is, then env-swapped.

        As-is first: most shared resources (queues, prompts) carry no env token
        at all, and an env-swapped variant must never shadow an exact match.
        """
        candidates: List[str] = []
        for candidate in (name, self._swap_env_in_name(name), (name or "").strip()):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        return candidates

    def _target_display_name(self, token: str, key: str, value: Optional[str]) -> Optional[str]:
        """Name the console should show for a resolved reference, or None if unknown.

        For name-keyed tokens this is the TARGET resource's actual name (which
        may differ from the key by env swap or case); for Lambda it is the
        function name; for Data Tables the target table name.

        Args:
            token: placeholder token of the reference.
            key: decoded placeholder key.
            value: the resolved target value, when already known.

        Returns:
            The display name, or None when nothing better than the raw key is known.
        """
        if token == "lambda":
            arn = value or ""
            return arn.split(":function:", 1)[1] if ":function:" in arn else self._swap_env_in_name(key)
        if token == "data_table":
            return self._data_table_display_name_for_uuid(value or "") or self._swap_env_in_name(key)
        if token == "lex_bot_alias":
            entry = self._load_connect_lex_bots().get(key)
            return (entry or {}).get("name") or key
        if token in _EXTERNAL_BY_ID or token == "aws_view":
            return key
        if _is_uuid(key):
            recovered = self._recover_raw_name(token, key)
            return recovered or None
        entry = self._lookup_live(token, key)
        if entry is not None:
            return entry.get("name") or key
        return self._swap_env_in_name(key)

    def _account_and_region(self) -> Tuple[str, str]:
        """``(target_account_id, region)`` - the two segments every rebuilt ARN needs.

        The account is looked up once per invocation (DescribeInstance, then
        STS) and cached; the region is the instance's region.
        """
        return self._get_account_id(), self.region

    # ======================================================================
    # Live lookup (resolution step 1)
    # ======================================================================
    def _map_for(self, token: str) -> Dict[str, Dict[str, Any]]:
        """Name -> {id, arn} map for ``token`` (loaded lazily, cached per invocation)."""
        loaders: Dict[str, Callable[[], Dict[str, Dict[str, Any]]]] = {
            "contact_flow": self._load_connect_flows,
            "contact_flow_module": self._load_connect_modules,
            "queue": self._load_connect_queues,
            "prompt": self._load_connect_prompts,
            "view": self._load_connect_views,
            "lambda": self._load_connect_lambda_functions,
            "hours_of_operation": self._load_connect_hours_of_operation,
            "routing_profile": self._load_connect_routing_profiles,
            "quick_connect": self._load_connect_quick_connects,
            "phone_number": self._load_connect_phone_numbers,
            "agent_status": self._load_connect_agent_statuses,
            "task_template": self._load_connect_task_templates,
            "data_table": self._load_connect_data_tables,
            "lex_bot_alias": self._load_connect_lex_bots,
        }
        loader = loaders.get(token)
        if loader is not None:
            return loader()
        if token in ("user", "security_profile", "evaluation_form", "integration_association"):
            return self._load_extra_map(token)
        return {}

    def _load_extra_map(self, token: str) -> Dict[str, Dict[str, Any]]:
        """Maps for the four tokens without a dedicated loader (rarely referenced by flows).

        Kept here rather than as loaders because their name fields differ
        (``Username``, ``Title``, a derived integration key) and they are only
        needed by the occasional evaluation or agent-transfer block.
        """
        if token in self._maps:
            return self._maps[token]
        iid = self.connect.instance_id
        table: Dict[str, Dict[str, Any]] = {}
        if token == "user":
            for item in self._retry_api_call("list_users", "UserSummaryList", InstanceId=iid):
                if item.get("Username"):
                    table[item["Username"]] = {"id": item.get("Id"), "arn": item.get("Arn")}
        elif token == "security_profile":
            for item in self._retry_api_call("list_security_profiles", "SecurityProfileSummaryList", InstanceId=iid):
                if item.get("Name"):
                    table[item["Name"]] = {"id": item.get("Id"), "arn": item.get("Arn")}
        elif token == "evaluation_form":
            for item in self._retry_api_call("list_evaluation_forms", "EvaluationFormSummaryList", InstanceId=iid):
                if item.get("Title"):
                    table[item["Title"]] = {"id": item.get("EvaluationFormId"), "arn": item.get("EvaluationFormArn")}
        elif token == "integration_association":
            for item in self._retry_api_call(
                "list_integration_associations", "IntegrationAssociationSummaryList", InstanceId=iid
            ):
                arn = item.get("IntegrationArn") or ""
                tail = arn.rsplit("/", 1)[-1] if "/" in arn else arn.rsplit(":", 1)[-1]
                if tail:
                    table[f"{item.get('IntegrationType') or 'UNKNOWN'}:{tail}"] = {
                        "id": item.get("IntegrationAssociationId"),
                        "arn": item.get("IntegrationAssociationArn"),
                    }
        self._maps[token] = table
        return table

    def _lookup_live(self, token: str, name: str) -> Optional[Dict[str, Any]]:
        """Target entry ``{id, arn, name, ...}`` for a source name, or None.

        Tries each env-swap candidate exactly, then case-insensitively. A
        case-insensitive hit that is ambiguous (two target resources differing
        only by case) is refused rather than guessed.

        Args:
            token: resource token whose map is searched.
            name: source resource name.

        Returns:
            A copy of the map entry with ``name`` set to the matched TARGET name,
            or None.
        """
        if not name:
            return None
        table = self._map_for(token)
        if not table:
            return None
        for candidate in self._name_candidates(name):
            entry = table.get(candidate)
            if entry is not None:
                return dict(entry, name=candidate)
        for candidate in self._name_candidates(name):
            matches = [k for k in table if k.lower() == candidate.lower()]
            if len(matches) == 1:
                logger.info("%s %r matched case-insensitively as %r", token, name, matches[0])
                return dict(table[matches[0]], name=matches[0])
            if len(matches) > 1:
                self._ambiguous(token, name, matches)
                return None
        return None

    def _ambiguous(self, token: str, name: str, matches: List[str]) -> None:
        """Record an ambiguous name match; resolution then falls through to overrides.

        Guessing between ``Sales`` and ``SALES`` would route contacts to the
        wrong queue with no error anywhere - refusing is the safe default.
        """
        message = f"{token} {name!r} is ambiguous in target ({sorted(matches)}); not guessed"
        logger.warning(message)
        self._report["warnings"].append(message)

    def register_created_resource(
        self, token: str, name: str, resource_id: Optional[str], arn: Optional[str], flow_type: Optional[str] = None
    ) -> None:
        """Make a resource created in THIS run resolvable without re-listing.

        Called after every stub / create so a later document in the same
        batch (or a later pass) resolves the new resource by name. Flows are
        registered under their type too (``by_type``) so a hold flow and a
        same-named contact flow never shadow each other.
        """
        if not name or not (resource_id or arn):
            return
        table = self._map_for(token)
        if token == "contact_flow":
            variant = {"id": resource_id, "arn": arn, "type": flow_type or "CONTACT_FLOW"}
            entry = table.setdefault(name, dict(variant, by_type={}))
            entry.setdefault("by_type", {})[variant["type"]] = variant
            if variant["type"] == "CONTACT_FLOW" or len(entry["by_type"]) == 1:
                entry.update(variant)
        else:
            table[name] = {"id": resource_id, "arn": arn}
        self._maps[token] = table
        self._resolution_cache = {k: v for k, v in self._resolution_cache.items() if k[0] != token or k[1] != name}
        logger.debug("Registered created %s %s -> %s", token, name, resource_id)

    def invalidate_maps(self, token: Optional[str] = None) -> None:
        """Forget cached maps (all, or one token) - e.g. after a DuplicateResourceException.

        The next lookup re-lists the instance, which is what a
        ``DuplicateResourceException`` (our cache missed a resource another
        process created) requires.
        """
        if token is None:
            self._maps.clear()
        else:
            self._maps.pop(token, None)

    def register_source_resources(self, documents: List[Dict[str, Any]]) -> None:
        """Index ``(token, source UUID) -> name`` for every document in the batch.

        The exporter's S3 payload carries the SOURCE ``resource_id``; with it
        a raw source ARN or UUID anywhere in the batch can be re-pointed at the
        target by name - the most reliable recovery for unsubstituted refs.
        """
        for document in documents:
            source_id = (document.get("source_resource_id") or "").lower()
            if source_id and document.get("resource_name"):
                self._source_names[(document["resource_type"], source_id)] = document["resource_name"]
        self._register_source_modules(documents)
        if self._source_names:
            logger.debug("Indexed %s source resource ID(s) of the batch", len(self._source_names))

    def _source_name_for_id(self, token: str, raw_id: str) -> Optional[str]:
        """Name of a batch resource by its SOURCE UUID, or None.

        The batch index is exact (the exporter recorded the source ID beside
        the name), so it is always consulted before any metadata heuristic.
        """
        return self._source_names.get((token, (raw_id or "").lower()))

    # ======================================================================
    # Overrides (resolution step 2)
    # ======================================================================
    def _resolve_override(self, token: str, key: str) -> Optional[str]:
        """Validated override for ``(token, key)`` (also tried with the env-swapped key).

        Operators record two kinds of override:

        * a target VALUE (ARN / UUID) - validated for shape and used as-is;
        * a target NAME (a resource renamed between environments, e.g.
          ``Sales`` -> ``Sales-Retail``) - looked up live in the target and the
          resolved ARN used. A name that does not exist is reported, not
          silently passed through as an invalid "ARN".

        A value ARN must also belong to the target's partition and Region and
        to the target account or one listed in ``ALLOWED_OVERRIDE_ACCOUNTS``
        (``_override_out_of_scope``): a prod flow must never be pointed at a
        dev Lambda by a copied mapping. A raw source flow UUID is resolved
        from the importer's own records (``contact_flow_id``) first; those and
        UUID-keyed ``contact_flow`` entries are used only while the target
        flow they name still exists.

        Args:
            token: placeholder token (``queue``, ``lambda``, ...).
            key: decoded placeholder key (normally the source resource name).

        Returns:
            The override value, or None when no usable override exists.
        """
        if token == "contact_flow" and _is_uuid(key):
            recorded = self.get_override(MACHINE_FLOW_ID_TOKEN, key)
            if recorded is not None and self._usable_flow_mapping(key, recorded, MACHINE_FLOW_ID_TOKEN):
                self._report["overrides"].append({"token": token, "key": key, "value": recorded, "via": "recorded"})
                logger.info("Recorded flow mapping used for source flow %s -> %s", key, recorded)
                self._trace_resolution(token, key, "recorded-mapping", recorded)
                return recorded
        for candidate in self._name_candidates(key):
            value = self.get_override(token, candidate)
            if value is None:
                continue
            if self._validate_override_value(token, value):
                out_of_scope = self._override_out_of_scope(token, value)
                if out_of_scope:
                    message = f"override for {token} {key!r} ignored: {out_of_scope} ({value!r})"
                    logger.warning(message)
                    self._report["warnings"].append(message)
                    continue
                if token == "contact_flow" and _is_uuid(candidate):
                    if not self._usable_flow_mapping(candidate, value, token):
                        continue
                self._report["overrides"].append({"token": token, "key": key, "value": value})
                logger.info("Override used for %s %r -> %s", token, key, value)
                self._trace_resolution(token, key, "override", value)
                return value
            if token in _NAME_KEYED_CONNECT or token in ("prompt", "view", "contact_flow"):
                entry = self._lookup_live(token, value)
                if entry is not None and entry.get("arn"):
                    self._report["overrides"].append({"token": token, "key": key, "value": entry["arn"], "via": value})
                    logger.info("Override renamed %s %r -> %r (%s)", token, key, value, entry["arn"])
                    self._trace_resolution(token, key, "override-name", entry["arn"])
                    return entry["arn"]
            message = f"override for {token} {key!r} has the wrong shape or names nothing ({value!r}); ignored"
            logger.warning(message)
            self._report["warnings"].append(message)
        return None

    @staticmethod
    def _validate_override_value(token: str, value: str) -> bool:
        """Shape check so a typo in the mapping store cannot produce an invalid flow.

        Modules and Data Tables take a bare UUID (a module override may also be
        a NAME, handled by ``_resolve_module_alias``); everything else must be
        an ARN of the right service.
        """
        if not isinstance(value, str) or not value.strip():
            return False
        if token in ("contact_flow_module", "data_table"):
            return _is_uuid(value.split(":", 1)[0]) or value.startswith("arn:")
        if token == "lambda":
            return value.startswith("arn:") and ":lambda:" in value
        if token in _CONNECT_SEGMENTS or token == "aws_view":
            return value.startswith("arn:") and ":connect:" in value
        if token in _EXTERNAL_BY_NAME:
            return value.startswith("arn:") and f":{_EXTERNAL_BY_NAME[token][0]}:" in value
        if token in _EXTERNAL_BY_ID or token == "lex_bot_alias":
            return value.startswith("arn:")
        return True

    def _target_partition(self) -> str:
        """ARN partition of the target Region (``aws``, ``aws-cn``, ``aws-us-gov``, ...)."""
        for prefix, partition in _PARTITION_BY_REGION_PREFIX:
            if (self.region or "").startswith(prefix):
                return partition
        return "aws"

    def _allowed_override_accounts(self) -> Set[str]:
        """The target account plus ``ALLOWED_OVERRIDE_ACCOUNTS`` (comma separated, read at call time).

        Entries that are not 12-digit account IDs are ignored with a warning:
        a typo must narrow what is allowed, never widen it.
        """
        allowed = {self._get_account_id()}
        for raw in os.environ.get("ALLOWED_OVERRIDE_ACCOUNTS", "").split(","):
            account = raw.strip()
            if not account:
                continue
            if _ACCOUNT_ID_RE.match(account):
                allowed.add(account)
            else:
                logger.warning("ALLOWED_OVERRIDE_ACCOUNTS entry %r is not a 12-digit account ID; ignored", account)
        return allowed

    def _override_out_of_scope(self, token: str, value: str) -> Optional[str]:
        """Why an override value may not be used in this target, or None when it may.

        Only ARNs are checked (a bare module / Data Table UUID or a renamed
        NAME is looked up in the target itself). Partition and Region must be
        the target's (global ARNs such as S3 buckets carry no Region), the
        account must be the target's or allowed by ``ALLOWED_OVERRIDE_ACCOUNTS``
        (AWS-managed views use the account ``aws``), and an instance-scoped
        Connect ARN must name the target instance - Connect cannot reach
        another instance's resources at runtime.
        """
        if not isinstance(value, str) or not value.startswith("arn:"):
            return None
        parts = value.split(":", 5)
        if len(parts) < 6:
            return "not a complete ARN"
        _arn, partition, service, region, account, resource = parts
        if partition != self._target_partition():
            return f"partition {partition} is not the target's {self._target_partition()}"
        if region and region != self.region:
            return f"region {region} is not the target region {self.region}"
        if account == "aws" and token in ("view", "aws_view") and service == "connect":
            return None
        if account and account not in self._allowed_override_accounts():
            return f"account {account} is neither the target account nor in ALLOWED_OVERRIDE_ACCOUNTS"
        if service == "connect" and resource.startswith("instance/"):
            instance = resource.split("/", 2)[1] if resource.count("/") >= 1 else ""
            if instance.lower() != self.instance_id.lower():
                return f"instance {instance} is not the target instance {self.instance_id}"
        return None

    def _usable_flow_mapping(self, source_id: str, value: str, namespace: str) -> bool:
        """True when a UUID-keyed flow mapping still names a live flow of the target instance.

        These records are written by the importer itself and go stale when
        the target flow is deleted or the instance is rebuilt; a stale ARN
        would import a flow that transfers into nothing.
        """
        out_of_scope = self._override_out_of_scope("contact_flow", value) if value.startswith("arn:") else None
        flow_id = value.split("/contact-flow/", 1)[1].split(":", 1)[0] if "/contact-flow/" in value else ""
        live_ids = {
            (variant.get("id") or "").lower()
            for entry in self._load_connect_flows().values()
            for variant in ((entry.get("by_type") or {}).values() or [entry])
        }
        if not out_of_scope and flow_id and flow_id.lower() in live_ids:
            return True
        message = (
            f"{namespace} mapping for source flow {source_id} -> {value!r} is stale "
            f"({out_of_scope or 'no such flow in the target'}); ignored"
        )
        logger.warning(message)
        self._report["warnings"].append(message)
        return False

    # ======================================================================
    # Dummy builders (resolution step 3) - one per ARN shape
    # ======================================================================
    def _dummy_uuid(self) -> str:
        """UUID for a dummy: deterministic per (instance, token, key) unless randomness is allowed.

        Deterministic dummies keep re-runs idempotent (the same unresolved
        reference always produces the same content, so no spurious flow
        versions); ``STRICT_NO_RANDOM_SUBSTITUTION=false`` opts into uuid4.
        """
        if self.strict_no_random:
            return str(uuid.uuid5(_DUMMY_NAMESPACE, f"{self.instance_id}/{self._dummy_seed}"))
        return str(uuid.uuid4())

    def _dummy_instance_prefix(self, region: str, account_id: str) -> str:
        """``arn:aws:connect:{region}:{acct}:instance/{target iid}`` for instance-scoped dummies."""
        return f"arn:aws:connect:{region}:{account_id}:instance/{self.instance_id}"

    def _dummy_lambda_arn(self, decoded: str, region: str, account_id: str) -> str:
        """``arn:aws:lambda:{region}:{acct}:function:{decoded}`` - the token already carries the name.

        Unlike the Connect builders this one keeps the source NAME: the
        dummy then reads as "the function we expected" in the console, which
        makes the missing association obvious to whoever opens the flow.
        """
        return f"arn:aws:lambda:{region}:{account_id}:function:{decoded}"

    def _dummy_prompt_arn(self, region: str, account_id: str) -> str:
        """``.../instance/{iid}/prompt/{uuid}``.

        Connect validates the prompt ARN's shape (and instance) on save, so a
        prompt dummy must be a prompt ARN of the TARGET instance.
        """
        return f"{self._dummy_instance_prefix(region, account_id)}/prompt/{self._dummy_uuid()}"

    def _dummy_queue_arn(self, region: str, account_id: str) -> str:
        """``.../instance/{iid}/queue/{uuid}``.

        Queue ARNs are validated for shape; a queue dummy of the target
        instance keeps the flow saveable while the queue is created.
        """
        return f"{self._dummy_instance_prefix(region, account_id)}/queue/{self._dummy_uuid()}"

    def _dummy_contact_flow_arn(self, region: str, account_id: str) -> str:
        """``.../instance/{iid}/contact-flow/{uuid}``.

        Used for TransferToFlow and flow EventHooks; the validator checks the
        ``contact-flow`` segment, so a module or view ARN would be rejected.
        The ID is the all-zero UUID (random only when
        ``STRICT_NO_RANDOM_SUBSTITUTION=false``): an S3-triggered import that
        sees it falls back to a batch import, which can create the missing flow.
        """
        flow_id = _ZERO_UUID if self.strict_no_random else self._dummy_uuid()
        return f"{self._dummy_instance_prefix(region, account_id)}/contact-flow/{flow_id}"

    def _dummy_module_id(self, region: Optional[str] = None, account_id: Optional[str] = None) -> str:
        """Bare UUID - modules are referenced by ID, never by ARN.

        ``_format_resolved`` adds ``:$LATEST`` for InvokeFlowModule, exactly as
        for a real module ID, so dummy and real output share one code path.
        """
        return self._dummy_uuid()

    def _dummy_view_arn(self, region: str, account_id: str, with_latest: bool = False) -> str:
        """``.../instance/{iid}/view/{uuid}`` (+ ``:$LATEST`` where the block requires it).

        ShowView and view EventHooks require the ``:$LATEST`` qualifier; the
        caller asks for it through ``context["latest"]``.
        """
        arn = f"{self._dummy_instance_prefix(region, account_id)}/view/{self._dummy_uuid()}"
        return arn + _LATEST if with_latest else arn

    def _dummy_data_table_id(self) -> str:
        """Bare DataTableId.

        DataTableId parameters take the bare UUID, never an ARN.
        """
        return self._dummy_uuid()

    def _dummy_lex_bot_alias_arn(self, decoded: str, region: str, account_id: str) -> str:
        """``arn:aws:lex:{region}:{acct}:bot-alias/{BOT}/{ALIAS}`` from the decoded pair when well-formed."""
        parts = [p for p in (decoded or "").split("/") if p]
        if len(parts) == 2:
            return f"arn:aws:lex:{region}:{account_id}:bot-alias/{parts[0]}/{parts[1]}"
        seed = self._dummy_uuid().replace("-", "").upper()
        return f"arn:aws:lex:{region}:{account_id}:bot-alias/{seed[:10]}/{seed[10:20]}"

    def _dummy_connect_resource_arn(self, segment: str, region: str, account_id: str) -> str:
        """Instance-scoped dummy for the remaining Connect types (hours, routing profile, ...).

        Phone numbers are not instance-scoped in their ARN, which is why the
        segment decides the prefix.

        Covers hours of operation, routing profiles, quick connects, users,
        agent statuses, task templates, security profiles, evaluation forms
        and integration associations - all ``instance/{iid}/{segment}/{uuid}``.
        """
        if segment == "phone-number":
            return f"arn:aws:connect:{region}:{account_id}:phone-number/{self._dummy_uuid()}"
        return f"{self._dummy_instance_prefix(region, account_id)}/{segment}/{self._dummy_uuid()}"

    def _dummy_external_arn(self, rtype: str, decoded: str, region: str, account_id: str) -> str:
        """Dummy for external services, in each service's own ARN shape.

        Name-keyed services keep the decoded name (it is already portable);
        ID-keyed services keep the source ID so the dummy still identifies
        which resource needs an override.
        """
        if rtype in _EXTERNAL_BY_NAME:
            service, path = _EXTERNAL_BY_NAME[rtype]
            if service == "s3":
                return f"arn:aws:s3:::{decoded}"
            return f"arn:aws:{service}:{region}:{account_id}:{path.format(name=decoded)}"
        if rtype in _EXTERNAL_BY_ID:
            service, path = _EXTERNAL_BY_ID[rtype]
            key = decoded if decoded else self._dummy_uuid()
            return f"arn:aws:{service}:{region}:{account_id}:{path.format(key=key)}"
        if rtype == "aws_view":
            return f"arn:aws:connect:{region}:aws:view/{decoded}"
        return f"{self._dummy_instance_prefix(region, account_id)}/{rtype.replace('_', '-')}/{self._dummy_uuid()}"

    def _generate_dummy_arn(
        self, rtype: str, enc: str, account_id: str, region: str, context: Optional[Dict[str, Any]] = None
    ) -> str:
        """Dispatcher -> the typed builder for ``rtype``; records the dummy.

        ``enc`` is the ENCODED key (as it appears in the placeholder) so the
        deterministic seed is identical no matter which code path asks.

        Args:
            rtype: token / resource type of the unresolved reference.
            enc: encoded key from the placeholder.
            account_id: target account (for the ARN account segment).
            region: target region.
            context: optional block context; ``latest`` adds ``:$LATEST`` to
                view dummies and ``reason`` is recorded with the dummy.

        Returns:
            The typed dummy value (ARN, or bare UUID for modules/Data Tables).
        """
        decoded = self.decode_token(enc)
        self._dummy_seed = f"{rtype}/{enc}"
        ctx = context or {}
        if rtype == "lambda":
            value = self._dummy_lambda_arn(decoded, region, account_id)
        elif rtype == "prompt":
            value = self._dummy_prompt_arn(region, account_id)
        elif rtype == "queue":
            value = self._dummy_queue_arn(region, account_id)
        elif rtype == "contact_flow":
            value = self._dummy_contact_flow_arn(region, account_id)
        elif rtype == "contact_flow_module":
            value = self._dummy_module_id(region, account_id)
        elif rtype == "view":
            value = self._dummy_view_arn(region, account_id, with_latest=bool(ctx.get("latest")))
        elif rtype == "data_table":
            value = self._dummy_data_table_id()
        elif rtype == "lex_bot_alias":
            value = self._dummy_lex_bot_alias_arn(decoded, region, account_id)
        elif rtype in _CONNECT_SEGMENTS:
            value = self._dummy_connect_resource_arn(_CONNECT_SEGMENTS[rtype], region, account_id)
        else:
            value = self._dummy_external_arn(rtype, decoded, region, account_id)
        self._record_dummy(rtype, decoded, value, ctx.get("reason") or "not found in target or overrides")
        return value

    def _dummy_for_event_hook(
        self,
        hook_key: str,
        enc: str,
        action_meta: Optional[Dict[str, Any]] = None,
        token: Optional[str] = None,
    ) -> str:
        """Dummy for an EventHook child whose target could not be resolved.

        The dummy must have the RIGHT type: a flow ARN under a view hook is
        rejected by the validator even as a placeholder. ``token`` is the type
        already settled by ``_hook_token_for``; without it, typing follows the
        hook-key rules via ``_HOOK_KEY_TO_RTYPE``.
        """
        if token in ("view", "contact_flow"):
            rtype = token
        else:
            rtype = (
                "view"
                if (action_meta or {}).get("useSetEventHook") is True
                else _HOOK_KEY_TO_RTYPE.get(hook_key, "contact_flow")
            )
        account_id, region = self._account_and_region()
        return self._generate_dummy_arn(
            rtype, enc, account_id, region, {"latest": rtype == "view", "reason": f"event hook {hook_key} unresolved"}
        )

    def _record_dummy(self, token: str, key: str, value: str, reason: str) -> None:
        """Record one dummy and log it; ``_emit_dummy_summary`` prints the per-import roll-up.

        Entries are de-duplicated per document but accumulated per batch
        (``dummy_report``), so the final notification lists each missing
        dependency once with every resource that needs it.
        """
        entry = {"token": token, "key": key, "value": value, "reason": reason, "resource": self._current_name}
        if entry not in self._report["dummies"]:
            self._report["dummies"].append(entry)
            self._batch_dummies.append(entry)
        logger.warning("Dummy %s for %s %r in %s (%s)", value, token, key, self._current_name or "document", reason)

    def _emit_dummy_summary(self) -> None:
        """One summary WARNING per import listing every missing dependency.

        Individual dummy lines get lost in a busy log group; this single line
        tells an operator exactly what to create (or map) in the target.
        """
        dummies = self._report["dummies"]
        if not dummies:
            return
        grouped: Dict[str, List[str]] = {}
        for entry in dummies:
            grouped.setdefault(entry["token"], []).append(entry["key"])
        logger.warning(
            "%s: %s unresolved reference(s) replaced by dummies: %s",
            self._current_name or "document",
            len(dummies),
            {token: sorted(set(keys)) for token, keys in grouped.items()},
        )

    def dummy_report(self) -> Dict[str, Any]:
        """Batch-wide dummy roll-up for the final summary / SNS notification.

        Returns:
            ``{"total", "by_token": {token: [keys]}, "resources": [names]}``.
        """
        by_token: Dict[str, Set[str]] = {}
        for entry in self._batch_dummies:
            by_token.setdefault(entry["token"], set()).add(entry["key"])
        return {
            "total": len(self._batch_dummies),
            "by_token": {token: sorted(keys) for token, keys in sorted(by_token.items())},
            "resources": sorted({e["resource"] for e in self._batch_dummies if e.get("resource")}),
        }

    # ======================================================================
    # Per-type resolvers - each returns (value, source) or None
    # ======================================================================
    def _resolve_named_connect(self, token: str, key: str) -> Optional[Tuple[str, str]]:
        """Shared path for instance-scoped, name-keyed Connect resources -> ARN.

        A key that is itself a UUID comes from a non-strict export (the
        exporter could not resolve the name and encoded the raw source UUID):
        it is accepted if the UUID exists in the target (same-instance
        re-import), otherwise its name is recovered and resolved.

        Args:
            token: one of the instance-scoped Connect tokens.
            key: resource name, or a raw source UUID.

        Returns:
            ``(arn, "live")`` or None when the target has no such resource.
        """
        if _is_uuid(key):
            table = self._map_for(token)
            for name, entry in table.items():
                if (entry.get("id") or "").lower() == key.lower():
                    return entry.get("arn") or entry.get("id"), "live"
            recovered = self._recover_raw_name(token, key)
            if not recovered:
                return None
            key = recovered
        entry = self._lookup_live(token, key)
        if entry is not None and (entry.get("arn") or entry.get("id")):
            self._report["live"] += 1
            return entry.get("arn") or entry.get("id"), "live"
        return None

    def _resolve_contact_flow(self, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """Flow name -> full ARN of the flow of the TYPE the referencing block requires.

        Flows created as stubs earlier in this run are in the map via
        ``register_created_resource``, which is what makes cyclic references
        resolvable in phase 2 without another ListContactFlows call. Names are
        unique per type only, so ``_expected_flow_type`` picks the variant
        (a ``CustomerHold`` hook needs the ``CUSTOMER_HOLD`` flow, not a
        same-named ``CONTACT_FLOW``). If only another type exists, it is used
        with a warning - ``_validate_flow_type_refs`` reports it again.
        """
        name = key
        if _is_uuid(key):
            for flow_name, entry in self._load_connect_flows().items():
                if any((v.get("id") or "").lower() == key.lower() for v in (entry.get("by_type") or {}).values()):
                    return entry.get("arn"), "live"
            name = self._source_name_for_id("contact_flow", key) or self._recover_raw_name("contact_flow", key) or ""
            if not name:
                return None
        entry = self._lookup_live("contact_flow", name)
        if entry is None:
            return None
        expected = self._expected_flow_type(ctx)
        variants = entry.get("by_type") or {}
        if expected and expected in variants:
            self._report["live"] += 1
            return variants[expected]["arn"], "live"
        if expected and variants and expected not in variants:
            message = f"flow {name!r} exists only as {sorted(variants)}; block needs {expected}"
            logger.warning(message)
            self._report["warnings"].append(message)
        if entry.get("arn"):
            self._report["live"] += 1
            return entry["arn"], "live"
        return None

    @staticmethod
    def _expected_flow_type(ctx: Dict[str, Any]) -> Optional[str]:
        """ContactFlowType a flow reference must have, from the referencing block / hook.

        Set-hold / set-whisper / set-queue hooks and transfers each accept one
        flow type only; None means "any" (e.g. a flow ARN stored in an attribute).

        Args:
            ctx: block context (``hook_key``, ``action_type``, ``param``).

        Returns:
            Required ContactFlowType, or None when any type is acceptable.
        """
        hook_types = {
            "CustomerQueue": "CUSTOMER_QUEUE",
            "CustomerHold": "CUSTOMER_HOLD",
            "CustomerWhisper": "CUSTOMER_WHISPER",
            "AgentHold": "AGENT_HOLD",
            "AgentWhisper": "AGENT_WHISPER",
        }
        if ctx.get("hook_key") in hook_types:
            return hook_types[ctx["hook_key"]]
        if ctx.get("action_type") == "TransferToFlow":
            return "CONTACT_FLOW"
        if ctx.get("action_type") == "CreateTask" and ctx.get("param") == "ContactFlowId":
            return "CONTACT_FLOW"
        return None

    def _resolve_contact_flow_module(self, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """Module name (or raw source UUID) -> BARE target module UUID.

        Goes through ``_resolve_module_alias`` so a module renamed between
        environments still resolves; raw UUID keys use the module-specific
        name recovery (batch index, ``contactFlowModuleName``, FlowModuleId
        displayName) before the generic one.

        Args:
            key: module name or raw source module UUID.
            ctx: block context (``action_id`` scopes the metadata search).

        Returns:
            ``(bare_uuid, "live")`` or None; ``_format_resolved`` adds ``:$LATEST``.
        """
        name = key
        if _is_uuid(key):
            if key.lower() in {(e.get("id") or "").lower() for e in self._load_connect_modules().values()}:
                return key, "live"
            name = self._find_module_name_for_uuid(self._current_content, key, ctx.get("action_id")) or ""
            if not name:
                return None
        target = self._target_module_id(name)
        if target:
            self._report["live"] += 1
            return target, "live"
        return None

    def _resolve_prompt(self, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """Prompt name -> prompt ARN; raw UUID keys recover the name from metadata first.

        Prompt metadata uses its own shapes (``promptName``, ``audioPrompt``)
        so the prompt-specific finder runs before the generic recovery.
        """
        if _is_uuid(key):
            name = self._find_prompt_name_in_metadata(self._current_content, key, ctx.get("action_id"))
            if name:
                found = self._resolve_named_connect("prompt", name)
                if found:
                    return found
        return self._resolve_named_connect("prompt", key)

    def _resolve_phone_number(self, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """E.164 number -> phone number ARN.

        Numbers are claimed per environment, so the same number rarely exists
        in the target; an override is the normal path for outbound caller ID.
        Formatting differences (spaces, missing ``+``) are normalised.
        """
        found = self._resolve_named_connect("phone_number", key)
        if found:
            return found
        normalised = "+" + re.sub(r"\D", "", key or "") if key and not _is_uuid(key) else None
        if normalised and normalised != key:
            entry = self._map_for("phone_number").get(normalised)
            if entry and entry.get("arn"):
                return entry["arn"], "live"
        return None

    def _resolve_view(self, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """Customer-managed view name -> view ARN (qualifier added by ``_format_resolved``).

        A key carrying a qualifier (``Name:$LATEST`` from a hand-edited file)
        is resolved without it. A name that only exists as an AWS-managed
        view (``standard-form``) is mapped to the shared AWS view ARN: older
        exporters typed every view hook as ``view`` regardless of owner.
        """
        name = key.split(":$", 1)[0] if isinstance(key, str) else key
        found = self._resolve_named_connect("view", name)
        if found:
            return found
        if isinstance(name, str) and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", name or "") and not _is_uuid(name):
            logger.info("View %r not customer-managed in target; using the AWS-managed view ARN", name)
            return self._resolve_aws_view(name, ctx)
        return None

    def _resolve_aws_view(self, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """AWS-managed view -> ``arn:aws:connect:{region}:aws:view/{name}``.

        AWS-managed views share one ARN per region, so this is a deterministic
        rebuild with the target region, not a lookup.

        Args:
            key: AWS-managed view name (e.g. ``standard-form``).
            ctx: block context (unused).

        Returns:
            ``(arn, "derived")`` or None for an empty key.
        """
        if not key:
            return None
        self._report["derived"] += 1
        return f"arn:aws:connect:{self.region}:aws:view/{key}", "derived"

    def _resolve_data_table_token(self, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """Data Table name -> target ``DataTableId`` (or ARN when the parameter wants an ARN).

        ``DataTableId`` parameters take the bare UUID; only parameters whose
        name ends in ``Arn`` get the table ARN. A raw source UUID key goes
        through the Data Table source map from metadata.

        Args:
            key: Data Table name, or raw source DataTableId.
            ctx: block context; ``param`` decides UUID vs ARN output.

        Returns:
            ``(value, source)`` - source may be ``dummy`` (already recorded).
        """
        name = key
        if _is_uuid(key):
            source_map = self._build_source_uuid_to_name(self._current_content)
            name = source_map.get(key.lower()) or self._recover_raw_name("data_table", key) or ""
            if not name:
                return None
        value, source = self._resolve_data_table(name)
        if source == "dummy":
            return value, "dummy"
        if str(ctx.get("param") or "").lower().endswith("arn"):
            entry = self._load_connect_data_tables().get(name) or {}
            return entry.get("arn") or value, source
        return value, source

    def _resolve_lambda(self, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """Function name (``name[:qualifier]``) -> ARN of the function associated with the target.

        The env token is swapped (``dev01-ivr-lookup`` -> ``test01-ivr-lookup``)
        and the qualifier kept. When the function exists but is not
        associated with the instance the ARN is still derived - Connect
        rejects the invoke at runtime, so a WARNING says exactly that.

        Args:
            key: ``function-name`` or ``function-name:qualifier``.
            ctx: block context (unused; kept for the resolver signature).

        Returns:
            ``(function_arn, "live")`` or None when no associated function matches.
        """
        functions = self._load_connect_lambda_functions()
        name, _, qualifier = key.partition(":")
        for candidate in self._name_candidates(name):
            qualified = f"{candidate}:{qualifier}" if qualifier else candidate
            entry = functions.get(qualified) or functions.get(candidate)
            if entry is not None:
                arn = entry["arn"]
                if qualifier and not arn.endswith(":" + qualifier):
                    arn = arn.split(":function:", 1)[0] + ":function:" + qualified
                self._report["live"] += 1
                return arn, "live"
        return None

    def _resolve_lex_bot_alias(self, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """``BOT_ID/ALIAS_ID`` -> Lex V2 alias ARN associated with the target.

        Bot and alias IDs are minted per account, so outside a shared account
        an override is the normal path; the live check covers same-account
        promotions where the alias is already associated.
        """
        entry = self._load_connect_lex_bots().get(key)
        if entry is not None:
            self._report["live"] += 1
            return entry["arn"], "live"
        return None

    def _resolve_external_by_name(self, token: str, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """SNS / SQS / Kinesis / Firehose / S3: rebuild the ARN in the target account.

        These keys are resource NAMES that IaC keeps consistent per
        environment, so the env token is swapped and the ARN rebuilt with the
        target account and region - a deterministic derivation, not a dummy.

        Args:
            token: one of the name-keyed external tokens.
            key: the source resource name.
            ctx: block context (unused).

        Returns:
            ``(arn, "derived")`` or None for an unknown token / empty key.
        """
        if token not in _EXTERNAL_BY_NAME or not key:
            return None
        service, path = _EXTERNAL_BY_NAME[token]
        name = self._swap_env_in_name(key)
        self._report["derived"] += 1
        if service == "s3":
            return f"arn:aws:s3:::{name}", "derived"
        account_id, region = self._account_and_region()
        return f"arn:aws:{service}:{region}:{account_id}:{path.format(name=name)}", "derived"

    def _resolve_external_by_id(self, token: str, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """Bedrock / Wisdom (Q) / Cases: account-specific IDs - override only.

        An ID from another account cannot be "translated"; without an
        override these fall through to a recorded dummy so the gap is visible
        instead of silently pointing at a non-existent resource.

        Args:
            token: one of the ID-keyed external tokens.
            key: the source ID.
            ctx: block context (unused).

        Returns:
            Always None - resolution continues with overrides.
        """
        return None

    def _resolver_for(self, token: str) -> Callable[[str, Dict[str, Any]], Optional[Tuple[str, str]]]:
        """Per-token resolver function (resolution step 1)."""
        table: Dict[str, Callable[[str, Dict[str, Any]], Optional[Tuple[str, str]]]] = {
            "contact_flow": self._resolve_contact_flow,
            "contact_flow_module": self._resolve_contact_flow_module,
            "prompt": self._resolve_prompt,
            "phone_number": self._resolve_phone_number,
            "view": self._resolve_view,
            "aws_view": self._resolve_aws_view,
            "data_table": self._resolve_data_table_token,
            "lambda": self._resolve_lambda,
            "lex_bot_alias": self._resolve_lex_bot_alias,
        }
        if token in table:
            return table[token]
        if token in _NAME_KEYED_CONNECT:
            # Queue, hours, routing profile, quick connect, agent status, task
            # template, user, security profile, evaluation form, integration
            # association: plain name -> ARN through the shared path.
            return lambda key, ctx: self._resolve_named_connect(token, key)
        if token in _EXTERNAL_BY_NAME:
            return lambda key, ctx: self._resolve_external_by_name(token, key, ctx)
        return lambda key, ctx: self._resolve_external_by_id(token, key, ctx)

    def _resolve_placeholder(self, token: str, key: str, ctx: Optional[Dict[str, Any]] = None) -> str:
        """Main resolve path: live -> override -> typed dummy, then the per-type output format.

        EventHook children are re-typed here from their hook key
        (``_classify_event_hook``): a view hook tokenised as ``contact_flow``
        by an older exporter would otherwise resolve to a flow ARN that the
        validator rejects.

        Args:
            token: placeholder token.
            key: decoded key (resource name, or a raw UUID from a non-strict export).
            ctx: block context - ``action_type``, ``param``, ``hook_key``,
                ``action_meta``, ``latest`` - which selects the output format.

        Returns:
            The value to substitute. Never raises: an unresolvable reference
            yields a typed dummy that is recorded in ``report()["dummies"]``.
        """
        context = dict(ctx or {})
        if context.get("hook_key") and token in ("view", "contact_flow"):
            hook_type = self._hook_token_for(token, key, context)
            if hook_type != token:
                logger.info("EventHook %s: placeholder type %s re-typed as %s", context["hook_key"], token, hook_type)
                token = hook_type
            context["latest"] = token == "view"
        found = self._cached_resolution(token, key, context)
        if found is not None:
            self._trace_resolution(token, key, "cache", found[0])
        else:
            found = self._resolver_for(token)(key, context)
            if found is not None:
                self._trace_resolution(token, key, found[1], found[0])
            else:
                override = self._resolve_override(token, key)
                if override is not None:
                    found = (override, "override")
            if found is not None and found[1] != "dummy":
                self._store_resolution(token, key, context, found)
        if found is None or found[1] == "dummy":
            if found is None:
                account_id, region = self._account_and_region()
                context.setdefault("reason", self._remediation_hint(token, key))
                if context.get("hook_key"):
                    value = self._dummy_for_event_hook(
                        context["hook_key"], _b64_encode(key), context.get("action_meta"), token
                    )
                else:
                    value = self._generate_dummy_arn(token, _b64_encode(key), account_id, region, context)
            else:
                value = found[0]
            self._trace_resolution(token, key, "dummy", value)
            return self._format_resolved(token, value, context)
        return self._format_resolved(token, found[0], context)

    def _trace_resolution(self, token: str, key: str, step: str, value: Any) -> None:
        """DEBUG trace of which resolution step produced a value (live / override / dummy / cache).

        With ``LOG_LEVEL=DEBUG`` the trace answers the usual operator question
        "why did this reference resolve to THAT?" without re-running the import.
        Counts per step are kept in the report for the per-document roll-up.
        """
        steps = self._report.setdefault("steps", {})
        steps[step] = steps.get(step, 0) + 1
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("resolve %s %r via %s -> %s", token, key, step, value)

    def _cached_resolution(self, token: str, key: str, ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        """Previously resolved ``(value, source)`` for ``(token, key, expected type)``.

        A batch of 100 flows references the same few queues and modules over
        and over; caching the *unformatted* value keeps lookups O(1) and makes
        every document resolve a name to the same target. The expected flow
        type is part of the key because one name can resolve to several flows.

        Args:
            token: placeholder token.
            key: decoded key.
            ctx: block context (only the expected flow type is used).

        Returns:
            Cached ``(value, source)`` or None.
        """
        return self._resolution_cache.get((token, key, self._expected_flow_type(ctx) or ""))

    def _store_resolution(self, token: str, key: str, ctx: Dict[str, Any], found: Tuple[str, str]) -> None:
        """Cache a live / override / derived resolution (dummies are never cached).

        Dummies are deliberately not cached: a later pass of the batch may
        have created the missing resource, and must then resolve it live.
        """
        self._resolution_cache[(token, key, self._expected_flow_type(ctx) or "")] = found

    def _remediation_hint(self, token: str, key: str) -> str:
        """Operator-facing hint for an unresolved reference: what to create or map.

        The hint names the store location for the configured
        ``MAPPING_STORAGE`` so the fix is copy-pasteable from the log line.
        """
        if self.mapping_storage == "parameter_store":
            where = f"SSM {self._ssm_parameter_path(token, key)}"
        elif self.mapping_storage == "dynamodb":
            where = f"DynamoDB {self.mapping_table_name} (env={self.target_env}, mapping_id={token}/{key})"
        elif self.mapping_storage == "s3":
            where = f"s3://{self.mapping_s3_bucket}/{self.mapping_s3_key} [{token}][{key}]"
        else:
            table = self.mapping_data_table_name or "<CONNECT_DATA_TABLE_NAME unset>"
            where = f"Data Table {table} (token={token}, key={key})"
        if token in _EXTERNAL_BY_ID or token == "lex_bot_alias":
            action = f"account-specific ID - add an override in {where}"
        elif token == "lambda":
            action = (
                f"associate function {self._swap_env_in_name(key)!r} with instance {self.instance_id} "
                f"or map it in {where}"
            )
        elif token in ("contact_flow", "contact_flow_module", "view"):
            action = f"include {token} {key!r} in the batch, create it in the target, or map it in {where}"
        elif token == "data_table":
            action = f"create Data Table {key!r} in the target or map it in {where}"
        else:
            action = f"create {token} {self._swap_env_in_name(key)!r} in the target or map it in {where}"
        if self._load_failures:
            action += f" (listing failed for {sorted(self._load_failures)} - check connect:List* permissions)"
        return action

    def _format_resolved(self, token: str, value: str, ctx: Dict[str, Any]) -> str:
        """Apply the per-type target format.

        * module -> bare UUID; ``<uuid>:$LATEST`` inside ``InvokeFlowModule``;
        * view -> ARN; ``:$LATEST`` for ``ShowView`` and view EventHooks;
        * data_table -> bare DataTableId (unless the parameter is an ARN);
        * everything else -> full ARN, untouched.

        Args:
            token: placeholder token.
            value: resolved (unformatted) value.
            ctx: block context (``action_type``, ``param``, ``latest``).

        Returns:
            The value in the format the block expects.
        """
        if not isinstance(value, str):
            return value
        if token == "contact_flow_module":
            bare = value.rsplit("/", 1)[-1] if value.startswith("arn:") else value
            bare = bare.split(":", 1)[0]
            if ctx.get("action_type") == "InvokeFlowModule" or ctx.get("latest"):
                return self._module_latest_ref(bare)
            return bare
        if token == "view":
            base = value[: -len(_LATEST)] if value.endswith(_LATEST) else value
            if ctx.get("action_type") == "ShowView" or ctx.get("latest"):
                return self._append_latest(base)
            return base
        if token == "data_table":
            wants_arn = str(ctx.get("param") or "").lower().endswith("arn")
            if not wants_arn:
                return value.rsplit("/", 1)[-1] if value.startswith("arn:") else value
            if _is_uuid(value):
                # A cached bare DataTableId reused for a parameter that takes the table ARN.
                for entry in self._load_connect_data_tables().values():
                    if (entry.get("id") or "").lower() == value.lower() and entry.get("arn"):
                        return entry["arn"]
                return f"{self._get_instance_arn()}/data-table/{value}"
        return value

    @staticmethod
    def _append_latest(value: str) -> str:
        """Append ``:$LATEST`` exactly once.

        Used for view ARNs only; modules use ``_module_latest_ref`` because a
        module reference must also lose any ARN prefix and numeric version.
        """
        return value if value.endswith(_LATEST) else value + _LATEST

    def _record_replacement(self, placeholder: str, value: str) -> None:
        """Remember ``placeholder -> value`` for the caller and the metadata pass.

        The first value wins: metadata must show the same target as the
        action, even if a later context would format it differently.
        """
        self._replacements.setdefault(placeholder, value)

    # ======================================================================
    # Text / tree resolution and per-block handlers
    # ======================================================================
    def _resolve_text(self, text: str, ctx: Optional[Dict[str, Any]] = None) -> str:
        """Replace every known placeholder inside one string.

        Placeholders may be embedded (``"Hello ${...}"`` in a Lambda input or a
        view template) or followed by a source qualifier (``${view_..}:$LATEST``)
        - the qualifier is kept and never doubled.

        Args:
            text: string that may contain placeholders.
            ctx: block context passed to every placeholder in the string.

        Returns:
            The string with every known placeholder substituted.
        """
        if not isinstance(text, str) or "${" not in text:
            return text
        context = ctx or {}

        def repl(match: "re.Match[str]") -> str:
            placeholder = match.group(0)
            parsed = self._parse_placeholder(placeholder)
            if parsed is None:
                return placeholder
            token, _, key = parsed
            if placeholder in self._replacements and not context.get("fresh"):
                value = self._format_resolved(token, self._replacements[placeholder], context)
            else:
                value = self._resolve_placeholder(token, key, context)
                self._record_replacement(placeholder, value)
            return value

        resolved = _PLACEHOLDER_RE.sub(repl, text)
        return resolved.replace(_LATEST + _LATEST, _LATEST)

    def _resolve_tree(self, node: Any, ctx: Optional[Dict[str, Any]] = None, key: Optional[str] = None) -> Any:
        """Resolve placeholders in every string of a JSON tree (dict keys untouched).

        The parameter name travels in the context so per-type formats that
        depend on it (``DataTableArn`` vs ``DataTableId``) are applied.
        """
        context = dict(ctx or {})
        if key is not None:
            context["param"] = key
        if isinstance(node, str):
            return self._resolve_text(node, context)
        if isinstance(node, list):
            return [self._resolve_tree(item, context, key) for item in node]
        if isinstance(node, dict):
            return {k: self._resolve_tree(v, context, k) for k, v in node.items()}
        return node

    def _hook_token_for(self, token: str, key: str, context: Dict[str, Any]) -> str:
        """Final type (``view`` / ``contact_flow``) of one EventHook child.

        The hook key alone is a weak signal: ``DisconnectAgentUI`` is a view
        hook in most flows but holds a CONTACT FLOW ARN in some (for example
        the AWS sample "after contact work" flow). The exporter derives the
        token from the real ARN, so it is trusted over the key unless there
        is evidence for a view:

        1. ``ActionMetadata.useSetEventHook == true`` -> view;
        2. a customer-managed view with that name exists in the target -> view;
        3. a contact flow with that name exists in the target -> keep flow;
        4. the name looks like an AWS-managed view (``standard-form``) -> view
           (an older exporter tokenised those as ``contact_flow``);
        5. otherwise keep the exported token.

        A ``view`` token under a flow-only hook key (``OnContactAcw``) is still
        re-typed to ``contact_flow`` from the key, as before.

        Args:
            token: token found in the export (``view`` or ``contact_flow``).
            key: decoded placeholder key (resource name).
            context: block context incl. ``hook_key`` and ``action_meta``.

        Returns:
            ``"view"`` or ``"contact_flow"``.
        """
        hook_type = self._classify_event_hook(context["hook_key"], context.get("action_meta"))
        if hook_type == token or not (token == "contact_flow" and hook_type == "view"):
            return hook_type
        meta = context.get("action_meta")
        if isinstance(meta, dict) and meta.get("useSetEventHook") is True:
            return "view"
        name = key.split(":$", 1)[0] if isinstance(key, str) else key
        if self._resolve_named_connect("view", name):
            return "view"
        if self._resolver_for("contact_flow")(key, context) is not None:
            return "contact_flow"
        if isinstance(name, str) and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", name) and not _is_uuid(name):
            return "view"
        return "contact_flow"

    def _classify_event_hook(self, hook_key: str, action_meta: Optional[Dict[str, Any]] = None) -> str:
        """View vs contact flow for one ``UpdateContactEventHooks`` child.

        1. ``ActionMetadata.useSetEventHook == true`` -> view;
        2. hook key ``DefaultAgentUI`` / ``DisconnectAgentUI`` -> view;
        3. anything else (``OnContactAcw``, ``CustomerQueue``, ...) -> contact flow.
        Unknown hook keys default to contact flow - new hooks Connect adds
        have so far all been flow hooks.

        Args:
            hook_key: the ``EventHooks`` child key.
            action_meta: the action's ActionMetadata entry, if any.

        Returns:
            ``"view"`` or ``"contact_flow"``.
        """
        if isinstance(action_meta, dict) and action_meta.get("useSetEventHook") is True:
            return "view"
        return _HOOK_KEY_TO_RTYPE.get(hook_key, "contact_flow")

    def _resolve_actions(self, content: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
        """Resolve every action with its block-specific handler.

        Returns ``{action_id: {parameter: target display name}}`` for the
        metadata pass, which uses it to fix ``parameters.<P>.displayName``.

        Args:
            content: document content; ``Actions`` are modified in place.

        Returns:
            Per-action parameter display names for ``_repair_block_refs_from_metadata``.
        """
        labels: Dict[str, Dict[str, str]] = {}
        action_meta_all = (
            ((content.get("Metadata") or {}).get("ActionMetadata") or {}) if isinstance(content, dict) else {}
        )
        for index, action in enumerate(content.get("Actions") or []):
            if not isinstance(action, dict):
                continue
            action_id = action.get("Identifier") or f"#{index}"
            before = copy.deepcopy(action.get("Parameters"))
            ctx = {
                "action_type": action.get("Type"),
                "action_id": action_id,
                "action_meta": action_meta_all.get(action_id) if isinstance(action_meta_all, dict) else None,
                "where": "actions",
            }
            handler = self._block_handler_for(action.get("Type") or "")
            handler(action, ctx)
            self._repair_block_arns(action, ctx)
            names = self._param_display_names(action, before)
            if names:
                labels[action_id] = names
        return labels

    def _block_handler_for(self, action_type: str) -> Callable[[Dict[str, Any], Dict[str, Any]], None]:
        """Handler for one block type; everything without special rules is generic."""
        return {
            "InvokeFlowModule": self._resolve_invoke_module_block,
            "ShowView": self._resolve_show_view_block,
            "UpdateContactEventHooks": self._resolve_event_hooks_block,
            "TransferToFlow": self._resolve_transfer_to_flow_block,
            "InvokeLambdaFunction": self._resolve_lambda_block,
            "ConnectParticipantWithLexBot": self._resolve_lex_block,
            "MessageParticipant": self._resolve_prompt_block,
            "GetParticipantInput": self._resolve_prompt_block,
            "MessageParticipantIteratively": self._resolve_prompt_block,
            "UpdateContactTargetQueue": self._resolve_queue_block,
            "TransferContactToQueue": self._resolve_queue_block,
            "CheckHoursOfOperation": self._resolve_hours_block,
            "UpdateContactAttributes": self._resolve_set_attributes_block,
            "UpdateFlowAttributes": self._resolve_set_attributes_block,
        }.get(action_type, self._resolve_generic_block)

    def _resolve_generic_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """Resolve placeholders in Parameters (and Transitions conditions) with the default formats.

        ``Transitions.Conditions[].Condition.Operands`` can compare against a
        queue or flow ARN (e.g. "is the current queue X"), so Transitions are
        resolved too; ``NextAction`` identifiers never contain placeholders
        and pass through unchanged.
        """
        if "Parameters" in action:
            action["Parameters"] = self._resolve_tree(action["Parameters"], ctx)
        if isinstance(action.get("Transitions"), dict):
            action["Transitions"] = self._resolve_tree(action["Transitions"], ctx)

    def _resolve_invoke_module_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """``InvokeFlowModule``: ``FlowModuleId`` -> ``<target uuid>:$LATEST``.

        Other parameters (module inputs) can hold any placeholder type and are
        resolved generically. A FlowModuleId that is still a raw ARN / UUID is
        left for ``_swap_module_uuids``.
        """
        params = action.get("Parameters")
        if not isinstance(params, dict):
            return
        module_ref = params.get("FlowModuleId")
        rest = {k: v for k, v in params.items() if k != "FlowModuleId"}
        resolved = self._resolve_tree(rest, ctx)
        if isinstance(module_ref, str) and "${" in module_ref:
            module_ctx = dict(ctx, action_type="InvokeFlowModule", latest=True, param="FlowModuleId")
            resolved["FlowModuleId"] = self._resolve_text(module_ref, module_ctx)
        elif module_ref is not None:
            resolved["FlowModuleId"] = module_ref
        action["Parameters"] = {k: resolved[k] for k in params}

    def _resolve_show_view_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """``ShowView``: ``ViewResource.Id`` -> ``<view arn>:$LATEST`` (never doubled).

        The view's ``InvocationTimeLimitSeconds`` / ``ViewData`` parameters are
        resolved generically - ViewData often carries queue or Data Table refs.
        """
        params = action.get("Parameters")
        if not isinstance(params, dict):
            return
        view_ctx = dict(ctx, action_type="ShowView", latest=True)
        resource = params.get("ViewResource")
        if isinstance(resource, dict) and isinstance(resource.get("Id"), str):
            resource["Id"] = self._resolve_text(resource["Id"], dict(view_ctx, param="Id"))
            if resource["Id"].startswith("arn:") and ":view/" in resource["Id"]:
                resource["Id"] = self._append_latest(resource["Id"].replace(_LATEST + _LATEST, _LATEST))
        for key, value in list(params.items()):
            if key != "ViewResource":
                params[key] = self._resolve_tree(value, ctx, key)

    def _resolve_event_hooks_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """``UpdateContactEventHooks``: type each child by its hook key.

        View children get ``:$LATEST``; flow children a full flow ARN. An
        unresolvable child becomes a dummy of the correct type.

        Args:
            action: the ``UpdateContactEventHooks`` action (modified in place).
            ctx: block context incl. ``action_meta`` for the ``useSetEventHook`` rule.
        """
        params = action.get("Parameters")
        hooks = params.get("EventHooks") if isinstance(params, dict) else None
        if not isinstance(hooks, dict):
            self._resolve_generic_block(action, ctx)
            return
        for hook_key, value in list(hooks.items()):
            if not isinstance(value, str):
                continue
            hook_ctx = dict(ctx, hook_key=hook_key, param=hook_key)
            rtype = self._classify_event_hook(hook_key, ctx.get("action_meta"))
            hook_ctx["latest"] = rtype == "view"
            resolved = self._resolve_text(value, hook_ctx)
            if rtype == "view" and resolved.startswith("arn:") and ":view/" in resolved:
                resolved = self._append_latest(resolved)
            hooks[hook_key] = resolved
        for key, value in list(params.items()):
            if key != "EventHooks":
                params[key] = self._resolve_tree(value, ctx, key)

    def _resolve_transfer_to_flow_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """``TransferToFlow``: ``ContactFlowId`` takes the full ARN of a ``CONTACT_FLOW``-type flow.

        A target flow that does not exist yet resolves through its stub (phase
        1), which is the main reason the stub phase exists. A transfer to the
        flow itself is legal (loops) but usually a copy/paste error, so it is
        logged at INFO.
        """
        self._resolve_generic_block(action, dict(ctx, action_type="TransferToFlow"))
        target = (action.get("Parameters") or {}).get("ContactFlowId")
        if not isinstance(target, str) or not target.startswith("arn:"):
            return
        own = self._lookup_live("contact_flow", self._current_name) if self._current_name else None
        if own and (own.get("arn") or "").lower() == target.lower():
            logger.info("%s: action %s transfers to its own flow", self._current_name, ctx.get("action_id"))

    def _resolve_lambda_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """``InvokeLambdaFunction``: function ARN, plus placeholders inside ``LambdaInvocationAttributes``.

        Two runtime traps are reported here because the validator accepts
        both: a function in another region than the instance, and a
        synchronous invocation timeout above Connect's 8-second ceiling.
        """
        self._resolve_generic_block(action, ctx)
        params = action.get("Parameters") or {}
        arn = params.get("LambdaFunctionARN")
        if isinstance(arn, str) and arn.startswith("arn:") and ":lambda:" in arn:
            region = arn.split(":")[3]
            if region and region != self.region:
                message = f"Lambda {arn} is in {region}, target instance is in {self.region}"
                logger.warning(message)
                self._report["warnings"].append(message)
        timeout = params.get("InvocationTimeLimitSeconds")
        synchronous = str(params.get("InvocationType") or "SYNCHRONOUS").upper() == "SYNCHRONOUS"
        try:
            if synchronous and timeout is not None and float(timeout) > 8:
                message = f"action {ctx.get('action_id')}: synchronous Lambda timeout {timeout}s exceeds 8s"
                logger.warning(message)
                self._report["warnings"].append(message)
        except (TypeError, ValueError):
            pass

    def _resolve_lex_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """``ConnectParticipantWithLexBot``: ``LexV2Bot.AliasArn`` (and prompt text placeholders).

        Lex V1 references (``LexBot.Name``/``Region``) carry no ARN and are
        left unchanged with a warning - V1 bots cannot be created any more and
        must be migrated rather than mapped. A V2 alias in another region than
        the instance only works when cross-region bot association is set up,
        so that is warned about too.
        """
        self._resolve_generic_block(action, ctx)
        params = action.get("Parameters") or {}
        if isinstance(params.get("LexBot"), dict) and "LexV2Bot" not in params:
            message = f"Lex V1 bot reference in action {ctx.get('action_id')} left unchanged"
            logger.warning(message)
            self._report["warnings"].append(message)
        alias_arn = (params.get("LexV2Bot") or {}).get("AliasArn") if isinstance(params.get("LexV2Bot"), dict) else None
        if isinstance(alias_arn, str) and alias_arn.startswith("arn:") and ":lex:" in alias_arn:
            region = alias_arn.split(":")[3]
            if region and region != self.region:
                message = f"Lex alias {alias_arn} is in {region}, instance is in {self.region}"
                logger.warning(message)
                self._report["warnings"].append(message)
            associated = {e["arn"] for e in self._load_connect_lex_bots().values()}
            if (
                associated
                and alias_arn not in associated
                and not any(d["value"] == alias_arn for d in self._report["dummies"])
            ):
                message = f"Lex alias {alias_arn} is not associated with instance {self.instance_id}"
                logger.warning(message)
                self._report["warnings"].append(message)

    def _resolve_prompt_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """Prompt-playing blocks: ``PromptId`` is a full prompt ARN; media URIs are left as-is.

        A raw (unsubstituted) prompt UUID or ARN is repaired by name from the
        metadata ``promptName`` - prompts are the most common raw reference in
        legacy exports because the console stores them by ID.
        """
        self._resolve_generic_block(action, ctx)
        params = action.get("Parameters") or {}
        for key in ("PromptId", "PromptArn"):
            value = params.get(key)
            if isinstance(value, str) and (_is_uuid(value) or _RAW_CONNECT_ARN_RE.fullmatch(value)):
                raw_id = value.rsplit("/", 1)[-1].split(":", 1)[0]
                if self._map_for("prompt") and raw_id.lower() in {
                    (e.get("id") or "").lower() for e in self._map_for("prompt").values()
                }:
                    continue
                name = self._find_prompt_name_in_metadata(self._current_content, raw_id, ctx.get("action_id"))
                if name:
                    params[key] = self._resolve_placeholder("prompt", name, dict(ctx, param=key))

    def _resolve_queue_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """Queue blocks: ``QueueId`` takes the full queue ARN (Connect accepts it everywhere).

        ``TransferContactToQueue`` without a ``QueueId`` transfers to the queue
        set earlier by ``UpdateContactTargetQueue``; if the flow has no such
        block the contact is dropped at runtime, so that is reported. Agent
        queue ARNs (``queue/agent/<user id>``) are per-user and never
        portable; they are flagged rather than silently imported.
        """
        self._resolve_generic_block(action, ctx)
        params = action.get("Parameters") or {}
        queue = params.get("QueueId")
        if action.get("Type") == "TransferContactToQueue" and not queue:
            actions = (self._current_content or {}).get("Actions") or []
            if not any(isinstance(a, dict) and a.get("Type") == "UpdateContactTargetQueue" for a in actions):
                message = f"action {ctx.get('action_id')}: TransferContactToQueue with no target queue set in this flow"
                logger.warning("%s: %s", self._current_name or "document", message)
                self._report["warnings"].append(message)
        if isinstance(queue, str) and "/queue/agent/" in queue:
            message = f"action {ctx.get('action_id')}: agent queue {queue} is user-specific and not portable"
            logger.warning("%s: %s", self._current_name or "document", message)
            self._report["warnings"].append(message)

    def _resolve_hours_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """``CheckHoursOfOperation``: ``HoursOfOperationId`` takes the hours ARN.

        Without ``HoursOfOperationId`` the block checks the hours of the
        contact's CURRENT queue; a flow that never sets a queue before the
        check then always takes the error branch at runtime - reported here.
        """
        self._resolve_generic_block(action, ctx)
        params = action.get("Parameters") or {}
        hours = params.get("HoursOfOperationId")
        if hours:
            if isinstance(hours, str) and hours.startswith("arn:") and "/operating-hours/" not in hours:
                message = f"action {ctx.get('action_id')}: HoursOfOperationId {hours} is not an hours ARN"
                logger.warning("%s: %s", self._current_name or "document", message)
                self._report["warnings"].append(message)
            return
        actions = (self._current_content or {}).get("Actions") or []
        if not any(isinstance(a, dict) and a.get("Type") == "UpdateContactTargetQueue" for a in actions):
            message = f"action {ctx.get('action_id')}: CheckHoursOfOperation uses the current queue, none is set"
            logger.info("%s: %s", self._current_name or "document", message)

    def _resolve_set_attributes_block(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> None:
        """``UpdateContactAttributes`` / ``UpdateFlowAttributes``: resolve values, flag dummies.

        Attributes often carry ARNs consumed later by a *dynamic* block
        (``TransferContactToQueue`` reading ``$.Attributes.queueArn``). The
        validator never sees through that indirection, so a dummy stored in
        an attribute only fails when a customer reaches it - it gets its own
        warning naming the attribute.
        """
        self._resolve_generic_block(action, ctx)
        params = action.get("Parameters") or {}
        dummies = {d["value"] for d in self._report["dummies"]}
        for scope in ("Attributes", "FlowAttributes"):
            attributes = params.get(scope)
            if not isinstance(attributes, dict):
                continue
            for name, value in attributes.items():
                raw = value.get("Value") if isinstance(value, dict) else value
                if isinstance(raw, str) and raw.split(_LATEST, 1)[0] in dummies:
                    message = f"action {ctx.get('action_id')}: {scope}.{name} holds a dummy ({raw}) used at runtime"
                    logger.warning("%s: %s", self._current_name or "document", message)
                    self._report["warnings"].append(message)

    def _param_display_names(self, action: Dict[str, Any], before: Any) -> Dict[str, str]:
        """``{parameter: target display name}`` for parameters that held a placeholder.

        Feeds ``parameters.<P>.displayName`` in ActionMetadata - the label the
        designer shows on the block. Only parameters that held exactly one
        placeholder get a ``displayName``: a composed string (prompt text with
        an embedded ARN) has no single resource to label.
        """
        names: Dict[str, str] = {}
        params = action.get("Parameters")
        if not isinstance(before, dict) or not isinstance(params, dict):
            return names
        for key, original in before.items():
            if not isinstance(original, str):
                continue
            placeholders = self._find_placeholders(original)
            if len(placeholders) != 1 or original.strip().split("}", 1)[0] + "}" != placeholders[0]:
                continue
            parsed = self._parse_placeholder(placeholders[0])
            if parsed is None:
                continue
            token, _, decoded = parsed
            display = self._target_display_name(token, decoded, params.get(key))
            if display:
                names[key] = display
        return names

    # ======================================================================
    # Raw source-ARN repair
    # ======================================================================
    def _source_instance_ids(self, content: Any) -> Set[str]:
        """Instance IDs (other than the target's) that appear in raw Connect ARNs."""
        text = content if isinstance(content, str) else json.dumps(content)
        found = {m.group(3).lower() for m in _RAW_CONNECT_ARN_RE.finditer(text)}
        found.discard(self.instance_id.lower())
        return found

    def _resolve_raw_source_arns(self, content_str: str) -> Tuple[str, int]:
        """Re-point literal source-instance Connect ARNs in ``content_str`` at the target.

        Exports can still contain unsubstituted source ARNs (an exporter
        strict-mode miss or a hand-edited file). Left alone, the flow imports
        and then silently calls the SOURCE environment at runtime. Each ARN
        is re-targeted by NAME (``_retarget_connect_arn``); unresolvable ones
        become typed dummies so the gap is reported.

        Args:
            content_str: the JSON-serialised document.

        Returns:
            ``(repaired_json, count)``.
        """
        if not isinstance(content_str, str) or "arn:" not in content_str:
            return content_str, 0
        count = 0

        def repl(match: "re.Match[str]") -> str:
            nonlocal count
            if match.group(3).lower() == self.instance_id.lower():
                return match.group(0)
            new_value = self._retarget_connect_arn(match.group(0), {"where": "raw"})
            if new_value and new_value != match.group(0):
                count += 1
                return new_value
            return match.group(0)

        repaired = _RAW_CONNECT_ARN_RE.sub(repl, content_str)
        if count:
            logger.warning("%s: re-pointed %s raw source ARN(s) at the target instance", self._current_name, count)
            self._report["warnings"].append(f"{count} raw source ARN(s) repaired")
        return repaired, count

    def _repair_block_arns(self, action: Dict[str, Any], ctx: Dict[str, Any]) -> int:
        """Repair raw source references in one action's parameters (block-aware).

        Runs after placeholder resolution, so anything still raw here was
        never tokenised. Flow-reference parameters holding a bare source flow
        UUID of this batch are mapped through the batch index; raw source ARNs
        are re-targeted by name. Returns the number of parameters repaired.
        """
        params = action.get("Parameters")
        if not isinstance(params, dict):
            return 0
        repaired = 0
        for key, value in list(params.items()):
            if not isinstance(value, str):
                continue
            if key in _FLOW_REF_PARAMS and _is_uuid(value.split(":", 1)[0]):
                name = self._source_name_for_id("contact_flow", value.split(":", 1)[0])
                entry = self._lookup_live("contact_flow", name) if name else None
                if entry and entry.get("arn"):
                    params[key] = entry["arn"]
                    repaired += 1
                continue
            if "arn:" in value and ":connect:" in value:
                match = _RAW_CONNECT_ARN_RE.search(value)
                if match and match.group(3).lower() != self.instance_id.lower():
                    target = self._retarget_connect_arn(match.group(0), dict(ctx, param=key))
                    if target:
                        params[key] = value.replace(match.group(0), target)
                        repaired += 1
        if repaired:
            logger.info(
                "Repaired %s raw reference(s) in action %s (%s)", repaired, ctx.get("action_id"), action.get("Type")
            )
        return repaired

    def _retarget_connect_arn(self, arn: str, ctx: Dict[str, Any]) -> Optional[str]:
        """One raw source Connect ARN -> the equivalent target ARN (by name), or a typed dummy.

        The instance ARN itself maps to the target instance ARN. Qualifiers
        (``:$SAVED``, ``:$LATEST``, ``:<n>``) are kept, except numeric
        versions which are instance-specific.

        Args:
            arn: one raw Connect ARN (instance-scoped, optionally qualified).
            ctx: context for name recovery (``action_id``) and the dummy reason.

        Returns:
            The target ARN, a typed dummy, or None for an unknown segment.
        """
        match = _RAW_CONNECT_ARN_RE.fullmatch(arn)
        if not match:
            return None
        segment, raw_id, qualifier = match.group(4), match.group(5), match.group(6) or ""
        if not segment:
            return self._get_instance_arn()
        token = _SEGMENT_TO_TOKEN.get(segment)
        if token is None:
            logger.warning("Unknown Connect ARN segment %r in %s; left unchanged", segment, arn)
            return None
        if qualifier and qualifier[1:].isdigit():
            qualifier = ""
        name = self._recover_raw_name(token, raw_id, ctx.get("action_id"))
        if token == "contact_flow_module":
            target_id = self._target_module_id(name) if name else None
            if target_id:
                return f"{self._get_instance_arn()}/flow-module/{target_id}{qualifier}"
        elif token == "data_table":
            if name:
                value, source = self._resolve_data_table(name)
                entry = self._load_connect_data_tables().get(name) or {}
                if source != "dummy" and entry.get("arn"):
                    return entry["arn"] + qualifier
                # Fallback / override / dummy UUIDs (dummies already recorded).
                return f"{self._get_instance_arn()}/data-table/{value}{qualifier}"
        elif name:
            entry = self._lookup_live(token, name)
            if entry and entry.get("arn"):
                return entry["arn"] + qualifier
        override = self._resolve_override(token, raw_id)
        if override:
            return override + qualifier
        account_id, region = self._account_and_region()
        reason = f"raw source ARN {arn} (name={name or 'unknown'})"
        dummy = self._generate_dummy_arn(token, _b64_encode(name or raw_id), account_id, region, {"reason": reason})
        if token in ("contact_flow_module", "data_table"):
            dummy = f"{self._get_instance_arn()}/{segment}/{dummy}"
        return dummy + qualifier

    def _recover_raw_name(self, token: str, raw_id: str, action_id: Optional[str] = None) -> Optional[str]:
        """Recover the NAME behind a raw source UUID, or None.

        Order: the batch index (exact - the exporter recorded the source ID),
        the type-specific metadata finders (modules, prompts, Data Tables),
        then a generic ``displayName``/``text`` search of the metadata tree.

        Args:
            token: resource token of the raw reference.
            raw_id: the source UUID.
            action_id: owning action (searched first in metadata).

        Returns:
            The recovered name, or None.
        """
        indexed = self._source_name_for_id(token, raw_id)
        if indexed:
            return indexed
        content = self._current_content
        if token == "contact_flow_module":
            return self._find_module_name_in_metadata(content, raw_id, action_id)
        if token == "prompt":
            return self._find_prompt_name_in_metadata(content, raw_id, action_id)
        if token == "data_table":
            name = self._build_source_uuid_to_name(content).get(raw_id.lower())
            if name:
                return name
        return self._display_name_for_raw_id(content, raw_id)

    @staticmethod
    def _display_name_for_raw_id(content: Any, raw_id: str) -> Optional[str]:
        """Generic metadata search: a ``displayName``/``text`` beside a value containing ``raw_id``.

        ``parameters.<P>.displayName`` cannot be paired with a UUID by
        position alone (the metadata repair rules handle that case with the
        parameter name), so this only looks at nodes that themselves hold the reference
        next to a ``displayName`` / ``text``.
        """
        if not isinstance(content, dict) or not raw_id:
            return None
        needle = raw_id.lower()

        def walk(node: Any) -> Optional[str]:
            if isinstance(node, dict):
                if any(isinstance(v, str) and needle in v.lower() for v in node.values()):
                    for key in _DISPLAY_KEYS:
                        value = node.get(key)
                        if isinstance(value, str) and value and needle not in value.lower():
                            return value
                for value in node.values():
                    found = walk(value)
                    if found:
                        return found
            elif isinstance(node, list):
                for item in node:
                    found = walk(item)
                    if found:
                        return found
            return None

        return walk(content.get("Metadata"))

    # ======================================================================
    # Public API
    # ======================================================================
    def resolve_arns(
        self, flow_content: Dict[str, Any], resource_name: str = ""
    ) -> Tuple[Dict[str, Any], Dict[str, str]]:
        """Resolve one document's content; returns ``(resolved_content, replacements)``.

        ``replacements`` maps every placeholder to the value substituted for
        it. It is what the caller logs and what ``flow_importer._find_unresolved``
        inspects together with ``report()["dummies"]`` - returning only the
        content would make unresolved-placeholder detection impossible.

        Pass order (each step relies on the previous one):

        1. Actions, block by block (per-type formats, EventHook typing) and
           block-level raw ARN repair;
        2. any other top-level key (view ``Template``, flow ``Settings``);
        3. ActionMetadata repair (same values as the actions) + display names;
        4. env-token swap in metadata display names;
        5. raw / dynamic Data Table IDs and raw source module UUIDs;
        6. raw source ARNs anywhere that are left;
        7. validation (leftover placeholders, source instance IDs) and the
           per-import dummy summary.
        """
        self._reset_run_state()
        if isinstance(flow_content, str):
            flow_content = json.loads(flow_content)
        if not isinstance(flow_content, dict):
            raise TypeError("resolve_arns expects a JSON object")
        content = copy.deepcopy(flow_content)
        self._current_content = content
        self._current_name = resource_name or str((content.get("Metadata") or {}).get("name") or "")

        self._prefetch_maps(content)
        param_names = self._resolve_actions(content) if isinstance(content.get("Actions"), list) else {}
        for key in list(content.keys()):
            if key in ("Metadata",):
                continue
            if key == "Actions" and all(isinstance(a, dict) for a in content.get("Actions") or []):
                continue
            if key == "Template":
                content[key] = self._resolve_view_content(content[key])
            else:
                content[key] = self._resolve_tree(content[key], {"where": key}, None)
        if isinstance(content.get("Metadata"), dict):
            self._repair_block_refs_from_metadata(content, self._replacements, param_names)
            content["Metadata"] = self._resolve_tree(content["Metadata"], {"where": "metadata"}, None)
            self._swap_env_in_metadata_display_names(content)
        self._resolve_data_table_ids(content)
        self._swap_module_uuids(content)
        # Source accounts come from the ORIGINAL document: block-level repair
        # may already have re-pointed the Connect ARNs that identify them.
        accounts = self._source_accounts(json.dumps(flow_content))
        if self._source_instance_ids(content) or accounts:
            text, _count = self._resolve_raw_source_arns(json.dumps(content))
            text, lambdas = self._repair_raw_lambda_arns(text, accounts)
            text, externals = self._repair_raw_external_arns(text, accounts)
            text, bots = self._repair_raw_lex_arns(text, accounts)
            if lambdas or externals or bots:
                logger.warning(
                    "%s: repaired raw source-account ARNs (lambda=%s, external=%s, lex=%s)",
                    self._current_name,
                    lambdas,
                    externals,
                    bots,
                )
            content = json.loads(text)
        self._validate_resolved_content(content)
        self._check_content_limits(content)
        self._validate_action_refs(content)
        self._validate_flow_type_refs(content)
        self._emit_dummy_summary()
        self._log_replacements()
        return content, dict(self._replacements)

    def _resolve_view_content(self, template: Any) -> Any:
        """Resolve a view ``Template`` given as a dict or as a JSON string.

        CreateView takes the template as a string; exports carry either form.
        A string is parsed, resolved as a tree and re-serialised so embedded
        placeholders are formatted per key; unparsable strings fall back to
        plain text substitution.
        """
        if isinstance(template, str):
            try:
                parsed = json.loads(template)
            except ValueError:
                return self._resolve_text(template, {"where": "Template"})
            return json.dumps(self._resolve_tree(parsed, {"where": "Template"}, None))
        return self._resolve_tree(template, {"where": "Template"}, None)

    def extract_contact_flow_dependencies(self, flow_content: Dict[str, Any]) -> Set[str]:
        """Typed names this document depends on: ``{"contact_flow:Name", "contact_flow_module:Name", "view:Name"}``.

        Feeds ``dependency_graph``. Placeholders give exact names; raw module
        UUIDs and EventHook children are covered through the same recovery
        chain the import uses, so the graph and the import agree.

        Args:
            flow_content: document content (dict or JSON string), unresolved.

        Returns:
            Set of ``"<resource_type>:<name>"`` strings; never includes the
            document itself.
        """
        dependencies: Set[str] = set()
        if isinstance(flow_content, str):
            try:
                flow_content = json.loads(flow_content)
            except ValueError:
                return dependencies
        if not isinstance(flow_content, dict):
            return dependencies
        actions_only = {k: v for k, v in flow_content.items() if k != "Metadata"}
        for placeholder in self._find_placeholders(actions_only):
            parsed = self._parse_placeholder(placeholder)
            if parsed and parsed[0] in ("contact_flow", "contact_flow_module", "view") and not _is_uuid(parsed[2]):
                dependencies.add(f"{parsed[0]}:{parsed[2]}")
        for name in self._invoked_module_names(flow_content):
            dependencies.add(f"contact_flow_module:{name}")
        dependencies |= self._dependencies_from_metadata(flow_content)
        dependencies |= self._dependencies_from_raw_refs(flow_content)
        own = str((flow_content.get("Metadata") or {}).get("name") or "")
        dependencies.discard(f"contact_flow:{own}")
        return dependencies

    def _dependencies_from_metadata(self, flow_content: Dict[str, Any]) -> Set[str]:
        """Dependencies only visible in metadata (raw exports): module names and flow names.

        ``contactFlowModuleName`` and ``ContactFlow.text`` survive even when the
        action holds a raw source UUID, so they keep the import order right
        for legacy exports.
        """
        found: Set[str] = set()
        action_meta = (flow_content.get("Metadata") or {}).get("ActionMetadata") or {}
        actions = {a.get("Identifier"): a for a in flow_content.get("Actions") or [] if isinstance(a, dict)}
        if not isinstance(action_meta, dict):
            return found
        for action_id, entry in action_meta.items():
            if not isinstance(entry, dict):
                continue
            action_type = (actions.get(action_id) or {}).get("Type")
            module_name = entry.get("contactFlowModuleName")
            if (
                action_type == "InvokeFlowModule"
                and isinstance(module_name, str)
                and module_name
                and "${" not in module_name
            ):
                found.add(f"contact_flow_module:{module_name}")
            flow_ref = entry.get("ContactFlow") or entry.get("contactFlow")
            if action_type == "TransferToFlow" and isinstance(flow_ref, dict):
                label = flow_ref.get("text") or flow_ref.get("displayName")
                if isinstance(label, str) and label and "${" not in label:
                    found.add(f"contact_flow:{label}")
        return found

    def write_flow_mapping(self, flow_id: str, flow_arn: str) -> bool:
        """Persist ``source flow ID -> target flow ARN`` in the mapping store (namespace ``contact_flow_id``).

        Lets a later run resolve raw source flow UUIDs (non-strict exports of
        flows outside this batch) through the override step. The record is
        kept apart from operators' ``contact_flow`` overrides and is checked
        against the live target before use (``_usable_flow_mapping``).
        Returns False (never raises) when the store is not configured or the
        write fails; an identical record already stored is not rewritten.

        Args:
            flow_id: SOURCE flow UUID (from the exporter payload).
            flow_arn: TARGET flow ARN.

        Returns:
            True when the mapping is persisted.
        """
        if not flow_id or not flow_arn:
            return False
        if self.mapping_storage == "connect_data_table" and not self.mapping_data_table_name:
            logger.debug("Mapping store not configured; flow mapping %s not persisted", flow_id)
            return False
        if self.get_override(MACHINE_FLOW_ID_TOKEN, flow_id) == flow_arn:
            logger.debug("Flow mapping %s -> %s already recorded", flow_id, flow_arn)
            return True
        written = self._write_mapping(MACHINE_FLOW_ID_TOKEN, flow_id, flow_arn)
        if written:
            logger.info("Recorded flow mapping %s -> %s in %s", flow_id, flow_arn, self.mapping_storage)
        return written

    def resolve_document(self, document: Dict[str, Any]) -> Dict[str, Any]:
        """Resolve a normalised export document: content plus module extras.

        Returns ``{"content", "replacements", "settings", "external", "report"}``.
        Module ``Settings`` are resolved after the content so they reuse the
        same replacement values (a default queue in Settings must match the
        one used in the module's blocks).

        Args:
            document: normalised document (see ``flow_importer._normalise_document``).

        Returns:
            Dict with the resolved content, the replacement map, module
            Settings / ExternalInvocationConfiguration and the report.
        """
        content, replacements = self.resolve_arns(document["content"], document.get("resource_name", ""))
        settings = external = None
        if document.get("resource_type") == "contact_flow_module":
            settings, external = self._prepare_module_payload(document)
            replacements.update({k: v for k, v in self._replacements.items() if k not in replacements})
        return {
            "content": content,
            "replacements": replacements,
            "settings": settings,
            "external": external,
            "report": self.report(),
        }

    def _validate_resolved_content(self, content: Any) -> List[str]:
        """Post-resolution checks; returns (and records) warnings.

        * known placeholders still present (a resolver bug or a token this
          build does not know) - reported, never silently imported;
        * source instance IDs still present (raw refs the repair missed);
        * ``:$LATEST:$LATEST`` (double qualifier) - rejected by Connect.

        Args:
            content: resolved document content.

        Returns:
            The warnings recorded for this document.
        """
        warnings: List[str] = []
        text = json.dumps(content)
        leftovers = self._find_placeholders(text)
        if leftovers:
            warnings.append(f"{len(leftovers)} placeholder(s) left unresolved: {leftovers[:5]}")
        foreign = self._source_instance_ids(text)
        if foreign:
            warnings.append(f"source instance ID(s) still referenced: {sorted(foreign)}")
        if _LATEST + _LATEST in text:
            warnings.append("double :$LATEST qualifier present")
        unknown = sorted(
            {
                m.group(1).split("_", 1)[0]
                for m in _PLACEHOLDER_RE.finditer(text)
                if self._token_for_inner(m.group(1)) is None
            }
        )
        if unknown and any(u in ("arn", "connect") for u in unknown):
            warnings.append(f"unrecognised placeholder token(s): {unknown}")
        for warning in warnings:
            logger.warning("%s: %s", self._current_name or "document", warning)
            self._report["warnings"].append(warning)
        return warnings

    def report(self) -> Dict[str, Any]:
        """Copy of the current document's resolution report (dummies, overrides, warnings).

        Keys: ``dummies`` (list), ``warnings`` (list), ``overrides`` (list),
        ``live`` / ``derived`` (counts) and ``steps`` (per-step counters).
        A copy is returned so callers cannot mutate the live report.
        """
        return copy.deepcopy(self._report)

    def _log_replacements(self) -> None:
        """One DEBUG line per replacement and one INFO roll-up per document."""
        for placeholder, value in self._replacements.items():
            logger.debug("Resolved %s -> %s", placeholder, value)
        if self._replacements:
            logger.info(
                "%s: %s placeholder(s) resolved (%s live, %s derived, %s override, %s dummy)",
                self._current_name or "document",
                len(self._replacements),
                self._report["live"],
                self._report["derived"],
                len(self._report["overrides"]),
                len(self._report["dummies"]),
            )

    # ======================================================================
    # Pre-fetch, extended raw repair and reference validation
    # ======================================================================
    def _prefetch_maps(self, content: Any) -> List[str]:
        """Load every map the document needs up front; returns the tokens referenced.

        Listing per token lazily mid-resolution interleaves List* failures
        with resolution warnings; loading first gives one clear "cannot list
        X" line before any dummy is produced, and surfaces IAM gaps even for a
        document that ends up importing with overrides.

        Args:
            content: unresolved document content.

        Returns:
            Tokens referenced by the document, in first-seen order.
        """
        tokens: List[str] = []
        for placeholder in self._find_placeholders(content):
            parsed = self._parse_placeholder(placeholder)
            if parsed and parsed[0] not in tokens:
                tokens.append(parsed[0])
        for token in tokens:
            if token in _EXTERNAL_BY_NAME or token in _EXTERNAL_BY_ID or token == "aws_view":
                continue
            try:
                loaded = self._map_for(token)
            except Exception as exc:  # noqa: BLE001 - a failed listing degrades to overrides
                logger.warning("Could not pre-load %s map: %s", token, exc)
                continue
            if not loaded:
                logger.info("%s: target has no %s resources (or they cannot be listed)", self._current_name, token)
        if tokens:
            logger.debug("%s references placeholder types %s", self._current_name, tokens)
        return tokens

    def _repair_raw_lambda_arns(self, content_str: str, source_accounts: Set[str]) -> Tuple[str, int]:
        """Re-point raw Lambda ARNs from a SOURCE account at the target's associated function.

        A hand-edited export (or one made with substitution disabled) keeps
        ``arn:aws:lambda:<region>:<source acct>:function:dev01-x``; invoking it
        from the target either fails on permissions or - worse - succeeds
        against the source environment. Matched by env-swapped function name.

        Args:
            content_str: JSON-serialised document.
            source_accounts: account IDs considered "source" (see ``_source_accounts``).

        Returns:
            ``(repaired_json, count)``.
        """
        if not source_accounts or ":lambda:" not in content_str:
            return content_str, 0
        pattern = re.compile(r"arn:aws[a-z-]{0,10}:lambda:([a-z0-9-]+):(\d{12}):function:([\w.-]+)((?::[\w$.-]+)?)")
        count = 0

        def repl(match: "re.Match[str]") -> str:
            nonlocal count
            if match.group(2) not in source_accounts:
                return match.group(0)
            name, qualifier = match.group(3), match.group(4).lstrip(":")
            found = self._resolve_lambda(f"{name}:{qualifier}" if qualifier else name, {})
            if found is None:
                logger.warning("Raw Lambda ARN %s from source account has no target equivalent", match.group(0))
                self._report["warnings"].append(f"raw lambda {match.group(0)} not repaired")
                return match.group(0)
            count += 1
            return found[0]

        repaired = pattern.sub(repl, content_str)
        return repaired, count

    def _repair_raw_external_arns(self, content_str: str, source_accounts: Set[str]) -> Tuple[str, int]:
        """Re-point raw SNS / SQS / Kinesis / Firehose ARNs from a source account (env-swapped name).

        Same rationale as Lambda: these names are kept consistent per
        environment by IaC, so the target ARN is derived, not guessed.
        """
        if not source_accounts:
            return content_str, 0
        count = 0
        for token, (service, path) in _EXTERNAL_BY_NAME.items():
            if service == "s3" or f":{service}:" not in content_str:
                continue
            resource = path.format(name="")
            pattern = re.compile(
                r"arn:aws[a-z-]{0,10}:" + service + r":([a-z0-9-]+):(\d{12}):" + re.escape(resource) + r"([\w.-]+)"
            )

            def repl(match: "re.Match[str]", token: str = token) -> str:
                nonlocal count
                if match.group(2) not in source_accounts:
                    return match.group(0)
                derived = self._resolve_external_by_name(token, match.group(3), {})
                if derived is None:
                    return match.group(0)
                count += 1
                return derived[0]

            content_str = pattern.sub(repl, content_str)
        return content_str, count

    def _repair_raw_lex_arns(self, content_str: str, source_accounts: Set[str]) -> Tuple[str, int]:
        """Raw Lex V2 alias ARNs from a source account -> associated target alias or override.

        Without a mapping the ARN is replaced by a typed dummy: invoking a bot
        in another account fails every call at runtime, which is worse than a
        reported import gap.
        """
        if not source_accounts or ":lex:" not in content_str:
            return content_str, 0
        pattern = re.compile(r"arn:aws[a-z-]{0,10}:lex:([a-z0-9-]+):(\d{12}):bot-alias/([A-Z0-9]{10})/([A-Z0-9]{10})")
        count = 0

        def repl(match: "re.Match[str]") -> str:
            nonlocal count
            if match.group(2) not in source_accounts:
                return match.group(0)
            key = f"{match.group(3)}/{match.group(4)}"
            count += 1
            return self._resolve_placeholder("lex_bot_alias", key, {"where": "raw"})

        return pattern.sub(repl, content_str), count

    def _source_accounts(self, content_str: str) -> Set[str]:
        """Account IDs in raw ARNs that are not the target account (Connect ARNs are authoritative).

        Only accounts seen on *source-instance* Connect ARNs count, so a
        legitimately cross-account resource (a shared Lambda in a tools
        account) is never rewritten just because it differs from the target.
        """
        target_account = self._get_account_id()
        accounts = {
            m.group(2)
            for m in _RAW_CONNECT_ARN_RE.finditer(content_str)
            if m.group(3).lower() != self.instance_id.lower() and m.group(2) != target_account
        }
        return accounts

    def _validate_action_refs(self, content: Any) -> List[str]:
        """Check each resolved action reference has the right ARN shape for its parameter.

        A parameter holding a resource of the wrong type (a prompt ARN in
        ``QueueId``) passes Connect's validator for some blocks and fails at
        runtime; a reference to another instance always fails at runtime.
        Returns (and records) the warnings.

        Args:
            content: resolved document content.

        Returns:
            Warnings for mis-typed or foreign-instance references.
        """
        expected_segments = {
            "QueueId": ("queue",),
            "PromptId": ("prompt",),
            "HoursOfOperationId": ("operating-hours",),
            "ContactFlowId": ("contact-flow",),
            "RoutingProfileId": ("routing-profile",),
            "AgentId": ("agent",),
            "TaskTemplateId": ("task-template",),
            "QuickConnectId": ("transfer-destination",),
        }
        warnings: List[str] = []
        if not isinstance(content, dict):
            return warnings
        for action in content.get("Actions") or []:
            params = action.get("Parameters") if isinstance(action, dict) else None
            if not isinstance(params, dict):
                continue
            for param, segments in expected_segments.items():
                value = params.get(param)
                if not isinstance(value, str) or not value.startswith("arn:") or ":connect:" not in value:
                    continue
                match = _RAW_CONNECT_ARN_RE.match(value)
                if match is None:
                    continue
                if match.group(3).lower() != self.instance_id.lower():
                    warnings.append(f"action {action.get('Identifier')}: {param} points at instance {match.group(3)}")
                elif match.group(4) and match.group(4) not in segments:
                    warnings.append(
                        f"action {action.get('Identifier')}: {param} holds a {match.group(4)} ARN, expected {segments[0]}"
                    )
            module_ref = params.get("FlowModuleId") if action.get("Type") == "InvokeFlowModule" else None
            if isinstance(module_ref, str) and "${" not in module_ref and not module_ref.endswith(_LATEST):
                warnings.append(f"action {action.get('Identifier')}: FlowModuleId {module_ref} lacks :$LATEST")
        for warning in warnings:
            logger.warning("%s: %s", self._current_name or "document", warning)
            self._report["warnings"].append(warning)
        return warnings

    def _validate_flow_type_refs(self, content: Any) -> List[str]:
        """Check flow references point at flows of the type their block requires.

        Example: ``UpdateContactEventHooks.CustomerHold`` must reference a
        ``CUSTOMER_HOLD`` flow. Connect rejects a mismatch with
        ``InvalidContactFlowException`` on save - reporting it here names the
        offending hook instead of the opaque API message.

        Args:
            content: resolved document content.

        Returns:
            Warnings for flow references of the wrong ContactFlowType.
        """
        warnings: List[str] = []
        if not isinstance(content, dict):
            return warnings
        by_arn: Dict[str, Tuple[str, str]] = {}
        for name, entry in self._load_connect_flows().items():
            for flow_type, variant in (entry.get("by_type") or {}).items():
                if variant.get("arn"):
                    by_arn[variant["arn"].lower()] = (name, flow_type)
        for action in content.get("Actions") or []:
            if not isinstance(action, dict):
                continue
            params = action.get("Parameters") or {}
            checks: List[Tuple[str, Any, Optional[str]]] = []
            if action.get("Type") == "UpdateContactEventHooks" and isinstance(params.get("EventHooks"), dict):
                for hook_key, value in params["EventHooks"].items():
                    checks.append((hook_key, value, self._expected_flow_type({"hook_key": hook_key})))
            elif action.get("Type") == "TransferToFlow":
                checks.append(("ContactFlowId", params.get("ContactFlowId"), "CONTACT_FLOW"))
            for label, value, expected in checks:
                if not expected or not isinstance(value, str):
                    continue
                actual = by_arn.get(value.split(":$", 1)[0].lower())
                if actual and actual[1] != expected:
                    warnings.append(
                        f"action {action.get('Identifier')}: {label} -> flow {actual[0]!r} is {actual[1]}, needs {expected}"
                    )
        for warning in warnings:
            logger.warning("%s: %s", self._current_name or "document", warning)
            self._report["warnings"].append(warning)
        return warnings

    def _dependencies_from_raw_refs(self, flow_content: Dict[str, Any]) -> Set[str]:
        """Dependencies hidden in raw source ARNs / UUIDs of resources in this batch.

        Only resources indexed by ``register_source_resources`` can be named;
        anything else is outside the batch and does not affect import order.
        """
        found: Set[str] = set()
        text = json.dumps({k: v for k, v in flow_content.items() if k != "Metadata"})
        for match in _RAW_CONNECT_ARN_RE.finditer(text):
            token = _SEGMENT_TO_TOKEN.get(match.group(4) or "")
            if token in ("contact_flow", "contact_flow_module", "view") and match.group(5):
                name = self._source_name_for_id(token, match.group(5))
                if name:
                    found.add(f"{token}:{name}")
        for action in flow_content.get("Actions") or []:
            params = action.get("Parameters") if isinstance(action, dict) else None
            if not isinstance(params, dict):
                continue
            hooks = params.get("EventHooks") if isinstance(params.get("EventHooks"), dict) else {}
            for hook_key, value in hooks.items():
                if isinstance(value, str) and _is_uuid(value.split(":", 1)[0]):
                    token = self._classify_event_hook(hook_key, None)
                    name = self._source_name_for_id(token, value.split(":", 1)[0])
                    if name:
                        found.add(f"{token}:{name}")
            for key in _FLOW_REF_PARAMS:
                value = params.get(key)
                if isinstance(value, str) and _is_uuid(value.split(":", 1)[0]):
                    name = self._source_name_for_id("contact_flow", value.split(":", 1)[0])
                    if name:
                        found.add(f"contact_flow:{name}")
        return found

    def resolution_summary(self) -> Dict[str, Any]:
        """Batch-level roll-up for the final status log and the SNS notification.

        Includes dummy counts per token, the types whose listing failed (an IAM
        gap looks exactly like "not found" otherwise) and the stubs created.
        """
        return {
            "dummies": self.dummy_report(),
            "listing_failures": dict(self._load_failures),
            "stubs_created": [
                f"{s['resource_type']}:{s['resource_name']}" for s in self._stubs if s["status"] == "stub_created"
            ],
            "maps_loaded": sorted(self._maps),
            "overrides_store": self.mapping_storage,
        }

    # ======================================================================
    # Content limits
    # ======================================================================
    def _check_content_limits(self, content: Any) -> List[str]:
        """Connect hard limits that otherwise surface as opaque API errors.

        * serialized content must stay under 256 KB;
        * action ``Identifier`` values must be unique (a duplicated block from
          a hand merge is rejected with a generic validation error);
        * ``StartAction`` must name an existing action.
        """
        warnings: List[str] = []
        if not isinstance(content, dict):
            return warnings
        size = len(json.dumps(content, separators=(",", ":")).encode("utf-8"))
        if size > 256_000:
            warnings.append(f"content is {size} bytes - exceeds the 256 KB Connect limit")
        identifiers = [a.get("Identifier") for a in content.get("Actions") or [] if isinstance(a, dict)]
        duplicates = sorted({i for i in identifiers if i and identifiers.count(i) > 1})
        if duplicates:
            warnings.append(f"duplicate action Identifier(s): {duplicates[:10]}")
        start = content.get("StartAction")
        if identifiers and start and start not in identifiers:
            warnings.append(f"StartAction {start} does not name an action")
        for warning in warnings:
            logger.warning("%s: %s", self._current_name or "document", warning)
            self._report["warnings"].append(warning)
        return warnings

    # ======================================================================
    # Name recovery and environment token swap in metadata
    # ======================================================================
    def _find_prompt_name_in_metadata(
        self, content: Any, prompt_ref: str, action_id: Optional[str] = None
    ) -> Optional[str]:
        """Recover a prompt's NAME for a raw UUID/ARN from the metadata tree.

        Non-strict exports encode raw source UUIDs; the console stores the
        prompt's display name next to it (``promptName``,
        ``parameters.PromptId.displayName`` or ``{"id": <uuid>, "text": <name>}``),
        which is enough to find the prompt in the target by name. The owning
        action's entry is searched first so a shared UUID cannot pick up an
        unrelated label.
        """
        if not prompt_ref or not isinstance(content, dict):
            return None
        needle = prompt_ref.rsplit("/", 1)[-1].split(":")[0].lower()
        metadata = content.get("Metadata") if isinstance(content.get("Metadata"), dict) else {}
        action_meta = metadata.get("ActionMetadata") if isinstance(metadata.get("ActionMetadata"), dict) else {}
        ordered = [action_meta[action_id]] if action_id in action_meta else []
        ordered += [entry for key, entry in action_meta.items() if key != action_id]

        def search(node: Any, owner_matches: bool) -> Optional[str]:
            if isinstance(node, list):
                for item in node:
                    found = search(item, owner_matches)
                    if found:
                        return found
                return None
            if not isinstance(node, dict):
                return None
            holds_ref = any(isinstance(v, str) and needle in v.lower() for v in node.values())
            if holds_ref or owner_matches:
                for key in ("promptName", "displayName", "text", "name"):
                    label = node.get(key)
                    if isinstance(label, str) and label and needle not in label.lower():
                        return label
            for meta_key in _PROMPT_META_KEYS + ("parameters",):
                child = node.get(meta_key)
                if isinstance(child, dict):
                    found = search(child.get("PromptId", child) if meta_key == "parameters" else child, holds_ref)
                    if found:
                        return found
            return None

        for index, entry in enumerate(ordered):
            found = search(entry, owner_matches=(index == 0 and action_id in action_meta))
            if found:
                logger.debug("Recovered prompt name %r for %s from metadata", found, prompt_ref)
                return found
        return None

    def _swap_env_in_metadata_display_names(self, content: Any) -> int:
        """Rewrite source-env substrings in metadata display names (``dev01`` -> ``test01``).

        Only display keys are touched: rewriting ``id`` fields here would
        corrupt references that were already resolved to target values.
        """
        if not isinstance(content, dict) or not isinstance(content.get("Metadata"), dict):
            return 0
        content["Metadata"], changed = self._deep_swap_env_token(content["Metadata"], display_only=True)
        if changed:
            logger.info("Swapped environment name in %s metadata display name(s)", changed)
        return changed

    def _deep_swap_env_token(self, node: Any, display_only: bool = True, key: Optional[str] = None) -> Tuple[Any, int]:
        """Recursively swap env tokens; returns ``(new_node, change_count)``.

        ``display_only`` restricts swaps to display keys (and to the flow's
        own ``name``/``description`` under ``Metadata``); with it off every
        string is swapped - used for module ``Settings`` descriptions.
        """
        if isinstance(node, str):
            if display_only and key not in _DISPLAY_KEYS + ("description", "promptName", "contactFlowModuleName"):
                return node, 0
            swapped = self._swap_env_in_name(node)
            return swapped, int(swapped != node)
        if isinstance(node, list):
            total = 0
            items = []
            for item in node:
                new_item, count = self._deep_swap_env_token(item, display_only, key)
                items.append(new_item)
                total += count
            return items, total
        if isinstance(node, dict):
            total = 0
            out: Dict[str, Any] = {}
            for child_key, value in node.items():
                new_value, count = self._deep_swap_env_token(value, display_only, child_key)
                out[child_key] = new_value
                total += count
            return out, total
        return node, 0
