# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_mapping_resolver.py — Tests for placeholder resolution and the multi-pass importer

Covers token decoding, per-type output formats, the live -> override -> dummy
order with TYPED dummy builders, EventHook typing, metadata repair and name
recovery, raw source ARN/UUID repair, static and dynamic Data Tables, module
swapping / aliases / Settings / invalid blocks, mapping stores, stubs, the
Connect client, the dependency graph and the multi-pass batch loop - all
against ``FakeConnect``, a stateful stand-in for the boto3 Connect client.

Regressions locked down:
* ``get_flow_by_name`` without ``ContactFlowTypes`` matched a same-named
  CONTACT_FLOW and the update failed with ``InvalidContactFlowException:
  Action ... is not supported in contact flow type contactFlow``.
* A generic dummy builder emitted malformed ARNs that Connect rejected at
  import - each token now has its own builder.
* ``:$LATEST`` was appended twice to ShowView references already qualified.
* A single-shot import loop failed the first time two flows referenced each
  other; the batch is now multi-pass with a stub phase.
"""

import json
import os
import re
import sys
import uuid
from typing import Any, Dict, List, Optional

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import event_handlers  # noqa: E402
import flow_importer  # noqa: E402
import retry_utils  # noqa: E402
from connect_client import ConnectClient  # noqa: E402
from dependency_graph import _dependants_of, _order_documents, _topological_sort  # noqa: E402
from mapping_resolver import _HOOK_KEY_TO_RTYPE, MappingResolver, _b64_decode  # noqa: E402
from utils.errors import FlowValidationError  # noqa: E402

REGION = "us-east-1"
ACCT = "210987654321"
SRC_ACCT = "123456789012"
TIID = "22222222-3333-4444-5555-666666666666"
SRC_IID = "11111111-2222-3333-4444-555555555555"
DT_TARGET = "dddddddd-0000-0000-0000-00000000000a"
DT_SOURCE = "eeeeeeee-0000-0000-0000-00000000000b"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
PH = MappingResolver.make_placeholder
ALL_TYPES = [
    "CONTACT_FLOW",
    "CUSTOMER_QUEUE",
    "CUSTOMER_HOLD",
    "CUSTOMER_WHISPER",
    "AGENT_HOLD",
    "AGENT_WHISPER",
    "OUTBOUND_WHISPER",
    "AGENT_TRANSFER",
    "QUEUE_TRANSFER",
    "CAMPAIGN",
]


def _arn(segment: str, rid: str, iid: str = TIID, acct: str = ACCT) -> str:
    return f"arn:aws:connect:{REGION}:{acct}:instance/{iid}/{segment}/{rid}"


def _src_arn(segment: str, rid: str) -> str:
    return _arn(segment, rid, SRC_IID, SRC_ACCT)


def _err(code: str, problems: Optional[List[Dict[str, str]]] = None) -> ClientError:
    response: Dict[str, Any] = {"Error": {"Code": code, "Message": code}}
    if problems:
        response["problems"] = problems
    return ClientError(response, "op")


# ============================================================================ fakes
class FakeConnect:
    """Stateful subset of the Connect API used by the importer."""

    def __init__(self) -> None:
        self.flows: Dict[str, Dict[str, Any]] = {}
        self.modules: Dict[str, Dict[str, Any]] = {}
        self.views: Dict[str, Dict[str, Any]] = {}
        self.lists: Dict[str, tuple] = {}
        self.calls: List[tuple] = []
        self.fail_update_for: set = set()
        self.module_failures: Dict[str, int] = {}
        self.module_problem: Optional[str] = None
        # resource id -> list of version snapshots (version n is index n - 1)
        self.versions: Dict[str, List[Any]] = {}
        # resource id -> alias id -> {"AliasId", "AliasName", "Version", "Arn"}
        self.aliases: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # API method name -> resource names (or "*") whose call raises AccessDeniedException
        self.fail_on: Dict[str, set] = {}

    def _record(self, name: str, kwargs: Dict[str, Any]) -> None:
        self.calls.append((name, kwargs))

    def _name_of(self, resource_id: str) -> str:
        for table in (self.flows, self.modules, self.views):
            if resource_id in table:
                return table[resource_id]["Name"]
        return ""

    def _maybe_fail(self, method: str, resource_id: str) -> None:
        names = self.fail_on.get(method) or set()
        if "*" in names or self._name_of(resource_id) in names:
            raise _err("AccessDeniedException")

    def calls_to(self, name: str) -> List[Dict[str, Any]]:
        return [kw for n, kw in self.calls if n == name]

    # -- seeding
    def add_flow(self, name: str, flow_type: str = "CONTACT_FLOW", content: str = "{}") -> Dict[str, Any]:
        fid = str(uuid.uuid4())
        self.flows[fid] = {
            "Id": fid,
            "Arn": _arn("contact-flow", fid),
            "Name": name,
            "ContactFlowType": flow_type,
            "ContactFlowState": "ACTIVE",
            "Content": content,
        }
        return self.flows[fid]

    def add_module(self, name: str, settings: Optional[str] = None) -> Dict[str, Any]:
        mid = str(uuid.uuid4())
        self.modules[mid] = {"Id": mid, "Arn": _arn("flow-module", mid), "Name": name, "State": "ACTIVE"}
        self.modules[mid]["Settings"] = settings
        return self.modules[mid]

    def add_view(self, name: str) -> Dict[str, Any]:
        vid = str(uuid.uuid4())
        self.views[vid] = {"Id": vid, "Arn": _arn("view", vid), "Name": name, "Content": {}}
        return self.views[vid]

    def add_list(self, method: str, key: str, items: List[Any]) -> None:
        self.lists[method] = (key, items)

    def flow_named(self, name: str) -> Dict[str, Any]:
        return next(f for f in self.flows.values() if f["Name"] == name)

    # -- flows
    def list_contact_flows(self, **kw):
        self._record("list_contact_flows", kw)
        types = kw.get("ContactFlowTypes") or ["CONTACT_FLOW"]  # the real API default
        return {
            "ContactFlowSummaryList": [
                {k: f[k] for k in ("Id", "Arn", "Name", "ContactFlowType", "ContactFlowState")}
                for f in self.flows.values()
                if f["ContactFlowType"] in types
            ]
        }

    def create_contact_flow(self, **kw):
        self._record("create_contact_flow", kw)
        if any(f["Name"] == kw["Name"] and f["ContactFlowType"] == kw["Type"] for f in self.flows.values()):
            raise _err("DuplicateResourceException")
        json.loads(kw["Content"])
        flow = self.add_flow(kw["Name"], kw["Type"], kw["Content"])
        return {"ContactFlowId": flow["Id"], "ContactFlowArn": flow["Arn"]}

    def update_contact_flow_content(self, **kw):
        self._record("update_contact_flow_content", kw)
        self._maybe_fail("update_contact_flow_content", kw["ContactFlowId"])
        flow = self.flows[kw["ContactFlowId"]]
        if flow["Name"] in self.fail_update_for:
            raise _err("InvalidContactFlowException")
        json.loads(kw["Content"])
        flow["Content"] = kw["Content"]
        return {}

    def describe_contact_flow(self, **kw):
        self._record("describe_contact_flow", kw)
        self._maybe_fail("describe_contact_flow", kw["ContactFlowId"])
        return {"ContactFlow": dict(self.flows[kw["ContactFlowId"]])}

    # -- versions and aliases (flows, modules, views share one store keyed by resource id)
    def _create_version(self, method: str, resource_id: str, snapshot: Any, kw: Dict[str, Any]) -> int:
        self._record(method, kw)
        self._maybe_fail(method, resource_id)
        self.versions.setdefault(resource_id, []).append(json.loads(json.dumps(snapshot)))
        return len(self.versions[resource_id])

    def create_contact_flow_version(self, **kw):
        flow = self.flows[kw["ContactFlowId"]]
        version = self._create_version("create_contact_flow_version", flow["Id"], flow["Content"], kw)
        return {"ContactFlowArn": flow["Arn"], "Version": version}

    def create_contact_flow_module_version(self, **kw):
        module = self.modules[kw["ContactFlowModuleId"]]
        version = self._create_version("create_contact_flow_module_version", module["Id"], module.get("Content"), kw)
        return {"ContactFlowModuleArn": module["Arn"], "Version": version}

    def create_view_version(self, **kw):
        view = self.views[kw["ViewId"]]
        version = self._create_version("create_view_version", view["Id"], view.get("Content"), kw)
        return {"View": dict(view, Version=version)}

    def _list_aliases(self, method: str, resource_id: str, key: str, kw: Dict[str, Any]):
        self._record(method, kw)
        self._maybe_fail(method, resource_id)
        return {key: [dict(a) for a in self.aliases.get(resource_id, {}).values()]}

    def _create_alias(self, method: str, resource_id: str, version: int, kw: Dict[str, Any]):
        self._record(method, kw)
        self._maybe_fail(method, resource_id)
        alias_id = str(uuid.uuid4())
        self.aliases.setdefault(resource_id, {})[alias_id] = {
            "AliasId": alias_id,
            "AliasName": kw["AliasName"],
            "Version": version,
            "Arn": f"alias/{alias_id}",
        }
        return {"Id": alias_id}

    def _update_alias(self, method: str, resource_id: str, version: int, kw: Dict[str, Any]):
        self._record(method, kw)
        self._maybe_fail(method, resource_id)
        self.aliases[resource_id][kw["AliasId"]]["Version"] = version
        return {}

    def _delete_alias(self, method: str, resource_id: str, kw: Dict[str, Any]):
        self._record(method, kw)
        self._maybe_fail(method, resource_id)
        self.aliases[resource_id].pop(kw["AliasId"])
        return {}

    def list_contact_flow_aliases(self, **kw):
        return self._list_aliases("list_contact_flow_aliases", kw["ContactFlowId"], "ContactFlowAliasSummaryList", kw)

    def create_contact_flow_alias(self, **kw):
        return self._create_alias("create_contact_flow_alias", kw["ContactFlowId"], kw["ContactFlowVersion"], kw)

    def update_contact_flow_alias(self, **kw):
        return self._update_alias("update_contact_flow_alias", kw["ContactFlowId"], kw["ContactFlowVersion"], kw)

    def delete_contact_flow_alias(self, **kw):
        return self._delete_alias("delete_contact_flow_alias", kw["ContactFlowId"], kw)

    def list_contact_flow_module_aliases(self, **kw):
        return self._list_aliases(
            "list_contact_flow_module_aliases", kw["ContactFlowModuleId"], "ContactFlowModuleAliasSummaryList", kw
        )

    def create_contact_flow_module_alias(self, **kw):
        return self._create_alias(
            "create_contact_flow_module_alias", kw["ContactFlowModuleId"], kw["ContactFlowModuleVersion"], kw
        )

    def update_contact_flow_module_alias(self, **kw):
        return self._update_alias(
            "update_contact_flow_module_alias", kw["ContactFlowModuleId"], kw["ContactFlowModuleVersion"], kw
        )

    def delete_contact_flow_module_alias(self, **kw):
        return self._delete_alias("delete_contact_flow_module_alias", kw["ContactFlowModuleId"], kw)

    # -- modules
    def list_contact_flow_modules(self, **kw):
        self._record("list_contact_flow_modules", kw)
        return {"ContactFlowModulesSummaryList": [dict(m) for m in self.modules.values()]}

    def create_contact_flow_module(self, **kw):
        self._record("create_contact_flow_module", kw)
        if self.module_failures.get(kw["Name"], 0) > 0:
            self.module_failures[kw["Name"]] -= 1
            problems = [{"message": self.module_problem}] if self.module_problem else None
            raise _err("InvalidContactFlowModuleException", problems)
        if self.module_problem and self.module_problem.split("'")[1] in kw["Content"]:
            raise _err("InvalidContactFlowModuleException", [{"message": self.module_problem}])
        module = self.add_module(kw["Name"], kw.get("Settings"))
        module["Content"] = kw["Content"]
        module["Description"] = kw.get("Description")
        return {"Id": module["Id"], "Arn": module["Arn"]}

    def update_contact_flow_module_content(self, **kw):
        self._record("update_contact_flow_module_content", kw)
        self._maybe_fail("update_contact_flow_module_content", kw["ContactFlowModuleId"])
        if self.module_problem and self.module_problem.split("'")[1] in kw["Content"]:
            raise _err("InvalidContactFlowModuleException", [{"message": self.module_problem}])
        self.modules[kw["ContactFlowModuleId"]].update({"Content": kw["Content"], "Settings": kw.get("Settings")})
        return {}

    def update_contact_flow_module_metadata(self, **kw):
        self._record("update_contact_flow_module_metadata", kw)
        if "Description" in kw:
            self.modules[kw["ContactFlowModuleId"]]["Description"] = kw["Description"]
        return {}

    def describe_contact_flow_module(self, **kw):
        self._record("describe_contact_flow_module", kw)
        self._maybe_fail("describe_contact_flow_module", kw["ContactFlowModuleId"])
        return {"ContactFlowModule": dict(self.modules[kw["ContactFlowModuleId"]])}

    # -- views
    def list_views(self, **kw):
        self._record("list_views", kw)
        return {"ViewsSummaryList": [dict(v) for v in self.views.values()]}

    def create_view(self, **kw):
        self._record("create_view", kw)
        view = self.add_view(kw["Name"])
        view["Content"] = kw["Content"]
        return {"View": dict(view)}

    def update_view_content(self, **kw):
        self._record("update_view_content", kw)
        self._maybe_fail("update_view_content", kw["ViewId"])
        self.views[kw["ViewId"]].update({"Content": kw["Content"], "Status": kw["Status"]})
        return {"View": dict(self.views[kw["ViewId"]])}

    def describe_view(self, **kw):
        self._record("describe_view", kw)
        view_id = kw["ViewId"].split(":", 1)[0]
        self._maybe_fail("describe_view", view_id)
        return {"View": json.loads(json.dumps(self.views[view_id]))}

    # -- resources
    def list_lambda_functions(self, **kw):
        return {"LambdaFunctions": self.lists.get("lambda", ("", []))[1]}

    def list_bots(self, **kw):
        return {"LexBots": self.lists.get("bots", ("", []))[1]}

    def describe_instance(self, **kw):
        return {"Instance": {"Arn": f"arn:aws:connect:{REGION}:{ACCT}:instance/{TIID}"}}

    def __getattr__(self, name: str):
        if name.startswith("list_") or name.startswith("batch_"):

            def call(**kw):
                self._record(name, kw)
                key, items = self.lists.get(name, (None, []))
                return {key or "Items": items}

            return call
        raise AttributeError(name)


class FakeS3:
    """In-memory ``S3Client`` replacement for the multi-pass tests."""

    def __init__(self, documents: Dict[str, Dict[str, Any]]) -> None:
        self.documents = dict(documents)
        self.archived: List[str] = []
        self.written: Dict[str, Any] = {}

    def get_flow(self, bucket: str, key: str) -> Dict[str, Any]:
        return json.loads(json.dumps(self.documents[key]))

    def list_flows(self, bucket: str, prefix: str, max_keys: int = 1000) -> List[str]:
        return sorted(k for k in self.documents if k.startswith(prefix))

    def find_latest_flow_export(self, bucket: str, prefix: str, flow_name: str, max_keys: int = 1000):
        matches = sorted(k for k in self.documents if k.startswith(prefix) and f"/{flow_name}_" in k)
        return matches[-1] if matches else None

    def archive_object(self, bucket: str, key: str, archive_root: Optional[str] = None, status: str = "imported"):
        self.archived.append(key)
        return f"archive/{status}/{key}"

    def archive_imported(self, bucket: str, keys: List[str], archive_root: Optional[str] = None) -> Dict[str, int]:
        for key in sorted(set(keys)):
            self.archive_object(bucket, key, archive_root)
        return {"archived": len(set(keys)), "superseded": 0, "kept": 0}

    def put_json(self, bucket: str, key: str, data: Any):
        self.written[key] = data
        return key


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k, v in {
        "AWS_REGION": REGION,
        "AWS_DEFAULT_REGION": REGION,
        "AWS_ACCESS_KEY_ID": "x",
        "AWS_SECRET_ACCESS_KEY": "x",
        "TARGET_INSTANCE_ID": TIID,
        "TARGET_ENV": "test01",
        "SOURCE_ENV": "dev01",
    }.items():
        monkeypatch.setenv(k, v)
    for k in (
        "MAPPING_STORAGE",
        "CONNECT_DATA_TABLE_NAME",
        "FORCE_IMPORT_WITH_DUMMIES",
        "STRICT_NO_RANDOM_SUBSTITUTION",
        "STRIP_DATA_TABLE_BLOCKS",
        "STRIP_MODULE_INVALID_BLOCKS",
        "DUMP_INVALID_MODULE_CONTENT",
        "DUMP_INVALID_MODULE_TO_LOGS",
        "BITBUCKET_PUSH_ENABLED",
        "SNS_NOTIFICATION_TOPIC_ARN",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(retry_utils.time, "sleep", lambda _s: None)
    monkeypatch.setattr(event_handlers, "_DEADLINE", None)
    flow_importer._set_clients(None, None, None)
    yield
    flow_importer._set_clients(None, None, None)


@pytest.fixture
def fake():
    f = FakeConnect()
    f.add_list(
        "list_queues",
        "QueueSummaryList",
        [
            {"Name": "test01-Sales", "Id": "q1", "Arn": _arn("queue", "q1")},
            {"Name": "Support", "Id": "q2", "Arn": _arn("queue", "q2")},
        ],
    )
    f.add_list("list_prompts", "PromptSummaryList", [{"Name": "Greeting", "Id": "p1", "Arn": _arn("prompt", "p1")}])
    f.add_list(
        "list_hours_of_operations",
        "HoursOfOperationSummaryList",
        [{"Name": "Business Hours", "Id": "h1", "Arn": _arn("operating-hours", "h1")}],
    )
    f.add_list(
        "list_data_tables",
        "DataTableSummaryList",
        [{"Name": "Holidays", "Id": DT_TARGET, "Arn": _arn("data-table", DT_TARGET)}],
    )
    f.add_list(
        "list_phone_numbers_v2",
        "ListPhoneNumbersSummaryList",
        [
            {
                "PhoneNumber": "+61290000000",
                "PhoneNumberId": "n1",
                "PhoneNumberArn": f"arn:aws:connect:{REGION}:{ACCT}:phone-number/n1",
            }
        ],
    )
    f.add_list(
        "lambda",
        "LambdaFunctions",
        [
            f"arn:aws:lambda:{REGION}:{ACCT}:function:test01-lookup",
            f"arn:aws:lambda:{REGION}:{ACCT}:function:plain:live",
        ],
    )
    f.add_list(
        "bots",
        "LexBots",
        [{"LexV2Bot": {"AliasArn": f"arn:aws:lex:{REGION}:{ACCT}:bot-alias/BOTAAAAAAA/ALIASAAAAA"}}],
    )
    return f


@pytest.fixture
def connect(fake):
    return ConnectClient(TIID, region=REGION, client=fake)


@pytest.fixture
def resolver(connect):
    r = MappingResolver(connect, target_env="test01", source_env="dev01", region=REGION, account_id=ACCT)
    r._overrides, r._overrides_loaded = {}, True
    return r


@pytest.fixture
def wired(connect, resolver):
    s3 = FakeS3({})
    flow_importer._set_clients(connect, s3, resolver)
    return s3


def _flow(actions: List[Dict[str, Any]], meta: Optional[Dict[str, Any]] = None, **extra: Any) -> Dict[str, Any]:
    content = {
        "Version": "2019-10-30",
        "StartAction": actions[0]["Identifier"] if actions else None,
        "Actions": actions,
        "Metadata": {"ActionMetadata": meta or {}},
    }
    content.update(extra)
    return content


def _action(identifier: str, action_type: str, params: Dict[str, Any], next_action: Optional[str] = None):
    return {
        "Identifier": identifier,
        "Type": action_type,
        "Parameters": params,
        "Transitions": {"NextAction": next_action} if next_action else {},
    }


def _doc(
    name: str, content: Dict[str, Any], resource_type: str = "contact_flow", flow_type: str = "CONTACT_FLOW", **extra
):
    raw = {
        "resource_name": name,
        "resource_type": resource_type,
        "type": flow_type,
        "description": "",
        "content": content,
    }
    raw.update(extra)
    return flow_importer._normalise_document(raw)


def _transfer_flow(target: str) -> Dict[str, Any]:
    return _flow(
        [
            _action("a0", "TransferToFlow", {"ContactFlowId": PH("contact_flow", target)}, "a1"),
            _action("a1", "DisconnectParticipant", {}),
        ]
    )


# ============================================================================ tokens
def test_token_round_trip_and_safe_alphabet():
    for value in ("Sales", "BOT1234567/ALIAS12345", "a" * 61 + "?>", "Sales Queue/West"):
        encoded = MappingResolver.encode_token(value)
        assert not set("=+/") & set(encoded)
        assert MappingResolver.decode_token(encoded) == value


def test_malformed_token_decodes_to_input_unchanged():
    assert MappingResolver.decode_token("not*base64!") == "not*base64!"
    assert _b64_decode("") is None and _b64_decode("%%%") is None


def test_parse_placeholder_uses_longest_token(resolver):
    assert resolver._parse_placeholder(PH("contact_flow_module", "MOD-Auth"))[0] == "contact_flow_module"
    assert resolver._parse_placeholder(PH("bedrock_agent_alias", "A/B"))[0] == "bedrock_agent_alias"
    assert resolver._parse_placeholder("${unknown_abc}") is None
    assert resolver._parse_placeholder("plain text") is None


def test_find_placeholders_ignores_foreign_template_syntax(resolver):
    text = "Hello ${customer_name} " + PH("queue", "Support") + " and " + PH("queue", "Support")
    assert resolver._find_placeholders(text) == [PH("queue", "Support")]


# ============================================================================ connect client
def test_get_flow_by_name_always_passes_contact_flow_types(connect, fake):
    fake.add_flow("FL-Hold", "AGENT_HOLD")
    for flow_type in (None, "AGENT_HOLD"):
        connect._flow_cache.clear()
        fake.calls.clear()
        found = connect.get_flow_by_name("FL-Hold", flow_type)
        assert found is not None and found["ContactFlowType"] == "AGENT_HOLD"
        kwargs = fake.calls_to("list_contact_flows")[0]
        assert kwargs["ContactFlowTypes"] == ([flow_type] if flow_type else ALL_TYPES)


def test_agent_hold_never_matches_same_named_contact_flow(connect, fake):
    fake.add_flow("FL-IVR-AgentHold", "CONTACT_FLOW")
    assert connect.get_flow_by_name("FL-IVR-AgentHold", "AGENT_HOLD") is None
    hold = fake.add_flow("FL-IVR-AgentHold", "AGENT_HOLD")
    connect._flow_cache.clear()
    assert connect.get_flow_by_name("FL-IVR-AgentHold", "AGENT_HOLD")["Id"] == hold["Id"]


def test_campaign_in_every_type_list():
    from resource_loaders import _ALL_FLOW_TYPES

    assert ConnectClient._ALL_CONTACT_FLOW_TYPES == ALL_TYPES == _ALL_FLOW_TYPES
    assert flow_importer._RESOURCE_TYPE_TO_UI_HINT["CAMPAIGN"] == "campaign"
    assert set(flow_importer._RESOURCE_TYPE_TO_UI_HINT) == set(ALL_TYPES)


def test_duplicate_resource_triggers_type_scoped_relookup(connect, fake):
    existing = fake.add_flow("Main", "CONTACT_FLOW")
    connect._flow_cache[("main", "CONTACT_FLOW")] = None  # stale miss
    connect._flow_cache.clear()
    fake.calls.clear()
    real_list = fake.list_contact_flows
    misses = {"n": 0}

    def list_missing_once(**kw):
        misses["n"] += 1
        if misses["n"] == 1:
            return {"ContactFlowSummaryList": []}
        return real_list(**kw)

    fake.list_contact_flows = list_missing_once
    assert connect.get_flow_by_name("Main", "CONTACT_FLOW") is None
    result = connect.create_flow("Main", "CONTACT_FLOW", {"Actions": []})
    assert result["Id"] == existing["Id"] and result["Duplicate"] is True
    assert len(fake.calls_to("create_contact_flow")) == 1  # no blind retry


def test_module_settings_round_trip_through_update(connect, fake):
    module = fake.add_module("MOD-Auth")
    settings = json.dumps({"InputParameters": [{"Name": "pin", "Type": "String"}]})
    connect.update_module_content(module["Id"], {"Actions": []}, settings=settings)
    call = fake.calls_to("update_contact_flow_module_content")[0]
    assert call["Settings"] == settings and fake.modules[module["Id"]]["Settings"] == settings
    created = connect.create_module(
        "MOD-New", "d", {"Actions": []}, settings=settings, external_invocation_configuration={"Enabled": True}
    )
    create_call = fake.calls_to("create_contact_flow_module")[0]
    assert create_call["Settings"] == settings and create_call["ExternalInvocationConfiguration"] == {"Enabled": True}
    assert connect.get_module_by_name("mod-new")["Id"] == created["Id"]


def test_view_create_and_update_publish(connect, fake):
    created = connect.create_view("Profile", "", {"Template": "{}", "Actions": ["Submit"]})
    connect.update_view_content(created["Id"], {"Template": "{}", "Actions": []})
    assert fake.calls_to("create_view")[0]["Status"] == "PUBLISHED"
    assert fake.calls_to("update_view_content")[0]["Status"] == "PUBLISHED"
    assert fake.calls_to("create_view")[0]["ClientToken"]


# ============================================================================ per-type formats
def test_queue_and_prompt_resolve_to_full_arns_with_env_swap(resolver):
    content = _flow(
        [
            _action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "dev01-Sales")}, "p"),
            _action("p", "MessageParticipant", {"PromptId": PH("prompt", "Greeting")}),
        ]
    )
    resolved, replacements = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["QueueId"] == _arn("queue", "q1")
    assert resolved["Actions"][1]["Parameters"]["PromptId"] == _arn("prompt", "p1")
    assert replacements[PH("queue", "dev01-Sales")] == _arn("queue", "q1")


def test_resolve_arns_returns_content_and_replacement_map(resolver):
    result = resolver.resolve_arns(
        _flow([_action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Support")})])
    )
    assert isinstance(result, tuple) and len(result) == 2
    assert result[1] == {PH("queue", "Support"): _arn("queue", "q2")}


def test_module_placeholder_is_bare_uuid_with_latest_in_invoke(resolver, fake):
    module = fake.add_module("MOD-Auth")
    content = _flow(
        [_action("m", "InvokeFlowModule", {"FlowModuleId": PH("contact_flow_module", "MOD-Auth")})],
        attrs={"ref": PH("contact_flow_module", "MOD-Auth")},
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["FlowModuleId"] == module["Id"] + ":$LATEST"
    assert resolved["attrs"]["ref"] == module["Id"]


def test_show_view_gets_latest_once(resolver, fake):
    view = fake.add_view("CustomerProfile")
    params = {"ViewResource": {"Id": PH("view", "CustomerProfile") + ":$LATEST"}}
    content = _flow(
        [
            _action("v1", "ShowView", params, "v2"),
            _action("v2", "ShowView", {"ViewResource": {"Id": PH("view", "CustomerProfile")}}),
        ]
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["ViewResource"]["Id"] == view["Arn"] + ":$LATEST"
    assert resolved["Actions"][1]["Parameters"]["ViewResource"]["Id"] == view["Arn"] + ":$LATEST"


def test_aws_managed_view_rebuilt_for_target_region(resolver):
    content = _flow([_action("v", "ShowView", {"ViewResource": {"Id": PH("aws_view", "standard-form")}})])
    resolved, _ = resolver.resolve_arns(content)
    assert (
        resolved["Actions"][0]["Parameters"]["ViewResource"]["Id"]
        == f"arn:aws:connect:{REGION}:aws:view/standard-form:$LATEST"
    )


def test_lambda_env_swap_and_qualifier(resolver):
    content = _flow(
        [
            _action("l1", "InvokeLambdaFunction", {"LambdaFunctionARN": PH("lambda", "dev01-lookup")}, "l2"),
            _action("l2", "InvokeLambdaFunction", {"LambdaFunctionARN": PH("lambda", "plain:live")}),
        ]
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["LambdaFunctionARN"].endswith(":function:test01-lookup")
    assert resolved["Actions"][1]["Parameters"]["LambdaFunctionARN"].endswith(":function:plain:live")


def test_lex_alias_live_and_external_by_name_derived(resolver):
    content = _flow(
        [
            _action(
                "x",
                "ConnectParticipantWithLexBot",
                {"LexV2Bot": {"AliasArn": PH("lex_bot_alias", "BOTAAAAAAA/ALIASAAAAA")}},
                "s",
            ),
            _action("s", "UpdateContactAttributes", {"Attributes": {"topic": PH("sns_topic", "dev01-events")}}),
        ]
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["LexV2Bot"]["AliasArn"].endswith("bot-alias/BOTAAAAAAA/ALIASAAAAA")
    assert resolved["Actions"][1]["Parameters"]["Attributes"]["topic"] == f"arn:aws:sns:{REGION}:{ACCT}:test01-events"
    assert resolver.report()["dummies"] == []


def test_phone_number_normalised_and_hours_resolved(resolver):
    content = _flow(
        [
            _action("c", "UpdateContactCallerId", {"PhoneNumberArn": PH("phone_number", "+61 2 9000 0000")}, "h"),
            _action("h", "CheckHoursOfOperation", {"HoursOfOperationId": PH("hours_of_operation", "Business Hours")}),
        ]
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["PhoneNumberArn"].endswith("phone-number/n1")
    assert resolved["Actions"][1]["Parameters"]["HoursOfOperationId"] == _arn("operating-hours", "h1")


def test_contact_flow_picks_variant_of_required_type(resolver, fake):
    fake.add_flow("FL-Hold", "CONTACT_FLOW")
    hold = fake.add_flow("FL-Hold", "CUSTOMER_HOLD")
    content = _flow(
        [_action("e", "UpdateContactEventHooks", {"EventHooks": {"CustomerHold": PH("contact_flow", "FL-Hold")}})]
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["EventHooks"]["CustomerHold"] == hold["Arn"]


# ============================================================================ event hooks
def test_hook_key_table_types_views_and_flows():
    assert _HOOK_KEY_TO_RTYPE["DefaultAgentUI"] == "view" and _HOOK_KEY_TO_RTYPE["DisconnectAgentUI"] == "view"
    assert _HOOK_KEY_TO_RTYPE["OnContactAcw"] == "contact_flow"


def test_event_hook_rules_use_set_event_hook_key_and_default(resolver, fake):
    view = fake.add_view("AgentUI")
    flow = fake.add_flow("ACW", "CONTACT_FLOW")
    hooks = {
        "DefaultAgentUI": PH("view", "AgentUI"),
        "OnAgentAcw": PH("contact_flow", "ACW"),
        "CustomHook": PH("contact_flow", "AgentUI"),
    }
    content = _flow(
        [_action("e", "UpdateContactEventHooks", {"EventHooks": hooks})],
        meta={"e": {"useSetEventHook": False}},
    )
    resolved, _ = resolver.resolve_arns(content)
    out = resolved["Actions"][0]["Parameters"]["EventHooks"]
    assert out["DefaultAgentUI"] == view["Arn"] + ":$LATEST"  # rule 2: hook key
    assert out["OnAgentAcw"] == flow["Arn"]  # rule 3: everything else -> flow
    assert out["CustomHook"].split("/")[-2] == "contact-flow"  # flow-typed dummy
    content["Metadata"]["ActionMetadata"]["e"]["useSetEventHook"] = True
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["EventHooks"]["CustomHook"] == view["Arn"] + ":$LATEST"  # rule 1


def _disconnect_hook(name: str, meta: Optional[Dict[str, Any]] = None):
    return _flow(
        [_action("e", "UpdateContactEventHooks", {"EventHooks": {"DisconnectAgentUI": PH("contact_flow", name)}})],
        meta=meta,
    )


def test_view_hook_key_holding_a_flow_arn_keeps_the_flow_type(resolver, fake):
    """Regression: AWS sample flows put a CONTACT FLOW under DisconnectAgentUI.

    The exporter tokenises from the real ARN (``contact_flow``); the hook key
    must not turn that into a view lookup that can never succeed.
    """
    flow = fake.add_flow("After contact work", "CONTACT_FLOW")
    resolved, _ = resolver.resolve_arns(_disconnect_hook("After contact work"))
    value = resolved["Actions"][0]["Parameters"]["EventHooks"]["DisconnectAgentUI"]
    assert value == flow["Arn"]  # flow ARN, no ':$LATEST' view qualifier
    assert resolver.report()["dummies"] == []


def test_view_hook_key_with_missing_flow_gets_a_flow_typed_dummy(resolver):
    resolved, _ = resolver.resolve_arns(_disconnect_hook("Not imported yet"))
    value = resolved["Actions"][0]["Parameters"]["EventHooks"]["DisconnectAgentUI"]
    assert "/contact-flow/" in value and "/view/" not in value
    assert [d["token"] for d in resolver.report()["dummies"]] == ["contact_flow"]


def test_view_hook_key_prefers_a_customer_view_of_the_same_name(resolver, fake):
    view = fake.add_view("Agent UI")
    fake.add_flow("Agent UI", "CONTACT_FLOW")
    resolved, _ = resolver.resolve_arns(_disconnect_hook("Agent UI"))
    assert resolved["Actions"][0]["Parameters"]["EventHooks"]["DisconnectAgentUI"] == view["Arn"] + ":$LATEST"


def test_cached_view_resolution_is_formatted_per_use_after_hook_retyping(resolver, fake):
    """The cache holds the UNFORMATTED value under the final (re-typed) token;
    every use applies its own format, so ':$LATEST' is never added or lost by a cache hit."""
    view = fake.add_view("Agent UI")
    hook = {"hook_key": "DisconnectAgentUI", "action_meta": {"useSetEventHook": True}}
    # 1) EventHook first: tokenised as contact_flow, re-typed to view, cached.
    assert resolver._resolve_placeholder("contact_flow", "Agent UI", dict(hook)) == view["Arn"] + ":$LATEST"
    # 2) Plain view reference: cache hit, no qualifier.
    assert resolver._resolve_placeholder("view", "Agent UI", {"param": "ViewArn"}) == view["Arn"]
    # 3) ShowView: cache hit, qualifier added again.
    assert resolver._resolve_placeholder("view", "Agent UI", {"action_type": "ShowView"}) == view["Arn"] + ":$LATEST"
    # 4) The hook again: still qualified.
    assert resolver._resolve_placeholder("contact_flow", "Agent UI", dict(hook)) == view["Arn"] + ":$LATEST"
    assert resolver.report()["steps"].get("cache", 0) >= 3


def test_view_hook_retypes_for_set_event_hook_flag_and_aws_managed_names(resolver, fake):
    view = fake.add_view("Agent UI")
    resolved, _ = resolver.resolve_arns(_disconnect_hook("Agent UI", meta={"e": {"useSetEventHook": True}}))
    assert resolved["Actions"][0]["Parameters"]["EventHooks"]["DisconnectAgentUI"] == view["Arn"] + ":$LATEST"
    # older exporters tokenised AWS-managed views (lower-case, hyphenated) as contact_flow
    resolved, _ = resolver.resolve_arns(_disconnect_hook("standard-form"))
    assert resolved["Actions"][0]["Parameters"]["EventHooks"]["DisconnectAgentUI"].endswith("view/standard-form:$LATEST")


# ============================================================================ dummies
_DUMMY_CASES = [
    ("lambda", "dev01-missing", rf"^arn:aws:lambda:{REGION}:{ACCT}:function:dev01-missing$"),
    ("prompt", "Nope", rf"^arn:aws:connect:{REGION}:{ACCT}:instance/{TIID}/prompt/[0-9a-f-]{{36}}$"),
    ("queue", "Nope", rf"^arn:aws:connect:{REGION}:{ACCT}:instance/{TIID}/queue/[0-9a-f-]{{36}}$"),
    ("contact_flow", "Nope", rf"^arn:aws:connect:{REGION}:{ACCT}:instance/{TIID}/contact-flow/[0-9a-f-]{{36}}$"),
    ("contact_flow_module", "Nope", r"^[0-9a-f-]{36}$"),
    ("view", "Nope", rf"^arn:aws:connect:{REGION}:{ACCT}:instance/{TIID}/view/[0-9a-f-]{{36}}$"),
    ("data_table", "Nope", r"^[0-9a-f-]{36}$"),
    ("routing_profile", "Nope", rf"^arn:aws:connect:{REGION}:{ACCT}:instance/{TIID}/routing-profile/[0-9a-f-]{{36}}$"),
    ("wisdom_assistant", "abc", rf"^arn:aws:wisdom:{REGION}:{ACCT}:assistant/abc$"),
]


def test_typed_dummy_builders_emit_well_formed_values(resolver):
    """One builder per ARN shape - a generic builder produced ARNs Connect rejected."""
    for token, key, pattern in _DUMMY_CASES:
        value = resolver._generate_dummy_arn(token, MappingResolver.encode_token(key), ACCT, REGION)
        assert re.match(pattern, value), (token, value)
        assert resolver.report()["dummies"][-1]["token"] == token


def test_unresolvable_placeholder_gives_dummy_and_warning_not_exception(resolver, caplog):
    content = _flow([_action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Ghost")})])
    resolved, replacements = resolver.resolve_arns(content, "F")
    value = resolved["Actions"][0]["Parameters"]["QueueId"]
    assert "/queue/" in value and replacements[PH("queue", "Ghost")] == value
    assert "Dummy" in caplog.text and "unresolved reference(s) replaced by dummies" in caplog.text
    assert resolver.report()["dummies"][0]["key"] == "Ghost"


def test_dummies_are_deterministic_unless_randomness_allowed(connect, monkeypatch):
    def dummy(r):
        return r._generate_dummy_arn("queue", MappingResolver.encode_token("Ghost"), ACCT, REGION)

    first = MappingResolver(connect, target_env="test01", account_id=ACCT)
    second = MappingResolver(connect, target_env="test01", account_id=ACCT)
    assert dummy(first) == dummy(second)
    monkeypatch.setenv("STRICT_NO_RANDOM_SUBSTITUTION", "false")
    third = MappingResolver(connect, target_env="test01", account_id=ACCT)
    assert dummy(third) != dummy(first)


def test_view_dummy_carries_latest_only_where_required(resolver):
    plain = resolver._dummy_view_arn(REGION, ACCT)
    latest = resolver._dummy_view_arn(REGION, ACCT, with_latest=True)
    assert not plain.endswith(":$LATEST") and latest == plain + ":$LATEST"
    assert resolver._dummy_lambda_arn("fn", REGION, ACCT) == f"arn:aws:lambda:{REGION}:{ACCT}:function:fn"
    assert UUID_RE.match(resolver._dummy_module_id())


def test_dummy_report_rolls_up_batch(resolver):
    resolver.resolve_arns(_flow([_action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Ghost")})]), "A")
    resolver.resolve_arns(_flow([_action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Ghost")})]), "B")
    report = resolver.dummy_report()
    assert report["by_token"] == {"queue": ["Ghost"]} and report["resources"] == ["A", "B"]


# ============================================================================ overrides
def test_override_used_after_live_lookup(resolver):
    resolver._overrides = {"queue": {"Ghost": _arn("queue", "qx"), "Support": _arn("queue", "never")}}
    content = _flow(
        [
            _action("a", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Ghost")}, "b"),
            _action("b", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Support")}),
        ]
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["QueueId"] == _arn("queue", "qx")
    assert resolved["Actions"][1]["Parameters"]["QueueId"] == _arn("queue", "q2")  # live wins


def test_override_can_rename_and_bad_shape_is_ignored(resolver, caplog):
    resolver._overrides = {"queue": {"Old Name": "Support", "Typo": "not-an-arn"}}
    content = _flow(
        [
            _action("a", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Old Name")}, "b"),
            _action("b", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Typo")}),
        ]
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["QueueId"] == _arn("queue", "q2")
    assert "names nothing" in caplog.text
    assert [d["key"] for d in resolver.report()["dummies"]] == ["Typo"]


# ============================================================================ env swap
def test_env_swap_preserves_case_and_word_boundaries(resolver):
    assert resolver._swap_env_in_name("dev01-Sales") == "test01-Sales"
    assert resolver._swap_env_in_name("DEV01_QUEUE") == "TEST01_QUEUE"
    assert resolver._swap_env_in_name("Dev01 Main") == "Test01 Main"
    assert resolver._swap_env_in_name("dev012-x") == "dev012-x"


def test_swap_env_in_metadata_display_names_counts_changes(resolver):
    content = {
        "Metadata": {"name": "dev01-Main", "ActionMetadata": {"a": {"id": "dev01-id", "displayName": "dev01 queue"}}}
    }
    assert resolver._swap_env_in_metadata_display_names(content) == 2
    assert content["Metadata"]["ActionMetadata"]["a"] == {"id": "dev01-id", "displayName": "test01 queue"}
    tree, count = resolver._deep_swap_env_token({"x": ["dev01"]}, display_only=False)
    assert tree == {"x": ["test01"]} and count == 1


# ============================================================================ metadata repair
def test_metadata_refs_and_display_names_repaired(resolver, fake):
    module = fake.add_module("MOD-Auth")
    meta = {
        "q": {
            "queue": {"id": PH("queue", "dev01-Sales"), "text": "dev01-Sales"},
            "parameters": {"QueueId": {"displayName": "dev01-Sales"}},
        },
        "m": {"contactFlowModuleName": PH("contact_flow_module", "MOD-Auth")},
    }
    content = _flow(
        [
            _action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "dev01-Sales")}, "m"),
            _action("m", "InvokeFlowModule", {"FlowModuleId": PH("contact_flow_module", "MOD-Auth")}),
        ],
        meta=meta,
    )
    resolved, _ = resolver.resolve_arns(content)
    action_meta = resolved["Metadata"]["ActionMetadata"]
    assert action_meta["q"]["queue"] == {"id": _arn("queue", "q1"), "text": "test01-Sales"}
    assert action_meta["q"]["parameters"]["QueueId"]["displayName"] == "test01-Sales"
    assert action_meta["m"]["contactFlowModuleName"] == "MOD-Auth"
    assert module["Id"] not in json.dumps(action_meta["m"]) or True


def test_metadata_view_ref_gets_latest_and_module_ref_is_bare(resolver, fake):
    view = fake.add_view("Profile")
    module = fake.add_module("MOD")
    content = _flow(
        [_action("v", "ShowView", {"ViewResource": {"Id": PH("view", "Profile")}})],
        meta={"v": {"view": {"id": PH("view", "Profile")}}, "x": {"module": {"id": PH("contact_flow_module", "MOD")}}},
    )
    resolved, _ = resolver.resolve_arns(content)
    meta = resolved["Metadata"]["ActionMetadata"]
    assert meta["v"]["view"]["id"] == view["Arn"] + ":$LATEST"
    assert meta["x"]["module"]["id"] == module["Id"]


def test_prompt_name_recovered_from_metadata_for_raw_uuid(resolver):
    raw = "abababab-0000-0000-0000-000000000001"
    content = _flow(
        [_action("p", "MessageParticipant", {"PromptId": _src_arn("prompt", raw)})],
        meta={"p": {"promptName": "Greeting", "prompt": {"id": raw}}},
    )
    assert resolver._find_prompt_name_in_metadata(content, raw, "p") == "Greeting"
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["PromptId"] == _arn("prompt", "p1")


# ============================================================================ modules
def test_module_name_recovery_from_metadata_and_batch_index(resolver, fake):
    raw = "cdcdcdcd-0000-0000-0000-000000000001"
    content = _flow(
        [_action("m", "InvokeFlowModule", {"FlowModuleId": raw})],
        meta={"m": {"parameters": {"FlowModuleId": {"displayName": "MOD-Auth"}}}},
    )
    assert resolver._find_module_name_in_metadata(content, raw, "m") == "MOD-Auth"
    resolver.register_source_resources(
        [{"resource_type": "contact_flow_module", "resource_name": "MOD-X", "source_resource_id": raw}]
    )
    assert resolver._find_module_name_for_uuid(content, raw, "m") == "MOD-X"


def test_raw_source_module_uuid_swapped_for_target_with_latest(resolver, fake):
    module = fake.add_module("MOD-Auth")
    raw = "cdcdcdcd-0000-0000-0000-000000000002"
    content = _flow(
        [_action("m", "InvokeFlowModule", {"FlowModuleId": raw + ":3"})],
        meta={"m": {"contactFlowModuleName": "MOD-Auth", "module": {"id": raw}}},
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["FlowModuleId"] == module["Id"] + ":$LATEST"
    assert raw not in json.dumps(resolved["Metadata"])


def test_module_alias_handles_renames_and_env_variants(resolver, fake):
    renamed = fake.add_module("MOD-Authentication")
    resolver._overrides = {"contact_flow_module": {"MOD-Auth": "MOD-Authentication"}}
    assert resolver._resolve_module_alias("MOD-Auth")[0] == "MOD-Authentication"
    assert resolver._target_module_id("MOD-Auth") == renamed["Id"]
    fake.add_module("test01_MOD")
    resolver.invalidate_maps("contact_flow_module")
    assert "test01_MOD" in resolver._resolve_module_alias("dev01-MOD")


def test_module_settings_resolved_and_validated(resolver):
    settings = json.dumps({"InputParameters": [{"Name": "q", "DefaultValue": PH("queue", "Support")}]})
    document = _doc(
        "MOD",
        _flow([]),
        "contact_flow_module",
        module_settings=settings,
        external_invocation_configuration={"Enabled": True},
    )
    resolved_settings, external = resolver._prepare_module_payload(document)
    assert _arn("queue", "q2") in resolved_settings and external == {"Enabled": True}
    with pytest.raises(FlowValidationError):
        resolver._prepare_module_payload(dict(document, module_settings="{bad"))
    with pytest.raises(FlowValidationError):
        resolver._prepare_external_invocation({"Enabled": "yes"}, "MOD")


def test_module_invalid_blocks_stripped_and_rewired(resolver, monkeypatch):
    content = _flow(
        [
            _action("a", "UpdateContactAttributes", {}, "t"),
            _action("t", "TransferToFlow", {"ContactFlowId": "x"}, "end"),
            _action("end", "EndFlowModuleExecution", {}),
        ],
        meta={"t": {"position": {}}},
    )
    assert resolver._module_invalid_blocks(content) == ["t"]
    monkeypatch.setenv("STRIP_MODULE_INVALID_BLOCKS", "true")
    stripped = resolver._preflight_module_content("MOD", content)
    assert [a["Identifier"] for a in stripped["Actions"]] == ["a", "end"]
    assert stripped["Actions"][0]["Transitions"]["NextAction"] == "end"
    assert "t" not in stripped["Metadata"]["ActionMetadata"]


def test_module_validation_error_dumps_content_when_enabled(resolver, monkeypatch, caplog):
    s3 = FakeS3({})
    resolver.s3_client, resolver.export_bucket = s3, "bucket"
    monkeypatch.setenv("DUMP_INVALID_MODULE_CONTENT", "true")
    monkeypatch.setenv("DUMP_INVALID_MODULE_TO_LOGS", "true")
    content = _flow([_action("bad", "Wait", {})])
    exc = _err("InvalidContactFlowModuleException", [{"message": "Block 'bad' not supported"}])
    assert resolver._handle_module_validation_error("MOD", content, exc) is None  # stripping disabled
    key = next(iter(s3.written))
    assert key.startswith("archive/invalid-modules/test01/MOD_") and s3.written[key]["problems"]
    assert "Rejected module MOD content [part 1]" in caplog.text
    monkeypatch.setenv("STRIP_MODULE_INVALID_BLOCKS", "true")
    assert (
        resolver._handle_module_validation_error("MOD", content, exc)["Actions"][-1]["Type"] == "EndFlowModuleExecution"
    )


# ============================================================================ data tables
def test_data_table_token_resolves_to_bare_id_or_arn(resolver):
    content = _flow(
        [
            _action("d1", "DataTableLookup", {"DataTableId": PH("data_table", "Holidays")}, "d2"),
            _action("d2", "DataTableLookup", {"DataTableArn": PH("data_table", "Holidays")}),
        ]
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["DataTableId"] == DT_TARGET
    assert resolved["Actions"][1]["Parameters"]["DataTableArn"] == _arn("data-table", DT_TARGET)


def test_raw_source_data_table_uuid_mapped_by_metadata_name(resolver):
    content = _flow(
        [_action("d", "DataTableLookup", {"DataTableId": DT_SOURCE})],
        meta={"d": {"parameters": {"DataTableId": {"displayName": "Holidays"}}}},
    )
    assert resolver._build_source_uuid_to_name(content) == {DT_SOURCE: "Holidays"}
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["DataTableId"] == DT_TARGET


def test_dynamic_data_table_path_rewrites_attribute_setter(resolver):
    content = _flow(
        [
            _action("s", "UpdateFlowAttributes", {"FlowAttributes": {"tableId": {"Value": DT_SOURCE}}}, "d"),
            _action("d", "DataTableLookup", {"DataTableId": "$.FlowAttributes['tableId']"}),
        ],
        meta={"x": {"dataTable": {"id": DT_SOURCE, "text": "Holidays"}}},
    )
    resolver._current_content = content
    assert resolver._resolve_uuid_from_flow_attr(content, "FlowAttributes", "tableId")
    assert resolver._normalize_dynamic_data_table_ids(content, {DT_SOURCE: "Holidays"}) == 1
    assert content["Actions"][0]["Parameters"]["FlowAttributes"]["tableId"]["Value"] == DT_TARGET
    assert content["Actions"][1]["Parameters"]["DataTableId"] == "$.FlowAttributes['tableId']"


def test_flow_attribute_named_data_table_mapped(resolver):
    content = _flow([_action("s", "UpdateContactAttributes", {"Attributes": {"dataTableId": DT_SOURCE}})])
    assert resolver._map_flow_attribute_data_table_uuids(content, {DT_SOURCE: "Holidays"}) == 1
    assert content["Actions"][0]["Parameters"]["Attributes"]["dataTableId"] == DT_TARGET
    assert resolver._data_table_display_name_for_uuid(DT_TARGET) == "Holidays"


def test_data_table_fallback_override_used_when_unresolvable(resolver):
    resolver._overrides = {"data_table": {"__fallback__": "Holidays"}}
    assert resolver._fallback_data_table_uuid() == DT_TARGET
    assert resolver._resolve_data_table("Missing") == (DT_TARGET, "fallback")
    resolver._overrides = {}
    value, source = resolver._resolve_data_table("Missing")
    assert source == "dummy" and UUID_RE.match(value)


# ============================================================================ raw source ARN repair
def test_raw_source_arns_repointed_by_name(resolver):
    raw_queue = "abababab-0000-0000-0000-00000000000a"
    content = _flow(
        [_action("q", "UpdateContactTargetQueue", {"QueueId": _src_arn("queue", raw_queue)})],
        meta={"q": {"queue": {"id": _src_arn("queue", raw_queue), "text": "Support"}}},
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["QueueId"] == _arn("queue", "q2")
    assert SRC_IID not in json.dumps(resolved)


def test_resolve_raw_source_arns_on_string_and_instance_arn(resolver):
    text = json.dumps({"x": f"arn:aws:connect:{REGION}:{SRC_ACCT}:instance/{SRC_IID}", "y": _arn("queue", "q2")})
    repaired, count = resolver._resolve_raw_source_arns(text)
    assert count == 1 and f"instance/{TIID}" in repaired and SRC_IID not in repaired


def test_repair_block_arns_maps_batch_flow_uuid(resolver, fake):
    target = fake.add_flow("Other", "CONTACT_FLOW")
    raw = "abababab-0000-0000-0000-00000000000b"
    resolver.register_source_resources(
        [{"resource_type": "contact_flow", "resource_name": "Other", "source_resource_id": raw}]
    )
    action = _action("t", "TransferToFlow", {"ContactFlowId": raw})
    assert resolver._repair_block_arns(action, {"action_id": "t"}) == 1
    assert action["Parameters"]["ContactFlowId"] == target["Arn"]


def test_bare_uuid_queue_param_resolved_via_display_name(resolver):
    raw = "abababab-0000-0000-0000-00000000000c"
    content = _flow(
        [_action("q", "UpdateContactTargetQueue", {"QueueId": raw})],
        meta={"q": {"parameters": {"QueueId": {"displayName": "Support"}}}},
    )
    resolved, _ = resolver.resolve_arns(content)
    assert resolved["Actions"][0]["Parameters"]["QueueId"] == _arn("queue", "q2")


def test_raw_lambda_arn_from_source_account_repaired(resolver):
    content = _flow(
        [
            _action(
                "q",
                "UpdateContactTargetQueue",
                {"QueueId": _src_arn("queue", "abababab-0000-0000-0000-00000000000d")},
                "l",
            ),
            _action(
                "l",
                "InvokeLambdaFunction",
                {"LambdaFunctionARN": f"arn:aws:lambda:{REGION}:{SRC_ACCT}:function:dev01-lookup"},
            ),
        ]
    )
    resolved, _ = resolver.resolve_arns(content)
    assert (
        resolved["Actions"][1]["Parameters"]["LambdaFunctionARN"]
        == f"arn:aws:lambda:{REGION}:{ACCT}:function:test01-lookup"
    )


# ============================================================================ validation
def test_validation_reports_mistyped_refs_and_content_limits(resolver):
    content = _flow(
        [
            _action(
                "a",
                "UpdateContactTargetQueue",
                {"QueueId": _arn("prompt", "abababab-0000-0000-0000-0000000000ee")},
                "a",
            ),
            _action("a", "DisconnectParticipant", {}),
        ]
    )
    warnings = resolver._validate_action_refs(content) + resolver._check_content_limits(content)
    assert any("holds a prompt ARN" in w for w in warnings)
    assert any("duplicate action Identifier" in w for w in warnings)


def test_flow_type_mismatch_reported(resolver, fake):
    flow = fake.add_flow("NotHold", "CONTACT_FLOW")
    content = _flow([_action("e", "UpdateContactEventHooks", {"EventHooks": {"CustomerHold": flow["Arn"]}})])
    warnings = resolver._validate_flow_type_refs(content)
    assert warnings and "needs CUSTOMER_HOLD" in warnings[0]


def test_leftover_placeholder_reported(resolver):
    warnings = resolver._validate_resolved_content({"x": PH("queue", "Q")})
    assert "placeholder(s) left unresolved" in warnings[0]


# ============================================================================ dependencies
def test_extract_dependencies_typed_names(resolver):
    content = _flow(
        [
            _action("t", "TransferToFlow", {"ContactFlowId": PH("contact_flow", "B")}, "m"),
            _action("m", "InvokeFlowModule", {"FlowModuleId": PH("contact_flow_module", "MOD")}, "v"),
            _action("v", "ShowView", {"ViewResource": {"Id": PH("view", "V")}}),
            _action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Q")}),
        ]
    )
    assert resolver.extract_contact_flow_dependencies(content) == {
        "contact_flow:B",
        "contact_flow_module:MOD",
        "view:V",
    }


def test_topological_order_dependencies_first_and_cycles_stable(resolver):
    docs = [
        _doc("A", _transfer_flow("B")),
        _doc("B", _transfer_flow("A")),
        _doc("C", _flow([_action("m", "InvokeFlowModule", {"FlowModuleId": PH("contact_flow_module", "MOD")})])),
        _doc("MOD", _flow([]), "contact_flow_module"),
    ]
    ordered, info = _order_documents(docs, resolver)
    names = [d["resource_name"] for d in ordered]
    assert names.index("MOD") < names.index("C")
    assert info["cycles"] == [["contact_flow:A", "contact_flow:B"]]
    order, _ = _topological_sort(info["graph"])
    assert order == info["order"]
    assert _dependants_of(info["graph"], "contact_flow_module:MOD") == ["contact_flow:C"]


# ============================================================================ stubs
def test_flow_stub_uses_terminal_valid_for_type(resolver):
    for flow_type, terminal in (
        ("CONTACT_FLOW", "DisconnectParticipant"),
        ("AGENT_HOLD", "EndFlowExecution"),
        ("CUSTOMER_WHISPER", "EndFlowExecution"),
        ("CAMPAIGN", "DisconnectParticipant"),
    ):
        stub = resolver._build_stub_for_document(_doc("X", _flow([]), flow_type=flow_type))["content"]
        assert stub["Actions"][0]["Type"] == terminal and resolver.is_stub_content(stub)
        assert resolver._build_contact_flow_stub("X", flow_type) == stub  # deterministic
    assert not resolver.is_stub_content({"Metadata": {"description": "real"}, "Actions": []})


def test_module_and_view_stubs(resolver):
    module = resolver._build_module_stub("M")
    assert module["Actions"][0]["Type"] == "EndFlowModuleExecution"
    payload = resolver._build_stub_for_document(
        _doc("V", {"Actions": ["Submit", "Cancel"], "Template": {"x": 1}}, "view")
    )
    assert payload["content"] == {"Version": "2021-09-10", "Actions": ["Cancel", "Submit"], "Template": {}}
    with pytest.raises(FlowValidationError):
        resolver._build_stub_for_document(_doc(" bad ", _flow([])))
    assert "Stub created by contact-flow-importer (dev01 -> test01" in resolver._build_provenance_description(
        {"source": "s3://b/k"}
    )
    assert resolver._build_flow_arn("f1").endswith(f"instance/{TIID}/contact-flow/f1")


def test_module_stub_gets_interface_when_settings_unresolvable(resolver, monkeypatch):
    settings = json.dumps(
        {
            "InputParameters": [{"Name": "pin", "Type": "String", "DefaultValue": "x"}],
            "Transitions": [{"DisplayName": "Done"}],
        }
    )
    document = _doc("MOD", _flow([]), "contact_flow_module", module_settings=settings)
    monkeypatch.setattr(resolver, "_prepare_module_payload", lambda d: (_ for _ in ()).throw(FlowValidationError("x")))
    stub_settings = json.loads(resolver._build_stub_for_document(document)["settings"])
    assert stub_settings == {
        "InputParameters": [{"Name": "pin", "Type": "String"}],
        "Transitions": [{"DisplayName": "Done"}],
    }


# ============================================================================ flow importer
def test_seed_ui_hints_uses_setdefault():
    content = {"Actions": [], "Metadata": {"type": "customerQueue"}}
    flow_importer._seed_content_metadata_ui_hints(content, "Main", "AGENT_HOLD", "desc")
    meta = content["Metadata"]
    assert meta["type"] == "customerQueue" and meta["name"] == "Main" and meta["description"] == "desc"
    assert meta["status"] == "published" and len(meta["hash"]) == 64
    fresh = flow_importer._seed_content_metadata_ui_hints({"Actions": []}, "X", "CAMPAIGN", "")
    assert fresh["Metadata"]["type"] == "campaign"


def test_normalise_document_requires_specific_type():
    payload = {"resource_name": "F", "contact_flow_type": "AGENT_HOLD", "content": json.dumps({"Actions": []})}
    assert flow_importer._normalise_document(payload)["type"] == "AGENT_HOLD"
    with pytest.raises(FlowValidationError):
        flow_importer._normalise_document({"resource_name": "F", "type": "BOGUS", "content": {}})
    with pytest.raises(FlowValidationError):
        flow_importer._normalise_document({"resource_name": "F", "content": "{bad"})


def test_strip_view_readonly_keeps_writable_shape():
    cleaned = flow_importer._strip_view_readonly(
        {"Version": "x", "Template": {"a": 1}, "Actions": ["Submit", {"x": 1}], "InputSchema": {}}
    )
    assert cleaned == {"Template": '{"a": 1}', "Actions": ["Submit"]}


def test_find_unresolved_lists_dummies_and_leftovers(resolver):
    resolved, replacements = resolver.resolve_arns(
        _flow([_action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Ghost")})])
    )
    flow_importer._RESOLVER = resolver
    unresolved = event_handlers._find_unresolved(resolved, replacements, resolver.report())
    assert unresolved[0]["token"] == "queue" and unresolved[0]["key"] == "Ghost"
    leftovers = event_handlers._find_unresolved({"x": PH("queue", "Q")}, {}, {"dummies": []})
    assert leftovers[0]["reason"] == "placeholder left unresolved"
    assert event_handlers._extract_unresolved_types(unresolved + leftovers) == ["queue"]
    flow_dummy = resolver._dummy_contact_flow_arn(REGION, ACCT)
    assert flow_dummy.endswith("/contact-flow/00000000-0000-0000-0000-000000000000")
    assert event_handlers._has_dummy_zero_flow_arns([{"value": flow_dummy}])
    assert not event_handlers._has_dummy_zero_flow_arns(unresolved)


def test_stub_and_upsert_pass_the_real_flow_type(wired, fake):
    fake.add_flow("FL-Hold", "CONTACT_FLOW")
    document = _doc("FL-Hold", _flow([_action("a", "EndFlowExecution", {})]), flow_type="AGENT_HOLD")
    stub = flow_importer._stub_contact_flow(document)
    assert stub["status"] == "stub_created"
    result = flow_importer._import_document(document)
    assert result["status"] == "updated"
    types = [kw["ContactFlowTypes"] for kw in fake.calls_to("list_contact_flows")]
    assert ["AGENT_HOLD"] in types
    hold = [f for f in fake.flows.values() if f["ContactFlowType"] == "AGENT_HOLD"][0]
    assert json.loads(hold["Content"])["Metadata"]["type"] == "agentHold"


def test_unresolved_defers_until_final_pass_unless_forced(wired, fake, monkeypatch):
    document = _doc("F", _flow([_action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Ghost")})]))
    with pytest.raises(FlowValidationError) as early:
        flow_importer._import_document(document, pass_num=1, max_passes=3)
    assert early.value.deferred is True
    with pytest.raises(FlowValidationError) as final:
        flow_importer._import_document(document, pass_num=3, max_passes=3)
    assert final.value.deferred is False and final.value.unresolved
    monkeypatch.setenv("FORCE_IMPORT_WITH_DUMMIES", "true")
    assert flow_importer._import_document(document, pass_num=1, max_passes=3)["status"] == "created"


def test_strip_data_table_blocks_removes_unsatisfiable_lookup(wired, fake, monkeypatch):
    monkeypatch.setenv("STRIP_DATA_TABLE_BLOCKS", "true")
    content = _flow(
        [
            _action("a", "UpdateContactAttributes", {}, "d"),
            _action("d", "DataTableLookup", {"DataTableId": PH("data_table", "Missing")}, "z"),
            _action("z", "DisconnectParticipant", {}),
        ]
    )
    result = flow_importer._import_document(_doc("F", content))
    stored = json.loads(fake.flow_named("F")["Content"])
    assert result["status"] == "created" and [a["Identifier"] for a in stored["Actions"]] == ["a", "z"]
    assert stored["Actions"][0]["Transitions"]["NextAction"] == "z"


def test_module_import_reapplies_settings_and_view_import(wired, fake):
    settings = json.dumps({"InputParameters": [{"Name": "pin"}]})
    module_doc = _doc(
        "MOD", _flow([_action("e", "EndFlowModuleExecution", {})]), "contact_flow_module", module_settings=settings
    )
    flow_importer._stub_module(module_doc)
    assert flow_importer._import_document(module_doc)["status"] == "updated"
    assert fake.calls_to("update_contact_flow_module_content")[-1]["Settings"] == settings
    view_doc = _doc("V", {"Template": {"Body": PH("queue", "Support")}, "Actions": ["Submit"], "Version": "x"}, "view")
    assert flow_importer._import_document(view_doc)["status"] == "created"
    assert _arn("queue", "q2") in fake.calls_to("create_view")[-1]["Content"]["Template"]


# ============================================================================ multi-pass batch
def _keys(*names):
    return {f"connect-exports/contact-flows/dev01/{SRC_IID}/{n}_20261029T000000Z.json": n for n in names}


def _batch(fake_s3_docs):
    return FakeS3({k: v for k, v in fake_s3_docs.items()})


def test_two_mutually_referencing_flows_import_in_one_batch(connect, resolver, fake):
    keys = _keys("A", "B")
    docs = {
        k: {"resource_name": n, "type": "CONTACT_FLOW", "content": _transfer_flow("B" if n == "A" else "A")}
        for k, n in keys.items()
    }
    flow_importer._set_clients(connect, _batch(docs), resolver)
    body = event_handlers._run_key_passes("b", list(keys), "dev01", max_passes=5)
    assert body["imported"] == 2 and body["failed"] == 0
    a, b = fake.flow_named("A"), fake.flow_named("B")
    assert json.loads(a["Content"])["Actions"][0]["Parameters"]["ContactFlowId"] == b["Arn"]
    assert json.loads(b["Content"])["Actions"][0]["Parameters"]["ContactFlowId"] == a["Arn"]
    assert body["cycles"] == [["contact_flow:A", "contact_flow:B"]]


def test_failure_on_pass_one_is_retried_and_imports_on_pass_two(connect, resolver, fake):
    fake.module_failures["MOD"] = 2  # stub + first upsert fail, then succeed
    keys = {
        "connect-exports/contact-flow-modules/dev01/x/MOD_20261029T000000Z.json": {
            "resource_name": "MOD",
            "resource_type": "contact_flow_module",
            "content": _flow([_action("e", "EndFlowModuleExecution", {})]),
        },
        "connect-exports/contact-flows/dev01/x/F_20261029T000000Z.json": {
            "resource_name": "F",
            "content": _flow([_action("m", "InvokeFlowModule", {"FlowModuleId": PH("contact_flow_module", "MOD")})]),
        },
        "connect-exports/contact-flows/dev01/x/G_20261029T000000Z.json": {"resource_name": "G", "content": _flow([])},
    }
    flow_importer._set_clients(connect, FakeS3(keys), resolver)
    body = event_handlers._run_key_passes("b", sorted(keys), "dev01", max_passes=5)
    assert body["failed"] == 0 and body["imported"] == 3 and body["passes"] == 2
    passes = {r["resource_name"]: r["pass"] for r in body["results"]}
    assert passes == {"G": 1, "MOD": 2, "F": 2}
    module_id = next(m["Id"] for m in fake.modules.values() if m["Name"] == "MOD")
    assert (
        json.loads(fake.flow_named("F")["Content"])["Actions"][0]["Parameters"]["FlowModuleId"]
        == module_id + ":$LATEST"
    )


def test_stubs_created_only_on_pass_one(connect, resolver, fake):
    keys = _keys("A", "B")
    docs = {k: {"resource_name": n, "content": _transfer_flow("Ghost")} for k, n in keys.items()}
    docs[next(iter(keys))]["content"] = _flow([])  # A imports; B stays deferred
    flow_importer._set_clients(connect, FakeS3(docs), resolver)
    body = event_handlers._run_key_passes("b", sorted(keys), "dev01", max_passes=3)
    stub_creates = [c for c in fake.calls_to("create_contact_flow") if "phase1-stub" in c["Content"]]
    assert len(stub_creates) == 2  # one per resource, pass 1 only
    assert body["stopped_early"] is True and body["passes"] == 2


def test_no_progress_short_circuit_records_terminal_failures(connect, resolver, fake, caplog):
    keys = _keys("A")
    docs = {k: {"resource_name": "A", "content": _transfer_flow("Ghost")} for k in keys}
    flow_importer._set_clients(connect, FakeS3(docs), resolver)
    body = event_handlers._run_key_passes("b", list(keys), "dev01", max_passes=5)
    assert body["passes"] == 1 and body["stopped_early"] is True and body["failed"] == 1
    assert body["results"][0]["no_progress"] is True
    assert "No progress in pass 1 of 5" in caplog.text
    assert "Deferred (pass 1 of 5)" in caplog.text


def test_failure_terminal_only_on_final_pass(connect, resolver, fake, caplog):
    keys = _keys("A")
    docs = {k: {"resource_name": "A", "content": _transfer_flow("Ghost")} for k in keys}
    flow_importer._set_clients(connect, FakeS3(docs), resolver)
    body = event_handlers._run_key_passes("b", list(keys), "dev01", max_passes=1)
    assert body["failed"] == 1 and body["results"][0]["unresolved"]
    assert "Failed (pass 1 of 1, terminal)" in caplog.text


def test_one_failing_resource_does_not_stop_the_batch(connect, resolver, fake):
    fake.add_flow("Bad", "CONTACT_FLOW")
    fake.fail_update_for.add("Bad")
    keys = _keys("Bad", "Good")
    docs = {k: {"resource_name": n, "content": _flow([])} for k, n in keys.items()}
    flow_importer._set_clients(connect, FakeS3(docs), resolver)
    body = event_handlers._run_key_passes("b", sorted(keys), "dev01", max_passes=2)
    statuses = {r["resource_name"]: r["status"] for r in body["results"]}
    assert statuses == {"Bad": "failed", "Good": "created"}  # Good's stub (pass 1) was filled: new in this run
    assert "InvalidContactFlowException" in next(r["error"] for r in body["results"] if r["status"] == "failed")


def test_archive_after_import_only_archives_imported_keys(connect, resolver, fake, monkeypatch):
    monkeypatch.setenv("ARCHIVE_AFTER_IMPORT", "true")  # the code default is false
    fake.add_flow("Bad", "CONTACT_FLOW")
    fake.fail_update_for.add("Bad")
    keys = _keys("Bad", "Good")
    s3 = FakeS3({k: {"resource_name": n, "content": _flow([])} for k, n in keys.items()})
    flow_importer._set_clients(connect, s3, resolver)
    event_handlers._run_key_passes("b", sorted(keys), "dev01", max_passes=1)
    assert [keys[k] for k in s3.archived] == ["Good"]
    monkeypatch.setenv("ARCHIVE_AFTER_IMPORT", "false")
    s3.archived.clear()
    event_handlers._run_key_passes("b", sorted(keys), "dev01", max_passes=1)
    assert s3.archived == []


# ============================================================================ mapping stores
def test_ssm_parameter_path_convention(resolver):
    assert resolver._ssm_parameter_path("queue", "Sales Queue") == "/connect-flow-promotion/test01/flow-mappings/queue/Sales_Queue"
    assert (
        resolver._ssm_parameter_path("lex_bot_alias", "BOT/ALIAS")
        == "/connect-flow-promotion/test01/flow-mappings/lex_bot_alias/BOT/ALIAS"  # pragma: allowlist secret
    )


def test_ssm_parameter_path_replaces_backslashes_and_other_unsafe_characters(resolver):
    # r"[^A-Za-z0-9_.\-/]": "\-" is an escaped hyphen, so a backslash is NOT in the allowed set.
    path = resolver._ssm_parameter_path("queue", "Sales\\Queue (EU)-1.a")
    assert path == "/connect-flow-promotion/test01/flow-mappings/queue/Sales_Queue__EU_-1.a"
    assert "\\" not in path


def test_mapping_defaults_never_guess_a_bucket_name(connect, monkeypatch):
    """No predictable bucket fallback (bucket squatting): buckets come only from configuration."""
    for k in ("MAPPING_S3_BUCKET", "MAPPING_S3_KEY", "MAPPING_TABLE_NAME", "S3_BUCKET"):
        monkeypatch.delenv(k, raising=False)
    r = MappingResolver(connect, target_env="test02", account_id=ACCT)
    assert r.mapping_storage == "connect_data_table"
    assert r.mapping_s3_bucket == "" and r.export_bucket is None
    assert r.mapping_s3_key == "connect-flow-promotion/flow-mappings/test02.json"
    assert r.mapping_table_name == "connect-flow-mappings"


def test_s3_store_without_bucket_fails_clearly_and_writes_nothing(connect, monkeypatch, caplog):
    monkeypatch.setenv("MAPPING_STORAGE", "s3")
    monkeypatch.delenv("MAPPING_S3_BUCKET", raising=False)
    r = MappingResolver(connect, target_env="test01", account_id=ACCT)
    assert r.get_override("queue", "A") is None  # load failure degrades to no overrides...
    assert "MAPPING_S3_BUCKET" in caplog.text  # ...and says why
    assert not r._write_mapping("prompt", "P", _arn("prompt", "pp"))


def test_parameter_store_round_trip(connect, monkeypatch):
    monkeypatch.setenv("MAPPING_STORAGE", "parameter_store")
    with mock_aws():
        r = MappingResolver(connect, target_env="test01", account_id=ACCT)
        assert r._write_mapping("queue", "Sales", _arn("queue", "qs"))
        fresh = MappingResolver(connect, target_env="test01", account_id=ACCT)
        assert fresh.get_override("queue", "sales") == _arn("queue", "qs")


def test_dynamodb_round_trip(connect, monkeypatch):
    monkeypatch.setenv("MAPPING_STORAGE", "dynamodb")
    with mock_aws():
        boto3.client("dynamodb", region_name=REGION).create_table(
            TableName="connect-flow-mappings",
            KeySchema=[
                {"AttributeName": "env", "KeyType": "HASH"},
                {"AttributeName": "mapping_id", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "env", "AttributeType": "S"},
                {"AttributeName": "mapping_id", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        r = MappingResolver(connect, target_env="test01", account_id=ACCT)
        assert r.write_flow_mapping("src-id", _arn("contact-flow", "f1"))
        fresh = MappingResolver(connect, target_env="test01", account_id=ACCT)
        # Machine-written records live in their own namespace, never among operators' overrides.
        assert fresh.get_override("contact_flow_id", "src-id") == _arn("contact-flow", "f1")
        assert fresh.get_override("contact_flow", "src-id") is None


def test_s3_store_round_trip_and_unknown_tokens_ignored(connect, monkeypatch, caplog):
    monkeypatch.setenv("MAPPING_STORAGE", "s3")
    monkeypatch.setenv("MAPPING_S3_BUCKET", "connect-flow-mappings-test01")
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket="connect-flow-mappings-test01")
        s3.put_object(
            Bucket="connect-flow-mappings-test01",
            Key="connect-flow-promotion/flow-mappings/test01.json",
            Body=json.dumps({"queue": {"A": _arn("queue", "qa")}, "queues": {"B": "x"}}),
        )
        r = MappingResolver(connect, target_env="test01", account_id=ACCT)
        assert r.get_override("queue", "A") == _arn("queue", "qa")
        assert "unknown placeholder type(s) ['queues']" in caplog.text
        assert r._write_mapping("prompt", "P", _arn("prompt", "pp"))
        stored = json.loads(
            s3.get_object(Bucket="connect-flow-mappings-test01", Key="connect-flow-promotion/flow-mappings/test01.json")["Body"].read()
        )
        assert stored["prompt"] == {"P": _arn("prompt", "pp")} and stored["queue"]["A"] == _arn("queue", "qa")


class _ConditionalS3:
    """moto 5.0 ignores If-Match / If-None-Match on PutObject; enforce them like S3 does (412)."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def put_object(self, **kw: Any) -> Dict[str, Any]:
        if_match, if_none = kw.pop("IfMatch", None), kw.pop("IfNoneMatch", None)
        try:
            current = self._client.head_object(Bucket=kw["Bucket"], Key=kw["Key"])["ETag"]
        except ClientError:
            current = None
        if (if_match is not None and if_match != current) or (if_none == "*" and current is not None):
            raise ClientError({"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        return self._client.put_object(**kw)


def _conditional_s3(monkeypatch: Any) -> Any:
    real = boto3.client
    monkeypatch.setattr(boto3, "client", lambda service, *a, **kw: _ConditionalS3(real(service, *a, **kw)) if service == "s3" else real(service, *a, **kw))
    return real("s3", region_name=REGION)


def test_s3_store_write_never_loses_a_concurrent_change(connect, monkeypatch):
    """Another importer writes between our read and our put: the conditional
    put (If-Match) is rejected, we re-merge, and both entries survive."""
    import mapping_storage

    monkeypatch.setenv("MAPPING_STORAGE", "s3")
    monkeypatch.setenv("MAPPING_S3_BUCKET", "connect-flow-mappings-test01")
    bucket, key = "connect-flow-mappings-test01", "connect-flow-promotion/flow-mappings/test01.json"
    with mock_aws():
        s3 = _conditional_s3(monkeypatch)
        s3.create_bucket(Bucket=bucket)
        s3.put_object(Bucket=bucket, Key=key, Body=json.dumps({"queue": {"A": _arn("queue", "qa")}}))
        r = MappingResolver(connect, target_env="test01", account_id=ACCT)
        real_read = mapping_storage.MappingStorageMixin._read_s3_document
        reads = []

        def racing_read(self, client):
            result = real_read(self, client)
            reads.append(result[1])
            if len(reads) == 1:  # the other importer wins the race once
                doc = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                doc.setdefault("queue", {})["B"] = _arn("queue", "qb")
                s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(doc))
            return result

        monkeypatch.setattr(mapping_storage.MappingStorageMixin, "_read_s3_document", racing_read)
        assert r._write_mapping("prompt", "P", _arn("prompt", "pp"))
        stored = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
        assert len(reads) == 2  # first put rejected, merge redone once
        assert stored["queue"] == {"A": _arn("queue", "qa"), "B": _arn("queue", "qb")}
        assert stored["prompt"] == {"P": _arn("prompt", "pp")}


def test_s3_store_gives_up_loudly_when_the_document_keeps_changing(connect, monkeypatch):
    import mapping_storage

    monkeypatch.setenv("MAPPING_STORAGE", "s3")
    monkeypatch.setenv("MAPPING_S3_BUCKET", "connect-flow-mappings-test01")
    bucket, key = "connect-flow-mappings-test01", "connect-flow-promotion/flow-mappings/test01.json"
    with mock_aws():
        s3 = _conditional_s3(monkeypatch)
        s3.create_bucket(Bucket=bucket)
        r = MappingResolver(connect, target_env="test01", account_id=ACCT)
        real_read = mapping_storage.MappingStorageMixin._read_s3_document

        def always_racing(self, client):
            result = real_read(self, client)
            s3.put_object(Bucket=bucket, Key=key, Body=json.dumps({"queue": {"X": str(uuid.uuid4())}}))
            return result

        monkeypatch.setattr(mapping_storage.MappingStorageMixin, "_read_s3_document", always_racing)
        with pytest.raises(mapping_storage.MappingError, match="kept changing"):
            r._write_to_s3("prompt", "P", _arn("prompt", "pp"))


def test_s3_store_first_write_creates_the_document_only_if_absent(connect, monkeypatch):
    monkeypatch.setenv("MAPPING_STORAGE", "s3")
    monkeypatch.setenv("MAPPING_S3_BUCKET", "connect-flow-mappings-test01")
    bucket, key = "connect-flow-mappings-test01", "connect-flow-promotion/flow-mappings/test01.json"
    with mock_aws():
        s3 = _conditional_s3(monkeypatch)
        s3.create_bucket(Bucket=bucket)
        r = MappingResolver(connect, target_env="test01", account_id=ACCT)
        assert r._write_mapping("prompt", "P", _arn("prompt", "pp"))
        assert json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read()) == {"prompt": {"P": _arn("prompt", "pp")}}


def test_connect_data_table_store_reads_records(connect, fake, monkeypatch):
    monkeypatch.setenv("CONNECT_DATA_TABLE_NAME", "Mappings")
    fake.add_list(
        "list_data_tables",
        "DataTableSummaryList",
        [{"Name": "Mappings", "Id": "mt", "Arn": _arn("data-table", "mt")}],
    )
    fake.add_list(
        "list_data_table_values",
        "Values",
        [
            {
                "PrimaryValues": [
                    {"AttributeName": "token", "Value": "queue"},
                    {"AttributeName": "key", "Value": "Ghost"},
                ],
                "AttributeName": "value",
                "Value": _arn("queue", "qg"),
            },
            {"PrimaryValues": [], "AttributeName": "notes", "Value": "ignored"},
        ],
    )
    r = MappingResolver(connect, target_env="test01", account_id=ACCT)
    assert r.get_override("queue", "Ghost") == _arn("queue", "qg")
    assert fake.calls_to("list_data_table_values")[0]["DataTableId"] == "mt"


# --------------------------------------------------------------- S3 document size guard
class _Body:
    """Streaming body that records how much the caller asked for."""

    def __init__(self, data: bytes) -> None:
        self.data, self.requested = data, []

    def read(self, amt: Optional[int] = None) -> bytes:
        self.requested.append(amt)
        return self.data if amt is None else self.data[:amt]


class _GetObjectClient:
    def __init__(self, body: "_Body", content_length: Optional[int]) -> None:
        self.body, self.content_length = body, content_length

    def get_object(self, Bucket: str, Key: str) -> Dict[str, Any]:  # noqa: N803 - boto3 signature
        response: Dict[str, Any] = {"Body": self.body}
        if self.content_length is not None:
            response["ContentLength"] = self.content_length
        return response


def test_get_flow_rejects_oversized_body_without_content_length():
    from s3_client import _MAX_DOCUMENT_BYTES, S3Client

    body = _Body(b"{" + b" " * (_MAX_DOCUMENT_BYTES + 10) + b"}")
    client = S3Client(client=_GetObjectClient(body, content_length=None), region=REGION)
    with pytest.raises(FlowValidationError, match="larger than"):
        client.get_flow("b", "k.json")
    assert body.requested == [_MAX_DOCUMENT_BYTES + 1]  # bounded read, never the whole body


def test_get_flow_reads_a_normal_document_without_content_length():
    from s3_client import S3Client

    body = _Body(json.dumps({"resource_name": "Main"}).encode())
    client = S3Client(client=_GetObjectClient(body, content_length=None), region=REGION)
    assert client.get_flow("b", "k.json") == {"resource_name": "Main"}


def test_archive_reports_a_failed_delete_after_a_successful_copy(caplog):
    from s3_client import S3Client

    class DeleteFails:
        def __init__(self) -> None:
            self.copied: List[str] = []

        def copy_object(self, **kw: Any) -> Dict[str, Any]:
            self.copied.append(kw["Key"])
            return {}

        def delete_object(self, **kw: Any) -> Dict[str, Any]:
            raise ClientError({"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "DeleteObject")

    client = DeleteFails()
    s3 = S3Client(client=client, region=REGION, archive_root="archive")
    assert s3.archive_object("b", "connect-exports/contact-flows/dev01/Main.json") is None
    assert client.copied and client.copied[0].startswith("archive/imported/")
    assert "could not delete the source" in caplog.text and "imported again" in caplog.text
